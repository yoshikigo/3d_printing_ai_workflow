"""本地模型（Ollama）呼叫：分「切片」和「看圖」兩組，各有主要與備援端點，並記錄 Prometheus 指標。

每組依序試：主要 → 備援。都失敗就丟 AllFailed，呼叫端再交給 Claude。
網址可以填 Tailscale IP，例如 http://100.64.0.10:11434。
"""
import os
import subprocess
import threading
import time

import requests
import errlog

import tracing

GROUPS = {
    "slice": {"label": "切片模型", "url": "ollama_url", "model": "qwen_model",
              "fb_url": "slice_fallback_url", "fb_model": "slice_fallback_model"},
    "vision": {"label": "看圖模型", "url": "vision_url", "model": "vision_model",
               "fb_url": "vision_fallback_url", "fb_model": "vision_fallback_model"},
}


def defaults():
    """設定預設值（讀環境變數）。切片模型預設在 11434（3090），看圖模型在 11435（3080 Ti）。"""
    e = os.environ.get
    return {
        "ollama_url": e("OLLAMA_URL", "http://localhost:11434"),
        "qwen_model": e("PW_QWEN_MODEL", "qwen4-35b-a3b-64k:latest"),
        "slice_fallback_url": e("PW_SLICE_FALLBACK_URL", ""),
        "slice_fallback_model": e("PW_SLICE_FALLBACK_MODEL", ""),
        # 切片模型的上下文長度。實測 qwen4-35b-a3b-64k 用 65536 在 3090 上約 21 GB、100% GPU
        "slice_num_ctx": e("PW_SLICE_NUM_CTX", "65536"),
        "vision_url": e("PW_VISION_URL", "http://localhost:11435"),
        "vision_model": e("PW_VISION_MODEL", "qwen3-vl:8b"),
        "vision_fallback_url": e("PW_VISION_FALLBACK_URL", ""),
        "vision_fallback_model": e("PW_VISION_FALLBACK_MODEL", ""),
    }


class AllFailed(Exception):
    pass


# ------------------------------------------------------------------ 指標
class Metrics:
    BUCKETS = (0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, float("inf"))

    def __init__(self):
        self.lock = threading.Lock()
        self.counters = {}     # (name, labels tuple) -> value
        self.hist = {}         # (name, labels tuple) -> [bucket counts..., sum, count]
        self.gauges = {}

    @staticmethod
    def _key(name, labels):
        return name, tuple(sorted(labels.items()))

    def inc(self, name, labels, v=1):
        with self.lock:
            k = self._key(name, labels)
            self.counters[k] = self.counters.get(k, 0) + v

    def set(self, name, labels, v):
        with self.lock:
            self.gauges[self._key(name, labels)] = v

    def observe(self, name, labels, seconds):
        with self.lock:
            k = self._key(name, labels)
            h = self.hist.setdefault(k, [0] * len(self.BUCKETS) + [0.0, 0])
            for i, b in enumerate(self.BUCKETS):
                if seconds <= b:
                    h[i] += 1
            h[-2] += seconds
            h[-1] += 1

    @staticmethod
    def _fmt(labels):
        if not labels:
            return ""
        esc = lambda v: str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
        return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in labels) + "}"

    def render(self, extra=()):
        """extra：[(name, type, help, [(labels dict, value), ...]), ...] 由資料庫算出的指標。"""
        out, seen = [], set()

        def head(name, typ, help_):
            if name not in seen:
                seen.add(name)
                out.append(f"# HELP {name} {help_}")
                out.append(f"# TYPE {name} {typ}")

        helps = HELP
        with self.lock:
            for (name, labels), v in sorted(self.counters.items()):
                head(name, "counter", helps.get(name, name))
                out.append(f"{name}{self._fmt(labels)} {v}")
            for (name, labels), v in sorted(self.gauges.items()):
                head(name, "gauge", helps.get(name, name))
                out.append(f"{name}{self._fmt(labels)} {v}")
            for (name, labels), h in sorted(self.hist.items()):
                head(name, "histogram", helps.get(name, name))
                for i, b in enumerate(self.BUCKETS):
                    le = "+Inf" if b == float("inf") else str(b)
                    out.append(f"{name}_bucket{self._fmt(labels + (('le', le),))} {h[i]}")
                out.append(f"{name}_sum{self._fmt(labels)} {round(h[-2], 3)}")
                out.append(f"{name}_count{self._fmt(labels)} {h[-1]}")
        for name, typ, help_, samples in extra:
            head(name, typ, help_)
            for labels, v in samples:
                out.append(f"{name}{self._fmt(tuple(sorted(labels.items())))} {v}")
        return "\n".join(out) + "\n"


HELP = {
    "pw_llm_requests_total": "本地模型呼叫次數（依組別、主要/備援、端點、模型、結果）",
    "pw_llm_request_duration_seconds": "本地模型呼叫延遲",
    "pw_llm_fallback_total": "主要端點失敗、改用備援的次數",
    "pw_llm_all_failed_total": "主要和備援都失敗、改交給 Claude 的次數",
    "pw_llm_endpoint_up": "端點最後一次呼叫是否成功（1 成功、0 失敗）",
    "pw_llm_active_endpoint": "各組目前使用中的端點（值為 1）",
    "pw_claude_calls_total": "Claude Code 呼叫次數（依用途與結果）",
    "pw_claude_auth_fallback_total": "訂閱登入失敗（登入失效、額度用完）改用 API key 的次數",
    "pw_claude_model_fallback_total": "難題模型（Opus）額度用完或不能用，改用平常模型的次數",
    "pw_claude_call_duration_seconds": "Claude Code 呼叫時間",
    "pw_cv_triggers_total": "OpenCV 觸發次數（依異常種類）",
    "pw_cv_false_alarms_total": "OpenCV 觸發後被否決的誤報次數（rejected_by：detector／vision_model／claude）",
    "pw_cv_confirmed_total": "OpenCV 觸發後經 Claude 確認、真的警示的次數",
    "pw_cv_unchecked_total": "OpenCV 觸發後模型都無法判斷的次數",
    "pw_vision_layer_total": "攝影機各層判斷次數（layer：obico／yolo／vision_model／claude；verdict：flag／pass／error）",
    "pw_layer_false_alarms_total": "某一層說有問題、最後沒有警示的次數（該層的誤報）",
    "pw_detector_duration_seconds": "偵測模型（Obico／YOLO）回應時間",
}

metrics = Metrics()


# ------------------------------------------------------------------ 端點選擇
class LLM:
    def __init__(self, get_settings):
        self.get_settings = get_settings
        self.active = {}          # group -> {"role","url","model","at","ok","error"}
        self._vision_cache = {}   # (url, model) -> (bool, ts)

    def endpoints(self, group):
        st = self.get_settings()
        g = GROUPS[group]
        eps = [{"role": "primary", "url": st.get(g["url"]) or "", "model": st.get(g["model"]) or ""}]
        if st.get(g["fb_url"]) and st.get(g["fb_model"]):
            eps.append({"role": "fallback", "url": st[g["fb_url"]], "model": st[g["fb_model"]]})
        return [e for e in eps if e["url"] and e["model"]]

    def _num_ctx(self, group):
        """上下文長度（0 或空白 = 用模型自己的設定）。"""
        if group != "slice":
            return 0
        try:
            return max(0, int(self.get_settings().get("slice_num_ctx") or 0))
        except ValueError:
            return 0

    def supports_images(self, url, model):
        hit = self._vision_cache.get((url, model))
        if hit and time.time() - hit[1] < 600:
            return hit[0]
        try:
            r = requests.post(url.rstrip("/") + "/api/show", json={"model": model}, timeout=10)
            ok = "vision" in (r.json().get("capabilities") or [])
        except (requests.RequestException, ValueError):
            ok = False
        self._vision_cache[(url, model)] = (ok, time.time())
        return ok

    def chat(self, group, build, timeout=900, need_vision=False, want_images=False):
        """build(vision: bool) 回傳不含 model 的 /api/chat body。回傳 (回應 json, 用到的端點資訊)。

        need_vision：一定要能看圖（不能看圖的端點直接跳過）；want_images：能看圖就給圖，不能就只給文字。"""
        errors = []
        eps = self.endpoints(group)
        for i, ep in enumerate(eps):
            vision = self.supports_images(ep["url"], ep["model"]) if (need_vision or want_images) else False
            if need_vision and not vision:
                errors.append(f"{ep['role']} {ep['model']} 不支援圖片")
                metrics.inc("pw_llm_requests_total", {"group": group, "role": ep["role"], "endpoint": ep["url"],
                                                      "model": ep["model"], "outcome": "no_vision"})
                continue
            body = dict(build(vision), model=ep["model"])
            ctx = self._num_ctx(group)
            if ctx:
                body["options"] = {**(body.get("options") or {}), "num_ctx": ctx}
            labels = {"group": group, "role": ep["role"], "endpoint": ep["url"], "model": ep["model"]}
            t0 = time.time()
            with tracing.generation(f"ollama:{group}", model=ep["model"], input=tracing.ollama_input(body),
                                    model_parameters=body.get("options"),
                                    metadata={"group": group, "role": ep["role"], "endpoint": ep["url"],
                                              "images": vision}) as gen:
                try:
                    r = requests.post(ep["url"].rstrip("/") + "/api/chat", json=body, timeout=timeout)
                    r.raise_for_status()
                    data = r.json()
                    outcome = "ok"
                    tracing.ollama_result(gen, data)
                except (requests.RequestException, ValueError) as e:
                    data, outcome = None, "error"
                    why = ("連不上" if isinstance(e, requests.ConnectionError) else "逾時" if isinstance(e, requests.Timeout)
                           else str(e)[:120])
                    errors.append(f"{'主要' if ep['role'] == 'primary' else '備援'}（{ep['url']}，{ep['model']}）{why}")
                    errlog.report(GROUPS.get(group, {}).get("label", group), errors[-1], "warning")
                    gen.error(why)
            dt = time.time() - t0
            metrics.inc("pw_llm_requests_total", {**labels, "outcome": outcome})
            metrics.observe("pw_llm_request_duration_seconds", labels, dt)
            metrics.set("pw_llm_endpoint_up", labels, 1 if data is not None else 0)
            if data is not None:
                if i > 0:
                    metrics.inc("pw_llm_fallback_total", {"group": group, "to_endpoint": ep["url"], "to_model": ep["model"]})
                for e in eps:
                    metrics.set("pw_llm_active_endpoint", {"group": group, "role": e["role"], "endpoint": e["url"],
                                                           "model": e["model"]}, 1 if e is ep else 0)
                self.active[group] = {**ep, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "ok": True, "vision": vision,
                                      "seconds": round(dt, 1), "error": "；".join(errors) or None}
                return data, self.active[group]
        metrics.inc("pw_llm_all_failed_total", {"group": group})
        errlog.report(GROUPS.get(group, {}).get("label", group), "主要和備援都不能用，改由 Claude 處理：" + "；".join(errors))
        self.active[group] = {"role": "claude", "url": "", "model": "Claude", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                              "ok": False, "error": "；".join(errors) or "沒有設定端點"}
        raise AllFailed("；".join(errors) or "沒有設定本地模型端點")

    def check(self, group):
        """設定頁的「測試」：逐一檢查每個端點。"""
        out = []
        for ep in self.endpoints(group):
            try:
                r = requests.get(ep["url"].rstrip("/") + "/api/tags", timeout=5)
                names = [m.get("name") for m in r.json().get("models", [])]
                ok = ep["model"] in names
                msg = "正常" if ok else f"連得上，但沒有 {ep['model']}（已有：{', '.join(names[:8]) or '無'}）"
                if ok and group == "vision" and not self.supports_images(ep["url"], ep["model"]):
                    ok, msg = False, f"{ep['model']} 不支援圖片"
            except requests.ConnectionError:
                ok, msg = False, "連不上（確認 Ollama 有開、OLLAMA_HOST 有對外、Tailscale 有連線）"
            except Exception as e:
                ok, msg = False, f"連不上：{str(e)[:100]}"
            metrics.set("pw_llm_endpoint_up", {"group": group, "role": ep["role"], "endpoint": ep["url"],
                                               "model": ep["model"]}, 1 if ok else 0)
            out.append({**ep, "ok": ok, "message": msg})
        return out


def record_claude(purpose, ok, seconds):
    metrics.inc("pw_claude_calls_total", {"purpose": purpose, "outcome": "ok" if ok else "error"})
    metrics.observe("pw_claude_call_duration_seconds", {"purpose": purpose}, seconds)


# ------------------------------------------------------------------ Claude Code 認證
# 主要用訂閱登入（CLAUDE_CODE_OAUTH_TOKEN，`claude setup-token` 拿到的）；ANTHROPIC_API_KEY 是選用的備援：
# 沒有訂閱 token，或訂閱那次因為登入失效／額度用完失敗時，才改用 API key（按用量計費）。
AUTH_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
FALLBACK_HINTS = ("401", "403", "429", "authenticat", "oauth", "/login", "expired", "invalid api key",
                  "usage limit", "rate limit", "rate_limit", "credit", "quota")


def claude_auth(cmd, env=None, mode=None):
    """回傳 (cmd, env, mode)。mode：oauth（訂閱）／api（API key，加 --bare）／none（用容器裡已登入的帳號）。"""
    env = {k: v for k, v in (env if env is not None else os.environ).items() if not (k in AUTH_KEYS and not v)}
    if mode is None:
        mode = "oauth" if env.get("CLAUDE_CODE_OAUTH_TOKEN") else "api" if env.get("ANTHROPIC_API_KEY") else "none"
    cmd = [c for c in cmd if c != "--bare"]
    if mode == "oauth":
        env.pop("ANTHROPIC_API_KEY", None)      # 兩個都有時 Claude Code 會優先用 API key，所以拿掉
    elif mode == "api":
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        cmd.insert(1, "--bare")
    return cmd, env, mode


def should_fallback(mode, text, env=None):
    """訂閱那次失敗、看起來是登入或額度問題，而且有設 API key → 改用 API key 再試一次。"""
    if mode != "oauth" or not (env if env is not None else os.environ).get("ANTHROPIC_API_KEY"):
        return False
    t = (text or "").lower()
    return any(h in t for h in FALLBACK_HINTS)


# ------------------------------------------------------------------ Claude 模型
MODEL_HINTS = ("limit", "quota", "429", "529", "overloaded", "model")


def with_model(cmd, model):
    """指定 claude 指令用哪個模型；空白 = 不指定，由 ANTHROPIC_MODEL 或 Claude Code 的預設決定。"""
    if "--model" in cmd:
        i = cmd.index("--model")
        cmd = cmd[:i] + cmd[i + 2:]
    return cmd + ["--model", model] if model else list(cmd)


def should_downgrade(out, stderr=""):
    """難題模型那次失敗，看起來是額度或模型不能用 → 改用平常的模型。"""
    out = out if isinstance(out, dict) else {}
    if out and not out.get("is_error"):
        return False
    t = f"{out.get('result') or ''}\n{stderr or ''}".lower()
    return any(h in t for h in MODEL_HINTS)


def report_downgrade(purpose, model, fallback, why):
    metrics.inc("pw_claude_model_fallback_total", {"purpose": purpose})
    errlog.report("Claude", f"{model} 不能用，這次改用 {fallback or '預設模型'}：{str(why)[:200]}", "warning")


def used_model(out, asked=""):
    """Claude Code 回報實際用的模型。會列出好幾個（例如背景用的 Haiku）時，優先回報指定的那個，其次是花費最多的。"""
    mu = (out or {}).get("modelUsage") or {}
    if not mu:
        return asked or None
    if asked in mu:
        return asked
    return max(mu, key=lambda k: (mu[k] or {}).get("costUSD") or 0)


def run_claude(cmd, purpose, fallback_model=None, **kw):
    """subprocess.run 包一層：處理認證（訂閱優先、API key 備援）、記錄 Claude 呼叫次數與時間、送 Langfuse。

    fallback_model：指定的模型額度用完或不能用時，改用這個模型再試一次（None = 不換）。
    會先試訂閱的平常模型，還是不行才輪到按用量計費的 API key。"""
    base_env = kw.pop("env", None)
    cmd0, env, mode = claude_auth(cmd, base_env)
    for attempt in (1, 2):
        t0 = time.time()
        outcome = "ok"
        with tracing.generation(f"claude:{purpose}", model=tracing.claude_model(cmd0) or "claude",
                                input=tracing.claude_prompt(cmd0),
                                metadata={"purpose": purpose, "auth": mode, "attempt": attempt}) as gen:
            try:
                p = subprocess.run(cmd0, env=tracing.with_traceparent(env), **kw)
                if p.returncode:
                    outcome = "error"
                elif '"is_error":true' in (p.stdout or "").replace(" ", ""):
                    outcome = "error"
                if isinstance(p.stdout, str):
                    tracing.claude_result(gen, tracing.parse_last_json(p.stdout), estimated=mode != "api")
                if p.returncode:
                    gen.error(f"exit {p.returncode}：{(p.stderr or '')[-300:]}")
            except Exception:
                outcome = "error"
                raise
            finally:
                record_claude(purpose, outcome == "ok", time.time() - t0)
        if outcome != "ok" and fallback_model is not None:
            out = tracing.parse_last_json(p.stdout)
            if should_downgrade(out, p.stderr):
                report_downgrade(purpose, tracing.claude_model(cmd), fallback_model,
                                 (out or {}).get("result") or p.stderr)
                return run_claude(with_model(cmd, fallback_model), purpose, env=base_env, **kw)
        if outcome == "ok" or attempt == 2 or not should_fallback(
                mode, f"{p.stdout or ''}\n{p.stderr or ''}", base_env):
            return p
        metrics.inc("pw_claude_auth_fallback_total", {"purpose": purpose})
        errlog.report("Claude", "訂閱登入失敗（登入失效或額度用完），這次改用 API key："
                      + f"{p.stderr or p.stdout or ''}"[-200:], "warning")
        cmd0, env, mode = claude_auth(cmd, base_env, mode="api")
    return p
