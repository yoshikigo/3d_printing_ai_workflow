"""列印時讓筆電保持清醒。

網站跑在容器裡，沒辦法直接叫主機的 logind，所以由主機上的小服務 host/print-awake.py
每 10 秒問網站一次「現在要不要保持清醒」，要的話它在主機上執行
`systemd-inhibit --what=sleep:idle:handle-lid-switch --mode=block`，不要了就結束它。
小服務順便回報：有沒有接電源、logind 的闔蓋設定、目前有沒有擋住待機。

要保持清醒的時候：印表機正在列印或暫停中、排隊清單有工作在列印、硬體檢查確認後 15 分鐘內
（加熱階段）、列印結束後還在等 OctoPrint 轉好縮時影片。
"""
import itertools
import threading
import time

from flask import jsonify, request

import errlog

HELPER_STALE = 120        # 超過這麼久沒回報就當作小服務沒在跑
AFTER_PREFLIGHT = 15 * 60


class Awake:
    def __init__(self, app, connect, octo_status, camera, site_key):
        self.app, self.connect, self.octo_status, self.camera = app, connect, octo_status, camera
        self.site_key = site_key
        self.lock = threading.Lock()
        self.helper = None        # 小服務最後一次回報的內容
        self.helper_at = 0.0
        # 請主機小服務代為執行的動作（白名單），例如重啟 OctoPrint
        self.actions = {}
        self._ids = itertools.count(1)
        self._routes()

    ACTIONS = {"restart_octoprint": "重啟 OctoPrint"}
    ACTION_TIMEOUT = 180      # 小服務多久沒來拿或沒回報結果就算失敗

    def request_action(self, name, who="網站"):
        if name not in self.ACTIONS:
            raise ValueError(name)
        with self.lock:
            for a in self.actions.values():   # 同樣的動作還在等，就不要再排一次
                if a["name"] == name and a["status"] in ("queued", "sent"):
                    return a
            a = {"id": next(self._ids), "name": name, "label": self.ACTIONS[name], "status": "queued",
                 "at": time.time(), "message": None}
            self.actions[a["id"]] = a
        errlog.report("OctoPrint", f"{who}要求{a['label']}，等主機小服務執行", "warning")
        return a

    def action_status(self, aid):
        with self.lock:
            a = self.actions.get(aid)
            if a and a["status"] in ("queued", "sent") and time.time() - a["at"] > self.ACTION_TIMEOUT:
                a.update(status="failed", message="主機小服務沒有回應（確認 print-awake 有在跑，且是新版）")
                errlog.report("防待機小服務", f"{a['label']}失敗：{a['message']}")
            return dict(a) if a else None

    def reasons(self):
        out = []
        try:
            st = self.octo_status()
            if st.get("printing"):
                out.append("正在列印")
            elif st.get("paused"):
                out.append("列印暫停中")
        except Exception:
            pass
        con = self.connect()
        try:
            if con.execute("SELECT 1 FROM jobs WHERE status='printing' LIMIT 1").fetchone() and "正在列印" not in out:
                out.append("排隊清單有工作在列印")
            row = con.execute("SELECT MAX(approved_at) FROM preflight WHERE approved_at IS NOT NULL").fetchone()
        finally:
            con.close()
        if row and row[0]:
            try:
                t = time.mktime(time.strptime(row[0][:19], "%Y-%m-%dT%H:%M:%S"))
                if time.time() - t < AFTER_PREFLIGHT:
                    out.append("剛通過硬體檢查，準備開始")
            except ValueError:
                pass
        if self.camera.state.get("pending_timelapse"):
            out.append("等 OctoPrint 轉好縮時影片")
        return out

    def helper_status(self):
        with self.lock:
            if not self.helper:
                return None
            return {**self.helper, "age": round(time.time() - self.helper_at), "alive": time.time() - self.helper_at < HELPER_STALE}

    def check(self):
        """給硬體檢查用：只警告，不擋。"""
        item = {"key": "awake", "label": "防待機", "skippable": True, "warn_only": True}
        h = self.helper_status()
        if not h or not h["alive"]:
            return {**item, "ok": False, "message": "筆電上的防待機小服務（print-awake）沒有在回報，列印中筆電可能會進入待機，"
                                                  "攝影機和縮時影片就會中斷。安裝方式見 README「列印時防止筆電待機」。"}
        problems, notes = [], []
        if not h.get("can_inhibit", True):
            problems.append(f"小服務無法擋住待機（{h.get('error') or 'systemd-inhibit 失敗'}）")
        ac = h.get("ac_online")
        if ac is False:
            problems.append(f"沒有接電源（電池 {h.get('battery_percent', '?')}%），長時間列印請接上變壓器")
        elif ac is None:
            notes.append("看不出有沒有接電源")
        lid = h.get("lid") or {}
        lid_ac = lid.get("HandleLidSwitchExternalPower") or lid.get("HandleLidSwitch")
        if lid_ac and lid_ac not in ("ignore", "lock"):
            notes.append(f"闔蓋設定是 {lid_ac}（列印中小服務會擋住，但用內建鏡頭時螢幕要保持打開）")
        if h.get("lid_closed"):
            problems.append("筆電螢幕是闔上的，內建鏡頭拍不到平台")
        msg = "；".join(problems + notes) or "小服務正常，列印中會擋住待機與闔蓋休眠，有接電源"
        return {**item, "ok": not problems, "message": msg}

    def _routes(self):
        app = self.app

        @app.post("/api/awake/heartbeat")
        def awake_heartbeat():
            if request.headers.get("X-Api-Key") != self.site_key:
                return jsonify(error="X-Api-Key 錯誤（要跟網站的 PW_API_KEY 一樣）"), 401
            d = request.get_json(silent=True) or {}
            keep = self.reasons()
            with self.lock:
                self.helper = {k: d.get(k) for k in ("host", "inhibiting", "can_inhibit", "error", "ac_online",
                                                     "battery_percent", "lid", "lid_closed")}
                self.helper_at = time.time()
                todo = [a for a in self.actions.values() if a["status"] == "queued"]
                for a in todo:
                    a["status"] = "sent"
            return jsonify(keep_awake=bool(keep), why="、".join(keep) or None,
                           actions=[{"id": a["id"], "name": a["name"]} for a in todo])

        @app.post("/api/awake/action-result")
        def awake_action_result():
            if request.headers.get("X-Api-Key") != self.site_key:
                return jsonify(error="X-Api-Key 錯誤"), 401
            d = request.get_json(silent=True) or {}
            with self.lock:
                a = self.actions.get(int(d.get("id") or 0))
                if not a:
                    return jsonify(error="沒有這個動作"), 404
                a.update(status="done" if d.get("ok") else "failed", message=str(d.get("message") or "")[:500])
            if a["status"] == "done":
                errlog.report("OctoPrint", f"已{a['label']}（由主機小服務執行）", "warning")
            else:
                errlog.report("防待機小服務", f"{a['label']}失敗：{a['message']}")
            return jsonify(ok=True)

        @app.get("/api/awake")
        def awake_get():
            return jsonify(reasons=self.reasons(), helper=self.helper_status())
