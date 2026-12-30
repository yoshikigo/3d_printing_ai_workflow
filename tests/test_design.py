"""用文字描述產生零件：假的 Claude Code + 真的 Sculta 和 PrusaSlicer（沒裝就跳過）。"""
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
from test_modelflow import client  # noqa: E402,F401

pytestmark = pytest.mark.skipif(not (shutil.which("prusa-slicer") and shutil.which(os.environ.get("PW_SCULTA_BIN", "sculta"))),
                                reason="需要 prusa-slicer 和 sculta")


@pytest.fixture()
def flow(client, monkeypatch, tmp_path):  # noqa: F811
    app, c, _ = client
    monkeypatch.setenv("FAKE_DESIGN_LOG", str(tmp_path / "prompts.log"))
    monkeypatch.setenv("FAKE_MODEL_LOG", str(tmp_path / "models.log"))

    class F:
        work = app.flow.work_root
        prompts = staticmethod(lambda: (tmp_path / "prompts.log").read_text().split("\n=====\n")[:-1])
        models = staticmethod(lambda: [x.split()[1] for x in (tmp_path / "models.log").read_text().splitlines()])
        post = staticmethod(lambda url, **body: c.post(url, json=body))
        get = staticmethod(lambda url: c.get(url))
        flow = app.flow

        def row(self, mid):
            return next(m for m in c.get("/api/models").get_json()["models"] if m["id"] == mid)

        def run(self, mid):
            app.flow.process(mid)
            return self.row(mid)

        def new(self, steps="good", text="放桌上的盒子"):
            monkeypatch.setenv("FAKE_DESIGN", steps)
            r = self.post("/api/models/design", text=text)
            assert r.status_code == 200, r.get_json()
            return r.get_json()["id"]
    return F()


def test_describe_preview_approve_slice(flow):
    mid = flow.new()
    m = flow.run(mid)
    assert m["status"] == "design", m["error"]
    assert m["title"] == "測試盒" and m["design"]["assumptions"] == ["壁厚 2 mm"]
    assert m["design"]["parts"] == [{"name": "盒身", "file": "box", "size_mm": [40, 30, 10], "has_image": True}]
    png = flow.get(f"/models/{mid}/design/box.png")
    assert png.status_code == 200 and png.data.startswith(b"\x89PNG")
    # 還沒同意：沒有切片，也不能確認列印
    assert not (flow.work / str(mid) / "gcode").exists()
    assert flow.post(f"/api/models/{mid}/confirm").status_code == 409

    assert flow.post(f"/api/models/{mid}/design", action="approve").status_code == 200
    assert flow.post(f"/api/models/{mid}/design", action="approve").status_code == 409     # 連按兩下
    m = flow.run(mid)
    assert m["status"] == "review", m["error"]
    assert (Path(m["folder"]) / "design" / "box.sculta").exists()
    assert m["notes"] == "放桌上的盒子"          # 切片時知道用途


@pytest.mark.parametrize("bad,why", [("gap", "2 塊"), ("thin", "0.45 mm"), ("big", "放不進"), ("syntax", "建模失敗"),
                                     ("meters", "單位可能錯了"), ("nofile", "design.json")])
def test_bad_part_goes_back_to_claude(flow, bad, why):
    m = flow.run(flow.new(f"{bad},good"))
    assert m["status"] == "design", m["error"]
    first, second = flow.prompts()
    assert "發現這些問題" not in first and why in second.split("發現這些問題")[1]
    assert m["cost_usd"] == pytest.approx(0.2)


def test_gives_up_after_three_tries_then_retry(flow):
    mid = flow.new("gap")
    m = flow.run(mid)
    assert m["status"] == "failed" and "2 塊" in m["error"] and len(flow.prompts()) == 3
    assert flow.post(f"/api/models/{mid}/design", action="approve").status_code == 409
    # 失敗後「附意見重試」：意見是給建模的，不是給切片的
    assert flow.post(f"/api/models/{mid}/reslice", feedback="兩塊接起來").status_code == 200
    flow.run(mid)
    assert "1. 兩塊接起來" in flow.prompts()[-1]


def test_cannot_stops_at_once(flow):
    m = flow.run(flow.new("cannot"))
    assert m["status"] == "failed" and m["error"] == "這個工具做不出公仔" and len(flow.prompts()) == 1


def test_revise_after_slicing_replaces_the_model(flow):
    mid = flow.new("lid,wide")
    assert len(flow.run(mid)["design"]["parts"]) == 2
    flow.post(f"/api/models/{mid}/design", action="approve")
    assert flow.run(mid)["status"] == "review"
    assert {p.name for p in (flow.work / str(mid) / "input").iterdir()} == {"box.stl", "lid.stl"}

    assert flow.post(f"/api/models/{mid}/design", action="revise", feedback=" ").status_code == 400
    assert flow.post(f"/api/models/{mid}/design", action="revise", feedback="寬度改 60，不要蓋子").status_code == 200
    m = flow.run(mid)
    assert m["status"] == "design" and m["design"]["parts"][0]["size_mm"][0] == 60
    assert "寬度改 60" in flow.prompts()[-1]
    flow.post(f"/api/models/{mid}/design", action="approve")
    m = flow.run(mid)
    assert m["status"] == "review", m["error"]
    assert [p.name for p in (flow.work / str(mid) / "input").iterdir()] == ["box.stl"]      # 拿掉的蓋子不會再切進去
    assert [p.name for p in (Path(m["folder"]) / "design").iterdir()] == ["box.sculta"]


def test_fit_parts_use_the_hard_model(flow):
    flow.run(flow.new(text="一般盒子"))
    flow.run(flow.new(text="盒蓋要有卡扣"))
    assert flow.models() == ["claude-sonnet-5-6", "claude-opus-5-6"]


def test_input_and_missing_sculta(flow, monkeypatch):
    assert flow.post("/api/models/design", text="  ").status_code == 400
    assert flow.post("/api/models/design", text="長" * 4001).status_code == 400
    import modelflow
    monkeypatch.setattr(modelflow.designer, "SCULTA_BIN", "/nope/sculta")
    mid = flow.new()
    m = flow.run(mid)
    assert m["status"] == "failed" and "重建網站映像檔" in m["error"]
    assert not (flow.work.parent.parent / "prompts.log").exists()       # 沒有花 Claude 額度


def test_file_names_cannot_escape(tmp_path):
    import designer
    (tmp_path / "design.json").write_text(json.dumps({"status": "ok", "parts": [{"file": "../x.sculta"}, {"file": "--out.sculta"}]}))
    design, problems = designer.check(tmp_path)
    assert design is None and len(problems) == 2


def test_threads_are_not_thin_walls(tmp_path):
    import designer
    for body, ok in (("p = cyl(7.5, 5.5, segs=6, z0=0) | add(thread(3.2, 4, 1.25, 12), at=(0,0,5))", True),
                     ("p = box(20, 20, 2, z0=0) | add(cyl(0.2, 30, z0=0))", False)):        # 螺栓可以，0.4 mm 的細桿不行
        (tmp_path / "p.sculta").write_text(f'units("mm")\n{body}\n')
        (tmp_path / "design.json").write_text(json.dumps({"status": "ok", "title": "t", "parts": [{"file": "p.sculta"}]}))
        design, problems = designer.check(tmp_path)
        assert bool(design) is ok, problems
