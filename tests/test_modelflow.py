"""新模型流程的端對端測試：假的 Claude Code + 真的 PrusaSlicer（沒裝 PrusaSlicer 就跳過）。"""
import importlib
import os
import shutil
import struct
import sys
import time

import pytest

HERE = os.path.dirname(__file__)
ROOT = os.path.join(HERE, "..")
pytestmark = pytest.mark.skipif(not shutil.which("prusa-slicer"), reason="需要 prusa-slicer")


def cube_stl(path, s=20):
    v = [(x, y, z) for x in (0, s) for y in (0, s) for z in (0, s)]
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(faces)))
        for a, b, c in faces:
            fh.write(struct.pack("<12fH", 0, 0, 0, *v[a], *v[b], *v[c], 0))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PW_LIBRARY_DIR", str(tmp_path / "lib"))
    monkeypatch.setenv("PW_CLAUDE_BIN", os.path.join(HERE, "fake_claude.py"))
    monkeypatch.setenv("OCTOPRINT_URL", "http://127.0.0.1:9")   # 沒有 OctoPrint
    monkeypatch.setenv("OCTOPRINT_API_KEY", "")
    monkeypatch.setenv("PW_WATCHER", "0")
    monkeypatch.setenv("PW_MODELFLOW", "0")
    monkeypatch.setenv("PW_PIPELINE", "claude")
    sys.path.insert(0, ROOT)
    for m in ("app", "modelflow"):
        sys.modules.pop(m, None)
    app = importlib.import_module("app")
    return app, app.app.test_client(), tmp_path


def wait_status(c, mid, want, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        m = next(x for x in c.get("/api/models").get_json()["models"] if x["id"] == mid)
        if m["status"] in want:
            return m
        time.sleep(0.2)
    raise AssertionError(f"timeout, last status {m['status']}")


def test_upload_slice_review_confirm(client):
    app, c, tmp = client
    cube_stl(tmp / "cube.stl")
    with open(tmp / "cube.stl", "rb") as fh:
        mid = c.post("/api/models", data={"files": (fh, "cube.stl"), "notes": "測試"}).get_json()["id"]
    app.flow.process(mid)
    m = wait_status(c, mid, {"review", "failed"})
    assert m["status"] == "review", m["error"]
    assert m["category"] == "測試與校正" and m["est_grams"] > 0 and m["has_preview"]
    assert (tmp / "lib" / "測試與校正" / "test-cube" / "gcode" / "test-cube.gcode").exists()
    assert (tmp / "lib" / "測試與校正" / "test-cube" / "README.md").exists()
    # 確認前排隊清單是空的
    assert c.get("/api/state").get_json()["jobs"] == []
    # 確認（OctoPrint 不在，所以只會排隊不會開印）
    r = c.post("/api/models/%d/confirm" % mid, json={"start": True}).get_json()
    assert r["queued"] and "沒有開印" in r["error"]
    jobs = c.get("/api/state").get_json()["jobs"]
    assert [j["status"] for j in jobs] == ["queued"]
    # 已確認的不能再確認一次
    assert c.post("/api/models/%d/confirm" % mid, json={}).status_code == 409


def test_reslice_with_feedback(client):
    app, c, tmp = client
    cube_stl(tmp / "cube.stl")
    with open(tmp / "cube.stl", "rb") as fh:
        mid = c.post("/api/models", data={"files": (fh, "cube.stl")}).get_json()["id"]
    app.flow.process(mid)
    assert c.post(f"/api/models/{mid}/reslice", json={"feedback": "層高改 0.12"}).get_json()["ok"]
    app.flow.process(mid)
    m = wait_status(c, mid, {"review"})
    assert m["result"]["settings"]["layer_height"] == 0.12


def test_download_failed_message(client):
    app, c, _ = client
    mid = c.post("/api/models", data={"url": "https://www.printables.com/model/1-x"}).get_json()["id"]
    app.flow.process(mid)
    m = wait_status(c, mid, {"failed"})
    assert "手動下載" in m["error"]


def test_rejects_bad_input(client):
    _, c, _ = client
    assert c.post("/api/models", data={}).status_code == 400
    assert c.post("/api/models", data={"url": "ftp://x"}).status_code == 400
