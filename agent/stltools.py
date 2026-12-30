"""STL 小工具（純 Python，不需要額外套件）。

  python agent/stltools.py info  model.stl     # 尺寸、體積、六個擺放方向的貼床面積與懸空面積
  python agent/stltools.py preview model.stl out.svg   # 等角視圖預覽圖
"""
import json
import math
import struct
import sys


def read_stl(path):
    with open(path, "rb") as fh:
        data = fh.read()
    tris = []
    if len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if 84 + n * 50 == len(data):
            for i in range(n):
                v = struct.unpack_from("<12f", data, 84 + i * 50)
                tris.append((v[3:6], v[6:9], v[9:12]))
            return tris
    verts = []
    for line in data.decode("utf-8", "ignore").splitlines():
        p = line.split()
        if len(p) == 4 and p[0] == "vertex":
            verts.append(tuple(float(x) for x in p[1:]))
            if len(verts) == 3:
                tris.append(tuple(verts))
                verts = []
    return tris


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _norm(v):
    l = math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
    return (v[0] / l, v[1] / l, v[2] / l) if l else (0, 0, 0), l


# 六個擺放方向：把模型的哪個面朝下，以及對應的 PrusaSlicer 旋轉參數
ORIENTS = {
    "原始方向（-Z 朝下）": ((0, 0, -1), ""),
    "+Z 朝下（上下翻轉）": ((0, 0, 1), "--rotate-x 180"),
    "-Y 朝下": ((0, -1, 0), "--rotate-x 90"),
    "+Y 朝下": ((0, 1, 0), "--rotate-x -90"),
    "-X 朝下": ((-1, 0, 0), "--rotate-y -90"),
    "+X 朝下": ((1, 0, 0), "--rotate-y 90"),
}


def info(tris):
    xs = [v[0] for t in tris for v in t]
    ys = [v[1] for t in tris for v in t]
    zs = [v[2] for t in tris for v in t]
    size = (max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs))
    vol = sum(a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0])
              for a, b, c in tris) / 6
    faces = []
    for a, b, c in tris:
        n, l = _norm(_cross(_sub(b, a), _sub(c, a)))
        faces.append((n, l / 2, (a, b, c)))
    orients = []
    for name, (down, flag) in ORIENTS.items():
        axis = [i for i in range(3) if down[i]][0]
        sign = down[axis]
        coords = [v[axis] * sign for t in tris for v in t]
        bottom = max(coords)
        on_bed = overhang = 0.0
        for n, area, tri in faces:
            d = n[0] * down[0] + n[1] * down[1] + n[2] * down[2]  # 1 = 面朝正下
            if d > 0.996:  # 5 度以內
                if min(abs(v[axis] * sign - bottom) for v in tri) < 0.05:
                    on_bed += area
                    continue
            if d > math.cos(math.radians(45)):  # 比 45 度更朝下 → 需要支撐
                overhang += area
        height = size[axis]
        orients.append({"orientation": name, "prusaslicer_flags": flag, "bed_contact_mm2": round(on_bed, 1),
                        "overhang_mm2": round(overhang, 1), "height_mm": round(height, 1)})
    return {"triangles": len(tris), "size_mm": [round(s, 2) for s in size],
            "volume_cm3": round(abs(vol) / 1000, 2), "orientations": orients,
            "fits_ender3s1": all(s <= m for s, m in zip(sorted(size[:2]), (210, 215))) and size[2] <= 270}


def preview(tris, out, size=300):
    """等角視圖、平面著色的 SVG。"""
    if not tris:
        raise ValueError("空的 STL")
    ca, sa = math.cos(math.radians(45)), math.sin(math.radians(45))
    ce, se = math.cos(math.radians(35)), math.sin(math.radians(35))

    def proj(v):
        x, y, z = v
        x1, y1 = x * ca - y * sa, x * sa + y * ca
        return (x1, -(z * ce - y1 * se)), y1 * ce + z * se  # (螢幕座標), 深度

    light = _norm((0.4, -0.6, 0.7))[0]
    polys = []
    for t in tris:
        n, _ = _norm(_cross(_sub(t[1], t[0]), _sub(t[2], t[0])))
        pts = [proj(v) for v in t]
        depth = sum(p[1] for p in pts) / 3
        shade = 0.35 + 0.65 * max(0.0, n[0] * light[0] + n[1] * light[1] + n[2] * light[2])
        polys.append((depth, [p[0] for p in pts], shade))
    polys.sort(key=lambda p: -p[0])
    xs = [p[0] for _, ps, _ in polys for p in ps]
    ys = [p[1] for _, ps, _ in polys for p in ps]
    w, h = max(xs) - min(xs) or 1, max(ys) - min(ys) or 1
    k = (size - 20) / max(w, h)
    ox, oy = (size - w * k) / 2 - min(xs) * k, (size - h * k) / 2 - min(ys) * k
    body = []
    for _, ps, s in polys:
        c = f"rgb({int(60 * s)},{int(130 * s)},{int(220 * s)})"
        pts = " ".join(f"{p[0] * k + ox:.1f},{p[1] * k + oy:.1f}" for p in ps)
        body.append(f'<polygon points="{pts}" fill="{c}" stroke="{c}" stroke-width="0.3"/>')
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" width="{size}" height="{size}">' + "".join(body) + "</svg>"
    with open(out, "w") as fh:
        fh.write(svg)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "info":
        print(json.dumps(info(read_stl(sys.argv[2])), ensure_ascii=False, indent=2))
    elif len(sys.argv) >= 4 and sys.argv[1] == "preview":
        preview(read_stl(sys.argv[2]), sys.argv[3])
    else:
        print(__doc__)
        sys.exit(1)
