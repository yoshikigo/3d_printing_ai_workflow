import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from leveling import MeshParser, analyse, knob_plan  # noqa: E402


def run(lines):
    p, out = MeshParser(), []
    for line in lines:
        m = p.feed(line)
        if m:
            out.append(m)
    return out


BILINEAR = """Send: M420 V
Recv: Bilinear Leveling Grid:
Recv:       0      1      2      3
Recv:  0 +0.100 +0.050 +0.020 -0.030
Recv:  1 +0.080 +0.040 +0.010 -0.050
Recv:  2 +0.060 +0.020 -0.020 -0.090
Recv:  3 +0.040 +0.000 -0.060 -0.150
Recv: 
Recv: echo:Bed Leveling ON
Recv: ok""".splitlines()


def test_bilinear_front_first():
    (m,) = run(BILINEAR)
    assert len(m["grid"]) == 4 and len(m["grid"][0]) == 4
    assert m["grid"][0][0] == 0.1          # 左前
    assert m["grid"][-1][-1] == -0.15      # 右後
    assert m["range"] == 0.25
    assert m["max"] == 0.1 and m["min"] == -0.15


def test_bilinear_ended_by_ok_without_blank():
    lines = [l for l in BILINEAR if l.strip() != "Recv:"]
    (m,) = run(lines)
    assert m["range"] == 0.25


UBL = """Recv: Bed Topography Report:
Recv: 
Recv: (  0,219)                        (219,219)
Recv:     0.300  0.200  0.100
Recv:     0.050 [0.020] 0.010
Recv:    -0.100 -0.050  0.000
Recv: (  0,  0)                        (219,  0)
Recv: ok""".splitlines()


def test_ubl_back_first_is_flipped():
    (m,) = run(UBL)
    assert m["grid"][0] == [-0.1, -0.05, 0.0]   # 前方
    assert m["grid"][-1] == [0.3, 0.2, 0.1]     # 後方
    assert m["range"] == 0.4


def test_mesh_bed_leveling():
    lines = """Recv: Num X,Y: 3,3
Recv: Z offset: 0.00000
Recv: Measured points:
Recv:         0        1        2
Recv:  0 +0.01000 +0.02000 +0.03000
Recv:  1 +0.01000 +0.02000 +0.03000
Recv:  2 +0.01000 +0.02000 +0.03000
Recv: ok""".splitlines()
    (m,) = run(lines)
    assert m["range"] == 0.02


def test_ignores_unrelated_output():
    assert run(["Recv: ok", "Recv: T:200.0 /200.0 B:60.0 /60.0", "Send: G28", "Recv:  0 1.0 2.0"]) == []


def test_two_meshes_in_a_row():
    assert len(run(BILINEAR + BILINEAR)) == 2


def test_knob_plan_bilinear():
    (m,) = run(BILINEAR)
    steps, warp = knob_plan(m, 0.2)
    assert not warp
    assert steps[0]["corner"] == "back_right" and steps[0]["action"] == "loosen"   # 偏低 → 放鬆讓它升高
    fl = next(s for s in steps if s["corner"] == "front_left")
    assert fl["action"] == "tighten"                                              # 偏高 → 旋緊讓它降低
    assert "左前旋鈕旋緊" in fl["text"]


def test_knob_plan_turns():
    # 右前偏高 0.35 mm（相對四角平均）→ 0.35 / 0.7 = 半圈
    m = analyse([[0.0, 0.0, 0.0, 0.0 + 0.35 * 4 / 3]] + [[0.0] * 4] * 2 + [[0.0] * 4])
    steps, _ = knob_plan(m, 0.3)
    assert steps[0]["corner"] == "front_right"
    assert "1/2 圈" in steps[0]["text"]


def test_level_bed_needs_nothing():
    m = analyse([[0.01, 0.0], [0.0, -0.01]])
    assert knob_plan(m, 0.3) == ([], False)


def test_warp_only():
    # 四角都一樣，只有中間凸起 → 旋鈕調不掉
    m = analyse([[0, 0, 0], [0, 0.5, 0], [0, 0, 0]])
    steps, warp = knob_plan(m, 0.3)
    assert steps == [] and warp
