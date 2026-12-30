"""Langfuse 追蹤（用假的 client）與 Claude 認證（訂閱優先、API key 備援）。"""
import contextlib
import os

import pytest

import llm
import tracing
from test_modelflow import client, cube_stl, pytestmark  # noqa: F401
from test_qwenflow import ollama, upload, get  # noqa: F401


class FakeObs:
    def __init__(self, rec, parent, **kw):
        self.kw, self.parent, self.updates = kw, parent, {}
        rec.append(self)

    def update(self, **kw):
        for k, v in kw.items():
            if k == "metadata" and isinstance(v, dict):
                self.updates.setdefault("metadata", {}).update(v)
            else:
                self.updates[k] = v


class FakeLangfuse:
    def __init__(self):
        self.obs, self.stack, self.traces = [], [], []

    @contextlib.contextmanager
    def start_as_current_observation(self, **kw):
        o = FakeObs(self.obs, self.stack[-1] if self.stack else None, **kw)
        self.stack.append(o)
        try:
            yield o
        finally:
            self.stack.pop()

    @contextlib.contextmanager
    def propagate(self, **kw):
        self.traces.append(kw)
        yield

    def flush(self):
        pass


@pytest.fixture()
def fake_lf():
    lf = FakeLangfuse()
    tracing.reset(lf, lf.propagate)
    yield lf
    tracing.reset()


def test_slice_flow_trace(client, ollama, fake_lf, monkeypatch):
    app, c, tmp = client
    url, calls = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    mid = upload(c, tmp)
    app.flow.process(mid)
    assert get(c, mid)["status"] == "review"
    assert fake_lf.traces[0]["trace_name"] == "slice_model" and fake_lf.traces[0]["session_id"] == f"model-{mid}"
    by = lambda n: [o for o in fake_lf.obs if o.kw["name"] == n]
    root = by("slice_model")[0]
    assert root.updates["output"]["status"] == "review" and root.updates["output"]["rounds"] == 2
    rounds = by("第 1 輪") + by("第 2 輪")
    assert [r.parent for r in rounds] == [root, root]
    assert rounds[0].updates["output"]["pass"] is False and rounds[1].updates["output"]["pass"] is True
    qwen = [o for o in by("ollama:slice") if o.parent is rounds[0]][0]
    assert qwen.kw["as_type"] == "generation" and qwen.kw["model"] == "qwen4-35b-a3b-64k:latest"
    assert qwen.kw["model_parameters"]["num_ctx"] == 65536 and qwen.updates["output"]
    review = [o for o in by("claude:review") if o.parent is rounds[0]][0]
    assert review.updates["usage_details"] == {"input": 1200, "output": 80}
    assert review.updates["cost_details"] == {"total": 0.01} and review.updates["model"] == "claude-sonnet-5-6"
    assert review.updates["metadata"]["cost_usd_estimated"] == 0.01    # 沒設 API key：成本是估算
    assert by("PrusaSlicer 切片")[0].parent is rounds[0]


def test_disabled_without_env(monkeypatch):
    for k in ("LANGFUSE_BASE_URL", "LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    tracing.reset()
    with tracing.trace("x") as t, tracing.generation("g", model="m") as g:
        t.update(output=1)
        g.error("nothing happens")
    assert tracing.client() is None
    tracing.reset()


def test_auth_prefers_subscription():
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "o", "ANTHROPIC_API_KEY": "a", "PATH": "/bin"}
    cmd, e, mode = llm.claude_auth(["claude", "-p", "hi"], env)
    assert mode == "oauth" and "ANTHROPIC_API_KEY" not in e and "--bare" not in cmd
    cmd, e, mode = llm.claude_auth(["claude", "-p", "hi"], {"ANTHROPIC_API_KEY": "a", "CLAUDE_CODE_OAUTH_TOKEN": ""})
    assert mode == "api" and cmd[1] == "--bare" and "CLAUDE_CODE_OAUTH_TOKEN" not in e
    assert llm.claude_auth(["claude"], {})[2] == "none"


def test_oauth_expired_falls_back_to_api_key(client, monkeypatch, tmp_path, fake_lf):
    app, c, tmp = client
    log = tmp_path / "auth.log"
    monkeypatch.setenv("FAKE_AUTH_LOG", str(log))
    monkeypatch.setenv("FAKE_OAUTH_EXPIRED", "1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sub-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-key")
    # 整個 Claude 流程：訂閱失效 → 改用 API key 成功
    c.post("/api/modelflow/settings", json={"flow_pipeline": "claude"})
    mid = upload(c, tmp)
    app.flow.process(mid)
    assert get(c, mid)["status"] == "review", get(c, mid)["error"]
    # 單次呼叫（使用建議）也一樣
    assert c.post("/api/tips/refresh").status_code == 200
    lines = log.read_text().splitlines()
    assert lines[0] == "oauth api_key=False oauth=True" and lines[1] == "api api_key=True oauth=False"
    assert lines[2].startswith("oauth") and lines[3].startswith("api")
    gens = [o for o in fake_lf.obs if o.kw["name"].startswith("claude:")]
    assert gens[0].updates["level"] == "ERROR" and gens[1].kw["metadata"]["auth"] == "api"
    assert 'pw_claude_auth_fallback_total{purpose="agent"} 1' in c.get("/metrics").get_data(as_text=True)


def test_no_fallback_without_api_key(client, monkeypatch, tmp_path):
    app, c, tmp = client
    log = tmp_path / "auth.log"
    monkeypatch.setenv("FAKE_AUTH_LOG", str(log))
    monkeypatch.setenv("FAKE_OAUTH_EXPIRED", "1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sub-token")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c.post("/api/modelflow/settings", json={"flow_pipeline": "claude"})
    mid = upload(c, tmp)
    with pytest.raises(RuntimeError, match="OAuth"):
        app.flow.process(mid)
    assert log.read_text().splitlines() == ["oauth api_key=False oauth=True"]
