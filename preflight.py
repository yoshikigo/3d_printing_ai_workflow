"""開印、調平前的硬體檢查。

每次按「開始列印」或「重新探測平台」之前先跑一次：
- 印表機：OctoPrint 連得上、印表機已連線（序列埠）、噴頭和熱床溫度有回報。
- 攝影機：實際拍兩張，確認不是全黑、不是一片同色（鏡頭被蓋住）、畫面沒有卡住，
  並把照片給使用者看，由使用者確認鏡頭有對準平台。
- 本地模型：切片模型和看圖模型（主要或備援）至少有一個端點有回應。
- 防待機（只警告不擋）：筆電上的 print-awake 小服務有在回報、有接電源、螢幕沒闔上。

印表機沒過一定擋住；攝影機和本地模型沒過也會擋，但使用者可以選擇略過。
檢查通過、使用者按確認後得到一張「通行證」，15 分鐘內用一次就失效。
"""
import glob
import io
import json
import os
import threading
import time
from pathlib import Path

import requests
from flask import abort, jsonify, request, send_file

SCHEMA = """
CREATE TABLE IF NOT EXISTS preflight (
  id INTEGER PRIMARY KEY, at TEXT, purpose TEXT, result TEXT, image TEXT,
  approved_at TEXT, skipped TEXT, used_at TEXT, used_for TEXT);
"""
VALID_SECONDS = 15 * 60
PURPOSE_ZH = {"print": "開始列印", "level": "平台調平探測"}
DEFAULTS = {"preflight_enabled": os.environ.get("PW_PREFLIGHT", "1")}


def image_stats(data):
    """回傳 (平均亮度 0-255, 亮度標準差, 寬, 高)。讀不了圖片丟 ValueError。"""
    try:
        from PIL import Image, ImageStat
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:
        raise ValueError(f"不是可以讀的圖片（{e}）")
    g = img.convert("L")
    g.thumbnail((320, 320))
    st = ImageStat.Stat(g)
    return st.mean[0], st.stddev[0], img.width, img.height


class Preflight:
    def __init__(self, app, connect, now, data_dir, octo, octo_status, camera, flow, awake=None):
        self.app, self.connect, self.now = app, connect, now
        self.octo, self.octo_status, self.camera, self.flow = octo, octo_status, camera, flow
        self.awake = awake
        self.dir = Path(data_dir) / "preflight"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        with connect() as con:
            con.executescript(SCHEMA)
        self._routes()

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

    def enabled(self):
        r = self._q("SELECT value FROM settings WHERE key='preflight_enabled'", one=True)
        return (r["value"] if r else DEFAULTS["preflight_enabled"]) == "1"

    # ------------------------------------------------------------ 各項檢查
    def check_printer(self):
        st = self.octo_status()
        item = {"key": "printer", "label": "印表機", "skippable": False, "ok": False}
        if not st["online"]:
            return {**item, "message": "OctoPrint 連不上。確認 OctoPrint 容器有在跑。"}
        if st["state"] in ("印表機未連線", "OctoPrint API key 錯誤"):
            hint = "確認 USB 線有插好、印表機有開機，再到 OctoPrint 按 Connect（或在網站按「連線印表機」）。" \
                if st["state"] == "印表機未連線" else "檢查 OCTOPRINT_API_KEY。"
            return {**item, "message": f"{st['state']}。{hint}"}
        port = ""
        try:
            c = self.octo("GET", "/api/connection", timeout=4)
            cur = (c.json().get("current") or {}) if c.ok else {}
            port = f"{cur.get('port') or '?'} @ {cur.get('baudrate') or '?'}"
        except (requests.RequestException, ValueError):
            pass
        temps = st.get("temps") or {}
        missing = [n for k, n in (("tool0", "噴頭"), ("bed", "熱床")) if (temps.get(k) or {}).get("actual") is None]
        if missing:
            return {**item, "message": f"印表機有連線，但沒有回報{'、'.join(missing)}溫度，可能序列埠通訊有問題。",
                    "detail": port}
        bad = [f"{n} {temps[k]['actual']:.0f}°C" for k, n in (("tool0", "噴頭"), ("bed", "熱床"))
               if not -5 <= temps[k]["actual"] <= 320]
        if bad:
            return {**item, "message": f"溫度讀數不合理（{'、'.join(bad)}），可能是溫度感測器鬆脫。", "detail": port}
        if st["printing"] or st["paused"]:
            return {**item, "message": "印表機正在列印或暫停中，等這一件結束再開始。", "detail": port}
        if not st["ready"]:
            return {**item, "message": f"印表機目前不能開始（{st['state']}）。", "detail": port}
        t = temps
        return {**item, "ok": True, "detail": port,
                "message": f"已連線（{port}），噴頭 {t['tool0']['actual']:.0f}°C、熱床 {t['bed']['actual']:.0f}°C"}

    def check_camera(self, pid):
        item = {"key": "camera", "label": "攝影機", "skippable": True, "ok": False, "needs_confirm": True}
        devs = sorted(glob.glob("/dev/video*"))
        dev_note = (f"這台看得到 {', '.join(devs)}。" if devs else
                    "（網站在容器裡看不到 /dev/video*，以 OctoPrint 實際拍到的照片為準）")
        url = self.camera.snapshot_url()
        shots = []
        try:
            for i in range(2):
                if i:
                    time.sleep(1.5)
                r = requests.get(url, timeout=10)
                if not r.ok or not r.content:
                    raise RuntimeError(f"HTTP {r.status_code}")
                shots.append(r.content)
        except Exception as e:
            why = "連不上" if isinstance(e, requests.ConnectionError) else "逾時" if isinstance(e, requests.Timeout) \
                else str(e)[:100]
            return {**item, "message": f"拍不到照片（{url}，{why}）。確認 OctoPrint 容器有接到鏡頭"
                                       f"（compose.yaml 的 /dev/video0）而且 mjpg-streamer 有開。{dev_note}"}
        img = self.dir / f"{pid}.jpg"
        img.write_bytes(shots[-1])
        try:
            mean, std, w, h = image_stats(shots[-1])
        except ValueError as e:
            return {**item, "image": True, "message": f"拍到的不是正常圖片：{e}"}
        info = {"image": True, "brightness": round(mean, 1), "contrast": round(std, 1), "size": f"{w}x{h}"}
        if mean < 15:
            return {**item, **info, "message": f"畫面幾乎全黑（亮度 {mean:.0f}/255）。筆電螢幕蓋著、鏡頭隱私遮罩沒打開，"
                                              "或房間太暗都會這樣。"}
        if std < 4:
            return {**item, **info, "message": f"畫面幾乎是同一個顏色（對比 {std:.1f}），鏡頭可能被擋住或對焦失敗。"}
        if shots[0] == shots[1]:
            return {**item, **info, "message": "隔 1.5 秒拍的兩張完全一樣，畫面可能卡住了。重開 OctoPrint 容器或重插鏡頭試試。"}
        return {**item, **info, "ok": True,
                "message": f"拍得到（{w}x{h}，亮度 {mean:.0f}）。請看照片確認鏡頭有對準平台。{dev_note if devs else ''}".strip()}

    def check_models(self):
        item = {"key": "models", "label": "本地模型", "skippable": True}
        groups, ok_all, lines = {}, True, []
        for g in ("slice", "vision"):
            eps = self.flow.llm.check(g)
            label = "切片模型" if g == "slice" else "看圖模型"
            good = [e for e in eps if e["ok"]]
            groups[g] = eps
            if not eps:
                ok_all = False
                lines.append(f"{label}：還沒設定")
            elif not good:
                ok_all = False
                lines.append(f"{label}：主要和備援都沒有回應（{eps[0]['message']}）")
            elif good[0]["role"] == "primary":
                lines.append(f"{label}：主要 {good[0]['model']} 正常")
            else:
                lines.append(f"{label}：主要沒有回應，會用備援 {good[0]['model']}")
        return {**item, "ok": ok_all, "message": "；".join(lines), "endpoints": groups}

    # ------------------------------------------------------------ 執行與通行證
    def run(self, purpose):
        with self.lock:
            pid = self._q("INSERT INTO preflight(at, purpose) VALUES(?, ?)", (self.now(), purpose), write=True)
            items = [self.check_printer(), self.check_camera(pid), self.check_models()]
            if self.awake:
                items.append(self.awake.check())
            image = str(self.dir / f"{pid}.jpg") if (self.dir / f"{pid}.jpg").exists() else None
            res = {"id": pid, "purpose": purpose, "purpose_zh": PURPOSE_ZH.get(purpose, purpose), "at": self.now(),
                   "items": items, "passed": all(i["ok"] for i in items if not i.get("warn_only")),
                   "warnings": [i["label"] for i in items if i.get("warn_only") and not i["ok"]]}
            self._q("UPDATE preflight SET result=?, image=? WHERE id=?",
                    (json.dumps(res, ensure_ascii=False), image, pid), write=True)
            return res

    def approve(self, pid, skip, camera_aimed):
        row = self._q("SELECT * FROM preflight WHERE id=?", (pid,), one=True)
        if not row or not row["result"]:
            return "找不到這次檢查", 404
        res = json.loads(row["result"])
        skip = set(skip or [])
        for it in res["items"]:
            if it.get("warn_only"):
                continue          # 只警告，不擋
            if it["ok"]:
                if it.get("needs_confirm") and it["key"] not in skip and not camera_aimed:
                    return "請先看照片，確認鏡頭有對準平台（或選擇略過攝影機檢查）", 400
                continue
            if it["key"] in skip and it["skippable"]:
                continue
            return f"{it['label']}沒有通過：{it['message']}", 409
        self._q("UPDATE preflight SET approved_at=?, skipped=? WHERE id=?",
                (self.now(), json.dumps(sorted(skip)), pid), write=True)
        return None, 200

    def consume(self, pid, purpose, used_for):
        """開印或探測前呼叫：沒開檢查就直接過；回傳錯誤訊息或 None。"""
        if not self.enabled():
            return None
        if not pid:
            return "開始前要先做硬體檢查"
        with self.lock:
            row = self._q("SELECT * FROM preflight WHERE id=?", (int(pid),), one=True)
            if not row or not row["approved_at"]:
                return "這次硬體檢查還沒確認通過"
            if row["used_at"]:
                return "這次硬體檢查已經用過了，請重新檢查"
            if row["purpose"] != purpose:
                return "硬體檢查的用途不符，請重新檢查"
            age = time.time() - time.mktime(time.strptime(row["at"][:19], "%Y-%m-%dT%H:%M:%S"))
            if age > VALID_SECONDS:
                return "硬體檢查已經超過 15 分鐘，請重新檢查"
            self._q("UPDATE preflight SET used_at=?, used_for=? WHERE id=?", (self.now(), used_for, int(pid)), write=True)
        return None

    def latest(self):
        row = self._q("SELECT * FROM preflight WHERE result IS NOT NULL ORDER BY id DESC LIMIT 1", one=True)
        if not row:
            return None
        res = json.loads(row["result"])
        res.update(approved_at=row["approved_at"], used_at=row["used_at"], skipped=json.loads(row["skipped"] or "[]"))
        return res

    # ------------------------------------------------------------ routes
    def _routes(self):
        app = self.app

        @app.post("/api/preflight")
        def preflight_run():
            purpose = (request.get_json(silent=True) or {}).get("purpose", "print")
            if purpose not in PURPOSE_ZH:
                return jsonify(error="purpose 只能是 print 或 level"), 400
            return jsonify(enabled=self.enabled(), **self.run(purpose))

        @app.post("/api/preflight/<int:pid>/approve")
        def preflight_approve(pid):
            d = request.get_json(silent=True) or {}
            err, code = self.approve(pid, d.get("skip"), bool(d.get("camera_aimed")))
            return (jsonify(error=err), code) if err else jsonify(ok=True, id=pid)

        @app.get("/api/preflight/<int:pid>/image.jpg")
        def preflight_image(pid):
            row = self._q("SELECT image FROM preflight WHERE id=?", (pid,), one=True)
            if not row or not row["image"] or not Path(row["image"]).exists():
                abort(404)
            return send_file(row["image"], mimetype="image/jpeg", max_age=0)

        @app.get("/api/preflight/settings")
        def preflight_settings_get():
            return jsonify(enabled=self.enabled(), latest=self.latest())

        @app.post("/api/preflight/settings")
        def preflight_settings_set():
            d = request.get_json(silent=True) or {}
            self._q("INSERT OR REPLACE INTO settings VALUES('preflight_enabled', ?)",
                    ("1" if d.get("enabled") else "0",), write=True)
            return jsonify(ok=True)
