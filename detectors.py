"""攝影機的第二層：專門的失敗偵測模型（不用 LLM，快又不花額度）。

- Obico ML API（自架，跑在 Arch NUC 的 GPU 上）：GET /p/?img=<網址>，回傳
  {"detections": [["failure", 信心, [中心x, 中心y, 寬, 高]], ...]}（像素）。它要自己來抓圖，
  所以網站會把這張畫面放在一個一次性的網址（/api/camera/frame/<token>.jpg），
  「網站對外網址」要填 NUC 連得到的位址（例如 SLES 筆電的 Tailscale IP）。
- 自己訓練的 YOLO（trainer/server.py，也跑在 NUC 上）：POST /predict 上傳圖片，回傳
  [{"name": "spaghetti", "conf": 0.8, "box": [x1, y1, x2, y2]}]（0 到 1 的比例）。

兩個都可以開，任何一個認為有問題就往下一層（看圖模型）送。
"""
import base64
import os
import secrets
import threading
import time

import requests
import errlog

import llm

CLASSES = ["spaghetti", "warping", "detached", "blob", "normal"]
CLASS_ZH = {"spaghetti": "炒麵", "warping": "翹邊", "detached": "脫板", "blob": "噴頭結塊", "normal": "正常"}

DEFAULTS = {
    "cam_det_every_frame": "1",          # OpenCV 每次看畫面時，也把同一張給偵測模型看
    "cam_det_obico": "0",
    "cam_obico_url": os.environ.get("PW_OBICO_URL", "http://localhost:3333"),
    "cam_obico_threshold": "0.35",
    "cam_det_yolo": "0",
    "cam_trainer_url": os.environ.get("PW_TRAINER_URL", "http://localhost:8765"),
    "cam_yolo_threshold": "0.40",
    "cam_public_url": os.environ.get("PW_PUBLIC_URL", ""),   # Obico 來抓圖用的網站網址
    "cam_vlm_enabled": "1",               # 第三層：看圖模型（Qwen3-VL）
    "cam_claude_enabled": "1",            # 第四層：Claude 確認
}
OBICO_TOKEN = os.environ.get("PW_OBICO_TOKEN", "")
TRAINER_TOKEN = os.environ.get("PW_TRAINER_TOKEN", "")


# 測試 Obico 能不能抓到本站圖片用的小張灰色 JPEG
TEST_JPEG = base64.b64decode("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+MzZGNywtQFdBRkxOUlNSMj5aYVpQYEpRUk//2wBDAQ4ODhMREyYVFSZPNS01T09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT0//wAARCAAwAEADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDIooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigAooooAKKKKACiiigD/9k=")


class NotReady(Exception):
    """這一層現在不能用（例如 YOLO 還沒有訓練好的模型）：跳過，不算錯誤。"""


def _raise_for(r, what):
    """HTTP 錯誤時把對方回的 message 一起帶出來（Obico 抓不到圖時原因就寫在裡面）。"""
    if r.ok:
        return
    try:
        msg = r.json().get("message") or r.json().get("error") or ""
    except ValueError:
        msg = r.text[:300]
    raise RuntimeError(f"{what} 回應 HTTP {r.status_code}" + (f"：{msg[:400]}" if msg else ""))


def _auth(token):
    return {"Authorization": f"Bearer {token}"} if token else {}


class FrameStore:
    """給 Obico 抓圖用的一次性網址，60 秒後失效。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.frames = {}

    def put(self, data):
        tok = secrets.token_urlsafe(16)
        with self.lock:
            now = time.time()
            self.frames = {k: v for k, v in self.frames.items() if now - v[1] < 60}
            self.frames[tok] = (data, now)
        return tok

    def get(self, tok):
        with self.lock:
            v = self.frames.get(tok)
        return v[0] if v and time.time() - v[1] < 60 else None


class Detectors:
    def __init__(self, get_settings):
        self.get_settings = get_settings
        self.frames = FrameStore()
        self.last = {}

    def enabled(self):
        st = self.get_settings()
        return [n for n in ("obico", "yolo") if st.get(f"cam_det_{n}") == "1"]

    def obico(self, data, st):
        base = (st.get("cam_public_url") or "").rstrip("/")
        if not base:
            raise RuntimeError("沒有設定「網站對外網址」，Obico 抓不到圖")
        tok = self.frames.put(data)
        r = requests.get(st["cam_obico_url"].rstrip("/") + "/p/", params={"img": f"{base}/api/camera/frame/{tok}.jpg"},
                         headers=_auth(OBICO_TOKEN), timeout=20)
        _raise_for(r, "Obico")
        dets = r.json().get("detections") or []
        score = max((float(d[1]) for d in dets), default=0.0)
        th = float(st.get("cam_obico_threshold") or 0.35)
        return {"layer": "obico", "failure": score >= th, "score": round(score, 3), "threshold": th,
                "boxes": [{"name": "failure", "conf": round(float(d[1]), 3), "cxcywh_px": [round(float(x), 1) for x in d[2]]}
                          for d in dets[:10]]}

    def yolo_ready(self, st=None):
        """YOLO 訓練服務有沒有使用中的模型（快取 60 秒，避免每張圖都去問 NUC）。回傳 (ok, 原因)。"""
        c = getattr(self, "_yolo_cache", None)
        if c and time.time() - c[0] < 60:
            return c[1]
        st = st or self.get_settings()
        try:
            r = requests.get(st["cam_trainer_url"].rstrip("/") + "/status", headers=_auth(TRAINER_TOKEN), timeout=5)
            _raise_for(r, "YOLO 訓練服務")
            act = r.json().get("active")
            res = (True, f"使用中的模型：{act}") if act else (False, "尚無訓練模型（資料集滿 300 張後在「偵測資料集」訓練）")
        except requests.ConnectionError:
            res = (False, "連不上 YOLO 訓練服務（確認服務有開、Tailscale 有連線）")
        except Exception as e:
            res = (False, str(e)[:200])
        self._yolo_cache = (time.time(), res)
        return res

    def yolo(self, data, st):
        ok, why = self.yolo_ready(st)
        if not ok:
            raise NotReady(why)
        r = requests.post(st["cam_trainer_url"].rstrip("/") + "/predict", files={"file": ("frame.jpg", data, "image/jpeg")},
                          headers=_auth(TRAINER_TOKEN), timeout=20)
        if r.status_code == 503:          # 訓練服務說還沒有模型：記下來，下一分鐘內不再打
            self._yolo_cache = (time.time(), (False, "尚無訓練模型"))
            raise NotReady("尚無訓練模型")
        _raise_for(r, "YOLO")
        d = r.json()
        th = float(st.get("cam_yolo_threshold") or 0.4)
        bad = [b for b in d.get("detections") or [] if b.get("name") != "normal"]
        score = max((float(b["conf"]) for b in bad), default=0.0)
        top = max(bad, key=lambda b: b["conf"])["name"] if bad else "normal"
        return {"layer": "yolo", "version": d.get("version"), "failure": score >= th, "score": round(score, 3),
                "threshold": th, "class": top if score >= th else "normal", "boxes": (d.get("detections") or [])[:10]}

    def run(self, data, which=None):
        """回傳每個偵測模型的結果；連不上的那一個記成 error，不算有問題也不算沒問題。"""
        st = self.get_settings()
        out = []
        for name in which or self.enabled():
            t0 = time.time()
            try:
                res = getattr(self, name)(data, st)
                verdict = "flag" if res["failure"] else "pass"
            except NotReady as e:
                res = {"layer": name, "failure": None, "skipped": str(e)}
                verdict = "skip"
            except Exception as e:
                res = {"layer": name, "failure": None, "error": str(e)[:400]}
                verdict = "error"
                errlog.report({"obico": "Obico", "yolo": "YOLO"}.get(name, name), f"偵測失敗：{str(e)[:300]}", "warning")
            res["seconds"] = round(time.time() - t0, 2)
            llm.metrics.inc("pw_vision_layer_total", {"layer": name, "verdict": verdict})
            llm.metrics.observe("pw_detector_duration_seconds", {"layer": name}, time.time() - t0)
            self.last[name] = {**res, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            out.append(res)
        return out

    def check(self, name):
        st = self.get_settings()
        try:
            if name == "obico":
                r = requests.get(st["cam_obico_url"].rstrip("/") + "/hc/", timeout=5)
                ok = r.ok
                msg = "Obico ML API 正常" if ok else f"HTTP {r.status_code}"
                if ok and not st.get("cam_public_url"):
                    ok, msg = False, "Obico 連得上，但還沒設定「網站對外網址」，它抓不到圖"
                elif ok:   # 真的請 Obico 來抓一張本站的圖，確認網址、憑證、驗證都沒問題
                    try:
                        res = self.obico(TEST_JPEG, st)
                        msg = f"Obico 正常，也抓得到本站圖片（分數 {res['score']}）"
                    except Exception as e:
                        ok, msg = False, f"Obico 連得上，但抓不到本站圖片：{str(e)[:300]}"
            else:
                self._yolo_cache = None
                ok, why = self.yolo_ready(st)
                msg = f"訓練服務正常，{why}" if ok else why
        except requests.ConnectionError:
            ok, msg = False, "連不上（確認服務有開、Tailscale 有連線）"
        except Exception as e:
            ok, msg = False, str(e)[:150]
        return {"ok": ok, "message": msg}
