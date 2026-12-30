"""難題判定：哪些模型的切片要交給比較強的 Claude 模型（預設 Opus）審查，其他用平常的模型（預設 Sonnet）。

只用程式算幾何和比對關鍵字，不花任何模型額度。判定結果會寫明原因，顯示在網站上。
"""
import re

import numpy as np

import stltools

OVERHANG_RATIO = 0.05        # 最省支撐的方向，懸空仍佔總表面積這麼多 → 懸空多（QWEN_SYSTEM 用 2% 判斷要不要支撐）
OVERHANG_DIFF = 0.02         # 兩個方向的懸空差超過總表面積這麼多才算有差別
BED_DIFF = 1.25              # 貼床面積大這麼多倍才算有差別
MIN_BED_MM2 = 25             # 每個方向的貼床面積都比這小 → 沒有平的底面
THIN_MM = 1.2                # 0.4 噴嘴三圈外牆；比這薄算薄壁
THIN_RATIO = 0.08            # 薄壁佔總表面積這麼多才算（避免尖角、浮雕文字誤判）
SAMPLES = 200

# 使用者寫的要求和檔名：用詞比較寬
FIT_WORDS = re.compile(r"卡榫|卡扣|卡勾|榫|扣合|緊配|干涉配合|鉸鏈|鉸接|活動關節|螺紋|公差"
                       r"|snap|press.?fit|friction.?fit|hinge|print.?in.?place|thread|dovetail|tolerance|(?<![a-z])clips?(?![a-z])", re.I)
# 作者頁面夾雜選單和留言，只認明確的詞
FIT_WORDS_STRICT = re.compile(r"卡榫|卡扣|緊配|鉸鏈|snap.?fit|press.?fit|friction.?fit|living.?hinge|print.?in.?place|dovetail", re.I)


def _arrays(tris):
    t = np.asarray(tris, dtype=np.float64)
    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    length = np.linalg.norm(n, axis=1)
    keep = length > 1e-9
    return t[keep], n[keep] / length[keep, None], length[keep] / 2


def thin_ratio(tris, samples=SAMPLES, limit=THIN_MM, facing=0.5):
    """薄壁（比 limit 薄）佔表面積的比例：依面積抽點，往模型裡面打一條射線，量到對面那片牆的距離。
    facing：對面的牆要多平行才算（1 = 完全平行）；調高可以不算螺紋、尖角這種斜面相接的邊。"""
    t, n, area = _arrays(tris)
    if len(t) < 4:
        return 0.0
    rng = np.random.default_rng(0)          # 固定種子，同一個模型每次結果一樣
    pick = rng.choice(len(t), samples, p=area / area.sum())
    r1, r2 = np.sqrt(rng.random(samples)), rng.random(samples)
    pts = (1 - r1)[:, None] * t[pick, 0] + (r1 * (1 - r2))[:, None] * t[pick, 1] + (r1 * r2)[:, None] * t[pick, 2]
    lo, hi = t.min(axis=1) - 1e-6, t.max(axis=1) + 1e-6
    thin = 0
    for p, d in zip(pts, -n[pick]):
        # 只看 limit 以內的三角形，大模型也很快
        end = p + d * limit
        near = np.flatnonzero(((lo <= np.maximum(p, end)) & (hi >= np.minimum(p, end))).all(axis=1))
        near = near[(n[near] @ d) > facing]    # 對面的牆：外法線跟射線同方向
        if not len(near):
            continue
        a, e1, e2 = t[near, 0], t[near, 1] - t[near, 0], t[near, 2] - t[near, 0]
        h = np.cross(d, e2)
        det = (e1 * h).sum(axis=1)
        det[np.abs(det) < 1e-12] = np.nan
        s = p - a
        u = (s * h).sum(axis=1) / det
        q = np.cross(s, e1)
        v = (q @ d) / det
        dist = (e2 * q).sum(axis=1) / det
        thin += bool(((u >= -1e-6) & (v >= -1e-6) & (u + v <= 1 + 1e-6) & (dist > 1e-3) & (dist < limit)).any())
    return thin / samples


def _surface(tris):
    return float(_arrays(tris)[2].sum())


def geometry_reasons(info, surface, thin):
    """單一模型檔的難題原因。info 是 stltools.info 的結果。"""
    orients, out = info["orientations"], []
    if not orients or surface <= 0:
        return out
    flat = max(orients, key=lambda o: (o["bed_contact_mm2"], -o["overhang_mm2"]))
    clean = min(orients, key=lambda o: (o["overhang_mm2"], -o["bed_contact_mm2"]))
    if flat["bed_contact_mm2"] < MIN_BED_MM2:
        out.append("方向難判斷：六個方向都沒有夠大的平底面")
    elif (flat["overhang_mm2"] - clean["overhang_mm2"] > OVERHANG_DIFF * surface
          and flat["bed_contact_mm2"] > BED_DIFF * clean["bed_contact_mm2"]):
        out.append(f"方向難判斷：貼床最穩的「{flat['orientation']}」和懸空最少的「{clean['orientation']}」不是同一個方向")
    ratio = clean["overhang_mm2"] / surface
    if ratio >= OVERHANG_RATIO:
        out.append(f"懸空多：最省支撐的方向仍有 {ratio:.0%} 的表面懸空")
    if thin >= THIN_RATIO:
        out.append(f"有薄壁：約 {thin:.0%} 的表面厚度不到 {THIN_MM} mm")
    return out


def assess(stls, geo, notes="", feedback="", author=""):
    """回傳難題原因的清單（空的 = 一般模型）。"""
    out = []
    for p in stls:
        tris = stltools.read_stl(p)
        prefix = f"{p.name}：" if len(stls) > 1 else ""
        out += [prefix + r for r in geometry_reasons(geo[p.name], _surface(tris), thin_ratio(tris))]
    # 檔名的底線、連字號換成空白，才比對得到單字
    mine = "\n".join([notes or "", feedback or "", *(re.sub(r"[_\-]+", " ", p.stem) for p in stls)])
    hit = FIT_WORDS.search(mine) or FIT_WORDS_STRICT.search(author or "")
    if hit:
        out.append(f"有卡榫或配合件：提到「{hit.group(0)}」")
    return out
