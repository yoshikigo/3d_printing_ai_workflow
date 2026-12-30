"""切片考題：題目、評分、考試（假的 Ollama）、依錯題改規則、採用。"""
import json
import threading

import pytest
from flask import Flask, jsonify, request
from werkzeug.serving import make_server

from test_modelflow import client, cube_stl, pytestmark  # noqa: F401  (fixture 與跳過條件)

SMART_RULE = "貼床面積最大而且懸空是 0 的方向優先"


@pytest.fixture()
def ollama():
    """會看幾何資料選方向，但只有規則裡有 SMART_RULE 時才會；否則一律原始方向。"""
    app = Flask("fake-ollama")
    calls = []

    @app.post("/api/chat")
    def chat():
        body = request.get_json()
        calls.append(body)
        if app.config.get("BROKEN"):
            return jsonify(message={"content": "我覺得要平放"})
        info = json.loads(body["messages"][1]["content"])
        geo = next(iter(info["模型幾何"].values()))["orientations"]
        best = geo[0]
        if SMART_RULE in body["messages"][0]["content"]:
            best = max(geo, key=lambda o: (o["overhang_mm2"] == 0, o["bed_contact_mm2"]))
        return jsonify(message={"content": json.dumps({
            "name": "x", "title": "x", "category": "其他", "orientation": best["orientation"], "layer_height": 0.2,
            "infill_percent": 15, "perimeters": 2, "supports": "none", "brim_mm": 0, "material": "PLA",
            "reasons": ["測試理由"], "warnings": []}, ensure_ascii=False)})

    srv = make_server("127.0.0.1", 0, app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", calls, app
    srv.shutdown()


def setup(c, url, keep=("coaster", "open-box")):
    """只留兩題，測試才跑得快。"""
    c.post("/api/modelflow/settings", json={"flow_pipeline": "qwen", "ollama_url": url})
    assert c.post("/api/exam/items", json={"builtin": True}).status_code == 200
    d = c.get("/api/exam").get_json()
    for i in d["items"]:
        if i["builtin"] not in keep:
            c.patch(f"/api/exam/items/{i['id']}", json={"enabled": False})
    return {i["builtin"]: i for i in d["items"]}


def run(app, c, kind="current"):
    rid = c.post("/api/exam/runs", json={"kind": kind}).get_json()["id"]
    app.exam.process(rid)
    return get_run(c, rid)


def get_run(c, rid):
    return next(r for r in c.get("/api/exam").get_json()["runs"] if r["id"] == rid)


def test_builtin_answers_are_consistent(client):
    """每一題的標準答案：網站收得下，而且對稱的方向沒有漏掉。"""
    app, c, _ = client
    c.post("/api/exam/items", json={"builtin": True})
    items = app.exam.items()
    assert len(items) == 8
    assert c.post("/api/exam/items", json={"builtin": True}).get_json()["ids"] == []       # 不會重複加入
    for i in items:
        assert app.exam_mod.clean_ref(i["ref"]) == i["ref"], i["title"]
        got = set(app.exam_mod.same_orientations(i["geometry"], i["ref"]["orientation"][0]))
        assert got == set(i["ref"]["orientation"]), i["title"]


def test_score_tolerance_and_skipped_fields(client):
    app, _, _ = client
    ref = {"orientation": ["-Y 朝下"], "supports": ["none"], "brim": True, "layer_height": 0.16, "infill_percent": None,
           "perimeters": 3, "material": "PLA", "nozzle_temp": None, "bed_temp": None}
    p = {"orientation": "-Y 朝下", "supports": "none", "brim_mm": 5, "layer_height": 0.2, "infill_percent": 90,
         "perimeters": 4, "material": "PLA", "nozzle_temp": None, "bed_temp": None}
    s = app.exam_mod.score
    assert all(x["ok"] for x in s(ref, p, {"ok": True}))
    bad = {x["key"] for x in s(ref, {**p, "brim_mm": 0, "layer_height": 0.24, "perimeters": 5}, {"ok": False, "error": "e"})
           if not x["ok"]}
    assert bad == {"brim", "layer_height", "perimeters", "slice"}
    assert "infill_percent" not in {x["key"] for x in s(ref, p, {"ok": True})}


def test_exam_propose_compare_adopt(client, ollama, monkeypatch):
    app, c, tmp = client
    url, calls, _ = ollama
    monkeypatch.setenv("FAKE_PROPOSE_LOG", str(tmp / "propose.txt"))
    items = setup(c, url)
    c.post("/api/modelflow/settings", json={"lessons": "- 舊規則\n"})
    r = run(app, c)
    assert (r["status"], r["ok"], r["done"], r["total"]) == ("done", 0, 6, 6), r["error"]
    assert r["fields"]["orientation"] == {"label": "擺放方向", "ok": 0, "total": 6}
    # 考的提示跟正式切片第一輪一樣：帶規則、溫度、上下文長度
    assert len(calls) == 6 and "舊規則" in calls[0]["messages"][0]["content"]
    assert calls[0]["options"] == {"temperature": 0.2, "num_ctx": 65536}
    # 沒考完、沒通過採用條件的不能採用
    assert c.post(f"/api/exam/runs/{r['id']}/adopt").status_code == 409

    new = c.post(f"/api/exam/runs/{r['id']}/propose").get_json()["id"]
    sent = (tmp / "propose.txt").read_text()
    assert "測試理由" in sent and "舊規則" in sent
    assert items["coaster"]["title"] not in sent.split("資料：")[1]      # 不給題目名稱，免得背答案
    # 改完規則還沒採用，正式的 lessons.md 不變
    assert "舊規則" in (tmp / "data" / "lessons.md").read_text()
    app.exam.process(new)
    n = get_run(c, new)
    assert (n["kind"], n["ok"], n["total"], n["base_run"]) == ("candidate", 6, 6, r["id"])
    detail = c.get(f"/api/exam/runs/{new}").get_json()
    assert detail["added"] == [SMART_RULE] and detail["dropped"] == ["舊規則"]

    # 考試期間正式切片又學到一條，採用時要留著
    with open(tmp / "data" / "lessons.md", "a") as fh:
        fh.write("- 考試期間學到的\n")
    assert c.post(f"/api/exam/runs/{new}/adopt").get_json() == {"ok": True, "rules": 2, "kept_newer": 1}
    text = (tmp / "data" / "lessons.md").read_text()
    assert SMART_RULE in text and "考試期間學到的" in text and "- 舊規則" not in text
    h = c.get("/api/modelflow/lessons-history").get_json()["history"][0]
    assert h["trigger"] == "切片考題" and "舊規則" in open(h["backup"]).read()
    assert c.post(f"/api/exam/runs/{new}/adopt").status_code == 409     # 不能採用兩次


def test_without_rules_and_bad_json(client, ollama):
    app, c, _ = client
    url, calls, fake = ollama
    setup(c, url, keep=("coaster",))
    c.post("/api/modelflow/settings", json={"lessons": f"- {SMART_RULE}\n"})
    assert run(app, c)["ok"] == 3
    assert run(app, c, "none")["ok"] == 0
    assert SMART_RULE not in calls[-1]["messages"][0]["content"]
    fake.config["BROKEN"] = True                 # 沒回 JSON 算答錯，不會整場中斷
    r = run(app, c)
    assert (r["status"], r["ok"], r["done"]) == ("done", 0, 3)


def test_model_offline_or_fallback_stops_run(client, ollama):
    app, c, _ = client
    url, _, _ = ollama
    setup(c, "http://127.0.0.1:9", keep=("coaster",))
    r = run(app, c)
    assert r["status"] == "failed" and "連不上" in r["error"] and r["done"] == 0
    c.post("/api/modelflow/settings", json={"slice_fallback_url": url, "slice_fallback_model": "small"})
    r = run(app, c)
    assert r["status"] == "failed" and "備援" in r["error"] and r["done"] == 0


def test_resume_after_restart_and_stop(client, ollama):
    app, c, _ = client
    url, calls, _ = ollama
    setup(c, url, keep=("coaster",))
    r = run(app, c)
    con = app.connect()
    con.execute("DELETE FROM exam_trials WHERE n=3")
    con.execute("UPDATE exam_runs SET status='running'")
    con.commit()
    app.exam_mod.Exam(Flask("restarted"), app.connect, app.now, app.DATA, app.flow)      # 網站重啟
    assert get_run(c, r["id"])["status"] == "pending"
    assert c.post("/api/exam/runs", json={}).status_code == 409           # 同時只能一場
    before = len(calls)
    app.exam.process(r["id"])
    assert len(calls) == before + 1 and get_run(c, r["id"])["done"] == 3  # 只補沒考的
    rid = c.post("/api/exam/runs", json={}).get_json()["id"]
    c.post(f"/api/exam/runs/{rid}/stop")
    app.exam.process(rid)
    assert (get_run(c, rid)["status"], get_run(c, rid)["done"]) == ("stopped", 0)


def test_add_reviewed_model_and_edit_answer(client, ollama):
    app, c, tmp = client
    url, _, _ = ollama
    c.post("/api/modelflow/settings", json={"flow_pipeline": "claude", "ollama_url": url})
    cube_stl(tmp / "cube.stl")
    with open(tmp / "cube.stl", "rb") as fh:
        mid = c.post("/api/models", data={"files": (fh, "cube.stl"), "notes": "測試"}).get_json()["id"]
    assert c.post("/api/exam/items", json={"model_id": mid}).status_code == 400      # 還沒切好
    app.flow.process(mid)
    assert [m["id"] for m in c.get("/api/exam").get_json()["models"]] == [mid]
    iid = c.post("/api/exam/items", json={"model_id": mid}).get_json()["ids"][0]
    d = c.get("/api/exam").get_json()
    it = d["items"][0]
    assert d["models"] == [] and it["notes"] == "測試" and c.get(f"/exam/{iid}/preview.svg").status_code == 200
    assert len(it["ref"]["orientation"]) == 6            # 方塊六個方向都一樣
    assert (it["ref"]["layer_height"], it["ref"]["infill_percent"], it["ref"]["brim"]) == (0.2, 15, True)
    r = run(app, c)
    assert r["ok"] == 0 and r["fields"]["brim"]["ok"] == 0
    # 改標準答案後，舊成績用新答案重算
    assert c.patch(f"/api/exam/items/{iid}", json={"ref": {**it["ref"], "layer_height": 9}}).status_code == 400
    assert c.patch(f"/api/exam/items/{iid}", json={"ref": {**it["ref"], "brim": None}}).status_code == 200
    assert get_run(c, r["id"])["ok"] == 3
    # 全對就不用改規則；刪掉題目後舊成績不會壞
    assert c.post(f"/api/exam/runs/{r['id']}/propose").status_code == 409
    assert c.delete(f"/api/exam/items/{iid}").status_code == 200
    assert get_run(c, r["id"])["total"] == 0


@pytest.mark.parametrize("args,want", [
    ("--rotate-x 90 --support-material --support-material-auto --support-material-buildplate-only", ("-Y 朝下", "buildplate")),
    ("--rotate-y=-90 --support-material", ("-X 朝下", "everywhere")),
    ("--layer-height 0.2", ("原始方向（-Z 朝下）", "none")),
    ("--rotate-x 37", None)])
def test_reference_from_claude_takeover(client, args, want):
    app, _, _ = client
    m = {"rounds": "[]", "takeover": 1, "result": json.dumps({"settings": {"extra_args": args, "infill": "20%", "brim_mm": 0}})}
    if want is None:
        with pytest.raises(ValueError):
            app.exam_mod.ref_from_model(m, {})
        return
    ref = app.exam_mod.ref_from_model(m, {})
    assert (ref["orientation"], ref["supports"]) == ([want[0]], [want[1]])
    assert ref["infill_percent"] == 20 and ref["brim"] is False and ref["nozzle_temp"] is None
