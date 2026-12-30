"""攝影機的第一層篩選：OpenCV 每 10 到 30 秒看一次畫面，只負責「觸發」，不會自己暫停。

偵測：
- 攝影機本身：全黑、畫面凍結、失焦（Laplacian 變異數太低）
- 噴頭區域長時間不動，但 G-code 進度還在增加（可能卡料或擠出停止）
- 平台區域突然大幅改變（可能脫板、被噴頭撞走）
- Z 高度一直增加，平台區域裡的物體輪廓卻沒有長高（可能脫板或炒麵）

攝影機問題直接在網站警示（模型看黑畫面沒有意義）；列印問題交給看圖模型（Qwen3-VL）看，
它也覺得有問題才請 Claude 確認，確認才警示，有開「自動暫停」才暫停。

Ender-3 S1 是平台前後移動的機型，所以平台區域的「突然改變」是跟最近幾張的中位數背景比，
而且要連續兩次都超過門檻才算。區域（ROI）由使用者在網站上框選，存成 0 到 1 的比例。
"""
import json
import threading
import time
from collections import deque

import numpy as np

try:
    import cv2
except ImportError:      # 沒裝 OpenCV 時整個功能停用，網站其他部分照常
    cv2 = None

import llm

DEFAULTS = {
    "cam_cv_enabled": "1",
    "cam_cv_interval_s": "15",          # 10 到 30 秒
    "cam_cv_sensitivity": "medium",     # low / medium / high
    "cam_roi_nozzle": json.dumps([0.30, 0.15, 0.40, 0.40]),   # [x, y, w, h]，比例
    "cam_roi_bed": json.dumps([0.10, 0.50, 0.80, 0.45]),
}
SENS = {
    # blur：清晰度掉到開印初期基準的幾成以下算失焦（每台鏡頭、每個場景的清晰度差很多，所以用相對值）
    #            失焦比例  噴頭不動秒數  不動門檻  平台變化比例  Z 增加 mm  高度最少要長（ROI 高度比例）
    "low":    {"blur": 0.30, "still_s": 240, "still": 1.5, "bed_frac": 0.35, "z_gain": 4.0, "grow": 0.01},
    "medium": {"blur": 0.45, "still_s": 150, "still": 2.0, "bed_frac": 0.25, "z_gain": 3.0, "grow": 0.02},
    "high":   {"blur": 0.60, "still_s": 90, "still": 3.0, "bed_frac": 0.15, "z_gain": 2.0, "grow": 0.03},
}
KIND_ZH = {"black": "畫面全黑", "frozen": "畫面凍結", "blur": "畫面失焦", "nozzle_still": "噴頭區域長時間不動",
           "bed_change": "平台區域突然大幅改變", "no_growth": "模型沒有長高"}
CAMERA_KINDS = ("black", "frozen", "blur")
BLUR_ABS = 10             # 還沒有基準時，清晰度低於這個才算失焦
COOLDOWN = 300            # 同一種異常 5 分鐘內只觸發一次
WIDTH = 480


def decode(data):
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("無法解碼圖片")
    h, w = img.shape[:2]
    if w > WIDTH:
        img = cv2.resize(img, (WIDTH, int(h * WIDTH / w)), interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def crop(gray, roi):
    h, w = gray.shape
    x, y, rw, rh = roi
    x0, y0 = int(max(0, x) * w), int(max(0, y) * h)
    x1, y1 = int(min(1, x + rw) * w), int(min(1, y + rh) * h)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return gray
    return gray[y0:y1, x0:x1]


class Analyzer:
    """純計算，方便測試。每張畫面呼叫 feed()，回傳這次偵測到的異常 [(kind, 說明, 數值)]。"""

    def __init__(self, sensitivity="medium", roi_nozzle=None, roi_bed=None):
        self.s = SENS.get(sensitivity, SENS["medium"])
        self.roi_nozzle = roi_nozzle or json.loads(DEFAULTS["cam_roi_nozzle"])
        self.roi_bed = roi_bed or json.loads(DEFAULTS["cam_roi_bed"])
        self.prev = None
        self.prev_bytes = None
        self.same = 0
        self.blurry = 0
        self.sharp_hist = []          # 開印初期的清晰度，算基準用
        self.bed_hist = deque(maxlen=6)
        self.bed_hits = 0
        self.still_since = None
        self.still_progress = None
        self.ref_bed = None           # 開印初期的平台（還沒有模型）
        self.heights = deque(maxlen=12)   # (z, 物體高度比例)
        self.last = {}

    def feed(self, data, z=None, progress=None, t=None):
        t = time.time() if t is None else t
        found = []
        gray = decode(data)
        mean = float(gray.mean())
        sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        self.last = {"brightness": round(mean, 1), "sharpness": round(sharp, 1)}
        # --- 攝影機本身
        if mean < 15:
            found.append(("black", f"亮度 {mean:.0f}/255", mean))
        self.same = self.same + 1 if (self.prev_bytes is not None and data == self.prev_bytes) or (
            self.prev is not None and self.prev.shape == gray.shape and float(cv2.absdiff(gray, self.prev).mean()) < 0.05) else 0
        self.prev_bytes = data
        if self.same >= 3:
            found.append(("frozen", f"連續 {self.same + 1} 張完全相同", self.same))
        if mean >= 15 and len(self.sharp_hist) < 8:
            self.sharp_hist.append(sharp)
        base = float(np.median(self.sharp_hist)) if len(self.sharp_hist) >= 4 else None
        limit = base * self.s["blur"] if base else BLUR_ABS
        self.last.update(sharpness_base=round(base, 1) if base else None, blur_limit=round(limit, 1))
        self.blurry = self.blurry + 1 if (mean >= 15 and sharp < limit) else 0
        if self.blurry >= 3:
            found.append(("blur", f"清晰度 {sharp:.0f}，低於 {limit:.0f}" + (f"（開印初期是 {base:.0f}）" if base else ""), sharp))
        if any(k in CAMERA_KINDS for k, _, _ in found) or self.prev is None or self.prev.shape != gray.shape:
            self.prev = gray
            return found
        # --- 噴頭區域：不動，但 G-code 進度還在走
        noz, noz_prev = crop(gray, self.roi_nozzle), crop(self.prev, self.roi_nozzle)
        motion = float(cv2.absdiff(cv2.GaussianBlur(noz, (5, 5), 0), cv2.GaussianBlur(noz_prev, (5, 5), 0)).mean())
        self.last["nozzle_motion"] = round(motion, 2)
        if motion < self.s["still"]:
            if self.still_since is None:
                self.still_since, self.still_progress = t, progress
            still = t - self.still_since
            advanced = progress is not None and self.still_progress is not None and progress - self.still_progress >= 0.2
            if still >= self.s["still_s"] and advanced:
                found.append(("nozzle_still", f"{still:.0f} 秒沒有動靜，但進度從 {self.still_progress:.1f}% 走到 {progress:.1f}%", still))
        else:
            self.still_since = None
        # --- 平台區域：跟最近幾張的中位數比
        bed = cv2.GaussianBlur(crop(gray, self.roi_bed), (7, 7), 0)
        if self.ref_bed is None or self.ref_bed.shape != bed.shape:
            self.ref_bed = bed.copy()
        if len(self.bed_hist) >= 3 and self.bed_hist[0].shape == bed.shape:
            bg = np.median(np.stack(self.bed_hist), axis=0).astype(np.uint8)
            frac = float((cv2.absdiff(bed, bg) > 35).mean())
            self.last["bed_change"] = round(frac, 3)
            self.bed_hits = self.bed_hits + 1 if frac > self.s["bed_frac"] else 0
            if self.bed_hits >= 2:
                found.append(("bed_change", f"平台區域 {frac * 100:.0f}% 的畫面跟剛才不同", frac))
                self.bed_hist.clear()
                self.bed_hits = 0
        self.bed_hist.append(bed)
        # --- 模型高度：Z 一直增加，物體卻沒長高
        if z is not None and self.ref_bed is not None:
            fg = cv2.morphologyEx((cv2.absdiff(bed, self.ref_bed) > 30).astype(np.uint8), cv2.MORPH_OPEN,
                                  np.ones((3, 3), np.uint8))
            rows = np.where(fg.mean(axis=1) > 0.02)[0]
            height = float(1 - rows.min() / fg.shape[0]) if rows.size else 0.0
            self.last["object_height"] = round(height, 3)
            if not self.heights or z - self.heights[-1][0] >= 0.5:
                self.heights.append((z, height))
            first = self.heights[0]
            if z - first[0] >= self.s["z_gain"] and max(h for _, h in self.heights) - first[1] < self.s["grow"]:
                found.append(("no_growth", f"Z 從 {first[0]:.1f} 升到 {z:.1f} mm，畫面裡的模型沒有變高", z - first[0]))
                self.heights.clear()
        self.prev = gray
        return found


class CvWatch:
    def __init__(self, camera):
        self.camera = camera
        self.analyzer = None
        self.key = None
        self.job_id = None
        self.cooldown = {}
        self.pending = {}         # event id -> kind，等模型判斷完統計誤報
        self.status = {"available": cv2 is not None, "running": False, "last": None, "last_at": None, "last_trigger": None}

    def settings(self):
        st = self.camera.settings()
        try:
            rn, rb = json.loads(st["cam_roi_nozzle"]), json.loads(st["cam_roi_bed"])
        except ValueError:
            rn, rb = json.loads(DEFAULTS["cam_roi_nozzle"]), json.loads(DEFAULTS["cam_roi_bed"])
        return st, rn, rb

    def start(self):
        if cv2 is None:
            return
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                st, _, _ = self.settings()
                wait = min(30, max(10, int(st.get("cam_cv_interval_s") or 15)))
            except Exception:
                wait = 15
            time.sleep(wait)
            try:
                self.tick()
            except Exception as e:
                self.camera.app.logger.warning("cvwatch: %s", e)

    def tick(self, data=None, t=None):
        st, rn, rb = self.settings()
        if cv2 is None or st["cam_enabled"] != "1" or st["cam_cv_enabled"] != "1":
            self.status["running"] = False
            return []
        job = self.camera._q("SELECT * FROM jobs WHERE status='printing'", one=True)
        printer = self.camera.octo_status()
        if not job or not printer["printing"]:
            self.status["running"] = False
            self.analyzer, self.job_id = None, None
            return []
        key = (st["cam_cv_sensitivity"], st["cam_roi_nozzle"], st["cam_roi_bed"])
        if self.analyzer is None or self.job_id != job["id"] or key != self.key:
            self.analyzer = Analyzer(st["cam_cv_sensitivity"], rn, rb)
            self.key, self.job_id = key, job["id"]
        if data is None:
            import requests
            r = requests.get(self.camera.snapshot_url(), timeout=10)
            r.raise_for_status()
            data = r.content
        progress = (printer.get("job") or {}).get("completion")
        found = self.analyzer.feed(data, z=self.camera.current_z, progress=progress, t=t)
        now = time.time() if t is None else t
        self.status.update(running=True, last=self.analyzer.last, last_at=self.camera.now())
        out = []
        for kind, detail, _ in found:
            if now - self.cooldown.get(kind, -1e9) < COOLDOWN:
                continue
            self.cooldown[kind] = now
            llm.metrics.inc("pw_cv_triggers_total", {"kind": kind})
            self.status["last_trigger"] = {"kind": kind, "zh": KIND_ZH[kind], "detail": detail, "at": self.camera.now()}
            if kind in CAMERA_KINDS:
                eid = self.camera.record_camera_problem(job, kind, KIND_ZH[kind], detail, data)
            else:
                eid = self.camera.check(job, "monitor", hint=f"OpenCV 偵測到「{KIND_ZH[kind]}」：{detail}。請特別注意這一點。",
                                        event_kind=f"cv_{kind}", data=data)
                self._count(eid, kind)
            out.append((kind, eid))
        # 第二層也可以每張都看（Obico／YOLO 很快、不花額度），自己發現問題就往下送
        if st.get("cam_det_every_frame") == "1" and self.camera.det.enabled() and not any(
                k in CAMERA_KINDS for k, _, _ in found) and not any(k.startswith("det_") for k, _ in out):
            det = self.camera.det.run(data)
            flagged = [r for r in det if r.get("failure")]
            if flagged and now - self.cooldown.get("detector", -1e9) >= COOLDOWN:
                self.cooldown["detector"] = now
                ek = "det_" + flagged[0]["layer"]
                eid = self.camera.check(job, "monitor", event_kind=ek, data=data, det=det)
                out.append((ek, eid))
        return out

    def _count(self, eid, kind):
        e = self.camera._q("SELECT local, claude, alert FROM camera_events WHERE id=?", (eid,), one=True)
        if not e:
            return
        local = json.loads(e["local"] or "{}")
        claude = json.loads(e["claude"] or "null")
        if e["alert"]:
            llm.metrics.inc("pw_cv_confirmed_total", {"kind": kind})
        elif local.get("role") == "detector" and local.get("status") == "ok":
            llm.metrics.inc("pw_cv_false_alarms_total", {"kind": kind, "rejected_by": "detector"})
        elif claude is not None:
            llm.metrics.inc("pw_cv_false_alarms_total", {"kind": kind, "rejected_by": "claude"})
        elif local.get("status") == "error":
            llm.metrics.inc("pw_cv_unchecked_total", {"kind": kind})
        else:
            llm.metrics.inc("pw_cv_false_alarms_total", {"kind": kind, "rejected_by": "vision_model"})

    def test(self, frames):
        """設定頁的「OpenCV 測試」：用連續兩張算一次數值，不觸發任何東西。"""
        st, rn, rb = self.settings()
        a = Analyzer(st["cam_cv_sensitivity"], rn, rb)
        found = []
        for f in frames:
            found = a.feed(f, z=None, progress=None)
        return {"values": a.last, "found": [{"kind": k, "zh": KIND_ZH[k], "detail": d} for k, d, _ in found],
                "thresholds": SENS.get(st["cam_cv_sensitivity"], SENS["medium"])}
