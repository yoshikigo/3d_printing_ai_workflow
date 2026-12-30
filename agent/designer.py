"""用文字描述產生零件：Claude Code 寫 Sculta 腳本，網站自己重建一次並檢查，使用者看過預覽同意才切片。

Sculta（https://github.com/wrong-nebula/sculta）是獨立的指令列程式。它對沒接在一起、太細的零件只給警告、
結束代碼仍是 0，所以 check() 不看它的結束代碼就放行，而是自己再驗一次。
"""
import json
import os
import re
import subprocess
from pathlib import Path

import difficulty
import stltools

SCULTA_BIN = os.environ.get("PW_SCULTA_BIN", "sculta")
GUIDE = Path(__file__).with_name("DESIGN_GUIDE.md")
ALLOWED_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash(sculta *)", "Bash(ls *)", "Bash(rm *.sculta)"]
MAX_PARTS = 6
MAX_ATTEMPTS = 3
BED = (210, 215, 270)          # 平台 220 × 220，留一點邊（和 stltools 的 fits_ender3s1 一樣）
NOZZLE_MM = 0.45               # 比這薄，0.4 噴嘴印不出來
PARALLEL = 0.9                 # 兩面夠平行才算薄壁，螺紋和尖角不算
WEAK_MM = 0.8                  # 比這薄只有一圈外牆


class DesignError(Exception):
    """直接告訴使用者的原因（不用再試）。"""


def _sculta(args, cwd):
    try:
        p = subprocess.run([SCULTA_BIN, *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    except FileNotFoundError:
        raise DesignError("找不到 Sculta，請重建網站映像檔（podman build）再試")
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "建模超過 2 分鐘"}
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "error": (p.stderr or p.stdout or f"結束代碼 {p.returncode}")[-300:]}


def ensure_installed(cwd):
    """沒裝 Sculta 就先停，不要白花 Claude 額度。"""
    try:
        subprocess.run([SCULTA_BIN, "--version"], cwd=cwd, capture_output=True, timeout=60, check=True)
    except (OSError, subprocess.SubprocessError):
        raise DesignError("找不到 Sculta，請重建網站映像檔（podman build）再試")


def build_prompt(text, feedbacks, problems):
    out = ["請依照下面的設計說明，在目前目錄建出使用者要的零件。",
           "使用者的描述：\n" + text]
    if feedbacks:
        out.append("使用者看過之前的版本後，依序提出這些修改意見（後面的優先）。目前目錄的檔案就是上一版，"
                   "請直接修改，沒提到的地方不要動：\n" + "\n".join(f"{i}. {f}" for i, f in enumerate(feedbacks, 1)))
    if problems:
        out.append("網站檢查你剛才做的版本，發現這些問題，請修正後再執行一次檢查，並更新 design.json：\n"
                   + "\n".join(f"- {p}" for p in problems))
    return "\n\n".join(out) + "\n\n---\n\n" + GUIDE.read_text()


def _strings(v):
    return [str(x)[:300] for x in v if str(x).strip()][:10] if isinstance(v, list) else []


def check(folder):
    """網站自己重建每個零件並檢查。回傳 (給網站顯示的設計, 要 Claude 修的問題)。"""
    folder = Path(folder)
    try:
        d = json.loads((folder / "design.json").read_text())
        assert isinstance(d, dict)
    except (OSError, ValueError, AssertionError):
        return None, ["沒有寫出 design.json，或內容不是正確的 JSON 物件"]
    if d.get("status") == "cannot":
        raise DesignError(str(d.get("message") or "這個描述沒辦法做成零件")[:500])
    parts = d.get("parts")
    if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS or not all(isinstance(p, dict) for p in parts):
        return None, [f"design.json 的 parts 要列出 1 到 {MAX_PARTS} 個零件"]
    out, problems, warnings, seen = [], [], [], set()
    for p in parts:
        fname = str(p.get("file") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,59}\.sculta", fname) or fname in seen:
            problems.append(f"檔名「{fname[:80]}」不能用：只能用英數字和連字號、結尾是 .sculta，而且不能重複")
            continue
        seen.add(fname)
        stem, name = fname[:-len(".sculta")], str(p.get("name") or fname)[:60]
        if not (folder / fname).is_file():
            problems.append(f"{fname}：檔案不存在")
            continue
        stl, png = folder / f"{stem}.stl", folder / f"{stem}.png"
        stl.unlink(missing_ok=True)
        png.unlink(missing_ok=True)
        r = _sculta(["eval", "--strict", "--json", "--out", stl.name, "--render", png.name,
                     "--view", "quad", "--size", "1024", fname], folder)
        if not r.get("ok") or not stl.exists():
            problems.append(f"{fname}：建模失敗：{str(r.get('error') or '沒有產生模型')[:300]}")
            continue
        inv = _sculta(["inspect", "--json", stl.name], folder).get("invariants") or {}
        tris = stltools.read_stl(stl)
        size = stltools.info(tris)["size_mm"]
        bad = []
        if not inv.get("watertight") or inv.get("non_manifold_edges"):
            bad.append("模型沒有封閉，切片會出錯")
        if inv.get("components", 1) != 1:
            bad.append(f"分成 {inv['components']} 塊沒有連在一起（或裡面有封死的空腔）。要連在一起的就讓形狀重疊，"
                       "要分開印的就拆成不同檔案")
        if max(size) < 3:
            bad.append(f"整個零件只有 {max(size)} mm，單位可能錯了，檢查第一行有沒有 units(\"mm\")")
        elif any(s > m for s, m in zip(sorted(size), BED)):
            bad.append(f"尺寸 {' × '.join(f'{s:g}' for s in size)} mm 放不進印表機（{' × '.join(map(str, BED))} mm）。"
                       "拆成幾個零件，或檢查單位")
        elif difficulty.thin_ratio(tris, limit=NOZZLE_MM, facing=PARALLEL) >= 0.02:
            bad.append(f"有些地方不到 {NOZZLE_MM} mm，0.4 mm 噴嘴印不出來，請加厚")
        elif difficulty.thin_ratio(tris, limit=WEAK_MM, facing=PARALLEL) >= 0.05:
            warnings.append(f"{name}有些地方不到 {WEAK_MM} mm，印得出來但容易斷")
        problems += [f"{fname}：{b}" for b in bad]
        out.append({"name": name, "file": stem, "size_mm": size, "has_image": png.exists()})
    if problems:
        return None, problems
    return {"title": str(d.get("title") or "自訂零件")[:60], "summary": str(d.get("summary") or "")[:500], "parts": out,
            "assumptions": _strings(d.get("assumptions")), "notes": _strings(d.get("notes")) + warnings}, []
