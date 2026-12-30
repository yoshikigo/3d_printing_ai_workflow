"""Qwen（假的 Ollama）→ PrusaSlicer → Claude 審查（假的 Claude）→ 重做／接手 的流程測試。"""
import json
import os
import threading

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from test_modelflow import client, cube_stl, pytestmark  # noqa: F401  (fixture 與跳過條件)


@pytest.fixture()
def ollama():
    app = Flask("fake-ollama")
    calls = []

    @app.post("/api/show")
    def show():
        return jsonify(capabilities=["completion", "vision"])

    @app.post("/api/chat")
    def chat():
        body = request.get_json()
        calls.append(body)
        if "agree_with_claude" in body["format"]["properties"]:
            return jsonify(message={"content": json.dumps({
                "agree_with_claude": True, "diagnosis": ["第一層附著不足"],
                "changes": [{"item": "Brim", "to": "8 mm", "reason": "PLA 小底面"}], "comments": "同意，Brim 可以再大一點"},
                ensure_ascii=False)})
        user = body["messages"][1]["content"]
        retry = "之前的嘗試" in user
        params = {"name": "detail-cube", "title": "細節方塊", "category": "測試與校正", "orientation": "原始方向（-Z 朝下）",
                  "layer_height": 0.16 if retry else 0.2, "infill_percent": 15, "perimeters": 2, "supports": "none",
                  "brim_mm": 0, "material": "PLA", "nozzle_temp": 250, "reasons": ["底面平"], "warnings": []}
        return jsonify(message={"role": "assistant", "content": json.dumps(params, ensure_ascii=False)})

    @app.get("/api/tags")
    def tags():
        return jsonify(models=[{"name": "qwen4-35b-a3b-64k:latest"}])

    srv = make_server("127.0.0.1", 0, app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", calls
    srv.shutdown()


def upload(c, tmp):
    cube_stl(tmp / "cube.stl")
    with open(tmp / "cube.stl", "rb") as fh:
        return c.post("/api/models", data={"files": (fh, "cube.stl")}).get_json()["id"]


def get(c, mid):
    return next(x for x in c.get("/api/models").get_json()["models"] if x["id"] == mid)


def test_qwen_fail_then_pass_and_lessons(client, ollama, monkeypatch):
    app, c, tmp = client
    url, calls = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    assert c.get("/api/modelflow/ollama-check").get_json()["ok"]
    mid = upload(c, tmp)
    app.flow.process(mid)
    m = get(c, mid)
    assert m["status"] == "review", m["error"]
    assert [r["review"]["pass"] for r in m["rounds"]] == [False, True]
    assert not m["takeover"]
    assert m["result"]["settings"]["layer_height"] == 0.16
    # 審查意見有交回給 Qwen
    assert "層高 0.2 對這個模型太粗" in calls[1]["messages"][1]["content"]
    # 切片模型每次都送上下文長度（預設 65536，跟 3090 上實測的一樣）
    assert calls[0]["options"] == {"temperature": 0.2, "num_ctx": 65536}
    # 通用規則寫進 lessons.md（重複的只寫一次），第二次呼叫時已經在 system prompt 裡
    lessons = c.get("/api/modelflow/settings").get_json()["lessons"]
    assert lessons.count("有細節的小模型層高用 0.16 以下") == 1
    assert "有細節的小模型層高用 0.16 以下" in calls[1]["messages"][0]["content"]
    assert (tmp / "lib" / "測試與校正" / "detail-cube" / "gcode" / "detail-cube.gcode").exists()


HYPER_PLA = {"material": "Hyper PLA", "color": "白", "brand": "Creality", "total_g": 1000, "diameter_mm": 1.75,
             "nozzle_min": 190, "nozzle_max": 230, "nozzle_temp": 210, "bed_min": 25, "bed_max": 60, "bed_temp": 60,
             "fan": 1}


def test_spool_spec_validation(client):
    _, c, _ = client
    assert c.post("/api/spools", json={**HYPER_PLA, "nozzle_temp": 240}).status_code == 400   # 建議值超出範圍
    assert c.post("/api/spools", json={**HYPER_PLA, "bed_min": 70}).status_code == 400        # 最低 > 最高
    assert c.post("/api/spools", json={**HYPER_PLA, "diameter_mm": "abc"}).status_code == 400
    sid = c.post("/api/spools", json=HYPER_PLA).get_json()["id"]
    assert c.patch(f"/api/spools/{sid}", json={"nozzle_max": 200}).status_code == 400       # 建議 210 會超出
    assert c.patch(f"/api/spools/{sid}", json={"bed_temp": 55, "fan": 0}).status_code == 200
    s = next(x for x in c.get("/api/state").get_json()["spools"] if x["id"] == sid)
    assert (s["bed_temp"], s["fan"], s["diameter_mm"], s["nozzle_min"]) == (55, 0, 1.75, 190)
    # 舊的耗材（沒有規格）也能新增
    old = c.post("/api/spools", json={"material": "PETG"}).get_json()["id"]
    s = next(x for x in c.get("/api/state").get_json()["spools"] if x["id"] == old)
    assert s["diameter_mm"] == 1.75 and s["nozzle_temp"] is None and s["fan"] == 1


def test_slicing_uses_selected_spool(client, ollama):
    app, c, tmp = client
    url, calls = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    c.post("/api/spools", json={"material": "PETG"})
    sid = c.post("/api/spools", json=HYPER_PLA).get_json()["id"]
    cube_stl(tmp / "cube.stl")
    with open(tmp / "cube.stl", "rb") as fh:
        mid = c.post("/api/models", data={"files": (fh, "cube.stl"), "spool_id": str(sid)}).get_json()["id"]
    app.flow.process(mid)
    m = get(c, mid)
    assert m["status"] == "review", m["error"]
    assert m["spool_id"] == sid
    # Qwen 看得到線材規格
    user = calls[0]["messages"][1]["content"]
    assert "190–230 °C，建議 210 °C" in user and "25–60 °C，建議 60 °C" in user and "1.75 mm" in user
    # Qwen 給 250 °C 超出線材範圍 → 限制在 230；熱床用建議值 60
    st = m["result"]["settings"]
    assert (st["nozzle_temp"], st["bed_temp"], st["filament_diameter"], st["fan"]) == (230, 60, 1.75, "開")
    gcode = (tmp / "lib" / "測試與校正" / "detail-cube" / "gcode" / "detail-cube.gcode").read_text()
    assert "M109 S230" in gcode and "M190 S60" in gcode
    assert "; filament_diameter = 1.75" in gcode
    # 確認後排隊的工作帶著這卷耗材
    c.post("/api/models/%d/confirm" % mid, json={})
    job = next(j for j in c.get("/api/state").get_json()["jobs"] if j["model_id"] == mid)
    assert job["spool_id"] == sid


def test_spool_fan_off_and_default_spool(client, ollama):
    app, c, tmp = client
    url, _ = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    sid = c.post("/api/spools", json={**HYPER_PLA, "fan": 0}).get_json()["id"]
    mid = upload(c, tmp)                      # 沒選耗材 → 用第一卷
    app.flow.process(mid)
    m = get(c, mid)
    assert m["spool_id"] == sid and m["result"]["settings"]["fan"] == "關"
    gcode = (tmp / "lib" / "測試與校正" / "detail-cube" / "gcode" / "detail-cube.gcode").read_text()
    assert "; cooling = 0" in gcode and "; max_fan_speed = 0" in gcode


def test_claude_agent_request_has_filament(client):
    app, c, tmp = client
    c.post("/api/modelflow/settings", json={"flow_pipeline": "claude"})
    sid = c.post("/api/spools", json=HYPER_PLA).get_json()["id"]
    mid = upload(c, tmp)
    app.flow.process(mid)
    req = json.load(open(tmp / "data" / "models" / str(mid) / "request.json"))
    assert req["filament"]["噴頭溫度"] == "190–230 °C，建議 210 °C"
    assert "--temperature 210" in req["filament_args"] and "--bed-temperature 60" in req["filament_args"]
    assert req["filament_limits"] == {"nozzle_min": 190, "nozzle_max": 230, "bed_min": 25, "bed_max": 60}
    assert get(c, mid)["spool_id"] == sid


def test_claude_takes_over_after_max_rounds(client, ollama, monkeypatch):
    app, c, tmp = client
    url, calls = ollama
    monkeypatch.setenv("FAKE_REVIEW", "fail")
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url, "flow_max_rounds": 2})
    mid = upload(c, tmp)
    app.flow.process(mid)
    m = get(c, mid)
    assert len(calls) == 2
    assert m["takeover"] == 1 and m["status"] == "review"
    assert m["rounds"][-1]["by"] == "claude" and "2 輪都沒有通過" in m["rounds"][-1]["note"]
    req = json.load(open(tmp / "data" / "models" / str(mid) / "request.json"))
    assert "由 Claude 接手修正" in req["feedback"] and "層高 0.2 對這個模型太粗" in req["feedback"]


def test_ollama_down_falls_back_to_claude(client):
    app, c, tmp = client
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": "http://127.0.0.1:9"})
    mid = upload(c, tmp)
    app.flow.process(mid)
    m = get(c, mid)
    assert m["takeover"] == 1 and m["status"] == "review"
    assert "本地切片模型無法使用" in m["rounds"][-1]["note"] and "連不上" in m["rounds"][-1]["note"]
    # 錯誤紀錄裡看得到切片模型連不上
    errs = c.get("/api/errors").get_json()["errors"]
    assert any(e["source"] == "切片模型" and "連不上" in e["message"] for e in errs)


def test_rounds_setting_limits(client):
    _, c, _ = client
    assert c.post("/api/modelflow/settings", json={"flow_max_rounds": 9}).status_code == 400
    assert c.post("/api/modelflow/settings", json={"flow_pipeline": "x"}).status_code == 400


def test_curate_when_over_limit_with_backup_and_history(client):
    app, c, tmp = client
    rules = "".join(f"- 規則 {i}\n" for i in range(12))
    c.post("/api/modelflow/settings", json={"lessons": "# x\n\n" + rules, "lessons_max_items": 10})
    assert app.flow.maybe_curate(over_only=True)["after"] == 6
    lessons = c.get("/api/modelflow/settings").get_json()["lessons"]
    assert lessons.count("\n- ") == 6
    h = c.get("/api/modelflow/lessons-history").get_json()["history"][0]
    assert h["trigger"] == "超過上限" and len(h["before_rules"]) == 12 and len(h["after_rules"]) == 6
    assert os.path.exists(h["backup"]) and "規則 11" in open(h["backup"]).read()
    # 整理後會一起更新使用建議
    assert c.get("/api/tips").get_json()["tips"]["sections"][0]["title"] == "材質"


def test_periodic_curate(client):
    app, c, _ = client
    c.post("/api/modelflow/settings", json={"lessons": "- a\n- b\n", "lessons_curate_days": 7})
    assert app.flow.maybe_curate() is None            # 第一次只記下開始時間
    app.flow._set("lessons_last_curated", "2020-01-01T00:00:00")
    assert app.flow.maybe_curate()["after"] == 1      # 超過 7 天 → 定期整理
    assert c.get("/api/modelflow/lessons-history").get_json()["history"][0]["trigger"] == "定期整理"


def test_project_feedback_analyse_and_next_version(client, ollama):
    app, c, tmp = client
    url, calls = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    mid = upload(c, tmp)
    app.flow.process(mid)
    pid = get(c, mid)["project_id"]
    assert pid and get(c, mid)["version"] == 1
    # 確認 → 排隊 → 記錄結果，自動寫進專案
    c.post(f"/api/models/{mid}/confirm", json={})
    job = c.get("/api/state").get_json()["jobs"][0]
    assert job["model_id"] == mid
    c.post(f"/api/jobs/{job['id']}/log", json={"result": "failed", "notes": "左前角翹邊", "grams": 3})
    p = c.get(f"/api/projects/{pid}").get_json()["project"]
    assert p["versions"][0]["feedback_entries"][0]["notes"] == "左前角翹邊"
    fid = p["versions"][0]["feedback_entries"][0]["id"]
    # 補照片
    (tmp / "a.jpg").write_bytes(b"\xff\xd8\xff fake jpeg")
    with open(tmp / "a.jpg", "rb") as fh:
        r = c.post(f"/api/projects/{pid}/feedback", data={"fid": fid, "photos": (fh, "a.jpg")}).get_json()
    assert r["ok"] and len(r["photos"]) == 1
    assert c.get(f"/projects/{pid}/photos/{r['photos'][0]}").status_code == 200
    # 分析：Claude 看照片提出修正，Qwen（支援圖片）也給判斷
    n_before = len(calls)
    app.projects.analyse(pid)
    p = c.get(f"/api/projects/{pid}").get_json()["project"]
    assert p["proposal_status"] == "ready"
    assert p["proposal"]["changes"][0]["item"] == "Brim"
    assert p["proposal"]["qwen"]["agree_with_claude"] and p["proposal"]["qwen"]["saw_photos"]
    assert calls[n_before]["messages"][1].get("images")          # 有把照片傳給 Qwen
    assert "底面小於 400 mm² 的模型要加 Brim" in c.get("/api/modelflow/settings").get_json()["lessons"]
    # 討論後切下一版
    c.post(f"/api/projects/{pid}/analyse", json={"message": "平台有清過"})  # 背景分析
    for _ in range(50):
        if c.get(f"/api/projects/{pid}").get_json()["project"]["proposal_status"] != "analysing":
            break
        import time; time.sleep(0.1)
    r = c.post(f"/api/projects/{pid}/reslice", json={"extra": "外觀要好看"}).get_json()
    mid2 = r["model_id"]
    app.flow.process(mid2)
    m2 = get(c, mid2)
    assert m2["status"] == "review" and m2["version"] == 2 and m2["project_id"] == pid
    assert m2["folder"].endswith("/v2")
    assert "Brim" in m2["feedback"] and "Qwen 的看法" in m2["feedback"] and "平台有清過" in m2["feedback"]
    assert "Brim" in calls[-1]["messages"][1]["content"] or "Brim" in calls[-2]["messages"][1]["content"]
    p = c.get(f"/api/projects/{pid}").get_json()["project"]
    assert [v["version"] for v in p["versions"]] == [1, 2]
    lst = c.get("/api/projects").get_json()["projects"]
    assert lst[0]["versions"] == 2 and lst[0]["last_result"] == "failed"


def test_project_analysis_text_only_qwen(client, ollama):
    """Qwen 不支援圖片時，只拿到 Claude 對照片的文字描述。"""
    app, c, tmp = client
    url, calls = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    mid = upload(c, tmp)
    app.flow.process(mid)
    pid = get(c, mid)["project_id"]
    c.post(f"/api/projects/{pid}/feedback", data={"model_id": mid, "notes": "拉絲", "result": "partial"})
    app.flow.llm.supports_images = lambda *a: False
    app.projects.analyse(pid)
    p = c.get(f"/api/projects/{pid}").get_json()["project"]
    assert p["proposal"]["qwen"]["saw_photos"] is False
    assert "左前角第一層翹起約 2 mm" in calls[-1]["messages"][1]["content"]
    assert "images" not in calls[-1]["messages"][1]


def test_primary_down_uses_fallback_and_metrics(client, ollama):
    """主要端點（例如 NUC 3090）連不上 → 改用備援（例如筆電 5060），網站和 /metrics 都看得到。"""
    app, c, tmp = client
    url, calls = ollama
    r = c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": "http://127.0.0.1:9",
                                                "slice_fallback_url": url, "slice_fallback_model": "qwen3:8b"})
    assert r.get_json()["ok"]
    chk = c.get("/api/modelflow/ollama-check?group=slice").get_json()
    assert [e["role"] for e in chk["endpoints"]] == ["primary", "fallback"] and not chk["primary_ok"]
    mid = upload(c, tmp)
    app.flow.process(mid)
    m = get(c, mid)
    assert m["status"] == "review" and not m["takeover"]
    assert m["rounds"][0]["llm"]["role"] == "fallback" and calls[0]["model"] == "qwen3:8b"
    act = c.get("/api/modelflow/settings").get_json()["llm_active"]["slice"]
    assert act["role"] == "fallback" and "連不上" in act["error"]
    text = c.get("/metrics").get_data(as_text=True)
    assert 'pw_llm_fallback_total{group="slice"' in text
    assert 'pw_llm_requests_total{endpoint="http://127.0.0.1:9",group="slice",model="qwen4-35b-a3b-64k:latest",outcome="error"' in text
    assert "pw_review_pass_ratio" in text and 'pw_claude_calls_total{outcome="ok",purpose="review"}' in text
    assert 'pw_models{status="review"} 1' in text


def test_settings_reject_bad_url(client):
    app, c, tmp = client
    r = c.post("/api/modelflow/settings", json={"vision_url": "100.64.0.10:11435"})
    assert r.status_code == 400
    r = c.post("/api/modelflow/settings", json={"vision_url": "http://100.64.0.10:11435/", "vision_fallback_url": ""})
    assert c.get("/api/modelflow/settings").get_json()["settings"]["vision_url"] == "http://100.64.0.10:11435"
    assert c.post("/api/modelflow/settings", json={"slice_num_ctx": 999999}).status_code == 400
    assert c.post("/api/modelflow/settings", json={"slice_num_ctx": 16384}).status_code == 200
    assert c.get("/api/modelflow/settings").get_json()["settings"]["slice_num_ctx"] == "16384"


def test_metrics_token(client, monkeypatch):
    app, c, tmp = client
    monkeypatch.setattr(app, "METRICS_TOKEN", "s3cret")
    assert c.get("/metrics").status_code == 401
    assert c.get("/metrics", headers={"Authorization": "Bearer s3cret"}).status_code == 200
