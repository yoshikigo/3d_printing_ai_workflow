"""本地模型流程：程式算幾何 → Qwen（Ollama）出切片參數 → PrusaSlicer 切片 → Claude Code 審查。

不通過就把 Claude 的意見交回 Qwen 重做；用完設定的輪數還不過，由呼叫端交給 Claude 接手。
Claude 每次指出的問題會整理成通用規則存進 lessons.md，之後每次都放進 Qwen 的 system prompt。
"""
import html
import json
import os
import re
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

import llm

import stltools

MODEL_EXT = (".stl", ".3mf", ".obj")
MATERIAL_PRESETS = {
    "PLA": "Generic PLA @CREALITY",
    "PETG": "Generic PETG @CREALITY",
    "ABS": "Generic ABS @CREALITY",
    "TPU": "Eolas Prints TPU 93A @CREALITY",
}
ORIENT_NAMES = list(stltools.ORIENTS)


# ------------------------------------------------------------------ 耗材
def material_key(material):
    """耗材填的材質（例如 PLA+、Hyper PLA、ASA）對到 PrusaSlicer 預設材質。"""
    m = str(material or "").upper()
    for k in MATERIAL_PRESETS:
        if k in m:
            return k
    return "ABS" if "ASA" in m else "PLA"


def filament_info(spool):
    """給 Qwen／Claude 看的線材規格（沒填的欄位不列）。"""
    if not spool:
        return None
    def rng(part):
        lo, hi, rec = spool.get(f"{part}_min"), spool.get(f"{part}_max"), spool.get(f"{part}_temp")
        txt = f"{lo:g}–{hi:g} °C" if lo is not None and hi is not None else ""
        if rec is not None:
            txt += (f"，建議 {rec:g} °C" if txt else f"建議 {rec:g} °C")
        return txt or None
    info = {"材質": spool.get("material"), "品牌": spool.get("brand") or None, "顏色": spool.get("color") or None,
            "線徑": f"{spool['diameter_mm']:g} mm" if spool.get("diameter_mm") else None,
            "噴頭溫度": rng("nozzle"), "熱床溫度": rng("bed"),
            "風扇": None if spool.get("fan") is None else ("開" if spool["fan"] else "關")}
    return {k: v for k, v in info.items() if v}


def _clamp_temp(v, spool, part):
    rec, lo, hi = spool.get(f"{part}_temp"), spool.get(f"{part}_min"), spool.get(f"{part}_max")
    try:
        v = float(v) if v is not None else None
    except (TypeError, ValueError):
        v = None
    if v is None:
        v = rec if rec is not None else (None if lo is None or hi is None else (lo + hi) / 2)
    if v is None:
        return None
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return int(round(v))


def apply_filament(params, spool):
    """依所選耗材改寫參數：材質照耗材、溫度限制在耗材範圍內（沒指定就用建議值）、帶入線徑與風扇。
    沒有選耗材時不帶溫度，沿用 PrusaSlicer 材質預設值。"""
    p = dict(params)
    if not spool:
        p["nozzle_temp"] = p["bed_temp"] = None
        p.pop("filament", None)
        return p
    p["material"] = material_key(spool.get("material"))
    p["nozzle_temp"] = _clamp_temp(p.get("nozzle_temp"), spool, "nozzle")
    p["bed_temp"] = _clamp_temp(p.get("bed_temp"), spool, "bed")
    p["filament"] = {"spool_id": spool.get("id"), "diameter_mm": spool.get("diameter_mm"),
                     "fan": None if spool.get("fan") is None else bool(spool["fan"])}
    return p


def filament_args(params):
    """耗材相關的 PrusaSlicer 參數（溫度、線徑、風扇）。"""
    args = []
    fil = params.get("filament") or {}
    if fil.get("diameter_mm"):
        args += ["--filament-diameter", f"{fil['diameter_mm']:g}"]
    if params.get("nozzle_temp"):
        args += ["--temperature", str(params["nozzle_temp"]), "--first-layer-temperature", str(params["nozzle_temp"])]
    if params.get("bed_temp") is not None:
        args += ["--bed-temperature", str(params["bed_temp"]), "--first-layer-bed-temperature", str(params["bed_temp"])]
    if fil.get("fan") is False:
        args += ["--no-cooling", "--no-fan-always-on", "--min-fan-speed", "0", "--max-fan-speed", "0",
                 "--bridge-fan-speed", "0"]
    return args
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) print-workflow/1.0"}


class StepError(Exception):
    """這一步失敗，訊息給使用者看。"""


# ------------------------------------------------------------------ 取得模型
def fetch_source(url, work):
    """下載網址上的模型檔，並把頁面文字存成 author_notes.txt。回傳作者建議文字。"""
    inp = work / "input"
    inp.mkdir(exist_ok=True)
    notes = ""
    try:
        r = requests.get(url, headers=UA, timeout=60)
    except requests.RequestException as e:
        raise StepError(f"連不到網址：{e}")
    ctype = r.headers.get("content-type", "")
    path_name = Path(urlparse(url).path).name
    if r.ok and "html" not in ctype and path_name.lower().endswith(MODEL_EXT + (".zip",)):
        (inp / path_name).write_bytes(r.content)
        return notes
    if not r.ok:
        raise StepError(f"網站回應 HTTP {r.status_code}，可能需要登入")
    page = r.text
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", page)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    notes = re.sub(r"\s+", " ", text).strip()[:6000]
    (work / "author_notes.txt").write_text(notes)
    links = set()
    for href in re.findall(r'href=["\']([^"\']+)["\']', page):
        full = urljoin(url, html.unescape(href))
        if urlparse(full).path.lower().endswith(MODEL_EXT + (".zip",)):
            links.add(full)
    got = 0
    for link in sorted(links)[:5]:
        try:
            d = requests.get(link, headers=UA, timeout=120)
            if d.ok and "html" not in d.headers.get("content-type", ""):
                (inp / Path(urlparse(link).path).name).write_bytes(d.content)
                got += 1
        except requests.RequestException:
            pass
    if not got:
        raise StepError("頁面上找不到可以直接下載的模型檔（這類網站通常需要登入）")
    return notes


def collect_stls(work):
    """把 input/ 的檔案整理成 stl/ 裡的 STL（解 ZIP、3MF/OBJ 轉 STL）。"""
    inp, out = work / "input", work / "stl"
    out.mkdir(exist_ok=True)
    for z in inp.glob("*.zip"):
        with zipfile.ZipFile(z) as zf:
            for n in zf.namelist():
                if n.lower().endswith(MODEL_EXT) and not n.startswith("__MACOSX"):
                    target = inp / Path(n).name
                    target.write_bytes(zf.read(n))
    for f in sorted(inp.iterdir()):
        low = f.name.lower()
        if low.endswith(".stl"):
            (out / f.name).write_bytes(f.read_bytes())
        elif low.endswith((".3mf", ".obj")):
            dest = out / (f.stem + ".stl")
            p = subprocess.run(["prusa-slicer", "--export-stl", "-o", str(dest), str(f)],
                               capture_output=True, text=True, timeout=300)
            if p.returncode:
                raise StepError(f"{f.name} 轉成 STL 失敗：{(p.stderr or p.stdout)[-300:]}")
    stls = sorted(p for p in out.glob("*.stl") if not p.stem.endswith("_oriented"))
    if not stls:
        raise StepError("沒有可以切片的模型檔（支援 STL、3MF、OBJ、ZIP）")
    return stls


def geometry(stls):
    return {p.name: stltools.info(stltools.read_stl(p)) for p in stls}


# ------------------------------------------------------------------ Qwen
PARAM_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "title": {"type": "string"},
        "category": {"type": "string", "enum": ["工具與收納", "機構零件", "玩具與模型", "家居裝飾", "測試與校正", "其他"]},
        "orientation": {"type": "string", "enum": ORIENT_NAMES},
        "layer_height": {"type": "number"},
        "infill_percent": {"type": "integer"},
        "perimeters": {"type": "integer"},
        "supports": {"type": "string", "enum": ["none", "buildplate", "everywhere"]},
        "brim_mm": {"type": "number"},
        "material": {"type": "string", "enum": list(MATERIAL_PRESETS)},
        "nozzle_temp": {"type": "integer"},
        "bed_temp": {"type": "integer"},
        "reasons": {"type": "array", "items": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["name", "title", "category", "orientation", "layer_height", "infill_percent", "perimeters",
                 "supports", "brim_mm", "material", "reasons", "warnings"],
}

QWEN_SYSTEM = """你是 3D 列印切片參數專家，負責替 Creality Ender-3 S1（0.4 mm 噴嘴、平台 220×220、高 270 mm）決定 PrusaSlicer 參數。
只輸出符合格式的 JSON，文字欄位一律用繁體中文。

判斷原則：
- 擺放方向：從 orientations 裡選。優先貼床面積（bed_contact_mm2）大、懸空面積（overhang_mm2）小的方向；受力零件讓受力方向和層線平行；外觀面朝上。
- 支撐：懸空面積很小（小於總表面積約 2%）就用 none；需要時優先 buildplate（只從平台長），內部也有懸空才用 everywhere。
- 層高：一般 0.2；細節、文字、曲面 0.12–0.16；大型不重外觀 0.24–0.28。範圍 0.08–0.28。
- 填充：裝飾 10–15；一般 15–20；受力 30–50 並把 perimeters 設 3–4。
- Brim：貼床面積小、又高又細、或 PETG/TPU 易翹時 5–8 mm，否則 0。
- 材質：有「使用的線材」就用它的材質；沒有時使用者沒指定就 PLA。
- 溫度：有「使用的線材」時，nozzle_temp、bed_temp 一定要在線材標示的範圍內，沒有特別理由就用建議值（例如大平面易翹可把熱床調高一點、細小件可把噴頭調低一點，並在 reasons 說明）。
- 作者建議和原則衝突時以作者建議為主，並在 reasons 說明。
- name 只用英數字和連字號，例如 cable-clip。
- reasons 每一項決定寫一條理由；warnings 寫使用者需要注意的事（可空）。
"""


def qwen_system_prompt(lessons):
    s = QWEN_SYSTEM
    if lessons.strip():
        s += "\n以前審查時學到的規則（一定要遵守）：\n" + lessons.strip() + "\n"
    return s


def request_info(geo, notes="", feedback="", url="", author="", spool=None):
    """給 Qwen（和審查的 Claude）看的任務資料。正式切片和切片考題共用，考出來的成績才有意義。"""
    info = {"使用者要求": notes or "", "使用者調整意見": feedback or "", "來源網址": url or "",
            "作者頁面文字（可能含列印建議）": author or "", "模型幾何": geo}
    if spool:
        info["使用的線材（材質與溫度範圍一定要照這個）"] = filament_info(spool)
    return info


def ask_qwen(llm_, lessons, request_info, history, timeout=900):
    """history：之前每一輪的參數和審查意見。回傳 (params, raw_text, 用到的端點)。

    llm_ 是 llm.LLM：先試主要端點，再試備援；都失敗丟 StepError，由 Claude 接手。"""
    user = {"任務": "決定切片參數", **request_info}
    if history:
        user["之前的嘗試與審查意見（請依意見修正）"] = [
            {"參數": h["params"], "切片結果": h.get("slice"), "審查意見": h.get("review")} for h in history]
    body = {
        "stream": False,
        "format": PARAM_SCHEMA,
        "options": {"temperature": 0.2},
        "messages": [
            {"role": "system", "content": qwen_system_prompt(lessons)},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, indent=1)},
        ],
    }
    try:
        data, ep = llm_.chat("slice", lambda vision: body, timeout=timeout)
    except llm.AllFailed as e:
        raise StepError(f"切片模型都連不上：{e}")
    raw = (data.get("message") or {}).get("content", "")
    try:
        params = json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            raise StepError("Qwen 沒有回傳 JSON")
        params = json.loads(m.group(0))
    return normalise(params), raw, ep


def normalise(p):
    """把模型輸出的參數限制在安全範圍內。"""
    def num(k, lo, hi, default):
        try:
            return min(hi, max(lo, float(p.get(k, default))))
        except (TypeError, ValueError):
            return default
    out = {
        "name": re.sub(r"[^A-Za-z0-9-]+", "-", str(p.get("name") or "model")).strip("-")[:60] or "model",
        "title": str(p.get("title") or p.get("name") or "模型")[:80],
        "category": p.get("category") if p.get("category") in PARAM_SCHEMA["properties"]["category"]["enum"] else "其他",
        "orientation": p.get("orientation") if p.get("orientation") in ORIENT_NAMES else ORIENT_NAMES[0],
        "layer_height": round(num("layer_height", 0.08, 0.28, 0.2), 2),
        "infill_percent": int(num("infill_percent", 0, 100, 15)),
        "perimeters": int(num("perimeters", 1, 8, 2)),
        "supports": p.get("supports") if p.get("supports") in ("none", "buildplate", "everywhere") else "none",
        "brim_mm": round(num("brim_mm", 0, 15, 0), 1),
        "material": p.get("material") if p.get("material") in MATERIAL_PRESETS else "PLA",
        "nozzle_temp": int(num("nozzle_temp", 150, 320, 0)) or None if p.get("nozzle_temp") is not None else None,
        "bed_temp": int(num("bed_temp", 0, 120, 0)) if p.get("bed_temp") is not None else None,
        "reasons": [str(x) for x in (p.get("reasons") or [])][:12],
        "warnings": [str(x) for x in (p.get("warnings") or [])][:8],
    }
    return out


# ------------------------------------------------------------------ 切片
def slicer_args(params):
    args = stltools.ORIENTS[params["orientation"]][1].split()
    args += ["--layer-height", str(params["layer_height"]), "--fill-density", f"{params['infill_percent']}%",
             "--perimeters", str(params["perimeters"]), "--brim-width", str(params["brim_mm"])]
    if params["supports"] != "none":
        args += ["--support-material", "--support-material-auto"]
        if params["supports"] == "buildplate":
            args += ["--support-material-buildplate-only"]
    return args + filament_args(params)


def slice_model(work, stls, params, profile, parse_gcode_meta):
    """回傳切片摘要 dict；失敗時 ok=False 並附上 PrusaSlicer 的訊息（交給下一輪修正）。"""
    gdir = work / "gcode"
    gdir.mkdir(exist_ok=True)
    for old in gdir.glob("*.gcode"):
        old.unlink()
    gcode = gdir / f"{params['name']}.gcode"
    args = slicer_args(params)
    cmd = ["prusa-slicer", "--export-gcode", "--load", str(profile), *args, "-o", str(gcode)]
    if len(stls) > 1:
        cmd.append("--merge")
    cmd += [str(p) for p in stls]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    log = (p.stdout + p.stderr)
    warnings = sorted({l.strip() for l in log.splitlines() if re.search(r"(?i)warning|error|empty|outside", l)})[:10]
    if p.returncode or not gcode.exists():
        return {"ok": False, "error": (p.stderr or p.stdout)[-600:], "warnings": warnings, "args": " ".join(args)}
    meta = parse_gcode_meta(gcode)
    oriented = work / "stl" / f"{params['name']}_oriented.stl"
    subprocess.run(["prusa-slicer", "--export-stl", *stltools.ORIENTS[params["orientation"]][1].split(),
                    "-o", str(oriented), str(stls[0])], capture_output=True, timeout=300)
    return {"ok": True, "gcode": f"gcode/{gcode.name}", "grams": meta["grams"], "seconds": meta["seconds"],
            "warnings": warnings, "args": " ".join(args),
            "preview_stl": f"stl/{oriented.name}" if oriented.exists() else None}


# ------------------------------------------------------------------ Claude 審查
REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "pass": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
        "suggestions": {"type": "array", "items": {"type": "string"}},
        "lessons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["pass", "issues", "suggestions", "lessons"],
}

REVIEW_PROMPT = """你是資深 3D 列印工程師，請審查另一個模型替 Creality Ender-3 S1（0.4 mm 噴嘴）決定的切片參數和切片結果。
判斷這份 G-code 能不能直接交給使用者確認列印。

通過標準：擺放方向合理（貼床穩、懸空少、受力方向對）、該有支撐的地方有支撐、層高和填充符合用途、
需要 Brim 時有加、有指定線材時溫度在線材範圍內、有尊重作者和使用者的要求、切片成功且預估時間與用量合理。小地方可以接受就判通過，不要吹毛求疵。

用繁體中文回答，輸出 JSON：
- pass：通過或不通過
- issues：不通過的具體原因（通過可以是空陣列）
- suggestions：要怎麼改，越具體越好（例如「orientation 改成 -Y 朝下」「supports 改 buildplate」）
- lessons：從這次問題整理出的「通用規則」，之後所有模型都適用，一條一句（沒有就空陣列；不要寫只適用這個模型的事）

以下是資料：
"""


def claude_review(claude_bin, work, request_info, params, slice_info, budget, timeout=600, model="",
                  fallback_model=None, hard=None):
    """hard：難題原因（difficulty.assess），有的話請審查特別看這些地方。回傳 (審查, 花費, 實際用的模型)。"""
    payload = {"使用者與作者資訊": request_info, "Qwen 決定的參數": params, "切片結果": slice_info}
    if hard:
        payload["程式判定的難題原因（請特別檢查這些地方）"] = hard
    prompt = REVIEW_PROMPT + json.dumps(payload, ensure_ascii=False, indent=1)
    cmd = [claude_bin, "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(REVIEW_SCHEMA),
           "--permission-mode", "dontAsk", "--max-budget-usd", str(budget), "--allowedTools", "Read"]
    if model:
        cmd += ["--model", model]
    env = {k: v for k, v in os.environ.items() if not (k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") and not v)}
    try:
        p = llm.run_claude(cmd, "review", fallback_model=fallback_model, cwd=work, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
    except FileNotFoundError:
        raise StepError(f"找不到 Claude Code（{claude_bin}）")
    except subprocess.TimeoutExpired:
        raise StepError("Claude 審查逾時")
    with open(work / "claude.log", "a") as fh:
        fh.write(p.stdout + "\n" + p.stderr + "\n")
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise StepError(f"Claude 審查沒有回傳結果：{(p.stderr or p.stdout)[-300:]}")
    if out.get("is_error") or "structured_output" not in out:
        raise StepError("Claude 審查失敗：" + str(out.get("result", ""))[:300])
    rv = out["structured_output"]
    return {"pass": bool(rv.get("pass")), "issues": rv.get("issues") or [], "suggestions": rv.get("suggestions") or [],
            "lessons": rv.get("lessons") or []}, out.get("total_cost_usd") or 0, llm.used_model(out, model)


# ------------------------------------------------------------------ lessons.md
def read_lessons(path):
    return Path(path).read_text() if Path(path).exists() else ""


def add_lessons(path, new):
    """把新的通用規則加進 lessons.md（重複的不加），回傳實際加入的條目。"""
    path = Path(path)
    text = read_lessons(path)
    have = {l[2:].strip() for l in text.splitlines() if l.startswith("- ")}
    added = []
    for l in (x.strip() for x in new):
        if l and l not in have:
            have.add(l)
            added.append(l)
    if added:
        if not text.strip():
            path.write_text(render_lessons(added))
        else:
            path.write_text(text.rstrip("\n") + "\n" + "".join(f"- {l}\n" for l in added))
    return added


# ------------------------------------------------------------------ 整理 lessons.md
CURATE_SCHEMA = {
    "type": "object",
    "properties": {
        "rules": {"type": "array", "items": {"type": "string"}},
        "removed": {"type": "array", "items": {"type": "object", "properties": {
            "rule": {"type": "string"}, "reason": {"type": "string"}}, "required": ["rule", "reason"]}},
        "summary": {"type": "string"},
    },
    "required": ["rules", "removed", "summary"],
}

CURATE_PROMPT = """下面是一份 3D 列印切片規則清單（給本地模型 Qwen 當 system prompt 用，印表機是 Creality Ender-3 S1、0.4 mm 噴嘴）。
清單是審查時一條一條累積的，可能有重複、互相矛盾、太針對單一模型或已經過時的規則。請整理它：

1. 合併意思重複的規則，寫成一條更清楚的。
2. 互相矛盾的規則：保留比較合理、比較新的那條（越下面的越新），或改寫成帶條件的一條。
3. 刪掉只適用單一模型、或太模糊沒辦法執行的規則。
4. 整理後最多 {max_items} 條，總長度不超過約 {max_bytes} 位元組；超過的話優先保留影響列印成敗的規則。
5. 每條一句、具體、可以直接執行，用繁體中文。

輸出 JSON：rules（整理後的規則，依重要性排序）、removed（刪掉或合併掉的規則與原因）、summary（一句話說明這次整理做了什麼）。

規則清單：
"""


def lesson_rules(text):
    return [l[2:].strip() for l in text.splitlines() if l.startswith("- ") and l[2:].strip()]


def render_lessons(rules):
    return ("# 切片審查學到的規則\n\nClaude 審查 Qwen 的切片參數時整理出來的通用規則，每次都會放進 Qwen 的 system prompt。可以直接編輯。\n\n"
            + "".join(f"- {r}\n" for r in rules))


def over_limit(text, max_items, max_bytes):
    return len(lesson_rules(text)) > max_items or len(text.encode()) > max_bytes


def curate_lessons(claude_bin, text, max_items, max_bytes, budget=0.5, timeout=600, model=""):
    rules = lesson_rules(text)
    prompt = CURATE_PROMPT.format(max_items=max_items, max_bytes=max_bytes) + "\n".join(
        f"{i + 1}. {r}" for i, r in enumerate(rules))
    cmd = [claude_bin, "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(CURATE_SCHEMA),
           "--permission-mode", "dontAsk", "--max-budget-usd", str(budget)]
    if model:
        cmd += ["--model", model]
    env = {k: v for k, v in os.environ.items() if not (k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") and not v)}
    try:
        p = llm.run_claude(cmd, "curate", capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        raise StepError(f"整理規則失敗：{e}")
    if out.get("is_error") or "structured_output" not in out:
        raise StepError("整理規則失敗：" + str(out.get("result", ""))[:300])
    so = out["structured_output"]
    new_rules = [r.strip() for r in so.get("rules") or [] if r.strip()]
    # 保險：Claude 給的還是超過上限就截掉最後面的
    while new_rules and over_limit(render_lessons(new_rules), max_items, max_bytes):
        new_rules.pop()
    return new_rules, so.get("removed") or [], so.get("summary") or "", out.get("total_cost_usd") or 0


# ------------------------------------------------------------------ 給使用者的最佳使用建議
TIPS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "sections": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string"}, "tips": {"type": "array", "items": {"type": "string"}}},
            "required": ["title", "tips"]}},
    },
    "required": ["summary", "sections"],
}

TIPS_PROMPT = """你要替一位 3D 列印使用者（Creality Ender-3 S1、0.4 mm 噴嘴，用一個會自動切片的網站）寫「最佳使用建議」。
根據下面的資料：切片審查累積的規則、這台印表機的列印結果紀錄（成功、失敗和備註）、自動切片的審查統計。

寫成使用者自己看得懂、照著做得到的白話建議，用繁體中文。分成幾個區塊，建議包含：
- 哪類模型用什麼材質、怎麼擺、要注意什麼
- 上傳模型前怎麼準備（例如在要求欄寫清楚用途、受力方向、要不要好看）
- 常見的失敗原因和怎麼避免（以紀錄裡真的發生過的為主）
- 平台、耗材等日常保養提醒（只寫跟紀錄有關的）
每個區塊 2 到 6 條，每條一兩句。資料很少時就寫少一點，不要編造沒有根據的經驗。
summary 用一句話說明這份建議主要根據什麼資料。

資料：
"""


def write_tips(claude_bin, data, budget=0.5, timeout=600, model=""):
    prompt = TIPS_PROMPT + json.dumps(data, ensure_ascii=False, indent=1)
    cmd = [claude_bin, "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(TIPS_SCHEMA),
           "--permission-mode", "dontAsk", "--max-budget-usd", str(budget)]
    if model:
        cmd += ["--model", model]
    env = {k: v for k, v in os.environ.items() if not (k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") and not v)}
    try:
        p = llm.run_claude(cmd, "tips", capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        raise StepError(f"產生使用建議失敗：{e}")
    if out.get("is_error") or "structured_output" not in out:
        raise StepError("產生使用建議失敗：" + str(out.get("result", ""))[:300])
    return out["structured_output"], out.get("total_cost_usd") or 0


# ------------------------------------------------------------------ 重印時 Qwen 的判斷
QWEN_OPINION_SCHEMA = {
    "type": "object",
    "properties": {
        "agree_with_claude": {"type": "boolean"},
        "diagnosis": {"type": "array", "items": {"type": "string"}},
        "changes": {"type": "array", "items": {"type": "object", "properties": {
            "item": {"type": "string"}, "to": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["item", "to", "reason"]}},
        "comments": {"type": "string"},
    },
    "required": ["agree_with_claude", "diagnosis", "changes", "comments"],
}

QWEN_OPINION_SYSTEM = """你是 3D 列印專家，印表機是 Creality Ender-3 S1（0.4 mm 噴嘴）。使用者印完一個模型不滿意，要再印一次。
Claude 已經看過成品照片並提出診斷和修正建議。請你獨立判斷：同不同意 Claude、你自己的診斷、你建議下一版改什麼。
只輸出符合格式的 JSON，用繁體中文。comments 用一兩句話說明你和 Claude 看法相同或不同的地方。
"""


def ask_qwen_opinion(llm_, lessons, data, claude_proposal, photo_paths, timeout=900):
    """回傳 (opinion dict, used_images bool)。看不到圖片的模型就只給 Claude 對照片的文字描述。"""
    import base64
    payload = {"專案資料": data, "Claude 的照片觀察": claude_proposal.get("photo_observations") or [],
               "Claude 的診斷": claude_proposal.get("diagnosis") or [], "Claude 的修正建議": claude_proposal.get("changes") or []}
    imgs = [p for p in photo_paths[:4] if str(p).lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    system = QWEN_OPINION_SYSTEM + (("\n以前學到的規則：\n" + lessons.strip()) if lessons.strip() else "")
    seen = {}

    def build(vision):
        use = bool(imgs) and vision
        seen["images"] = use
        msg = {"role": "user", "content": json.dumps(payload, ensure_ascii=False, indent=1)
               + ("\n\n附上成品照片，請自己看。" if use else "\n\n（你看不到照片，請依 Claude 的照片觀察判斷。）")}
        if use:
            msg["images"] = [base64.b64encode(Path(p).read_bytes()).decode() for p in imgs]
        return {"stream": False, "format": QWEN_OPINION_SCHEMA, "options": {"temperature": 0.2},
                "messages": [{"role": "system", "content": system}, msg]}

    try:
        data_, ep = llm_.chat("slice", build, timeout=timeout, want_images=bool(imgs))
        raw = (data_.get("message") or {}).get("content", "")
        op = json.loads(raw if raw.strip().startswith("{") else re.search(r"\{.*\}", raw, re.S).group(0))
    except Exception as e:
        raise StepError(f"Qwen 判斷失敗：{e}")
    return {"agree_with_claude": bool(op.get("agree_with_claude")), "diagnosis": [str(x) for x in op.get("diagnosis") or []],
            "changes": [c for c in op.get("changes") or [] if isinstance(c, dict)], "comments": str(op.get("comments") or ""),
            "saw_photos": seen.get("images", False), "model": ep["model"], "role": ep["role"]}, seen.get("images", False)
