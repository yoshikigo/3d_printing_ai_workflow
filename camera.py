"""攝影機監控：第一層檢查、列印中定時檢查、縮時影片。

分工（省 Claude 額度）：
- 每張照片先給 Ollama 上支援圖片的模型（Qwen-VL 之類）判斷。
- 只有本地模型覺得有問題時，才請 Claude 看同一張照片確認。
- Claude 也確認有問題，才在網站上警示；有開「自動暫停」才會暫停列印（預設關閉）。

照片和縮時影片存在列印專案資料夾裡（data/projects/<專案>/camera/<工作>/），重印分析時 Claude 和 Qwen 都看得到。
"""
import base64
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import requests
import errlog

import cvwatch
import detectors
import llm
import tracing
from flask import abort, jsonify, request, send_file

SCHEMA = """
CREATE TABLE IF NOT EXISTS camera_events (
  id INTEGER PRIMARY KEY, job_id INTEGER, model_id INTEGER, project_id INTEGER, at TEXT, kind TEXT,
  image TEXT, local TEXT, claude TEXT, alert INTEGER DEFAULT 0, paused INTEGER DEFAULT 0, acked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS camera_media (
  id INTEGER PRIMARY KEY, job_id INTEGER, model_id INTEGER, project_id INTEGER, at TEXT, kind TEXT, path TEXT);
"""

DEFAULTS = {
    "cam_enabled": "0",
    "cam_snapshot_url": "",                  # 空白 = <OctoPrint>/webcam/?action=snapshot
    "cam_first_layer": "1",
    "cam_interval_min": "5",
    "cam_pause_on_failure": "0",             # 預設關閉
    "cam_timelapse": "1",
    **cvwatch.DEFAULTS,                      # 第一層：OpenCV
    **detectors.DEFAULTS,                    # 第二層：Obico／自己訓練的 YOLO；第三、四層的開關
}

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "warning", "failure"]},
        "problem": {"type": "string", "enum": ["none", "first_layer_poor", "warping", "detached", "spaghetti",
                                               "no_extrusion", "layer_shift", "blob", "other"]},
        "confidence": {"type": "number"},
        "description": {"type": "string"},
        # 問題的位置 [x1, y1, x2, y2]，0 到 1000 的相對座標（Qwen-VL 習慣的格式），拿來做 YOLO 標註
        "box": {"type": "array", "items": {"type": "number"}},
    },
    "required": ["status", "problem", "confidence", "description"],
}
CONFIRM_SCHEMA = {
    "type": "object",
    "properties": {
        "confirmed": {"type": "boolean"},
        "problem": {"type": "string"},
        "description": {"type": "string"},
        "recommend_pause": {"type": "boolean"},
        "problem_class": {"type": "string", "enum": detectors.CLASSES},
    },
    "required": ["confirmed", "problem", "description", "recommend_pause", "problem_class"],
}
PROBLEM_ZH = {"none": "正常", "first_layer_poor": "第一層不良", "detached": "脫板", "spaghetti": "炒麵（亂絲）",
              "no_extrusion": "擠出中斷", "layer_shift": "錯層", "blob": "噴頭結塊", "other": "其他異常", "warping": "翹邊",
              "camera": "攝影機異常"}

LOCAL_PROMPT = {
    "first_layer": "這是 3D 列印機（Creality Ender-3 S1）剛印完第一層的照片。請判斷第一層有沒有黏好：線條是否均勻相連、"
                   "有沒有翹起、間隙或線條太扁太透明（噴頭太近）、線條圓而分開（噴頭太遠）。",
    "monitor": "這是 3D 列印機（Creality Ender-3 S1）列印中的照片。請判斷有沒有失敗：模型脫離平台、"
               "炒麵（大量亂絲）、擠出中斷（噴頭在動但沒有出料）、錯層、噴頭結塊。",
}
SUFFIX = ("只輸出 JSON：status（ok／warning／failure）、problem、confidence（0 到 1）、description（繁體中文一句話），"
          "有問題時 box 給問題的位置 [x1, y1, x2, y2]（0 到 1000 的相對座標）。"
          "看不清楚或不確定就回 ok 並把 confidence 設低，不要誤報。")


class Camera:
    def __init__(self, app, connect, now, data_dir, octo, octo_status, flow, projects, octo_url):
        self.app, self.connect, self.now = app, connect, now
        self.octo, self.octo_status, self.flow, self.projects = octo, octo_status, flow, projects
        self.octo_url = octo_url
        self.root = Path(data_dir)
        self.current_z = None          # 由 OctoPrint 即時資料更新
        self.state = {"job_id": None, "first_layer_done": False, "last_check": 0, "last_image": None,
                      "pending_timelapse": []}
        with connect() as con:
            con.executescript(SCHEMA)
            if "layers" not in [r[1] for r in con.execute("PRAGMA table_info(camera_events)")]:
                con.execute("ALTER TABLE camera_events ADD COLUMN layers TEXT")
        self.det = detectors.Detectors(self.settings)
        self.dataset = None            # dataset.Dataset 建好後設定
        self.cv = cvwatch.CvWatch(self)
        self._routes()

    # ------------------------------------------------------------ helpers
    def _q(self, sql, args=(), one=False, write=False):
        con = self.connect()
        try:
            cur = con.execute(sql, args)
            if write:
                con.commit()
                return cur.lastrowid
            rows = [dict(r) for r in cur.fetchall()]
            return (rows[0] if rows else None) if one else rows
        finally:
            con.close()

    def settings(self):
        out = dict(DEFAULTS)
        for r in self._q("SELECT key, value FROM settings WHERE key LIKE 'cam_%'"):
            out[r["key"]] = r["value"]
        return out

    def snapshot_url(self):
        return self.settings()["cam_snapshot_url"] or f"{self.octo_url}/webcam/?action=snapshot"

    def vision_model(self):
        """目前使用中的看圖模型（主要或備援），還沒用過就顯示設定的主要模型。"""
        act = self.flow.llm.active.get("vision")
        return act["model"] if act else self.flow.settings()["vision_model"]

    def job_dir(self, job):
        """照片存放位置：有專案就放專案資料夾，Claude 重印分析時讀得到。"""
        pid = None
        if job.get("model_id"):
            m = self._q("SELECT project_id FROM models WHERE id=?", (job["model_id"],), one=True)
            pid = m and m["project_id"]
        base = (self.root / "projects" / str(pid)) if pid else (self.root / "camera_misc")
        d = base / "camera" / f"job{job['id']}"
        d.mkdir(parents=True, exist_ok=True)
        return d, pid

    def take_snapshot(self, dest):
        r = requests.get(self.snapshot_url(), timeout=15)
        if not r.ok or not r.content or "image" not in r.headers.get("content-type", "image/jpeg"):
            raise RuntimeError(f"拍照失敗：HTTP {r.status_code}")
        dest.write_bytes(r.content)
        return dest

    # ------------------------------------------------------------ 判斷
    def ask_local(self, image, kind, hint=None):
        """看圖模型：主要 → 備援，都失敗丟 llm.AllFailed。hint：OpenCV 觸發時的提示。"""
        body = {"stream": False, "format": CHECK_SCHEMA, "options": {"temperature": 0},
                "messages": [{"role": "user", "content": LOCAL_PROMPT[kind] + (hint or "") + SUFFIX,
                              "images": [base64.b64encode(Path(image).read_bytes()).decode()]}]}
        data, ep = self.flow.llm.chat("vision", lambda vision: body, timeout=300, need_vision=True)
        out = json.loads((data.get("message") or {}).get("content", "{}"))
        out["confidence"] = float(out.get("confidence") or 0)
        out["model"], out["role"] = ep["model"], ep["role"]
        return out

    def ask_claude(self, image, kind, local, hint=None):
        prompt = (f"請用 Read 工具打開 {Path(image).name}。這是 Creality Ender-3 S1 "
                  f"{'剛印完第一層' if kind == 'first_layer' else '列印中'}的攝影機照片。"
                  + ("本地看圖模型暫時不能用，請你直接判斷有沒有問題（脫板、炒麵、第一層沒黏好、噴頭撞件等）。"
                     if local.get("role") == "claude" else f"本地模型判斷有問題：{json.dumps(local, ensure_ascii=False)}。")
                  + (hint or "") + "請確認是不是真的有問題（confirmed），problem_class 從 spaghetti（炒麵）、warping（翹邊）、"
                  "detached（脫板）、blob（噴頭結塊）、normal（正常或其他）選一個，problem 用繁體中文寫問題名稱，"
                  "description 寫一兩句說明，recommend_pause 表示是否建議馬上暫停。光線、反光、角度造成的誤判請回 confirmed=false。")
        cmd = [self.flow.claude_bin(), "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(CONFIRM_SCHEMA),
               "--permission-mode", "dontAsk", "--max-budget-usd", "0.5", "--allowedTools", "Read"]
        cmd = llm.with_model(cmd, self.flow.claude_model())
        env = {k: v for k, v in os.environ.items() if not (k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") and not v)}
        p = llm.run_claude(cmd, "camera_confirm", cwd=Path(image).parent, capture_output=True, text=True, timeout=300,
                           stdin=subprocess.DEVNULL, env=env)
        out = json.loads(p.stdout.strip().splitlines()[-1])
        if out.get("is_error") or "structured_output" not in out:
            raise RuntimeError(str(out.get("result", ""))[:200])
        return out["structured_output"]

    def check(self, job, kind, hint=None, event_kind=None, data=None, det=None):
        """Langfuse：每次檢查一條 trace，同一件列印歸在同一個 session（job-<id>）。"""
        ek = event_kind or kind
        with tracing.trace("camera_check", session_id=f"job-{job['id']}", tags=["camera", ek],
                           metadata={"job_id": job["id"], "kind": ek},
                           input={"kind": ek, "hint": hint}) as tr:
            eid = self._check(job, kind, hint, event_kind, data, det)
            try:
                e = self._q("SELECT local, claude, alert, layers FROM camera_events WHERE id=?", (eid,), one=True)
                if e:
                    tr.update(output={"alert": bool(e["alert"]), "layers": json.loads(e["layers"] or "[]"),
                                      "local": json.loads(e["local"] or "null"), "claude": json.loads(e["claude"] or "null")},
                              level="WARNING" if e["alert"] else None)
            except Exception:
                pass
        return eid

    def _check(self, job, kind, hint=None, event_kind=None, data=None, det=None):
        """拍一張（或用 data 這張），依序交給：偵測模型（Obico／YOLO）→ 看圖模型 → Claude。回傳事件 id。

        kind 決定提示詞（first_layer／monitor）；event_kind 是存進紀錄的種類：
        cv_<種類> = OpenCV 觸發、det_<模型> = 偵測模型觸發、其他 = 定時檢查。每一層都可以在設定關掉。"""
        st = self.settings()
        ek = event_kind or kind
        d, pid = self.job_dir(job)
        img = d / f"{ek}-{time.strftime('%H%M%S')}.jpg"
        if data is not None:
            img.write_bytes(data)
        else:
            self.take_snapshot(img)
        self.state["last_image"] = str(img)
        layers = []
        # --- 第二層：偵測模型
        if det is None and self.det.enabled():
            det = self.det.run(img.read_bytes())
        det = det or []
        layers += det
        known = [r for r in det if r.get("failure") is not None]
        flagged = [r for r in known if r["failure"]]
        if flagged:
            hint = (hint or "") + "偵測模型認為有問題：" + "、".join(
                f"{'Obico' if r['layer'] == 'obico' else 'YOLO'}（信心 {r['score']}"
                + (f"，{detectors.CLASS_ZH.get(r.get('class'), '')}" if r.get("class") else "") + "）" for r in flagged) + "。"
        if ek.startswith("cv_") and known and not flagged:
            # OpenCV 觸發，但偵測模型說沒問題 → 到此為止，不花看圖模型和 Claude
            local = {"status": "ok", "problem": "none", "confidence": max(r["score"] for r in known), "role": "detector",
                     "description": "偵測模型判斷正常，OpenCV 的觸發當作誤報"}
            return self._save(job, pid, ek, img, local, None, False, False, layers)
        # --- 第三層：看圖模型
        local_down = False
        if st["cam_vlm_enabled"] == "1":
            try:
                local = self.ask_local(img, kind, hint)
                layers.append({"layer": "vision_model", "failure": local["status"] != "ok" and local["confidence"] >= 0.5,
                               "status": local["status"], "problem": local["problem"], "score": local["confidence"],
                               "model": local.get("model")})
            except Exception as e:
                # 主要和備援看圖模型都不能用 → 這張直接交給 Claude 看
                local_down = True
                local = {"status": "error", "problem": "other", "confidence": 0, "role": "claude",
                         "description": f"看圖模型都不能用，改由 Claude 直接判斷（{str(e)[:200]}）"}
                layers.append({"layer": "vision_model", "failure": None, "error": str(e)[:200]})
            llm.metrics.inc("pw_vision_layer_total", {"layer": "vision_model", "verdict": (
                "error" if local_down else "flag" if layers[-1]["failure"] else "pass")})
        elif flagged:
            top = max(flagged, key=lambda r: r["score"])
            cls = top.get("class") or "spaghetti"
            local = {"status": "failure", "problem": {"normal": "other"}.get(cls, cls), "confidence": top["score"],
                     "role": "detector", "description": f"偵測模型（{top['layer']}）認為有問題，看圖模型已關閉"}
        else:
            local = {"status": "ok", "problem": "none", "confidence": 0, "role": "detector",
                     "description": "偵測模型沒有發現問題" if known else "沒有開啟可以判斷的模型"}
        # --- 第四層：Claude 確認
        claude, alert, paused = None, False, False
        suspicious = local_down or (local.get("status") in ("warning", "failure") and local["confidence"] >= 0.5)
        if suspicious and st["cam_claude_enabled"] == "1":
            try:
                claude = self.ask_claude(img, kind, local, hint)
                layers.append({"layer": "claude", "failure": bool(claude.get("confirmed")),
                               "class": claude.get("problem_class")})
                llm.metrics.inc("pw_vision_layer_total", {"layer": "claude", "verdict": "flag" if claude.get("confirmed") else "pass"})
            except Exception as e:
                errlog.report("Claude", f"確認攝影機畫面失敗：{str(e)[:300]}")
                claude = {"confirmed": local["status"] == "failure", "problem": PROBLEM_ZH.get(local["problem"], "異常"),
                          "description": f"Claude 確認失敗（{e}），依本地模型判斷", "recommend_pause": False}
                llm.metrics.inc("pw_vision_layer_total", {"layer": "claude", "verdict": "error"})
            alert = bool(claude.get("confirmed"))
        elif suspicious:
            alert = local["status"] == "failure"          # Claude 關閉：以前一層的判斷為準
        if alert and st["cam_pause_on_failure"] == "1" and (claude or {}).get("recommend_pause", True):
            try:
                paused = self.octo("POST", "/api/job", json={"command": "pause", "action": "pause"}).ok
            except requests.RequestException:
                pass
        return self._save(job, pid, ek, img, local, claude, alert, paused, layers)

    def _save(self, job, pid, ek, img, local, claude, alert, paused, layers):
        # 哪一層喊有問題、最後卻沒有警示 → 那一層誤報
        if not alert:
            for r in layers:
                if r.get("failure"):
                    llm.metrics.inc("pw_layer_false_alarms_total", {"layer": r["layer"]})
        eid = self._q("INSERT INTO camera_events(job_id,model_id,project_id,at,kind,image,local,claude,alert,paused,acked,layers)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (job["id"], job.get("model_id"), pid, self.now(), ek, str(img),
                       json.dumps(local, ensure_ascii=False), json.dumps(claude, ensure_ascii=False) if claude else None,
                       int(alert), int(paused), int(not alert), json.dumps(layers, ensure_ascii=False)), write=True)
        if self.dataset:
            try:
                self.dataset.add_from_event(eid)
            except Exception as e:
                self.app.logger.warning("dataset: %s", e)
        return eid

    def record_camera_problem(self, job, kind, zh, detail, data):
        """OpenCV 發現攝影機本身的問題（全黑、凍結、失焦）：直接警示，不問模型、不暫停。"""
        d, pid = self.job_dir(job)
        img = d / f"cv_{kind}-{time.strftime('%H%M%S')}.jpg"
        img.write_bytes(data)
        local = {"status": "warning", "problem": "camera", "confidence": 1, "role": "opencv",
                 "description": f"{zh}（{detail}），這段時間的攝影機監控可能沒有效果"}
        return self._q("INSERT INTO camera_events(job_id,model_id,project_id,at,kind,image,local,claude,alert,paused,acked)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (job["id"], job.get("model_id"), pid, self.now(), f"cv_{kind}", str(img),
                        json.dumps(local, ensure_ascii=False), None, 1, 0, 0), write=True)

    # ------------------------------------------------------------ 縮時影片
    def fetch_timelapse(self, item):
        """列印結束後 OctoPrint 要一段時間才會轉好影片，找到就下載進專案。"""
        try:
            r = self.octo("GET", "/api/timelapse")
            files = sorted(r.json().get("files") or [], key=lambda f: f.get("date") or "", reverse=True)
        except Exception:
            return False
        stem = Path(item["gcode"]).stem
        for f in files:
            if stem[:20] in f.get("name", "") and f.get("url"):
                url = f["url"] if f["url"].startswith("http") else self.octo_url + f["url"]
                d, pid = self.job_dir(item["job"])
                dest = d / f["name"]
                resp = self.octo("GET", url.replace(self.octo_url, ""), timeout=300) if url.startswith(self.octo_url) \
                    else requests.get(url, timeout=300)
                if resp.ok:
                    dest.write_bytes(resp.content)
                    self._q("INSERT INTO camera_media(job_id,model_id,project_id,at,kind,path) VALUES(?,?,?,?,?,?)",
                            (item["job"]["id"], item["job"].get("model_id"), pid, self.now(), "timelapse", str(dest)),
                            write=True)
                    return True
        return False

    # ------------------------------------------------------------ 背景監看
    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        self.cv.start()

    def _loop(self):
        while True:
            time.sleep(20)
            try:
                self.tick()
            except Exception as e:
                self.app.logger.warning("camera: %s", e)

    def tick(self):
        st = self.settings()
        # 縮時影片：結束後 20 分鐘內持續找
        for item in list(self.state["pending_timelapse"]):
            if self.fetch_timelapse(item) or time.time() - item["since"] > 1200:
                self.state["pending_timelapse"].remove(item)
        if st["cam_enabled"] != "1":
            return
        job = self._q("SELECT * FROM jobs WHERE status='printing'", one=True)
        printer = self.octo_status()
        if not job or not printer["printing"]:
            if self.state["job_id"] and st["cam_timelapse"] == "1":
                old = self._q("SELECT * FROM jobs WHERE id=?", (self.state["job_id"],), one=True)
                if old:
                    self.state["pending_timelapse"].append({"job": old, "gcode": old["filename"].split("_", 1)[-1],
                                                            "since": time.time()})
            self.state.update(job_id=None, first_layer_done=False)
            return
        if self.state["job_id"] != job["id"]:
            self.state.update(job_id=job["id"], first_layer_done=False, last_check=time.time())
        # 第一層：Z 高度超過第一層（約 0.4 mm）時拍；拿不到 Z 就在開印 4 分鐘後拍
        if st["cam_first_layer"] == "1" and not self.state["first_layer_done"]:
            pt = ((printer.get("job") or {}).get("printTime") or 0)
            z = self.current_z
            if (z is not None and 0.4 < z < 2) or (z is None and pt >= 240):
                self.state["first_layer_done"] = True
                self.check(job, "first_layer")
                self.state["last_check"] = time.time()
                return
        interval = max(1, int(st["cam_interval_min"] or 5)) * 60
        if time.time() - self.state["last_check"] >= interval:
            self.state["last_check"] = time.time()
            self.check(job, "monitor")

    # ------------------------------------------------------------ 給其他模組用
    def events_for_model(self, model_id):
        out = self._q("SELECT * FROM camera_events WHERE model_id=? ORDER BY id", (model_id,))
        for e in out:
            e["local"] = json.loads(e["local"] or "null")
            e["claude"] = json.loads(e["claude"] or "null")
        media = self._q("SELECT * FROM camera_media WHERE model_id=? ORDER BY id", (model_id,))
        return out, media

    def summary_for_analysis(self, model_id):
        """重印分析時附上：攝影機事件的文字和照片相對路徑（相對專案資料夾）。"""
        events, media = self.events_for_model(model_id)
        res = []
        for e in events:
            rel = "camera/" + Path(e["image"]).parent.name + "/" + Path(e["image"]).name
            kz = "第一層" if e["kind"] == "first_layer" else (
                "OpenCV：" + cvwatch.KIND_ZH.get(e["kind"][3:], e["kind"]) if e["kind"].startswith("cv_") else
                "偵測模型觸發" if e["kind"].startswith("det_") else "列印中")
            res.append({"時間": e["at"], "類型": kz,
                        "本地模型": (e["local"] or {}).get("description"), "Claude 確認": (e["claude"] or {}).get("description"),
                        "警示": bool(e["alert"]), "照片": rel})
        return {"攝影機紀錄": res, "縮時影片": [Path(m["path"]).name for m in media]}

    def alert_state(self):
        e = self._q("SELECT * FROM camera_events WHERE alert=1 AND acked=0 ORDER BY id DESC LIMIT 1", one=True)
        if e:
            e["claude"] = json.loads(e["claude"] or "null")
            e["local"] = json.loads(e["local"] or "null")
        last = self._q("SELECT id, at, kind, local, alert FROM camera_events ORDER BY id DESC LIMIT 1", one=True)
        if last:
            last["local"] = json.loads(last["local"] or "null")
        return {"alert": e, "last": last, "enabled": self.settings()["cam_enabled"] == "1"}

    # ------------------------------------------------------------ 偵測狀態
    def detection_status(self):
        """列印卡片上的「偵測狀態」：每一層有沒有開、最後一次判斷的時間與結果，沒開的寫原因。"""
        st = self.settings()
        cam_on = st["cam_enabled"] == "1"
        events = self._q("SELECT at, kind, layers, local, claude, alert FROM camera_events ORDER BY id DESC LIMIT 100") or []
        def last_layer(name):
            for e in events:
                for r in json.loads(e["layers"] or "[]"):
                    if r.get("layer") == name:
                        return e, r
            return None, None
        def verdict(r):
            if r.get("skipped"):
                return "unknown", "跳過：" + r["skipped"]
            if r.get("error"):
                return "error", "失敗：" + str(r["error"])[:120]
            if r.get("failure") is None:
                return "unknown", "沒有判斷"
            if r["failure"]:
                cls = detectors.CLASS_ZH.get(r.get("class"), r.get("class") or "")
                return "flag", f"有問題{('（' + cls + '）') if cls else ''}" + (f"，信心 {r['score']}" if r.get("score") is not None else "")
            return "ok", "正常" + (f"（分數 {r['score']}）" if r.get("score") is not None else "")
        rows = []
        # OpenCV
        cv = self.cv.status
        row = {"key": "opencv", "name": "OpenCV（筆電）", "enabled": cam_on and st.get("cam_cv_enabled") == "1"}
        if not cv.get("available"):
            row.update(enabled=False, reason="沒有安裝 OpenCV")
        elif st.get("cam_cv_enabled") != "1":
            row["reason"] = "設定裡關閉"
        if cv.get("last_at"):
            trig = cv.get("last_trigger")
            row.update(at=cv["last_at"], state="flag" if trig and trig.get("at") == cv["last_at"] else "ok",
                       result=(f"觸發：{trig['zh']}" if trig and trig.get("at") == cv["last_at"] else "畫面正常")
                       + (f"（上次觸發 {trig['at'][11:16]} {trig['zh']}）" if trig and trig.get("at") != cv["last_at"] else ""))
        rows.append(row)
        # Obico／YOLO
        for name, label in (("obico", "Obico（NUC 3080 Ti）"), ("yolo", "YOLO（NUC 3080 Ti）")):
            row = {"key": name, "name": label, "enabled": cam_on and st.get(f"cam_det_{name}") == "1"}
            if st.get(f"cam_det_{name}") != "1":
                row["reason"] = "設定裡關閉"
            elif name == "obico" and not st.get("cam_public_url"):
                row["reason"] = "還沒設定「網站對外網址」，Obico 抓不到圖"
            elif name == "yolo":
                ok, why = self.det.yolo_ready(st)
                if not ok:
                    row["reason"] = why + "，先跳過這一層"
            last = self.det.last.get(name)
            e, r = last and (None, last) or last_layer(name)
            if r:
                state, text = verdict(r)
                row.update(at=r.get("at") or (e and e["at"]), state=state, result=text)
            rows.append(row)
        # 看圖模型
        row = {"key": "vision_model", "name": f"看圖模型（{self.vision_model()}）",
               "enabled": cam_on and st.get("cam_vlm_enabled") == "1"}
        if st.get("cam_vlm_enabled") != "1":
            row["reason"] = "設定裡關閉"
        e, r = last_layer("vision_model")
        if r:
            state, text = verdict(r)
            if not r.get("error"):
                loc = json.loads(e["local"] or "null") or {}
                text = ("正常" if loc.get("status") == "ok" else PROBLEM_ZH.get(loc.get("problem"), loc.get("status") or "")) \
                    + (f"・{loc['description'][:80]}" if loc.get("description") else "")
                state = "ok" if loc.get("status") == "ok" else "flag"
            row.update(at=e["at"], state=state, result=text)
        rows.append(row)
        # Claude
        row = {"key": "claude", "name": "Claude（確認）", "enabled": cam_on and st.get("cam_claude_enabled") == "1"}
        if st.get("cam_claude_enabled") != "1":
            row["reason"] = "設定裡關閉"
        e = next((e for e in events if e["claude"]), None)
        if e:
            c = json.loads(e["claude"])
            row.update(at=e["at"], state="flag" if c.get("confirmed") else "ok",
                       result=("確認有問題：" if c.get("confirmed") else "判斷沒問題：") + (c.get("problem") or c.get("description") or "")[:80])
        elif row["enabled"]:
            row["result"] = "只在前面幾層懷疑有問題時才會請 Claude 確認（省額度），目前還沒用到"
        rows.append(row)
        for r in rows:
            if not cam_on:
                r["enabled"], r["reason"] = False, "攝影機監控關閉（到「攝影機監控」頁開啟）"
            if not r["enabled"] and not r.get("reason"):
                r["reason"] = "關閉"
        return {"enabled": cam_on, "layers": rows, "interval_min": st["cam_interval_min"],
                "cv_interval_s": st.get("cam_cv_interval_s")}

    # ------------------------------------------------------------ routes
    def _routes(self):
        app = self.app

        @app.get("/api/camera")
        def cam_get():
            return jsonify(settings=self.settings(), snapshot_url=self.snapshot_url(), vision_model=self.vision_model(),
                           **self.alert_state())

        @app.post("/api/camera/settings")
        def cam_settings():
            d = request.get_json(silent=True) or {}
            con = self.connect()
            try:
                for k in DEFAULTS:
                    if k in d:
                        v = d[k]
                        if isinstance(v, bool):
                            v = "1" if v else "0"
                        if k == "cam_interval_min" and not 1 <= int(v) <= 60:
                            return jsonify(error="檢查間隔要在 1 到 60 分鐘之間"), 400
                        if k == "cam_cv_interval_s" and not 10 <= int(v) <= 30:
                            return jsonify(error="OpenCV 檢查間隔要在 10 到 30 秒之間"), 400
                        if k in ("cam_obico_threshold", "cam_yolo_threshold") and not 0.05 <= float(v) <= 0.95:
                            return jsonify(error="門檻要在 0.05 到 0.95 之間"), 400
                        if k in ("cam_obico_url", "cam_trainer_url", "cam_public_url") and v and \
                                not str(v).startswith(("http://", "https://")):
                            return jsonify(error=f"網址要用 http:// 開頭（{v}）"), 400
                        if k == "cam_cv_sensitivity" and v not in cvwatch.SENS:
                            return jsonify(error="敏感度只能是 low、medium、high"), 400
                        if k in ("cam_roi_nozzle", "cam_roi_bed"):
                            if v is None:
                                continue
                            if not isinstance(v, str):
                                v = json.dumps(v)
                            r = json.loads(v)
                            if not (isinstance(r, list) and len(r) == 4 and all(0 <= float(x) <= 1 for x in r)
                                    and r[2] > 0.02 and r[3] > 0.02):
                                return jsonify(error="區域要是 [x, y, 寬, 高]，都在 0 到 1 之間"), 400
                            v = json.dumps([round(float(x), 4) for x in r])
                        con.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (k, str(v)))
                con.commit()
            finally:
                con.close()
            return jsonify(ok=True)

        @app.get("/api/camera/live.jpg")
        def cam_live():
            try:
                r = requests.get(self.snapshot_url(), timeout=10)
            except requests.RequestException:
                abort(502)
            if not r.ok:
                abort(502)
            return r.content, 200, {"Content-Type": r.headers.get("content-type", "image/jpeg"), "Cache-Control": "no-store"}

        @app.post("/api/camera/test")
        def cam_test():
            """拍一張並用本地模型判斷，測試整條路是否通。不會請 Claude、不會暫停。"""
            d = self.root / "camera_misc" / "test"
            d.mkdir(parents=True, exist_ok=True)
            try:
                img = self.take_snapshot(d / "test.jpg")
            except Exception as e:
                return jsonify(ok=False, error=f"拍不到照片（{self.snapshot_url()}）：{e}")
            try:
                return jsonify(ok=True, result=self.ask_local(img, "monitor"))
            except Exception as e:
                return jsonify(ok=False, error=f"拍照成功，但看圖模型判斷失敗（請在「自動切片設定」的看圖模型填支援圖片的模型，"
                                              f"例如 qwen3-vl:8b）：{e}")

        @app.get("/api/camera/frame/<tok>.jpg")
        def cam_frame(tok):
            """給 Obico 抓圖用的一次性網址。"""
            data = self.det.frames.get(tok)
            if data is None:
                abort(404)
            return data, 200, {"Content-Type": "image/jpeg", "Cache-Control": "no-store"}

        @app.get("/api/camera/detector-check")
        def cam_det_check():
            name = request.args.get("name", "obico")
            if name not in ("obico", "yolo"):
                abort(400)
            return jsonify(**self.det.check(name), last=self.det.last.get(name))

        @app.get("/api/camera/cv")
        def cam_cv_status():
            return jsonify(**self.cv.status, sensitivity_levels=list(cvwatch.SENS), kinds=cvwatch.KIND_ZH)

        @app.post("/api/camera/cv-test")
        def cam_cv_test():
            if cvwatch.cv2 is None:
                return jsonify(ok=False, error="沒有安裝 OpenCV（opencv-python-headless）")
            try:
                frames = []
                for i in range(2):
                    if i:
                        time.sleep(1)
                    r = requests.get(self.snapshot_url(), timeout=10)
                    r.raise_for_status()
                    frames.append(r.content)
                return jsonify(ok=True, **self.cv.test(frames))
            except Exception as e:
                return jsonify(ok=False, error=f"拍不到照片或無法分析：{e}")

        @app.post("/api/camera/ack")
        def cam_ack():
            self._q("UPDATE camera_events SET acked=1 WHERE alert=1", write=True)
            return jsonify(ok=True)

        @app.get("/api/camera/file/<int:eid>")
        def cam_file(eid):
            e = self._q("SELECT image FROM camera_events WHERE id=?", (eid,), one=True)
            if not e or not Path(e["image"]).exists():
                abort(404)
            return send_file(e["image"])

        @app.get("/api/camera/media/<int:mid>")
        def cam_media(mid):
            m = self._q("SELECT path FROM camera_media WHERE id=?", (mid,), one=True)
            if not m or not Path(m["path"]).exists():
                abort(404)
            return send_file(m["path"])
