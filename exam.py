"""切片考題：用固定的題目反覆考 Qwen，確認 lessons.md 的規則真的讓它變好。

題目 = 模型 + 要求 + 標準答案（內建，或從 Claude 審查過的模型加入）。一次考試每題跑 3 次，走跟正式切片
第一輪一樣的提示和 PrusaSlicer，但用標準答案評分，不花 Claude 額度。考完可以請 Claude 依錯題改規則，
用新規則重考、跟原本比較，由使用者決定要不要採用。這個模組不會開印，也不會把 G-code 放進排隊。
"""
import contextlib
import json
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from flask import abort, jsonify, request, send_file

import errlog
import examset
import llm
import qwenflow
import stltools
import tracing

SCHEMA = """
CREATE TABLE IF NOT EXISTS exam_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, title TEXT, notes TEXT, feedback TEXT, author TEXT, why TEXT,
  builtin TEXT, model_id INTEGER, spool TEXT, geometry TEXT, ref TEXT, enabled INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS exam_runs (
  id INTEGER PRIMARY KEY, created_at TEXT, finished_at TEXT,
  status TEXT DEFAULT 'pending',      -- pending / running / done / stopped / failed
  stage TEXT, error TEXT,
  kind TEXT,                          -- current（目前規則）/ none（不帶規則）/ candidate（Claude 改的規則）
  lessons TEXT, origin_lessons TEXT, base_run INTEGER, item_ids TEXT, trials INTEGER, model TEXT,
  proposal TEXT, decision TEXT);      -- decision：adopted / rejected
CREATE TABLE IF NOT EXISTS exam_trials (
  id INTEGER PRIMARY KEY, run_id INTEGER, item_id INTEGER, n INTEGER, at TEXT, seconds REAL,
  params TEXT, slice TEXT, error TEXT, UNIQUE(run_id, item_id, n));
"""
TRIALS = 3
LABELS = {"orientation": "擺放方向", "supports": "支撐", "brim": "Brim", "layer_height": "層高", "infill_percent": "填充",
          "perimeters": "外牆圈數", "material": "材質", "nozzle_temp": "噴頭溫度", "bed_temp": "熱床溫度", "slice": "切片", "answer": "回答格式"}
TOLERANCE = {"layer_height": 0.04, "infill_percent": 10, "perimeters": 1, "nozzle_temp": 10, "bed_temp": 10}
RANGES = {"layer_height": (0.08, 0.28), "infill_percent": (0, 100), "perimeters": (1, 8), "nozzle_temp": (150, 320),
          "bed_temp": (0, 120)}
SUPPORTS = {"none": "不用", "buildplate": "只從平台長", "everywhere": "任何地方"}


class Stopped(Exception):
    pass


# ------------------------------------------------------------------ 評分
def score(ref, params, sl, error=None):
    """逐項比對標準答案，回傳 [{key, label, ok, want, got}]。標準答案是 None 的項目不考。"""
    if error or not params:
        return [{"key": "answer", "label": LABELS["answer"], "ok": False, "want": "可以用的參數", "got": error or "沒有回答"}]
    out = []

    def add(key, ok, want, got):
        out.append({"key": key, "label": LABELS[key], "ok": bool(ok), "want": want, "got": got})
    add("orientation", params["orientation"] in ref["orientation"], " 或 ".join(ref["orientation"]), params["orientation"])
    add("supports", params["supports"] in ref["supports"], " 或 ".join(SUPPORTS[s] for s in ref["supports"]),
        SUPPORTS[params["supports"]])
    if ref.get("brim") is not None:
        add("brim", (params["brim_mm"] > 0) == ref["brim"], "要加" if ref["brim"] else "不用", f"{params['brim_mm']:g} mm")
    for k, tol in TOLERANCE.items():
        if ref.get(k) is not None:
            got = params.get(k)
            add(k, got is not None and abs(got - ref[k]) <= tol + 1e-6, f"{ref[k]:g} ± {tol:g}", "沒給" if got is None else f"{got:g}")
    if ref.get("material"):
        add("material", params["material"] == ref["material"], ref["material"], params["material"])
    add("slice", sl and sl.get("ok"), "成功", "成功" if sl and sl.get("ok") else "失敗：" + str((sl or {}).get("error") or "")[-200:])
    return out


def same_orientations(geo, name):
    """幾何上跟這個方向一樣好的方向（對稱的模型翻面也算對）：貼床、懸空、高度都差不到 2%。"""
    if len(geo) != 1:
        return [name]
    os_ = {o["orientation"]: o for o in next(iter(geo.values()))["orientations"]}
    me = os_[name]

    def near(a, b):
        return abs(a - b) <= max(0.02 * max(abs(a), abs(b)), 0.5)
    return [n for n, o in os_.items() if all(near(o[k], me[k]) for k in ("bed_contact_mm2", "overhang_mm2", "height_mm"))]


def ref_from_model(m, geo):
    """從切好、審查過的模型取出標準答案。Claude 接手的模型只有 result.settings，從文字和切片參數讀回來。"""
    rounds = json.loads(m["rounds"] or "[]")
    passed = [r for r in rounds if r.get("by") == "qwen" and (r.get("review") or {}).get("pass")]
    if passed and not m["takeover"]:
        p = passed[-1]["params"]
        orientation, supports = p["orientation"], p["supports"]
        vals = {k: p.get(k) for k in ("layer_height", "infill_percent", "perimeters", "nozzle_temp", "bed_temp", "material")}
        brim = p["brim_mm"]
    else:
        st = (json.loads(m["result"] or "{}")).get("settings") or {}
        args = str(st.get("extra_args") or "").replace("=", " ").split()
        rot = " ".join(f"{a} {float(b):g}" for a, b in zip(args, args[1:]) if a.startswith("--rotate"))
        orientation = next((n for n, (_, flag) in stltools.ORIENTS.items() if flag == rot), None)
        if orientation is None:
            raise ValueError("這個模型的擺放角度不在六個基本方向裡，沒辦法當考題")
        if "--support-material-buildplate-only" in args:
            supports = "buildplate"
        elif "--support-material" in args:
            supports = "everywhere"
        else:
            supports = "none"

        def num(k):
            try:
                return float(str(st.get(k)).strip().rstrip("%"))
            except ValueError:
                return None
        vals = {"layer_height": num("layer_height"), "infill_percent": num("infill"), "perimeters": num("perimeters"),
                "nozzle_temp": num("nozzle_temp"), "bed_temp": num("bed_temp"), "material": st.get("material")}
        brim = num("brim_mm")
    if vals["material"] not in qwenflow.MATERIAL_PRESETS:
        vals["material"] = None
    return {"orientation": same_orientations(geo, orientation), "supports": [supports],
            "brim": None if brim is None else brim > 0, **vals}


def clean_ref(d):
    """檢查網站送來的標準答案。"""
    ori = [o for o in d.get("orientation") or [] if o in qwenflow.ORIENT_NAMES]
    sup = [s for s in d.get("supports") or [] if s in SUPPORTS]
    if not ori or not sup:
        raise ValueError("擺放方向和支撐至少要各選一個")
    out = {"orientation": ori, "supports": sup, "brim": d.get("brim") if isinstance(d.get("brim"), bool) else None,
           "material": d.get("material") if d.get("material") in qwenflow.MATERIAL_PRESETS else None}
    for k, (lo, hi) in RANGES.items():
        v = d.get(k)
        if v in (None, ""):
            out[k] = None
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{LABELS[k]}要填數字")
        if not lo <= v <= hi:
            raise ValueError(f"{LABELS[k]}要在 {lo:g} 到 {hi:g} 之間")
        out[k] = v
    return out


# ------------------------------------------------------------------ 請 Claude 改規則
PROPOSE_PROMPT = """你在訓練一個本地模型（Qwen）替 Creality Ender-3 S1（0.4 mm 噴嘴）決定切片參數。它每次都會看到「固定說明」和「規則清單」。
下面是它用目前的規則清單考試的結果：每一題跑好幾次，列出答錯的項目、標準答案和它自己寫的理由。

請找出它為什麼會答錯，修改規則清單，讓它下次遇到「同類的模型」也會答對：
1. 規則要通用、具體、可以直接執行，最好寫成「看到什麼數字或要求，就怎麼選」，引用它看得到的欄位（bed_contact_mm2、overhang_mm2、height_mm、使用者要求）。
2. 不可以提到題目名稱、檔名或某一題的尺寸，也不要把答案背下來。之後印的是別的模型。
3. 跟錯題無關、沒有問題的規則照原文保留；互相矛盾或害它答錯的規則要改寫或刪掉。
4. 不要重複「固定說明」已經寫清楚的事，除非它一直沒照做，那就寫得更明確。
5. 如果你覺得是標準答案不合理，不要為它寫規則，在 summary 說明是哪一題、為什麼。
6. 最多 {max_items} 條，總長度不超過約 {max_bytes} 位元組，每條一句，用繁體中文。

輸出 JSON：rules（完整的新規則清單，包含保留的）、removed（刪掉或改寫的舊規則與原因）、summary（一兩句話：主要錯在哪裡、改了什麼）。

資料：
"""


def propose_rules(claude_bin, payload, max_items, max_bytes, budget=0.5, timeout=280, model=""):
    prompt = PROPOSE_PROMPT.format(max_items=max_items, max_bytes=max_bytes) + json.dumps(payload, ensure_ascii=False, indent=1)
    cmd = [claude_bin, "-p", prompt, "--output-format", "json", "--json-schema", json.dumps(qwenflow.CURATE_SCHEMA),
           "--permission-mode", "dontAsk", "--max-budget-usd", str(budget)]
    if model:
        cmd += ["--model", model]
    try:
        p = llm.run_claude(cmd, "exam", capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError, IndexError) as e:
        raise qwenflow.StepError(f"Claude 改規則失敗：{e}")
    if out.get("is_error") or "structured_output" not in out:
        raise qwenflow.StepError("Claude 改規則失敗：" + str(out.get("result", ""))[:300])
    so = out["structured_output"]
    rules = [r.strip() for r in so.get("rules") or [] if r.strip()]
    while rules and qwenflow.over_limit(qwenflow.render_lessons(rules), max_items, max_bytes):
        rules.pop()
    if not rules:
        raise qwenflow.StepError("Claude 沒有給出新規則")
    return rules, {"summary": so.get("summary") or "", "removed": so.get("removed") or [],
                   "cost_usd": out.get("total_cost_usd") or 0}


class Exam:
    def __init__(self, app, connect, now, data_dir, flow):
        self.app, self.connect, self.now, self.flow = app, connect, now, flow
        self.root = Path(data_dir) / "exam"
        self.root.mkdir(parents=True, exist_ok=True)
        self.wake = threading.Event()
        self.lock = threading.Lock()         # 同時只准一個「開始考試／改規則」
        with connect() as con:
            con.executescript(SCHEMA)
            # 網站重啟時考到一半的，從還沒考的地方接著考
            con.execute("UPDATE exam_runs SET status='pending', stage='網站重新啟動，接著考' WHERE status='running'")
        self._routes()

    # ------------------------------------------------------------ 資料庫
    def _q(self, sql, args=(), write=False):
        con = self.connect()
        try:
            cur = con.execute(sql, args)
            if write:
                con.commit()
                return cur.lastrowid
            return [dict(r) for r in cur.fetchall()]
        finally:
            con.close()

    def _one(self, sql, args=()):
        r = self._q(sql, args)
        return r[0] if r else None

    def _run_update(self, rid, **kw):
        self._q(f"UPDATE exam_runs SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), rid), write=True)

    def items(self):
        out = self._q("SELECT * FROM exam_items WHERE geometry IS NOT NULL ORDER BY id")
        for i in out:
            for k in ("spool", "geometry", "ref"):
                i[k] = json.loads(i[k]) if i[k] else None
        return out

    # ------------------------------------------------------------ 題目
    def _add(self, stls, preview=None, **kw):
        """stls：[(檔名, 寫檔函式)]。先寫檔、算幾何，成功才留在資料庫。"""
        iid = self._q("INSERT INTO exam_items(created_at, enabled) VALUES(?, 0)", (self.now(),), write=True)
        d = self.root / str(iid)
        try:
            (d / "stl").mkdir(parents=True)
            for name, write in stls:
                write(d / "stl" / name)
            paths = sorted((d / "stl").glob("*.stl"))
            geo = qwenflow.geometry(paths)
            ref = kw.pop("ref")
            ref = ref(geo) if callable(ref) else ref
            if preview:
                shutil.copy2(preview, d / "preview.svg")
            else:
                stltools.preview(stltools.read_stl(paths[0]), d / "preview.svg")
            vals = {**kw, "geometry": json.dumps(geo, ensure_ascii=False), "ref": json.dumps(ref, ensure_ascii=False), "enabled": 1}
            self._q(f"UPDATE exam_items SET {', '.join(k + '=?' for k in vals)} WHERE id=?", (*vals.values(), iid), write=True)
        except Exception:
            self._q("DELETE FROM exam_items WHERE id=?", (iid,), write=True)
            shutil.rmtree(d, ignore_errors=True)
            raise
        return iid

    def add_builtin(self):
        have = {i["builtin"] for i in self.items()}
        ids = []
        for b in examset.BUILTIN:
            if b["key"] not in have:
                ids.append(self._add([(b["key"] + ".stl", lambda p, b=b: examset.write_stl(b["mesh"](), p))],
                                     title=b["title"], notes=b["notes"], why=b["why"], builtin=b["key"], ref=b["ref"],
                                     spool=json.dumps(b["spool"], ensure_ascii=False) if b.get("spool") else None))
        return ids

    def add_model(self, mid):
        m = self._one("SELECT * FROM models WHERE id=?", (mid,))
        if not m or m["status"] not in ("review", "confirmed"):
            raise ValueError("只有切好、審查過的模型可以當考題")
        if self._one("SELECT id FROM exam_items WHERE model_id=?", (mid,)):
            raise ValueError("這個模型已經是考題了")
        work = self.flow.work_root / str(mid)
        oriented = Path((json.loads(m["result"] or "{}").get("preview_stl")) or "").name
        stls = [p for p in sorted((work / "stl").glob("*.stl")) if not p.stem.endswith("_oriented") and p.name != oriented]
        if not stls:
            raise ValueError("找不到這個模型的 STL 檔")
        author = (work / "author_notes.txt").read_text()[:4000] if (work / "author_notes.txt").exists() else ""
        spool = self.flow.spool(m.get("spool_id"))
        reasons = json.loads(m["result"] or "{}").get("reasons") or []
        return self._add([(p.name, lambda d, p=p: shutil.copy2(p, d)) for p in stls],
                         preview=work / "preview.svg" if (work / "preview.svg").exists() else None,
                         title=m["title"] or m["name"], notes=m["notes"] or "", feedback=m["feedback"] or "", author=author,
                         why="；".join(reasons[:3]), model_id=mid, ref=lambda geo: ref_from_model(m, geo),
                         spool=json.dumps(spool, ensure_ascii=False) if spool else None)

    # ------------------------------------------------------------ 考試
    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            r = self._one("SELECT id FROM exam_runs WHERE status='pending' ORDER BY id LIMIT 1")
            if r:
                self.process(r["id"])

    def _busy(self):
        return self._one("SELECT id FROM exam_runs WHERE status IN ('pending','running')")

    def create_run(self, kind, lessons, item_ids, **kw):
        if self._busy():
            raise ValueError("已經有一場考試在進行")
        vals = {"created_at": self.now(), "status": "pending", "stage": "準備中", "kind": kind, "lessons": lessons,
                "item_ids": json.dumps(item_ids), "trials": TRIALS, **kw}
        rid = self._q(f"INSERT INTO exam_runs({', '.join(vals)}) VALUES({', '.join('?' * len(vals))})",
                      tuple(vals.values()), write=True)
        self.wake.set()
        return rid

    def _checkpoint(self, rid):
        """使用者按了停止就停；有新模型在切片時先讓它用顯示卡。"""
        while True:
            if self._one("SELECT status FROM exam_runs WHERE id=?", (rid,))["status"] != "running":
                raise Stopped()
            if not self._one("SELECT id FROM models WHERE status IN ('pending','running') LIMIT 1"):
                return
            self._run_update(rid, stage="先讓新模型切片，切完接著考")
            time.sleep(3)

    def process(self, rid):
        run = self._one("SELECT * FROM exam_runs WHERE id=?", (rid,))
        self._q("UPDATE exam_runs SET status='running' WHERE id=? AND status='pending'", (rid,), write=True)
        # 有「用時載入、用完卸載」功能時，整場考試期間讓模型留在顯示卡上
        holding = getattr(self.flow.llm, "holding", None)
        try:
            with holding("slice") if holding else contextlib.nullcontext():
                self._trials(rid, run)
            status, error = "done", None
        except Stopped:
            status, error = "stopped", None
        except Exception as e:
            if not isinstance(e, qwenflow.StepError):
                self.app.logger.exception("exam %s", rid)
            status, error = "failed", str(e)
            errlog.report("切片考題", f"第 {rid} 場考試中斷：{e}")
        self._run_update(rid, status=status, error=error, stage=None, finished_at=self.now())
        tracing.flush()

    def _trials(self, rid, run):
        items = {i["id"]: i for i in self.items()}
        ids = [i for i in json.loads(run["item_ids"]) if i in items]
        done = {(t["item_id"], t["n"]) for t in self._q("SELECT item_id, n FROM exam_trials WHERE run_id=?", (rid,))}
        sliced = {}          # 同一題給了一樣的參數就不用再切一次
        for iid in ids:
            it = items[iid]
            for n in range(1, run["trials"] + 1):
                if (iid, n) in done:
                    continue
                self._checkpoint(rid)
                self._run_update(rid, stage=f"{it['title']}：第 {n}/{run['trials']} 次")
                self._trial(rid, run, it, n, sliced)

    def _trial(self, rid, run, it, n, sliced):
        t0 = time.time()
        info = qwenflow.request_info(it["geometry"], notes=it["notes"], feedback=it["feedback"], author=it["author"],
                                     spool=it["spool"])
        params = sl = error = None
        with tracing.trace("slice_exam", session_id=f"exam-{rid}", tags=["exam", run["kind"]], input=info,
                           metadata={"run": rid, "item": it["title"], "n": n}) as tr:
            try:
                params, _, ep = qwenflow.ask_qwen(self.flow.llm, run["lessons"], info, [])
            except (qwenflow.StepError, ValueError, AttributeError) as e:
                if isinstance(e.__context__, llm.AllFailed):
                    raise                       # 連不上不是答錯，整場中斷
                error = f"回傳的不是可以用的 JSON（{str(e)[:100]}）"
            else:
                if ep["role"] != "primary":     # 換了模型，成績就不能比
                    raise qwenflow.StepError(f"主要切片模型連不上，回答的是備援 {ep['model']}，成績不能混在一起")
                self._run_update(rid, model=ep["model"])
                params = qwenflow.apply_filament(params, it["spool"])
                key = (it["id"], params["material"], *qwenflow.slicer_args(params))
                if key not in sliced:
                    sliced[key] = self._slice(it, params)
                sl = sliced[key]
            checks = score(it["ref"], params, sl, error)
            tr.update(output={"params": params, "wrong": [c for c in checks if not c["ok"]]})
        self._q("INSERT OR REPLACE INTO exam_trials(run_id,item_id,n,at,seconds,params,slice,error) VALUES(?,?,?,?,?,?,?,?)",
                (rid, it["id"], n, self.now(), round(time.time() - t0, 1),
                 json.dumps(params, ensure_ascii=False) if params else None,
                 json.dumps(sl, ensure_ascii=False) if sl else None, error), write=True)

    def _slice(self, it, params):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:      # G-code 只用來確認切得出來，看完就丟
            work = Path(tmp)
            (work / "stl").mkdir()
            try:
                sl = qwenflow.slice_model(work, sorted((self.root / str(it["id"]) / "stl").glob("*.stl")), params,
                                          self.flow.ensure_profile(params["material"]), self.flow.parse_gcode_meta)
            except subprocess.TimeoutExpired:
                sl = {"ok": False, "error": "PrusaSlicer 逾時"}
        return {k: sl.get(k) for k in ("ok", "error", "grams", "seconds", "warnings")}

    # ------------------------------------------------------------ 成績
    def graded(self, rid, items):
        """用目前的標準答案評分（改了答案，舊成績跟著重算，前後才能比）。題目刪掉的不算。"""
        out = []
        for t in self._q("SELECT * FROM exam_trials WHERE run_id=? ORDER BY item_id, n", (rid,)):
            if t["item_id"] not in items:
                continue
            t["params"] = json.loads(t["params"]) if t["params"] else None
            t["slice"] = json.loads(t["slice"]) if t["slice"] else None
            t["checks"] = score(items[t["item_id"]]["ref"], t["params"], t["slice"], t["error"])
            t["ok"] = all(c["ok"] for c in t["checks"])
            out.append(t)
        return out

    def summary(self, run, items):
        trials = self.graded(run["id"], items)
        by_item, fields = {}, {}
        for t in trials:
            b = by_item.setdefault(t["item_id"], {"ok": 0, "done": 0})
            b["done"] += 1
            b["ok"] += t["ok"]
            for c in t["checks"]:
                f = fields.setdefault(c["key"], {"label": LABELS[c["key"]], "ok": 0, "total": 0})
                f["total"] += 1
                f["ok"] += c["ok"]
        n_items = len([i for i in json.loads(run["item_ids"]) if i in items])
        return {**{k: run[k] for k in ("id", "created_at", "finished_at", "status", "stage", "error", "kind", "base_run",
                                       "trials", "model", "decision")},
                "rules": len(qwenflow.lesson_rules(run["lessons"] or "")), "ok": sum(t["ok"] for t in trials),
                "done": len(trials), "total": n_items * run["trials"], "items": by_item, "fields": fields,
                "avg_seconds": round(sum(t["seconds"] or 0 for t in trials) / len(trials), 1) if trials else None}

    # ------------------------------------------------------------ 改規則、採用
    def propose(self, rid):
        run = self._one("SELECT * FROM exam_runs WHERE id=?", (rid,))
        if not run or run["status"] != "done":
            raise ValueError("要考完一整場才能改規則")
        if self._busy():
            raise ValueError("已經有一場考試在進行")
        if run["kind"] == "none":
            raise ValueError("「不帶規則」是對照用的，請用目前規則的考試來改")
        items = {i["id"]: i for i in self.items()}
        wrong = {}
        for t in self.graded(rid, items):
            if not t["ok"]:
                it = items[t["item_id"]]
                w = wrong.setdefault(it["id"], {
                    "使用者要求": it["notes"], "使用者調整意見": it["feedback"] or "", "模型幾何": it["geometry"],
                    "為什麼標準答案是這樣": it["why"] or "", "跑了幾次": run["trials"], "答錯的那幾次": []})
                w["答錯的那幾次"].append({"錯的項目": [{"項目": c["label"], "標準答案": c["want"], "它的回答": c["got"]}
                                             for c in t["checks"] if not c["ok"]],
                                  "它寫的理由": (t["params"] or {}).get("reasons")})
        if not wrong:
            raise ValueError("這場全部答對，不用改規則")
        st = self.flow.settings()
        old = qwenflow.lesson_rules(run["lessons"] or "")
        rules, prop = propose_rules(self.flow.claude_bin(), {
            "固定說明": qwenflow.QWEN_SYSTEM, "目前的規則清單": old, "錯題": list(wrong.values())},
            int(st["lessons_max_items"]), int(st["lessons_max_bytes"]), model=self.flow.claude_model())
        return self.create_run("candidate", qwenflow.render_lessons(rules), [i for i in json.loads(run["item_ids"]) if i in items],
                               base_run=rid, proposal=json.dumps(prop, ensure_ascii=False),
                               origin_lessons=run["origin_lessons"] if run["kind"] == "candidate" else run["lessons"])

    def adopt(self, rid):
        run = self._one("SELECT * FROM exam_runs WHERE id=?", (rid,))
        if not run or run["kind"] != "candidate" or run["status"] != "done" or run["decision"]:
            raise ValueError("這組規則目前不能採用")
        prop = json.loads(run["proposal"] or "{}")
        before = qwenflow.read_lessons(self.flow.lessons_path)
        # 考試期間正式切片又學到的規則要留著，不能被蓋掉
        origin = set(qwenflow.lesson_rules(run["origin_lessons"] or ""))
        rules = qwenflow.lesson_rules(run["lessons"])
        newer = [r for r in qwenflow.lesson_rules(before) if r not in origin and r not in rules]
        self.flow.replace_lessons("切片考題", rules + newer, prop.get("removed") or [], prop.get("summary") or "",
                                  prop.get("cost_usd") or 0)
        self._run_update(rid, decision="adopted")
        return {"rules": len(rules) + len(newer), "kept_newer": len(newer)}

    # ------------------------------------------------------------ routes
    def _routes(self):
        app = self.app

        def body():
            return request.get_json(silent=True) or {}

        @app.get("/api/exam")
        def exam_get():
            items = self.items()
            by_id = {i["id"]: i for i in items}
            runs = [self.summary(r, by_id) for r in self._q("SELECT * FROM exam_runs ORDER BY id DESC LIMIT 20")]
            used = {i["model_id"] for i in items}
            models = [m for m in self._q("SELECT id, title, name FROM models WHERE status IN ('review','confirmed')"
                                         " ORDER BY id DESC LIMIT 50") if m["id"] not in used]
            for i in items:
                i["size_mm"] = [g["size_mm"] for g in i.pop("geometry").values()]
                i["spool"] = qwenflow.filament_info(i["spool"])
                i.pop("author")
            missing = len(examset.BUILTIN) - sum(1 for i in items if i["builtin"])
            return jsonify(items=items, runs=runs, models=models, builtin_missing=missing, trials=TRIALS,
                           orientations=qwenflow.ORIENT_NAMES, supports=list(SUPPORTS.items()))

        @app.post("/api/exam/items")
        def exam_add():
            d = body()
            try:
                ids = self.add_builtin() if d.get("builtin") else [self.add_model(int(d.get("model_id") or 0))]
            except ValueError as e:
                return jsonify(error=str(e)), 400
            return jsonify(ok=True, ids=ids)

        @app.patch("/api/exam/items/<int:iid>")
        def exam_edit(iid):
            d, vals = body(), {}
            try:
                if "ref" in d:
                    vals["ref"] = json.dumps(clean_ref(d["ref"] or {}), ensure_ascii=False)
            except ValueError as e:
                return jsonify(error=str(e)), 400
            if "enabled" in d:
                vals["enabled"] = 1 if d["enabled"] else 0
            if vals:
                self._q(f"UPDATE exam_items SET {', '.join(k + '=?' for k in vals)} WHERE id=?", (*vals.values(), iid), write=True)
            return jsonify(ok=True)

        @app.delete("/api/exam/items/<int:iid>")
        def exam_del(iid):
            if self._busy():
                return jsonify(error="考試進行中，考完或停止後才能刪題目"), 409
            self._q("DELETE FROM exam_items WHERE id=?", (iid,), write=True)
            self._q("DELETE FROM exam_trials WHERE item_id=?", (iid,), write=True)
            shutil.rmtree(self.root / str(iid), ignore_errors=True)
            return jsonify(ok=True)

        @app.get("/exam/<int:iid>/preview.svg")
        def exam_preview(iid):
            p = self.root / str(iid) / "preview.svg"
            if not p.exists():
                abort(404)
            return send_file(p, mimetype="image/svg+xml")

        @app.post("/api/exam/runs")
        def exam_start():
            kind = body().get("kind", "current")
            if kind not in ("current", "none"):
                return jsonify(error="只能考目前規則或不帶規則"), 400
            ids = [i["id"] for i in self.items() if i["enabled"]]
            if not ids:
                return jsonify(error="還沒有要考的題目，先加入考題"), 400
            with self.lock:
                try:
                    rid = self.create_run(kind, qwenflow.read_lessons(self.flow.lessons_path) if kind == "current" else "", ids)
                except ValueError as e:
                    return jsonify(error=str(e)), 409
            return jsonify(ok=True, id=rid)

        @app.get("/api/exam/runs/<int:rid>")
        def exam_run(rid):
            run = self._one("SELECT * FROM exam_runs WHERE id=?", (rid,))
            if not run:
                abort(404)
            items = {i["id"]: i for i in self.items()}
            trials = [{k: t[k] for k in ("item_id", "n", "ok", "checks", "seconds", "error")}
                      | {"reasons": (t["params"] or {}).get("reasons") or []} for t in self.graded(rid, items)]
            origin = qwenflow.lesson_rules(run["origin_lessons"] or "")
            rules = qwenflow.lesson_rules(run["lessons"] or "")
            return jsonify(trials=trials, rules=rules, proposal=json.loads(run["proposal"]) if run["proposal"] else None,
                           added=[r for r in rules if r not in origin] if run["kind"] == "candidate" else [],
                           dropped=[r for r in origin if r not in rules] if run["kind"] == "candidate" else [])

        @app.post("/api/exam/runs/<int:rid>/<action>")
        def exam_action(rid, action):
            try:
                if action == "stop":
                    self._q("UPDATE exam_runs SET status='stopped', stage=NULL, finished_at=? WHERE id=?"
                            " AND status IN ('pending','running')", (self.now(), rid), write=True)
                    return jsonify(ok=True)
                if action == "propose":
                    if not self.lock.acquire(blocking=False):
                        raise ValueError("Claude 正在改規則")
                    try:
                        return jsonify(ok=True, id=self.propose(rid))
                    finally:
                        self.lock.release()
                if action == "adopt":
                    return jsonify(ok=True, **self.adopt(rid))
                if action == "reject":
                    self._q("UPDATE exam_runs SET decision='rejected' WHERE id=? AND kind='candidate' AND decision IS NULL",
                            (rid,), write=True)
                    return jsonify(ok=True)
            except ValueError as e:
                return jsonify(error=str(e)), 409
            except qwenflow.StepError as e:
                return jsonify(error=str(e)), 502
            abort(404)
