"""難題判定（difficulty.py）和 Claude 模型切換：平常用 Sonnet，難題換 Opus，不能用時退回 Sonnet。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
import difficulty  # noqa: E402
import examset  # noqa: E402
import stltools  # noqa: E402

from test_modelflow import client, pytestmark as needs_slicer  # noqa: E402,F401
from test_qwenflow import get, ollama, upload  # noqa: E402,F401

SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"


def assess(tmp, tris, name="part", **kw):
    p = tmp / f"{name}.stl"
    examset.write_stl(tris, p)
    return difficulty.assess([p], {p.name: stltools.info(stltools.read_stl(p))}, **kw)


def test_simple_models_are_not_hard(tmp_path):
    assert assess(tmp_path, examset.boxes((0, 0, 0, 20, 20, 20))) == []
    assert assess(tmp_path, examset.boxes((0, 0, 0, 40, 40, 3)), notes="一般杯墊") == []


def test_geometry_reasons(tmp_path):
    ball = [(0.5, 0), *[(20 * (1 - (1 - i / 10) ** 2) ** 0.5, 2 * i) for i in range(1, 20)], (0.5, 40)]
    r = assess(tmp_path, examset.lathe(ball))
    assert any("沒有夠大的平底面" in x for x in r) and any(x.startswith("懸空多") for x in r)
    assert any(x.startswith("有薄壁") for x in assess(tmp_path, examset.boxes((0, 0, 0, 40, 40, 0.8))))
    # 線軸：立著印貼床最穩但有懸空，躺著懸空較少
    bobbin = next(i for i in examset.BUILTIN if i["key"] == "bobbin")["mesh"]()
    assert any("不是同一個方向" in x for x in assess(tmp_path, bobbin))


@pytest.mark.parametrize("kw,hard", [
    ({"notes": "蓋子有卡榫"}, True), ({"name": "box_snap-lid"}, True), ({"name": "cable_clip"}, True),
    ({"author": "This uses a snap-fit lid"}, True),
    ({"author": "Forum threads | Clips | tolerance"}, False),      # 網站選單的字不算
    ({"name": "eclipse"}, False), ({"notes": "放桌上的盒子"}, False)])
def test_fit_words(tmp_path, kw, hard):
    assert bool(assess(tmp_path, examset.boxes((0, 0, 0, 20, 20, 20)), **kw)) is hard


@pytest.fixture()
def log(tmp_path, monkeypatch):
    p = tmp_path / "models.log"
    monkeypatch.setenv("FAKE_MODEL_LOG", str(p))
    monkeypatch.setenv("ANTHROPIC_MODEL", "should-be-overridden")
    return lambda: [tuple(x.split()[:2]) for x in p.read_text().splitlines()]


def run(client, ollama, notes="", **settings):
    app, c, tmp = client
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": ollama[0], **settings})
    mid = upload(c, tmp)
    if notes:
        app.flow._update(mid, notes=notes)
    app.flow.process(mid)
    m = get(c, mid)
    assert m["status"] == "review", m["error"]
    return m


@needs_slicer
def test_normal_model_uses_sonnet(client, ollama, log):
    m = run(client, ollama)
    assert m["hard"] == [] and log() == [("review", SONNET)] * 2
    assert m["rounds"][0]["claude_model"] == SONNET


@needs_slicer
def test_hard_model_uses_opus_and_can_be_turned_off(client, ollama, log):
    m = run(client, ollama, notes="有卡榫")
    assert "卡榫" in m["hard"][0] and log() == [("review", OPUS)] * 2
    assert m["rounds"][0]["claude_model"] == OPUS
    run(client, ollama, notes="有卡榫", claude_auto_hard=False)
    assert log()[2:] == [("review", SONNET)] * 2


@needs_slicer
def test_takeover_after_max_rounds_uses_opus(client, ollama, log, monkeypatch):
    monkeypatch.setenv("FAKE_REVIEW", "fail")
    m = run(client, ollama, flow_max_rounds=2)
    assert log() == [("review", SONNET)] * 2 + [("agent", OPUS)]
    assert m["hard"] == ["Qwen 2 輪都沒有通過審查"] and m["claude_model"] == OPUS


@needs_slicer
def test_takeover_because_qwen_is_down_is_not_hard(client, log):
    m = run(client, ("http://127.0.0.1:9",))
    assert m["takeover"] and m["hard"] == [] and log() == [("agent", SONNET)]


@needs_slicer
def test_opus_limit_falls_back_to_sonnet_before_api_key(client, ollama, log, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_MODEL_DOWN", OPUS)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "y")
    m = run(client, ollama, notes="有卡榫")
    assert log() == [("review", OPUS), ("review", SONNET)] * 2
    assert m["rounds"][0]["claude_model"] == SONNET
    monkeypatch.setenv("FAKE_REVIEW", "fail")
    m = run(client, ollama, flow_max_rounds=1)
    assert log()[-2:] == [("agent", OPUS), ("agent", SONNET)] and m["claude_model"] == SONNET
    assert " api" not in (tmp_path / "models.log").read_text()      # 都用訂閱，沒有動到按量計費的 API key
    errs = client[1].get("/api/errors").get_json()["errors"]
    assert any("claude-opus-5-6 不能用" in e["message"] for e in errs)


@needs_slicer
def test_failed_print_analysis_uses_opus(client, ollama, log):
    app, c, _ = client
    m = run(client, ollama)
    pid = m["project_id"]
    for result, want in (("failed", OPUS), ("success", SONNET)):
        c.post(f"/api/projects/{pid}/feedback", data={"model_id": m["id"], "notes": "x", "result": result})
        app.projects.analyse(pid)
        assert log()[-1] == ("analyse", want)
        assert c.get(f"/api/projects/{pid}").get_json()["project"]["proposal"]["model"] == want


@needs_slicer
def test_model_settings(client, log):
    app, c, _ = client
    assert c.post("/api/modelflow/settings", json={"claude_model": "a b; rm"}).status_code == 400
    assert c.post("/api/modelflow/settings", json={"claude_model": "", "claude_hard_model": OPUS}).status_code == 200
    assert app.flow.pick_model(False) == ("", None) and app.flow.pick_model(True) == (OPUS, "")
