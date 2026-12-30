"""Langfuse 追蹤（選用）。

設了 LANGFUSE_BASE_URL（或 LANGFUSE_HOST）、LANGFUSE_PUBLIC_KEY、LANGFUSE_SECRET_KEY 才會送；沒設、或沒裝 langfuse
套件，所有函式都什麼也不做。追蹤出錯也絕對不能讓切片或攝影機流程失敗，所以每一步都包了 try。

結構：
- trace()：一個流程一條 trace，例如一個模型的切片流程（session = model-<id>）、一次攝影機檢查、一次重印分析。
- span()：流程裡的一段，例如「第 2 輪」「PrusaSlicer 切片」。
- generation()：一次模型呼叫（Ollama 或 Claude），記輸入、輸出、token、成本、延遲。
"""
import contextlib
import json
import logging
import os
import threading

log = logging.getLogger("tracing")
_client = None
_propagate = None   # langfuse.propagate_attributes（設定 trace 名稱、session、tags）
_tried = False
_lock = threading.Lock()


def enabled():
    e = os.environ.get
    return bool((e("LANGFUSE_BASE_URL") or e("LANGFUSE_HOST")) and e("LANGFUSE_PUBLIC_KEY") and e("LANGFUSE_SECRET_KEY"))


def client():
    """Langfuse client；沒設定或載入失敗回 None（只試一次）。"""
    global _client, _propagate, _tried
    if _tried:
        return _client
    with _lock:
        if _tried:
            return _client
        _tried = True
        if not enabled():
            return None
        try:
            from langfuse import Langfuse, propagate_attributes
            _propagate = propagate_attributes
            _client = Langfuse(environment=os.environ.get("LANGFUSE_TRACING_ENVIRONMENT") or None)
            log.info("Langfuse 追蹤已啟用：%s", os.environ.get("LANGFUSE_BASE_URL") or os.environ.get("LANGFUSE_HOST"))
        except Exception as e:  # 套件沒裝、版本不對
            log.warning("Langfuse 無法啟用：%s", e)
            _client = None
    return _client


def reset(new_client=None, propagate=None):
    """測試用：換掉 client（None = 下次重新讀環境變數）。"""
    global _client, _propagate, _tried
    _client, _propagate, _tried = new_client, propagate, new_client is not None


class Obs:
    """包一層 Langfuse observation；沒有 Langfuse 時 update() 什麼也不做。"""

    def __init__(self, obs=None):
        self.obs = obs

    def update(self, **kw):
        if self.obs is None:
            return
        try:
            self.obs.update(**{k: v for k, v in kw.items() if v is not None})
        except Exception as e:
            log.debug("Langfuse update 失敗：%s", e)

    def error(self, message):
        self.update(level="ERROR", status_message=str(message)[:500])


@contextlib.contextmanager
def _observe(as_type, name, trace_attrs=None, **kw):
    c = client()
    if c is None:
        yield Obs()
        return
    stack = contextlib.ExitStack()
    try:
        if trace_attrs is not None and _propagate is not None:
            stack.enter_context(_propagate(**trace_attrs))
        obs = stack.enter_context(c.start_as_current_observation(
            name=name, as_type=as_type, **{k: v for k, v in kw.items() if v is not None}))
    except Exception as e:
        stack.close()
        log.debug("Langfuse 開始 %s 失敗：%s", name, e)
        yield Obs()
        return
    with stack:
        o = Obs(obs)
        try:
            yield o
        except BaseException as e:
            o.error(f"{type(e).__name__}: {e}")
            raise


def trace(name, session_id=None, tags=None, metadata=None, input=None):
    """一個流程的最外層。session_id 讓同一個模型（重做、Claude 接手、重新切片）的 trace 歸在一起。"""
    attrs = {"trace_name": name}
    if session_id:
        attrs["session_id"] = str(session_id)[:200]
    if tags:
        attrs["tags"] = list(tags)
    if metadata:
        attrs["metadata"] = {k: str(v)[:200] for k, v in metadata.items() if v is not None}
    return _observe("chain", name, trace_attrs=attrs, input=input)


def span(name, input=None, metadata=None, as_type="span"):
    return _observe(as_type, name, input=input, metadata=metadata)


def generation(name, model=None, input=None, model_parameters=None, metadata=None):
    return _observe("generation", name, model=model, input=input,
                    model_parameters={k: v for k, v in (model_parameters or {}).items()
                                      if isinstance(v, (str, int, float, bool))} or None,
                    metadata=metadata)


# ------------------------------------------------------------------ 幫手
def ollama_input(body):
    """Ollama /api/chat 的 messages，圖片（base64）換成張數，不把整張圖塞進 trace。"""
    out = []
    for m in body.get("messages") or []:
        m = dict(m)
        if m.get("images"):
            m["images"] = f"[{len(m['images'])} 張圖片]"
        out.append(m)
    return out


def ollama_result(gen, data):
    """把 Ollama 回應的內容、token 數、模型內部時間記到 generation。"""
    msg = (data or {}).get("message") or {}
    usage = {}
    if data.get("prompt_eval_count") is not None:
        usage["input"] = int(data["prompt_eval_count"])
    if data.get("eval_count") is not None:
        usage["output"] = int(data["eval_count"])
    ns = lambda k: round(data[k] / 1e9, 3) if data.get(k) else None
    gen.update(output=msg.get("content"), usage_details=usage or None,
               metadata={"load_seconds": ns("load_duration"), "prompt_seconds": ns("prompt_eval_duration"),
                         "eval_seconds": ns("eval_duration"), "total_seconds": ns("total_duration")})


def claude_prompt(cmd):
    try:
        return cmd[cmd.index("-p") + 1]
    except (ValueError, IndexError):
        return None


def claude_model(cmd):
    try:
        return cmd[cmd.index("--model") + 1]
    except (ValueError, IndexError):
        return None


def claude_result(gen, out, estimated=True):
    """Claude Code 的 result（--output-format json 或 stream-json 最後一筆）：輸出、token、成本、實際模型。

    estimated：用訂閱登入時不按用量計費，total_cost_usd 只是 Claude Code 依 API 價格算的估算值。"""
    if not isinstance(out, dict):
        return
    u = out.get("usage") or {}
    usage = {k: int(u[src]) for k, src in (("input", "input_tokens"), ("output", "output_tokens"),
                                             ("cache_read_input_tokens", "cache_read_input_tokens"),
                                             ("cache_creation_input_tokens", "cache_creation_input_tokens"))
             if u.get(src) is not None}
    models = list((out.get("modelUsage") or {}).keys())
    cost = out.get("total_cost_usd")
    gen.update(output=out.get("structured_output") if out.get("structured_output") is not None else out.get("result"),
               model=models[0] if models else None,
               usage_details=usage or None,
               cost_details={"total": float(cost)} if cost is not None else None,
               metadata={"cost_usd_estimated" if estimated else "cost_usd": cost,
                         "cost_note": "訂閱登入：依 API 價格估算，實際不另外計費" if estimated else "API key：實際計費",
                         "num_turns": out.get("num_turns"), "duration_ms": out.get("duration_ms"),
                         "claude_session_id": out.get("session_id"), "models": models or None})
    if out.get("is_error"):
        gen.error(str(out.get("result") or "Claude 回報錯誤")[:500])


def parse_last_json(text):
    for line in reversed((text or "").strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def traceparent():
    """目前這個 observation 的 W3C trace context。傳給 `claude -p`（環境變數 TRACEPARENT），
    Claude Code 自己的 OTel spans（如果有設定送到 Langfuse）就會掛在這次呼叫底下，而不是另一條 trace。"""
    if client() is None:
        return None
    try:
        from opentelemetry import trace as ot
        ctx = ot.get_current_span().get_span_context()
        if ctx.is_valid:
            return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{int(ctx.trace_flags):02x}"
    except Exception:
        pass
    return None


def with_traceparent(env):
    tp = traceparent()
    if tp and "TRACEPARENT" not in env:
        env = dict(env, TRACEPARENT=tp)
    return env


def flush():
    c = client()
    if c is not None:
        try:
            c.flush()
        except Exception:
            pass
