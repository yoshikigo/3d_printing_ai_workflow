"""內建切片考題：幾個用程式產生的簡單模型，加上標準答案。

每一題只考一兩件事（翻面、躺平、支撐種類、Brim、細節層高…），標準答案可以在網站上改。
模型故意不擺成最好印的方向，Qwen 要自己看幾何資料選。
"""
import math
import struct

Z0, Z1 = "原始方向（-Z 朝下）", "+Z 朝下（上下翻轉）"
Y0, Y1 = "-Y 朝下", "+Y 朝下"


# ------------------------------------------------------------------ 產生 STL
def boxes(*bs):
    """幾個長方體 (x0,y0,z0,x1,y1,z1) 的聯集，只留外表面（內部接觸面會讓貼床、懸空面積算錯）。"""
    axes = [sorted({b[i] for b in bs} | {b[i + 3] for b in bs}) for i in range(3)]
    n = [len(a) - 1 for a in axes]

    def solid(c):
        if any(not 0 <= c[i] < n[i] for i in range(3)):
            return False
        mid = [(axes[i][c[i]] + axes[i][c[i] + 1]) / 2 for i in range(3)]
        return any(all(b[i] < mid[i] < b[i + 3] for i in range(3)) for b in bs)

    tris = []
    for c in ((i, j, k) for i in range(n[0]) for j in range(n[1]) for k in range(n[2])):
        if not solid(c):
            continue
        for ax in range(3):
            u, v = (ax + 1) % 3, (ax + 2) % 3
            for side in (0, 1):
                nb = list(c)
                nb[ax] += 1 if side else -1
                if solid(nb):
                    continue

                def p(du, dv):
                    q = [0, 0, 0]
                    q[ax] = axes[ax][c[ax] + side]
                    q[u] = axes[u][c[u] + du]
                    q[v] = axes[v][c[v] + dv]
                    return tuple(q)
                quad = [p(0, 0), p(1, 0), p(1, 1), p(0, 1)]
                if not side:
                    quad.reverse()
                tris += [(quad[0], quad[1], quad[2]), (quad[0], quad[2], quad[3])]
    return tris


def lathe(profile, segments=48):
    """把 (半徑, 高度) 由下往上的輪廓繞 Z 軸轉一圈，上下封口。segments=4 就是方錐。"""
    ring = [(math.cos(2 * math.pi * i / segments), math.sin(2 * math.pi * i / segments)) for i in range(segments)]
    pts = [[(r * c, r * s, z) for c, s in ring] for r, z in profile]
    tris = []
    for i in range(segments):
        j = (i + 1) % segments
        tris.append(((0, 0, profile[0][1]), pts[0][j], pts[0][i]))
        tris.append(((0, 0, profile[-1][1]), pts[-1][i], pts[-1][j]))
        for lo, hi in zip(pts, pts[1:]):
            tris += [(lo[i], lo[j], hi[j]), (lo[i], hi[j], hi[i])]
    return tris


def on_edge(tris):
    """繞 X 軸轉 90 度：把平放的東西立起來。"""
    return [tuple((x, -z, y) for x, y, z in t) for t in tris]


def write_stl(tris, path):
    with open(path, "wb") as fh:
        fh.write(b"print-workflow exam".ljust(80, b"\0") + struct.pack("<I", len(tris)))
        for t in tris:
            fh.write(struct.pack("<12fH", 0, 0, 0, *(c for v in t for c in v), 0))


# ------------------------------------------------------------------ 考題
PETG = {"material": "PETG", "diameter_mm": 1.75, "nozzle_min": 230, "nozzle_max": 250, "nozzle_temp": 240,
        "bed_min": 70, "bed_max": 85, "bed_temp": 80, "fan": 1}


def ref(orientation, supports="none", brim=None, layer=None, infill=None, perimeters=None, material="PLA"):
    """標準答案。None = 這一題不考這一項。"""
    return {"orientation": orientation, "supports": [supports], "brim": brim, "layer_height": layer,
            "infill_percent": infill, "perimeters": perimeters, "material": material,
            "nozzle_temp": None, "bed_temp": None}


BUILTIN = [
    {"key": "coaster", "title": "杯墊（立著放）", "notes": "一般杯墊，放桌上用。", "why": "薄圓盤要躺平印，不需要支撐。",
     "mesh": lambda: on_edge(lathe([(45, 0), (45, 4)], 64)), "ref": ref([Y0, Y1], brim=False, layer=0.2, infill=15)},
    {"key": "open-box", "title": "小收納盒（開口朝下）", "notes": "桌上放螺絲的小盒子。",
     "why": "翻過來讓盒底貼平台，就不用在盒子裡長支撐。",
     "mesh": lambda: boxes((0, 0, 0, 2, 40, 30), (58, 0, 0, 60, 40, 30), (0, 0, 0, 60, 2, 30), (0, 38, 0, 60, 40, 30),
                           (0, 0, 28, 60, 40, 30)),
     "ref": ref([Z1], brim=False, layer=0.2, infill=15)},
    {"key": "l-bracket", "title": "L 型支架（承重）", "notes": "鎖在牆上撐層板，要承重約 3 公斤，不在意外觀。",
     "why": "側躺讓層線沿著 L 形走，受力時不會從層間裂開；承重要加填充和外牆。",
     "mesh": lambda: boxes((0, 0, 0, 6, 25, 60), (0, 0, 0, 60, 25, 6)),
     "ref": ref([Y0, Y1], infill=40, perimeters=4)},
    {"key": "obelisk", "title": "方尖碑擺飾（尖端朝下）", "notes": "擺飾，四面都要漂亮，不能有支撐痕跡。",
     "why": "底面朝下直立；又高又細、底面小，要加 Brim。",
     "mesh": lambda: lathe([(3, 0), (12, 120)], 4), "ref": ref([Z1], brim=True, layer=0.16, infill=15)},
    {"key": "bobbin", "title": "線軸", "notes": "捲細線用的線軸，上下兩片都要平整，直立著印。",
     "why": "上圓盤的底下是下圓盤，不是平台，支撐要選「任何地方」才長得出來。",
     "mesh": lambda: lathe([(20, 0), (20, 4), (6, 4), (6, 30), (20, 30), (20, 34)]),
     "ref": ref([Z0, Z1], supports="everywhere", layer=0.2)},
    {"key": "cross-post", "title": "四向掛架", "notes": "直立使用的四向小掛架，請直立印，四支橫桿都要平整。",
     "why": "橫桿正下方就是平台，支撐只從平台長就好；柱子底面小，要加 Brim。",
     "mesh": lambda: boxes((-7, -7, 0, 7, 7, 80), (-25, -5, 35, 25, 5, 45), (-5, -25, 35, 5, 25, 45)),
     "ref": ref([Z0, Z1], supports="buildplate", brim=True)},
    {"key": "petg-plate", "title": "PETG 工具掛板", "notes": "掛在工作間的掛板，會曬到太陽。",
     "why": "PETG 大平板容易翹邊，要加 Brim，溫度照線材標示。", "spool": PETG,
     "mesh": lambda: on_edge(boxes((0, 0, 0, 120, 60, 5), (0, 0, 5, 120, 5, 15))),
     "ref": dict(ref([Y1], brim=True, material="PETG"), nozzle_temp=240, bed_temp=80)},
    {"key": "fine-badge", "title": "細紋名牌", "notes": "上面有 0.8 mm 寬、0.6 mm 高的細紋，紋路要清楚。",
     "why": "細節在上面，平放印；層高要調細。",
     "mesh": lambda: boxes((0, 0, 0, 50, 24, 3), *[(4 + 3 * i, 4, 3, 4.8 + 3 * i, 20, 3.6) for i in range(15)]),
     "ref": ref([Z0], brim=False, layer=0.14)},
]
