"""攝影機監控：本地模型先看，覺得有問題才請 Claude 確認；確認才警示，有開才暫停。"""
import importlib
import json
import os
import sys
import threading

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

HERE = os.path.dirname(__file__)
JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


def serve(app):
    srv = make_server("127.0.0.1", 0, app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    octo = Flask("octo")
    state = {"paused": False, "local": "failure"}

    @octo.get("/webcam/")
    def snap():
        return JPEG, 200, {"Content-Type": "image/jpeg"}

    @octo.get("/api/printer")
    def printer():
        return jsonify(state={"text": "Printing", "flags": {"printing": True, "paused": False, "operational": True, "ready": False}},
                       temperature={})

    @octo.get("/api/job")
    def job():
        return jsonify(job={"file": {"name": "x.gcode"}}, progress={"completion": 10, "printTime": 300, "printTimeLeft": 900},
                       state="Printing")

    @octo.post("/api/job")
    def job_cmd():
        state["paused"] = request.get_json()["command"] == "pause"
        return "", 204

    @octo.get("/api/timelapse")
    def tl():
        return jsonify(files=[{"name": "x_20261219.mp4", "date": "2026-12-19", "url": "/downloads/timelapse/x_20261219.mp4"}])

    @octo.get("/downloads/timelapse/<name>")
    def tl_file(name):
        return b"mp4data", 200, {"Content-Type": "video/mp4"}

    ollama = Flask("ollama")
    seen = []

    @ollama.post("/api/chat")
    def chat():
        body = request.get_json()
        seen.append(body)
        st = state["local"]
        return jsonify(message={"content": json.dumps({"status": st, "problem": "detached" if st != "ok" else "none",
                                                       "confidence": 0.9, "description": "模型好像脫板了" if st != "ok" else "正常"})})

    @ollama.post("/api/show")
    def show():
        return jsonify(capabilities=["completion", "vision"])

    s1, octo_url = serve(octo)
    s2, ollama_url = serve(ollama)
    monkeypatch.setenv("PW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PW_LIBRARY_DIR", str(tmp_path / "lib"))
    monkeypatch.setenv("PW_CLAUDE_BIN", os.path.join(HERE, "fake_claude.py"))
    monkeypatch.setenv("OCTOPRINT_URL", octo_url)
    monkeypatch.setenv("OCTOPRINT_API_KEY", "k")
    monkeypatch.setenv("OLLAMA_URL", ollama_url)
    monkeypatch.setenv("PW_VISION_URL", ollama_url)
    monkeypatch.setenv("PW_VISION_FALLBACK_URL", "")
    monkeypatch.setenv("PW_WATCHER", "0")
    monkeypatch.setenv("PW_MODELFLOW", "0")
    sys.path.insert(0, os.path.join(HERE, ".."))
    for m in ("app", "modelflow", "projects", "camera"):
        sys.modules.pop(m, None)
    app = importlib.import_module("app")
    yield app, app.app.test_client(), state, seen
    s1.shutdown()
    s2.shutdown()


def job(app):
    con = app.connect()
    cur = con.execute("INSERT INTO jobs(name,filename,position,status,created_at) VALUES('x','1_x.gcode',1,'printing','t')")
    con.commit()
    return dict(con.execute("SELECT * FROM jobs WHERE id=?", (cur.lastrowid,)).fetchone())


def test_confirmed_failure_alerts_and_pauses_when_enabled(env):
    app, c, state, seen = env
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_pause_on_failure": True})
    eid = app.camera.check(job(app), "monitor")
    st = c.get("/api/state").get_json()["camera"]
    assert st["alert"]["id"] == eid and st["alert"]["paused"] == 1 and state["paused"]
    assert seen[-1]["messages"][0]["images"]            # 照片有傳給本地模型
    assert c.get(f"/api/camera/file/{eid}").data == JPEG
    c.post("/api/camera/ack")
    assert c.get("/api/state").get_json()["camera"]["alert"] is None


def test_pause_off_by_default(env):
    app, c, state, _ = env
    c.post("/api/camera/settings", json={"cam_enabled": True})
    app.camera.check(job(app), "monitor")
    assert c.get("/api/state").get_json()["camera"]["alert"] and not state["paused"]


def test_claude_rejects_false_alarm(env, monkeypatch):
    app, c, state, _ = env
    monkeypatch.setenv("FAKE_CAM_CONFIRM", "0")
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_pause_on_failure": True})
    app.camera.check(job(app), "monitor")
    assert c.get("/api/state").get_json()["camera"]["alert"] is None and not state["paused"]


def test_local_ok_does_not_call_claude(env, monkeypatch):
    app, c, state, _ = env
    state["local"] = "ok"
    monkeypatch.setenv("PW_CLAUDE_BIN", "/nonexistent")   # 呼叫 Claude 就會失敗
    eid = app.camera.check(job(app), "first_layer")
    e = app.camera._q("SELECT * FROM camera_events WHERE id=?", (eid,), one=True)
    assert e["claude"] is None and e["alert"] == 0


def test_tick_first_layer_then_timelapse(env):
    app, c, state, _ = env
    state["local"] = "ok"
    c.post("/api/camera/settings", json={"cam_enabled": True})
    j = job(app)
    app.camera.current_z = 0.6
    app.camera.tick()
    kinds = [e["kind"] for e in app.camera._q("SELECT kind FROM camera_events")]
    assert kinds == ["first_layer"]
    # 列印結束 → 下載縮時影片
    con = app.connect(); con.execute("UPDATE jobs SET status='finished' WHERE id=?", (j["id"],)); con.commit()
    app.camera.tick()
    app.camera.tick()
    media = app.camera._q("SELECT * FROM camera_media")
    assert media and open(media[0]["path"], "rb").read() == b"mp4data"


def test_camera_test_endpoint(env):
    _, c, state, _ = env
    state["local"] = "ok"
    r = c.post("/api/camera/test").get_json()
    assert r["ok"] and r["result"]["status"] == "ok"


def test_vision_fallback_then_claude(env, monkeypatch):
    """看圖模型主要連不上 → 備援；兩個都連不上 → 直接交給 Claude 判斷。"""
    app, c, state, seen = env
    ollama_url = app.flow.settings()["vision_url"]
    c.post("/api/modelflow/settings", json={"vision_url": "http://127.0.0.1:9", "vision_fallback_url": ollama_url,
                                            "vision_fallback_model": "qwen2.5vl:3b"})
    state["local"] = "ok"
    eid = app.camera.check(job(app), "monitor")
    e = app.camera._q("SELECT * FROM camera_events WHERE id=?", (eid,), one=True)
    assert json.loads(e["local"])["role"] == "fallback" and seen[-1]["model"] == "qwen2.5vl:3b" and e["claude"] is None
    assert c.get("/api/state").get_json()["llm_active"]["vision"]["role"] == "fallback"
    c.post("/api/modelflow/settings", json={"vision_fallback_url": "http://127.0.0.1:9"})
    eid = app.camera.check(job(app), "monitor")
    e = app.camera._q("SELECT * FROM camera_events WHERE id=?", (eid,), one=True)
    assert json.loads(e["local"])["role"] == "claude" and e["claude"]          # Claude 直接看了
    assert c.get("/api/state").get_json()["llm_active"]["vision"]["role"] == "claude"
    text = c.get("/metrics").get_data(as_text=True)
    assert 'pw_llm_all_failed_total{group="vision"}' in text and 'purpose="camera_confirm"' in text


def test_detection_status_rows(env):
    app, c, state, _ = env
    det = c.get("/api/state").get_json()["detection"]
    assert not det["enabled"] and all("攝影機監控關閉" in l["reason"] for l in det["layers"])
    c.post("/api/camera/settings", json={"cam_enabled": True, "cam_det_yolo": True})
    app.camera.check(job(app), "monitor")
    rows = {l["key"]: l for l in c.get("/api/state").get_json()["detection"]["layers"]}
    assert list(rows) == ["opencv", "obico", "yolo", "vision_model", "claude"]
    assert not rows["obico"]["enabled"] and rows["obico"]["reason"] == "設定裡關閉"
    assert rows["yolo"]["enabled"] and rows["yolo"]["reason"]          # 訓練服務連不上／沒有模型 → 寫原因
    assert rows["vision_model"]["at"] and rows["vision_model"]["state"] == "flag"
    assert rows["claude"]["at"] and rows["claude"]["state"] == "flag" and "確認有問題" in rows["claude"]["result"]
