"""開印、調平前的硬體檢查：印表機、攝影機（全黑／卡住）、本地模型，以及通行證規則。"""
import importlib
import io
import os
import random
import sys
import threading

import pytest
from flask import Flask, jsonify, request
from PIL import Image
from werkzeug.serving import make_server

HERE = os.path.dirname(__file__)


def jpeg(color=None, seed=None):
    img = Image.new("RGB", (64, 48), color or (0, 0, 0))
    if color is None:
        rnd = random.Random(seed)
        img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(64 * 48)])
    buf = io.BytesIO()
    img.save(buf, "JPEG")
    return buf.getvalue()


def serve(app):
    srv = make_server("127.0.0.1", 0, app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    octo = Flask("octo")
    state = {"cam": "ok", "n": 0, "connected": True, "printed": [], "commands": []}
    frozen = jpeg(seed=1)

    @octo.get("/webcam/")
    def snap():
        state["n"] += 1
        if state["cam"] == "down":
            return "no", 500
        data = {"ok": jpeg(seed=state["n"]), "black": jpeg((2, 2, 2)), "frozen": frozen}[state["cam"]]
        return data, 200, {"Content-Type": "image/jpeg"}

    @octo.get("/api/printer")
    def printer():
        if not state["connected"]:
            return "Printer is not operational", 409
        return jsonify(state={"text": "Operational", "flags": {"printing": False, "paused": False, "operational": True,
                                                               "ready": True}},
                       temperature={"tool0": {"actual": 24.5, "target": 0}, "bed": {"actual": 23.1, "target": 0}})

    @octo.get("/api/job")
    def job():
        return jsonify(job={"file": {"name": None}}, progress={}, state="Operational")

    @octo.get("/api/connection")
    def conn():
        return jsonify(current={"port": "/dev/ttyUSB0", "baudrate": 115200,
                                "state": state.get("conn_state", "Operational")})

    @octo.post("/api/files/local")
    def upload():
        state["printed"].append(request.files["file"].filename)
        return jsonify(done=True), 201

    @octo.post("/api/printer/command")
    def command():
        state["commands"] += request.get_json()["commands"]
        return "", 204

    ollama = Flask("ollama")

    @ollama.get("/api/tags")
    def tags():
        return jsonify(models=[{"name": "qwen4-35b-a3b-64k:latest"}, {"name": "qwen3-vl:8b"}])

    @ollama.post("/api/show")
    def show():
        return jsonify(capabilities=["completion", "vision"])

    s1, octo_url = serve(octo)
    s2, ollama_url = serve(ollama)
    monkeypatch.setenv("PW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PW_LIBRARY_DIR", str(tmp_path / "lib"))
    monkeypatch.setenv("OCTOPRINT_URL", octo_url)
    monkeypatch.setenv("OCTOPRINT_API_KEY", "k")
    monkeypatch.setenv("OLLAMA_URL", ollama_url)
    monkeypatch.setenv("PW_VISION_URL", ollama_url)
    monkeypatch.setenv("PW_WATCHER", "0")
    monkeypatch.setenv("PW_MODELFLOW", "0")
    sys.path.insert(0, os.path.join(HERE, ".."))
    for m in ("app", "modelflow", "projects", "camera", "preflight"):
        sys.modules.pop(m, None)
    app = importlib.import_module("app")
    c = app.app.test_client()
    yield app, c, state
    s1.shutdown()
    s2.shutdown()


def add_job(c):
    return c.post("/api/jobs", data={"file": (io.BytesIO(b"G28\n"), "cube.gcode")}).get_json()["id"]


def items(r):
    return {i["key"]: i for i in r["items"]}


def test_reorder_queue(env):
    """拖曳排序：照送來的順序排；沒列到的接在後面，不認識的 id 忽略。"""
    app, c, state = env
    a, b, d = add_job(c), add_job(c), add_job(c)
    order = lambda: [j["id"] for j in c.get("/api/state").get_json()["jobs"]]
    assert order() == [a, b, d]
    assert c.post("/api/jobs/order", json={"ids": [d, a, b]}).status_code == 200 and order() == [d, a, b]
    new = add_job(c)
    assert c.post("/api/jobs/order", json={"ids": [b, 999, d, b, a]}).status_code == 200 and order() == [b, d, a, new]
    assert c.post("/api/jobs/order", json={}).status_code == 400 and order() == [b, d, a, new]


def test_all_pass_then_print_once(env):
    app, c, state = env
    jid = add_job(c)
    r = c.post(f"/api/jobs/{jid}/start", json={})
    assert r.status_code == 428 and "硬體檢查" in r.get_json()["error"] and not state["printed"]
    pf = c.post("/api/preflight", json={"purpose": "print"}).get_json()
    it = items(pf)
    assert pf["passed"] and it["printer"]["ok"] and "/dev/ttyUSB0" in it["printer"]["message"]
    assert it["camera"]["ok"] and it["models"]["ok"]
    assert c.get(f"/api/preflight/{pf['id']}/image.jpg").data[:2] == b"\xff\xd8"
    # 沒確認鏡頭對準不能過
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={}).status_code == 400
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={"camera_aimed": True}).status_code == 200
    # 用途不同不能拿來探測
    assert c.post("/api/leveling/probe", json={"preflight_id": pf["id"]}).status_code == 428
    assert c.post(f"/api/jobs/{jid}/start", json={"preflight_id": pf["id"]}).status_code == 200
    assert state["printed"] == ["cube.gcode"]
    # 同一張通行證不能再用
    jid2 = add_job(c)
    r = c.post(f"/api/jobs/{jid2}/start", json={"preflight_id": pf["id"]})
    assert r.status_code == 428 and "用過" in r.get_json()["error"]


def test_black_and_frozen_camera_block_unless_skipped(env):
    app, c, state = env
    state["cam"] = "black"
    pf = c.post("/api/preflight", json={"purpose": "level"}).get_json()
    assert not pf["passed"] and "全黑" in items(pf)["camera"]["message"]
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={"camera_aimed": True}).status_code == 409
    state["cam"] = "frozen"
    pf = c.post("/api/preflight", json={"purpose": "level"}).get_json()
    assert "卡住" in items(pf)["camera"]["message"]
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={"skip": ["camera"]}).status_code == 200
    assert c.post("/api/leveling/probe", json={"preflight_id": pf["id"]}).status_code == 200
    assert state["commands"] == ["G28", "G29", "M420 S1 V"]


def test_printer_failure_cannot_be_skipped(env):
    app, c, state = env
    state["connected"] = False
    state["cam"] = "down"
    pf = c.post("/api/preflight", json={"purpose": "print"}).get_json()
    it = items(pf)
    assert not it["printer"]["ok"] and "USB" in it["printer"]["message"]
    assert not it["camera"]["ok"] and "拍不到" in it["camera"]["message"]
    r = c.post(f"/api/preflight/{pf['id']}/approve", json={"skip": ["camera", "printer"]})
    assert r.status_code == 409 and "印表機" in r.get_json()["error"]


def test_models_down_skippable_and_disable(env):
    app, c, state = env
    c.post("/api/modelflow/settings", json={"ollama_url": "http://127.0.0.1:9", "vision_url": "http://127.0.0.1:9"})
    pf = c.post("/api/preflight", json={"purpose": "print"}).get_json()
    assert not items(pf)["models"]["ok"] and "沒有回應" in items(pf)["models"]["message"]
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={"camera_aimed": True}).status_code == 409
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={"camera_aimed": True, "skip": ["models"]}).status_code == 200
    # 關掉檢查就直接開印
    c.post("/api/preflight/settings", json={"enabled": False})
    jid = add_job(c)
    assert c.post(f"/api/jobs/{jid}/start", json={}).status_code == 200


def test_awake_warns_only_and_keeps_awake_after_approval(env):
    app, c, state = env
    pf = c.post("/api/preflight", json={"purpose": "print"}).get_json()
    aw = items(pf)["awake"]
    assert aw["warn_only"] and not aw["ok"] and "print-awake" in aw["message"]
    assert pf["passed"] and pf["warnings"] == ["防待機"]
    assert c.post("/api/awake/heartbeat", json={}).status_code == 401
    hb = lambda body: c.post("/api/awake/heartbeat", json=body, headers={"X-Api-Key": app.SITE_KEY}).get_json()
    assert hb({"inhibiting": False, "ac_online": True})["keep_awake"] is False
    assert c.post(f"/api/preflight/{pf['id']}/approve", json={"camera_aimed": True}).status_code == 200
    r = hb({"inhibiting": False, "ac_online": False, "battery_percent": 40, "lid": {"HandleLidSwitch": "suspend"}})
    assert r["keep_awake"] and "硬體檢查" in r["why"]
    pf2 = c.post("/api/preflight", json={"purpose": "print"}).get_json()
    msg = items(pf2)["awake"]["message"]
    assert "沒有接電源" in msg and "suspend" in msg
    text = c.get("/metrics").get_data(as_text=True)
    assert "pw_awake_helper_up 1" in text and "pw_laptop_battery_percent 40" in text


def test_host_helper_inhibits_while_printing(env, tmp_path, monkeypatch):
    """主機小服務：網站說要保持清醒就執行 systemd-inhibit，說不用就結束它。"""
    import importlib.util
    app, c, state = env
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "systemd-inhibit").write_text("#!/bin/sh\nexec sleep 300\n")
    (fake / "systemd-inhibit").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    srv, url = serve(app.app)
    monkeypatch.setenv("PW_URL", url)
    monkeypatch.setenv("PW_API_KEY", app.SITE_KEY)
    spec = importlib.util.spec_from_file_location("print_awake", os.path.join(HERE, "..", "host", "print-awake.py"))
    pa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pa)
    try:
        assert pa.heartbeat()["keep_awake"] is False
        con = app.connect()
        con.execute("INSERT INTO jobs(name,filename,position,status,created_at) VALUES('x','1_x.gcode',1,'printing','t')")
        con.commit()
        d = pa.heartbeat()
        assert d["keep_awake"] and "列印" in d["why"]
        pa.start(d["why"])
        assert pa.inhibiting()
        assert c.get("/api/awake").get_json()["helper"]["alive"]
        pa.heartbeat()
        assert c.get("/api/state").get_json()["awake"]["helper"]["inhibiting"] is True
        pa.stop()
        assert not pa.inhibiting()
    finally:
        pa.stop()
        srv.shutdown()


def test_reject_bgcode_and_warn_other_printer(env):
    app, c, state = env
    # .bgcode（二進位）和 3MF 直接拒收，不會進排隊
    r = c.post("/api/jobs", data={"file": (io.BytesIO(b"GCDE\x01\x00\x00\x00" + b"\x00" * 64), "BonkersBenchy_PLA_8m.bgcode")})
    assert r.status_code == 415 and "Binary G-code" in r.get_json()["error"]
    r = c.post("/api/jobs", data={"file": (io.BytesIO(b"PK\x03\x04xxxx"), "benchy.gcode.3mf")})
    assert r.status_code == 415
    r = c.post("/api/files/local", headers={"X-Api-Key": app.SITE_KEY},
               data={"file": (io.BytesIO(b"GCDE\x01"), "a.bgcode")})
    assert r.status_code == 415
    assert not [j for j in c.get("/api/state").get_json()["jobs"] if j["status"] == "queued"]
    # 給別台印表機切的：可以排隊，但開印前要確認（force）
    g = b"; generated by PrusaSlicer\nM862.3 P \"MK4\"\nG28\nG1 X10\n; printer_model = MK4\n"
    jid = c.post("/api/jobs", data={"file": (io.BytesIO(g), "benchy_mk4.gcode")}).get_json()["id"]
    job = next(j for j in c.get("/api/state").get_json()["jobs"] if j["id"] == jid)
    assert "MK4" in job["warning"]
    pf = c.post("/api/preflight", json={"purpose": "print"}).get_json()
    c.post(f"/api/preflight/{pf['id']}/approve", json={"camera_aimed": True})
    r = c.post(f"/api/jobs/{jid}/start", json={"preflight_id": pf["id"]})
    assert r.status_code == 412 and not state["printed"]
    # 警告沒有用掉硬體檢查通行證
    assert c.post(f"/api/jobs/{jid}/start", json={"preflight_id": pf["id"], "force": True}).status_code == 200
    # Ender-3 S1 切的不會警告
    ok = b"G28\nG1 X1\n; printer_model = ENDER3S1\n; printer_settings_id = Creality Ender-3 S1\n"
    jid = c.post("/api/jobs", data={"file": (io.BytesIO(ok), "ok.gcode")}).get_json()["id"]
    assert next(j for j in c.get("/api/state").get_json()["jobs"] if j["id"] == jid)["warning"] is None


def test_error_log_collects_and_dedupes(env):
    app, c, state = env
    # OctoPrint 斷線：狀態變壞時記一次，持續斷線不重複記
    state["connected"] = False
    state["conn_state"] = "Offline after error: Serial port /dev/ttyUSB0 disappeared"
    app.health_check()
    app.health_check()
    errs = c.get("/api/errors").get_json()
    octo = [e for e in errs["errors"] if e["source"] == "OctoPrint"]
    assert len(octo) == 1 and octo[0]["count"] == 1 and "ttyUSB0 disappeared" in octo[0]["message"]
    assert c.get("/api/state").get_json()["errors_unread"] >= 1
    # print-awake 回報（要帶 key），同樣訊息合併、次數加一
    body = {"source": "防待機小服務", "message": "lid_settings 失敗：TypeError: capture_output"}
    assert c.post("/api/errors/report", json=body).status_code == 401
    for _ in range(2):
        c.post("/api/errors/report", json=body, headers={"X-Api-Key": app.SITE_KEY})
    e = next(e for e in c.get("/api/errors").get_json()["errors"] if e["source"] == "防待機小服務")
    assert e["count"] == 2
    # 小服務回報過但之後不回報了 → 記一筆
    app.awake.helper, app.awake.helper_at = {"host": "x", "error": None}, 0
    app.health_check()
    assert any("沒有回報" in e["message"] for e in c.get("/api/errors").get_json()["errors"])
    # app.logger 的警告也會進來
    app.app.logger.warning("watcher: boom")
    assert any(e["message"] == "watcher: boom" for e in c.get("/api/errors").get_json()["errors"])
    # 已讀、刪除已讀
    c.post("/api/errors/ack", json={})
    assert c.get("/api/state").get_json()["errors_unread"] == 0
    c.delete("/api/errors")
    assert c.get("/api/errors").get_json()["errors"] == []
    # 已讀後再發生 → 新的一筆
    state["connected"] = True
    app.health_check()
    state["connected"] = False
    app.health_check()
    assert c.get("/api/state").get_json()["errors_unread"] == 1


def test_print_awake_reports_probe_errors(env, monkeypatch):
    app, c, state = env
    spec = importlib.util.spec_from_file_location("print_awake2", os.path.join(HERE, "..", "host", "print-awake.py"))
    pa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pa)
    sent = []
    monkeypatch.setattr(pa, "post", lambda path, body: sent.append((path, body)) or {"keep_awake": False})

    def lid_settings():
        raise TypeError("__init__() got an unexpected keyword argument 'capture_output'")
    monkeypatch.setattr(pa, "lid_settings", lid_settings)
    pa.heartbeat()
    rep = [b for p, b in sent if p == "/api/errors/report"]
    assert rep and "capture_output" in rep[0]["message"] and rep[0]["source"] == "防待機小服務"
    hb = [b for p, b in sent if p == "/api/awake/heartbeat"]
    assert hb and hb[0]["lid"] == {}      # 讀不到闔蓋設定也照樣回報心跳


def test_preheat_load_unload_use_spool_temps(env):
    app, c, state = env
    sid = c.post("/api/spools", json={"material": "Hyper PLA", "nozzle_min": 190, "nozzle_max": 230, "nozzle_temp": 210,
                                      "bed_min": 25, "bed_max": 60, "bed_temp": 60}).get_json()["id"]
    r = c.post("/api/printer/heat", json={"action": "preheat", "spool_id": sid}).get_json()
    assert (r["nozzle"], r["bed"]) == (210, 60) and state["commands"][-2:] == ["M104 S210", "M140 S60"]
    state["commands"].clear()
    c.post("/api/printer/heat", json={"action": "load", "spool_id": sid})
    cmds = state["commands"]
    assert cmds.index("M109 S210") < next(i for i, x in enumerate(cmds) if x.startswith("G1 E"))   # 到溫才擠出
    state["commands"].clear()
    c.post("/api/printer/heat", json={"action": "unload"})            # 沒選耗材 → PLA 預設 210
    assert "M109 S210" in state["commands"] and any(x.startswith("G1 E-") for x in state["commands"])
    c.post("/api/printer/heat", json={"action": "cool"})
    assert state["commands"][-2:] == ["M104 S0", "M140 S0"]
    assert c.post("/api/printer/heat", json={"action": "x"}).status_code == 404


def test_print_stage_and_timezone_migration(env):
    app, c, state = env
    def st(tool, bed, comp=0, printing=True):
        return {"printing": printing, "paused": False, "job": {"completion": comp},
                "temps": {"tool0": {"actual": tool[0], "target": tool[1]}, "bed": {"actual": bed[0], "target": bed[1]}}}
    job = {"status": "printing", "started_at": "2026-12-20T21:00:00", "end_state": None}
    with app.app.app_context():
        assert app.print_stage(st((140, 150), (40, 60)), job)["current"] == 1          # 150 °C、還沒探測 → 歸零調平
        con = app.db()
        con.execute("INSERT INTO meshes(created_at) VALUES('2026-12-20T21:03:00')")
        con.commit()
        assert app.print_stage(st((180, 210), (60, 60)), job)["current"] == 2          # 探測完，加熱到列印溫度
        assert app.print_stage(st((209, 210), (60, 60), comp=0.5), job)["current"] == 3
        done = app.print_stage(st((30, 0), (30, 0), printing=False), {**job, "status": "finished", "end_state": "完成"})
        assert done["current"] == 4 and done["done"]
        # 時區：舊的 UTC 時間一次換成本地時間，只做一次
        con.execute("DELETE FROM settings WHERE key='tz_migrated'")
        con.execute("INSERT INTO errors(source,message,first_at,last_at) VALUES('x','y','2026-12-20T13:36:00','2026-12-20T13:36:00')")
        con.commit()
    monkeypatch_tz = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Taipei"
    import time as _t
    _t.tzset()
    try:
        with app.connect() as con:
            assert app.migrate_timezone(con) > 0
            assert app.migrate_timezone(con) == 0
            assert con.execute("SELECT last_at FROM errors WHERE source='x'").fetchone()[0] == "2026-12-20T21:36:00"
            assert con.execute("SELECT created_at FROM meshes").fetchone()[0] == "2026-12-21T05:03:00"
    finally:
        if monkeypatch_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = monkeypatch_tz
        _t.tzset()


def test_restart_octoprint_through_host_helper(env, monkeypatch):
    app, c, state = env
    hb = lambda: c.post("/api/awake/heartbeat", json={"host": "x"}, headers={"X-Api-Key": app.SITE_KEY}).get_json()
    # 小服務沒在回報 → 不能代為重啟
    assert c.post("/api/octoprint/restart").status_code == 503
    hb()
    aid = c.post("/api/octoprint/restart").get_json()["id"]
    assert c.post("/api/octoprint/restart").get_json()["id"] == aid          # 還在等就不重複排
    acts = hb()["actions"]
    assert acts == [{"id": aid, "name": "restart_octoprint"}] and hb()["actions"] == []
    # 小服務：只認白名單，用 systemctl --user --machine=<帳號>@.host restart
    spec = importlib.util.spec_from_file_location("print_awake3", os.path.join(HERE, "..", "host", "print-awake.py"))
    pa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pa)
    ran, sent = [], []
    class R:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setenv("PW_HOST_USER", "bigred")
    monkeypatch.setattr(pa.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or R())
    monkeypatch.setattr(pa, "post", lambda path, body: sent.append((path, body)) or
                        c.post(path, json=body, headers={"X-Api-Key": app.SITE_KEY}).get_json())
    pa.do_actions(acts + [{"id": 999, "name": "rm -rf /"}])
    assert ran == [["systemctl", "--user", "--machine=bigred@.host", "restart", "octoprint.service"]]
    assert sent[1][1]["ok"] is False and "不認得" in sent[1][1]["message"]
    a = c.get(f"/api/host/actions/{aid}").get_json()
    assert a["status"] == "done" and "bigred" in a["message"]
    errs = [e["message"] for e in c.get("/api/errors").get_json()["errors"]]
    assert any("要求重啟 OctoPrint" in m for m in errs) and any("已重啟 OctoPrint" in m for m in errs)
    # 列印中不能重啟
    monkeypatch.setattr(app, "octo_status", lambda: {"printing": True, "paused": False, "online": True})
    assert c.post("/api/octoprint/restart").status_code == 409
