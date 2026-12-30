"""OpenCV 第一層篩選：只負責觸發，交給看圖模型，再由 Claude 確認。"""
import cv2
import numpy as np

import cvwatch
from test_camera import env, job  # noqa: F401  (fixture)

H, W = 240, 320
NOZ = [0.30, 0.15, 0.40, 0.40]
BED = [0.10, 0.60, 0.80, 0.35]


def base(seed=0):
    return np.random.default_rng(seed).integers(0, 256, (H, W), dtype=np.uint8)


def enc(img):
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()


def frame(i, nozzle_moves=True, bed=None):
    """背景固定；左上角每張都變（避免被當成凍結）；噴頭區域可選要不要動；bed 可以覆蓋平台區域。"""
    img = base()
    img[0:30, 0:40] = np.random.default_rng(1000 + i).integers(0, 256, (30, 40), dtype=np.uint8)
    if nozzle_moves:
        y0, x0 = int(NOZ[1] * H), int(NOZ[0] * W)
        img[y0:y0 + 90, x0:x0 + 120] = np.random.default_rng(2000 + i).integers(0, 256, (90, 120), dtype=np.uint8)
    if bed is not None:
        bed(img)
    return enc(img)


def analyzer(sens="medium"):
    return cvwatch.Analyzer(sens, NOZ, BED)


def kinds(found):
    return [k for k, _, _ in found]


def test_camera_problems():
    a = analyzer()
    assert "black" in kinds(a.feed(enc(np.zeros((H, W), np.uint8))))
    a = analyzer()
    same = frame(0)
    out = [kinds(a.feed(same, t=i)) for i in range(4)]
    assert "frozen" in out[3] and "frozen" not in out[2]
    a = analyzer()
    smooth = enc(np.tile(np.linspace(60, 200, W, dtype=np.uint8), (H, 1)))
    out = [kinds(a.feed(smooth if i % 2 else enc(np.tile(np.linspace(61, 201, W, dtype=np.uint8), (H, 1))), t=i))
           for i in range(3)]
    assert "blur" in out[2]


def test_nozzle_still_needs_progress():
    a = analyzer()
    found = []
    for i in range(14):                      # 每 15 秒一張，共 195 秒，噴頭不動
        found += kinds(a.feed(frame(i, nozzle_moves=False), progress=10 + i * 0.1, t=i * 15))
    assert "nozzle_still" in found
    a = analyzer()                           # 進度沒走（例如在加熱）就不觸發
    found = []
    for i in range(14):
        found += kinds(a.feed(frame(i, nozzle_moves=False), progress=0.5, t=i * 15))
    assert "nozzle_still" not in found
    a = analyzer()                           # 噴頭有動也不觸發
    found = []
    for i in range(14):
        found += kinds(a.feed(frame(i), progress=10 + i * 0.1, t=i * 15))
    assert "nozzle_still" not in found


def test_bed_sudden_change_and_growth():
    def blob(img):
        img[int(0.62 * H):int(0.93 * H), int(0.12 * W):int(0.85 * W)] = 255
    a = analyzer()
    found = [kinds(a.feed(frame(i), t=i * 15)) for i in range(4)]
    found += [kinds(a.feed(frame(4 + i, bed=blob), t=(4 + i) * 15)) for i in range(2)]
    assert "bed_change" in found[-1] and not any("bed_change" in f for f in found[:-1])

    # Z 升高但平台區域沒變 → 沒長高
    a = analyzer()
    found = []
    for i in range(10):
        found += kinds(a.feed(frame(i), z=0.3 + i * 0.5, t=i * 15))
    assert "no_growth" in found

    # 模型一層一層長高 → 不觸發
    def grow(n):
        def f(img):
            top = int(0.93 * H) - 3 * n
            img[top:int(0.93 * H), 140:180] = 250
        return f
    a = analyzer()
    found = []
    for i in range(10):
        found += kinds(a.feed(frame(i, bed=grow(i)), z=0.3 + i * 0.5, t=i * 15))
    assert "no_growth" not in found


def test_trigger_goes_to_vision_then_claude_and_metrics(env):
    app, c, state, seen = env
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_roi_nozzle": NOZ, "cam_roi_bed": BED})
    job(app)
    cv = app.camera.cv
    prog = iter(range(10, 1000))
    real = app.camera.octo_status

    def status():                            # G-code 進度每次往前一點
        st = real()
        st["job"] = dict(st["job"] or {}, completion=next(prog) * 0.1)
        return st
    app.camera.octo_status = status
    # 看圖模型說沒問題 → 被否決的誤報，不警示、不問 Claude
    state["local"] = "ok"
    out = []
    for i in range(14):
        out += cv.tick(data=frame(i, nozzle_moves=False), t=1000 + i * 15)
    assert [k for k, _ in out] == ["nozzle_still"]
    e = app.camera._q("SELECT * FROM camera_events WHERE id=?", (out[0][1],), one=True)
    assert e["kind"] == "cv_nozzle_still" and not e["alert"] and e["claude"] is None
    assert "OpenCV 偵測到" in seen[-1]["messages"][0]["content"]
    # 冷卻時間內同一種不再觸發
    assert cv.tick(data=frame(99, nozzle_moves=False), t=1000 + 15 * 15) == []
    # 看圖模型覺得脫板、Claude 確認 → 警示
    state["local"] = "failure"
    cv.cooldown.clear()
    out = cv.tick(data=frame(100, nozzle_moves=False), t=1000 + 16 * 15)
    e = app.camera._q("SELECT * FROM camera_events WHERE id=?", (out[0][1],), one=True)
    assert e["alert"] == 1 and e["claude"]
    # 攝影機全黑 → 直接提醒，不問模型
    n = len(seen)
    out = cv.tick(data=enc(np.zeros((H, W), np.uint8)), t=5000)
    assert out[0][0] == "black" and len(seen) == n
    assert c.get("/api/state").get_json()["camera"]["alert"]["kind"] == "cv_black"
    text = c.get("/metrics").get_data(as_text=True)
    assert 'pw_cv_triggers_total{kind="nozzle_still"}' in text
    assert 'pw_cv_false_alarms_total{kind="nozzle_still",rejected_by="vision_model"}' in text
    assert 'pw_cv_confirmed_total{kind="nozzle_still"}' in text
    st = c.get("/api/camera/cv").get_json()
    assert st["running"] and st["last_trigger"]["kind"] == "black"


def test_roi_validation(env):
    app, c, state, seen = env
    assert c.post("/api/camera/settings", json={"cam_roi_bed": [0.1, 0.2, 1.5, 0.3]}).status_code == 400
    assert c.post("/api/camera/settings", json={"cam_cv_interval_s": 5}).status_code == 400
    assert c.post("/api/camera/settings", json={"cam_cv_sensitivity": "extreme"}).status_code == 400
    assert c.post("/api/camera/settings", json={"cam_roi_bed": [0.1, 0.2, 0.5, 0.3], "cam_cv_sensitivity": "high"}).status_code == 200
    assert c.get("/api/camera").get_json()["settings"]["cam_roi_bed"] == "[0.1, 0.2, 0.5, 0.3]"


def test_blur_relative_to_baseline():
    """清晰度掉到開印初期的一半以下才算失焦；本來就比較糊的鏡頭不會一直誤報。"""
    a = analyzer()
    found = []
    for i in range(6):
        found += kinds(a.feed(frame(i), t=i * 15))
    assert "blur" not in found
    soft = [enc(cv2.GaussianBlur(cv2.imdecode(np.frombuffer(frame(10 + i), np.uint8), 0), (21, 21), 8)) for i in range(3)]
    found = [kinds(a.feed(f, t=100 + i * 15)) for i, f in enumerate(soft)]
    assert "blur" in found[2]
