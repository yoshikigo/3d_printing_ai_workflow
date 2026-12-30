"""第二層偵測模型（Obico、自己訓練的 YOLO）、主動學習資料集、訓練服務。"""
import importlib.util
import io
import json
import os
import threading
import time
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from test_camera import env, job  # noqa: F401  (fixture)

HERE = os.path.dirname(__file__)


def jpg(seed=0):
    img = np.random.default_rng(seed).integers(0, 256, (240, 320, 3), dtype=np.uint8)
    return cv2.imencode(".jpg", img)[1].tobytes()


def serve(app):
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


@pytest.fixture()
def obico():
    app = Flask("obico")
    st = {"score": 0.0, "fetched": []}

    @app.get("/p/")
    def p():
        import requests
        if st.get("fail"):          # 像真的 Obico 抓不到圖時一樣回 400 和原因
            return jsonify(detections=[], message="Failed to get image - SSLError: certificate verify failed"), 400
        r = requests.get(request.args["img"], timeout=5)        # 像真的 Obico 一樣自己來抓圖
        st["fetched"].append(r.status_code)
        dets = [["failure", st["score"], [160.0, 120.0, 80.0, 60.0]]] if st["score"] else []
        return jsonify(detections=dets)

    @app.get("/hc/")
    def hc():
        return "ok"
    srv, url = serve(app)
    yield url, st
    srv.shutdown()


@pytest.fixture()
def site(env):
    app, c, state, seen = env
    srv, url = serve(app.app)
    yield app, c, state, seen, url
    srv.shutdown()


def ev(app, eid):
    e = app.camera._q("SELECT * FROM camera_events WHERE id=?", (eid,), one=True)
    e["local"], e["claude"], e["layers"] = json.loads(e["local"] or "null"), json.loads(e["claude"] or "null"), \
        json.loads(e["layers"] or "[]")
    return e


def test_opencv_trigger_rejected_by_obico(site, obico):
    app, c, state, seen, url = site
    ob_url, ob = obico
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_det_obico": True, "cam_obico_url": ob_url,
                                         "cam_public_url": url})
    n = len(seen)
    eid = app.camera.check(job(app), "monitor", hint="OpenCV…", event_kind="cv_bed_change", data=jpg())
    e = ev(app, eid)
    assert ob["fetched"] == [200] and e["local"]["role"] == "detector" and not e["alert"]
    assert len(seen) == n                       # 沒有問看圖模型
    assert e["layers"][0]["layer"] == "obico" and e["layers"][0]["failure"] is False


def test_obico_flag_goes_to_vision_and_claude_then_dataset(site, obico):
    app, c, state, seen, url = site
    ob_url, ob = obico
    ob["score"] = 0.7
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_det_obico": True, "cam_obico_url": ob_url,
                                         "cam_public_url": url})
    state["local"] = "failure"
    eid = app.camera.check(job(app), "monitor", event_kind="det_obico", data=jpg())
    e = ev(app, eid)
    assert e["alert"] == 1 and e["claude"]["problem_class"] == "detached"
    assert "Obico（信心 0.7）" in seen[-1]["messages"][0]["content"]
    assert [l["layer"] for l in e["layers"]] == ["obico", "vision_model", "claude"]
    items = c.get("/api/dataset?review=").get_json()["items"]
    assert items[0]["label"] == "detached" and items[0]["source"] == "claude" and items[0]["box_source"] == "obico"
    x1, y1, x2, y2 = items[0]["boxes"][0]["box"]
    assert abs(x1 - 0.375) < 0.01 and abs(y2 - 0.625) < 0.01
    text = c.get("/metrics").get_data(as_text=True)
    assert 'pw_vision_layer_total{layer="obico",verdict="flag"}' in text
    assert 'pw_dataset_items{label="detached"} 1' in text


def test_layers_can_be_switched_off_and_feedback(env):
    app, c, state, seen = env
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_claude_enabled": False})
    j = job(app)
    state["local"] = "failure"
    eid = app.camera.check(j, "monitor", data=jpg(1))
    e = ev(app, eid)
    assert e["alert"] == 1 and e["claude"] is None             # Claude 關掉：以看圖模型為準
    it = c.get("/api/dataset?review=1").get_json()["items"][0]
    assert it["label"] == "detached" and it["source"] == "qwen" and it["needs_review"] and it["box_source"] == "roi"
    # 正常畫面 10 分鐘內只收一張
    state["local"] = "ok"
    app.camera.check(j, "monitor", data=jpg(2))
    app.camera.check(j, "monitor", data=jpg(3))
    assert c.get("/api/dataset").get_json()["stats"]["by_label"]["normal"] == 1
    # 印完回報成功 → Qwen 判失敗的那張建議改正常
    assert app.dataset.apply_feedback(j["id"], "success", "") == 1
    it = next(x for x in c.get("/api/dataset?review=1").get_json()["items"] if x["id"] == it["id"])
    assert it["suggest"] == "normal" and "印成功" in it["note"]
    # 使用者修正
    assert c.patch(f"/api/dataset/{it['id']}", json={"label": "spaghetti", "boxes": []}).status_code == 400
    assert c.patch(f"/api/dataset/{it['id']}", json={"label": "spaghetti",
                                                     "boxes": [{"box": [0.1, 0.2, 0.5, 0.6]}]}).status_code == 200
    it = next(x for x in c.get("/api/dataset").get_json()["items"] if x["id"] == it["id"])
    assert it["source"] == "user" and it["reviewed"] and not it["needs_review"]
    # 看圖模型和 Claude 都關掉、也沒有偵測模型 → 不判斷
    c.post("/api/camera/settings", json={"cam_vlm_enabled": False})
    n = len(seen)
    e = ev(app, app.camera.check(j, "monitor", data=jpg(4)))
    assert len(seen) == n and not e["alert"] and "沒有開啟" in e["local"]["description"]


def test_export_yolo_format(env):
    app, c, state, seen = env
    c.post("/api/camera/settings", json={"cam_enabled": True})
    j = job(app)
    state["local"] = "failure"
    app.camera.check(j, "monitor", data=jpg(5))
    state["local"] = "ok"
    app.camera.check(j, "monitor", data=jpg(6))
    z = zipfile.ZipFile(io.BytesIO(c.get("/api/dataset/export.zip").data))
    names = z.namelist()
    assert "data.yaml" in names and "names:\n  0: spaghetti\n  1: warping\n  2: detached\n  3: blob\n" in z.read("data.yaml").decode()
    labels = {n: z.read(n).decode() for n in names if n.startswith("labels/")}
    assert sorted(len(v.split()) for v in labels.values()) == [0, 5]     # 正常是空的；脫板有一個框
    assert any(v.startswith("2 ") for v in labels.values())


# ------------------------------------------------------------------ 訓練服務
class FakeBoxes:
    def __init__(self):
        self.xyxyn = np.array([[0.2, 0.3, 0.6, 0.7]])
        self.cls = np.array([0.0])
        self.conf = np.array([0.82])


class FakeYOLO:
    def __init__(self, path):
        self.path = path

    def add_callback(self, name, fn):
        self.cb = fn

    def train(self, data, epochs, imgsz, device, batch, project, name, exist_ok, verbose):
        assert batch == -1
        assert Path(data).read_text().startswith("path: /")
        w = Path(project) / name / "weights"
        w.mkdir(parents=True, exist_ok=True)
        (w / "best.pt").write_bytes(b"weights")
        self.cb(type("T", (), {"epoch": epochs - 1, "epochs": epochs})())
        return type("R", (), {"results_dict": {"metrics/precision(B)": 0.81, "metrics/recall(B)": 0.7,
                                               "metrics/mAP50(B)": 0.75, "metrics/mAP50-95(B)": 0.42}})()

    def predict(self, img, **kw):
        return [type("P", (), {"names": {0: "spaghetti", 1: "warping", 2: "detached", 3: "blob"}, "boxes": FakeBoxes()})()]


@pytest.fixture()
def trainer(tmp_path, monkeypatch):
    monkeypatch.setenv("TRAINER_DATA", str(tmp_path / "trainer"))
    monkeypatch.setenv("TRAINER_TOKEN", "tt")
    spec = importlib.util.spec_from_file_location("trainer_server", os.path.join(HERE, "..", "trainer", "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.load_yolo = FakeYOLO
    srv, url = serve(mod.app)
    yield mod, url
    srv.shutdown()


def test_train_and_use_yolo(env, trainer, monkeypatch):
    app, c, state, seen = env
    mod, url = trainer
    import detectors
    monkeypatch.setattr(detectors, "TRAINER_TOKEN", "tt")
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_trainer_url": url})
    j = job(app)
    state["local"] = "failure"
    for i in range(25):
        app.camera.check(j, "monitor", data=jpg(10 + i))
    st = c.get("/api/dataset").get_json()["stats"]
    assert st["total"] == 25 and not st["ready_to_train"]
    c.post("/api/dataset/settings", json={"dataset_threshold": 50})
    # 假的印表機正在列印：不訓練（看圖模型和訓練都在 3080 Ti），除非確定要
    assert app.camera.octo_status()["printing"]
    r = c.post("/api/dataset/train", json={})
    assert r.status_code == 409 and "正在列印" in r.get_json()["error"]
    r = c.post("/api/dataset/train", json={"force": True}).get_json()
    assert r.get("version") == "v1", r
    for _ in range(50):
        m = c.get("/api/dataset/models").get_json()
        if m["trainer"]["job"]["state"] != "training":
            break
        time.sleep(0.1)
    assert m["trainer"]["job"]["state"] == "done", m
    v = m["trainer"]["versions"][0]
    assert m["trainer"]["active"] == "v1" and v["metrics"]["map50"] == 0.75 and v["images"]["val"] > 0
    # 開啟 YOLO 這一層：跟 LLM 判斷一致
    c.post("/api/camera/settings", json={"cam_det_yolo": True, "cam_yolo_threshold": 0.5})
    e = ev(app, app.camera.check(j, "monitor", data=jpg(99)))
    yl = e["layers"][0]
    assert yl["layer"] == "yolo" and yl["version"] == "v1" and yl["failure"] and yl["class"] == "spaghetti"
    m = c.get("/api/dataset/models").get_json()
    assert m["trainer"]["versions"][0]["agreement"] == {"n": 1, "agree": 1, "rate": 1.0}
    assert c.get("/api/camera/detector-check?name=yolo").get_json()["ok"]
    assert 'pw_detector_llm_agreement_ratio{detector="yolo:v1"} 1.0' in c.get("/metrics").get_data(as_text=True)


def test_trainer_rejects_bad_zip_and_token(trainer):
    mod, url = trainer
    import requests
    assert requests.get(url + "/status").status_code == 401
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../evil.txt", "x")
    r = requests.post(url + "/train", files={"dataset": ("d.zip", buf.getvalue())}, headers={"Authorization": "Bearer tt"})
    assert r.status_code == 400


def test_yolo_without_model_is_skipped_not_error(env):
    app, c, state, seen = env
    calls = []
    t = Flask("t")

    @t.get("/status")
    def status():
        calls.append("status")
        return jsonify(versions=[], active=None)

    @t.post("/predict")
    def predict():
        calls.append("predict")
        return jsonify(error="還沒有訓練好的模型"), 503
    srv, url = serve(t)
    try:
        c.post("/api/camera/settings", json={"cam_enabled": True, "cam_det_yolo": True, "cam_trainer_url": url})
        j = job(app)
        for i in range(3):
            app.camera.check(j, "monitor", data=jpg(i))
        assert calls == ["status"]                       # 問一次就知道沒有模型，不去打 /predict
        errs = c.get("/api/errors").get_json()["errors"]
        assert not any(e["source"] == "YOLO" for e in errs)
        row = next(l for l in c.get("/api/state").get_json()["detection"]["layers"] if l["key"] == "yolo")
        assert "尚無訓練模型" in row["reason"] and "跳過" in row["result"]
    finally:
        srv.shutdown()


def test_obico_fetch_error_shows_reason(site, obico):
    app, c, state, seen, url = site
    o_url, ost = obico
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_det_obico": True, "cam_obico_url": o_url,
                                         "cam_public_url": url})
    # 測試按鈕真的請 Obico 抓一張本站的圖
    assert c.get("/api/camera/detector-check?name=obico").get_json()["ok"] and ost["fetched"] == [200]
    ost["fail"] = True
    r = c.get("/api/camera/detector-check?name=obico").get_json()
    assert not r["ok"] and "certificate verify failed" in r["message"]
    app.camera.check(job(app), "monitor", data=jpg(1))
    e = next(e for e in c.get("/api/errors").get_json()["errors"] if e["source"] == "Obico")
    assert "HTTP 400" in e["message"] and "certificate verify failed" in e["message"]


def test_pretrain_on_public_dataset_then_finetune(env, trainer, monkeypatch, tmp_path):
    app, c, state, seen = env
    mod, url = trainer
    import detectors
    monkeypatch.setattr(detectors, "TRAINER_TOKEN", "tt")
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_trainer_url": url})

    def fake_roboflow(dst):        # 跟 Roboflow YOLOv8 匯出一樣的結構
        for split in ("train", "valid"):
            (dst / split / "images").mkdir(parents=True)
            (dst / split / "labels").mkdir(parents=True)
            for i in range(3):
                (dst / split / "images" / f"{i}.jpg").write_bytes(jpg(i))
                (dst / split / "labels" / f"{i}.txt").write_text("0 0.5 0.5 0.2 0.2\n1 0.1 0.1 0.1 0.1\n")
        (dst / "data.yaml").write_text("names: ['fail_spaghetti', 'other']\nnc: 2\n")
        return dst
    mod.PUBLIC_FETCHERS = {"roboflow": fake_roboflow}
    monkeypatch.delenv("ROBOFLOW_API_KEY", raising=False)
    r = c.post("/api/dataset/pretrain", json={"sources": ["roboflow"], "force": True})
    assert r.status_code == 502 and "ROBOFLOW_API_KEY" in r.get_json()["error"]
    monkeypatch.setenv("ROBOFLOW_API_KEY", "k")
    # 列印中不訓練（除非確定要）
    assert c.post("/api/dataset/pretrain", json={"sources": ["roboflow"]}).status_code == 409
    r = c.post("/api/dataset/pretrain", json={"sources": ["roboflow"], "force": True}).get_json()
    assert r["version"] == "v1"
    for _ in range(50):
        m = c.get("/api/dataset/models").get_json()
        if m["trainer"]["job"]["state"] not in ("downloading", "training"):
            break
        time.sleep(0.1)
    assert m["trainer"]["job"]["state"] == "done", m
    v = m["trainer"]["versions"][0]
    assert v["kind"] == "public" and "CC BY 4.0" in v["sources"][0]["license"] and m["trainer"]["active"] == "v1"
    ds = Path(mod.DATA) / "datasets" / "v1"
    labels = (ds / "labels" / "train" / "roboflow_00000.txt").read_text() + \
        "".join(p.read_text() for p in (ds / "labels" / "train").glob("*.txt"))
    assert "0 0.5 0.5 0.2 0.2" in labels and "\n1 " not in labels and not labels.startswith("1 ")   # 只留炒麵
    assert "0: spaghetti" in (ds / "data.yaml").read_text()
    # 之後用自己的資料訓練：base_model=auto → 從公開資料集那一版接著微調
    assert mod.resolve_base("auto") == v["weights"]
    assert mod.resolve_base("version:v1") == v["weights"] and mod.resolve_base("yolo26n.pt") == "yolo26n.pt"
