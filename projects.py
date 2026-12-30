"""列印專案：同一個模型的每一次切片和列印都歸在同一個專案下。

- 每次切好（等你確認的那一份）就是專案的一個版本。
- 印完可以上傳成品照片、寫回饋；排隊清單裡「記錄結果」也會自動寫進對應版本。
- 要再印時，Claude 會看上一版的參數、照片和回饋，提出修正建議，你可以在網站上回覆討論；
  確認後用修正內容切出新版本（照樣經過 Qwen／Claude 審查流程，照樣要你確認才列印）。
- 回饋整理出的通用規則會寫進 lessons.md，也會成為「使用建議」的資料。
"""
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from flask import abort, jsonify, request, send_file
from werkzeug.utils import secure_filename

import llm
import tracing
import qwenflow

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY, title TEXT, category TEXT, folder TEXT, created_at TEXT, updated_at TEXT,
  proposal TEXT, proposal_status TEXT DEFAULT 'none', proposal_error TEXT, discussion TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS project_feedback (
  id INTEGER PRIMARY KEY, project_id INTEGER, model_id INTEGER, result TEXT, notes TEXT,
  photos TEXT DEFAULT '[]', created_at TEXT, source TEXT);
"""
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic")

PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "photo_observations": {"type": "array", "items": {"type": "string"}},
        "diagnosis": {"type": "array", "items": {"type": "string"}},
        "changes": {"type": "array", "items": {"type": "object", "properties": {
            "item": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"},
            "reason": {"type": "string"}}, "required": ["item", "to", "reason"]}},
        "questions": {"type": "array", "items": {"type": "string"}},
        "lessons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "photo_observations", "diagnosis", "changes", "questions", "lessons"],
}

PROPOSAL_PROMPT = """你是資深 3D 列印工程師。使用者用 Creality Ender-3 S1（0.4 mm 噴嘴）印了下面這個模型，結果不如預期，想再印一次。
請根據每一版的切片參數、使用者的回饋、photos/ 資料夾裡的成品照片，以及列印過程中攝影機拍的照片（camera/ 資料夾，「攝影機紀錄」列出路徑；請用 Read 工具打開照片仔細看），診斷問題並提出下一版的修正。

- photo_observations：每張照片看到什麼，寫得具體到別人不看照片也能理解（例如「左前角第一層翹起約 2 mm」「懸空處有明顯下垂和拉絲」）。這段會交給看不到照片的模型參考。
- diagnosis：從照片和回饋看出的問題與可能原因，一條一句（例如「第一層邊角翹起，貼床面積太小且沒有 Brim」）。
- changes：下一版要改的參數，item 用「擺放方向、層高、填充、外牆圈數、支撐、Brim、材質、溫度、其他」這類名稱，寫出從什麼改成什麼、為什麼。
  機器本身的問題（例如平台不平、噴嘴堵塞、耗材受潮）不是切片參數，請放在 diagnosis，並在 changes 用 item「其他」提醒使用者先處理。
- questions：如果資訊不夠，要問使用者的問題（沒有就空陣列）。
- lessons：可以套用到其他模型的通用規則（沒有就空陣列，不要寫只適用這個模型的事）。
- summary：一句話總結。
全部用繁體中文。

資料：
"""


class Projects:
    def __init__(self, app, connect, now, data_dir, flow):
        self.app, self.connect, self.now, self.flow = app, connect, now, flow
        self.root = Path(data_dir) / "projects"
        self.root.mkdir(parents=True, exist_ok=True)
        with connect() as con:
            con.executescript(SCHEMA)
            for table, col, typ in (("models", "project_id", "INTEGER"), ("models", "version", "INTEGER"),
                                    ("jobs", "model_id", "INTEGER")):
                if col not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            con.execute("UPDATE projects SET proposal_status='failed', proposal_error='伺服器重新啟動，請重新分析'"
                        " WHERE proposal_status='analysing'")
        self.camera = None          # app 建立攝影機模組後設定
        flow.on_ready = self.attach
        flow.dest_for = self.dest_for
        self._routes()

    # ------------------------------------------------------------ helpers
    def _q(self, sql, args=(), one=False, write=False):
        con = self.connect()
        try:
            cur = con.execute(sql, args)
            if write:
                con.commit()
                return cur.lastrowid
            rows = [dict(r) for r in cur.fetchall()]
            return (rows[0] if rows else None) if one else rows
        finally:
            con.close()

    def dest_for(self, mid, category, name, library):
        """切片結果的存放位置：第一版放在 <分類>/<名稱>/，之後的版本放在專案資料夾的 v2、v3…"""
        m = self._q("SELECT project_id FROM models WHERE id=?", (mid,), one=True)
        if m and m["project_id"]:
            p = self._q("SELECT folder FROM projects WHERE id=?", (m["project_id"],), one=True)
            n = self._q("SELECT COALESCE(MAX(version),0)+1 AS n FROM models WHERE project_id=? AND id!=?",
                        (m["project_id"], mid), one=True)["n"]
            if p and p["folder"]:
                return Path(p["folder"]) / f"v{n}"
        return None

    def attach(self, mid):
        """模型切好時呼叫：沒有專案就開一個，有的話編成下一個版本。"""
        m = self._q("SELECT * FROM models WHERE id=?", (mid,), one=True)
        if not m["project_id"]:
            pid = self._q("INSERT INTO projects(title,category,folder,created_at,updated_at) VALUES(?,?,?,?,?)",
                          (m["title"], m["category"], m["folder"], self.now(), self.now()), write=True)
            self._q("UPDATE models SET project_id=?, version=1 WHERE id=?", (pid, mid), write=True)
        else:
            if not m["version"]:
                n = self._q("SELECT COALESCE(MAX(version),0)+1 AS n FROM models WHERE project_id=?",
                            (m["project_id"],), one=True)["n"]
                self._q("UPDATE models SET version=? WHERE id=?", (n, mid), write=True)
            self._q("UPDATE projects SET updated_at=?, proposal_status='used' WHERE id=?",
                    (self.now(), m["project_id"]), write=True)

    def record_print(self, model_id, result, notes):
        """排隊清單記錄結果時呼叫，自動寫進專案回饋。"""
        m = self._q("SELECT project_id FROM models WHERE id=?", (model_id,), one=True)
        if not m or not m["project_id"]:
            return
        self._q("INSERT INTO project_feedback(project_id,model_id,result,notes,created_at,source) VALUES(?,?,?,?,?,?)",
                (m["project_id"], model_id, result, notes, self.now(), "列印紀錄"), write=True)
        self._q("UPDATE projects SET updated_at=? WHERE id=?", (self.now(), m["project_id"]), write=True)

    def feedback_for_tips(self):
        rows = self._q("SELECT p.title, f.result, f.notes FROM project_feedback f JOIN projects p ON p.id=f.project_id"
                       " ORDER BY f.id DESC LIMIT 60")
        props = self._q("SELECT title, proposal FROM projects WHERE proposal IS NOT NULL ORDER BY updated_at DESC LIMIT 20")
        diag = []
        for p in props:
            diag += [f"{p['title']}：{d}" for d in (json.loads(p["proposal"]).get("diagnosis") or [])]
        return {"專案回饋": rows, "照片與回饋診斷出的問題": diag[:40]}

    def project_detail(self, pid):
        p = self._q("SELECT * FROM projects WHERE id=?", (pid,), one=True)
        if not p:
            return None
        p["proposal"] = json.loads(p["proposal"]) if p["proposal"] else None
        p["discussion"] = json.loads(p["discussion"] or "[]")
        versions = self._q("SELECT id, version, status, created_at, title, folder, result, est_grams, est_seconds,"
                           " pipeline, takeover, feedback, notes FROM models WHERE project_id=? ORDER BY version, id", (pid,))
        fbs = self._q("SELECT * FROM project_feedback WHERE project_id=? ORDER BY id", (pid,))
        for f in fbs:
            f["photos"] = json.loads(f["photos"] or "[]")
        for v in versions:
            r = json.loads(v.pop("result") or "null") or {}
            v["settings"] = r.get("settings") or {}
            v["has_preview"] = (self.flow.work_root / str(v["id"]) / "preview.svg").exists()
            v["feedback_entries"] = [f for f in fbs if f["model_id"] == v["id"]]
            if self.camera:
                ev, media = self.camera.events_for_model(v["id"])
                v["camera"] = [{"id": e["id"], "at": e["at"], "kind": e["kind"], "alert": e["alert"],
                                "local": e["local"], "claude": e["claude"]} for e in ev]
                v["media"] = [{"id": m["id"], "kind": m["kind"], "name": Path(m["path"]).name} for m in media]
        p["versions"] = versions
        return p

    # ------------------------------------------------------------ 修正建議
    def analyse(self, pid):
        with tracing.trace("reprint_analysis", session_id=f"project-{pid}", tags=["project"],
                           metadata={"project_id": pid}):
            self._analyse(pid)
        tracing.flush()

    def _analyse(self, pid):
        p = self.project_detail(pid)
        work = self.root / str(pid)
        photos_dir = work / "photos"
        photos_dir.mkdir(parents=True, exist_ok=True)
        data = {"專案": p["title"], "分類": p["category"], "版本": [
            {"版本": v["version"], "參數": v["settings"], "預估克數": v["est_grams"], "預估秒數": v["est_seconds"],
             "當時的要求與調整意見": {"要求": v["notes"], "調整意見": v["feedback"]},
             "列印回饋": [{"結果": f["result"], "回饋": f["notes"], "照片": [f"photos/{x}" for x in f["photos"]]}
                      for f in v["feedback_entries"]],
             **(self.camera.summary_for_analysis(v["id"]) if self.camera else {})} for v in p["versions"]],
            "和使用者的討論": p["discussion"]}
        prompt = PROPOSAL_PROMPT + json.dumps(data, ensure_ascii=False, indent=1)
        cmd = [self.flow.claude_bin(), "-p", prompt, "--output-format", "json",
               "--json-schema", json.dumps(PROPOSAL_SCHEMA), "--permission-mode", "dontAsk",
               "--max-budget-usd", "1", "--allowedTools", "Read"]
        # 印壞了要從照片找原因 → 難題模型；印成功的用平常的模型
        last = next((f["result"] for v in reversed(p["versions"]) for f in reversed(v["feedback_entries"]) if f["result"]), None)
        model, fallback = self.flow.pick_model(last not in (None, "success"))
        cmd = llm.with_model(cmd, model)
        env = {k: v for k, v in os.environ.items() if not (k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") and not v)}
        try:
            out = llm.run_claude(cmd, "analyse", fallback_model=fallback, cwd=work, capture_output=True, text=True, timeout=900,
                                 stdin=subprocess.DEVNULL, env=env)
            res = json.loads(out.stdout.strip().splitlines()[-1])
            if res.get("is_error") or "structured_output" not in res:
                raise RuntimeError(str(res.get("result", ""))[:300])
            prop = res["structured_output"]
        except Exception as e:
            self._q("UPDATE projects SET proposal_status='failed', proposal_error=? WHERE id=?",
                    (f"分析失敗：{e}", pid), write=True)
            return
        prop["at"] = self.now()
        prop["model"] = llm.used_model(res, model)
        prop["added_lessons"] = qwenflow.add_lessons(self.flow.lessons_path, prop.get("lessons") or [])
        # 也請本地 Qwen 獨立判斷；看不到圖片的模型就給 Claude 對照片的文字描述
        st = self.flow.settings()
        if st["flow_pipeline"] == "qwen":
            photos = sorted(photos_dir.glob("*"))
            cam = sorted((work / "camera").glob("*/*.jpg")) if (work / "camera").exists() else []
            photos = photos + [c for c in cam if "first_layer" in c.name][-1:] + cam[-1:]
            try:
                prop["qwen"], _ = qwenflow.ask_qwen_opinion(
                    self.flow.llm, qwenflow.read_lessons(self.flow.lessons_path), data, prop, photos)
            except qwenflow.StepError as e:
                prop["qwen"] = {"error": str(e)}
        disc = p["discussion"] + [{"by": "claude", "at": self.now(), "text": prop["summary"]}]
        self._q("UPDATE projects SET proposal=?, proposal_status='ready', proposal_error=NULL, discussion=?, updated_at=?"
                " WHERE id=?", (json.dumps(prop, ensure_ascii=False), json.dumps(disc, ensure_ascii=False),
                                self.now(), pid), write=True)
        if prop["added_lessons"]:
            self.flow.maybe_curate(over_only=True)

    def start_analyse(self, pid):
        self._q("UPDATE projects SET proposal_status='analysing', proposal_error=NULL WHERE id=?", (pid,), write=True)
        threading.Thread(target=self.analyse, args=(pid,), daemon=True).start()

    def reslice(self, pid, extra):
        """照修正建議切下一版：拿上一版的模型檔當輸入，修正內容當調整意見。"""
        p = self.project_detail(pid)
        last = p["versions"][-1]
        prop = p["proposal"] or {}
        lines = ["這是同一個專案的再次列印，請依下面的修正建議和使用者回饋調整（上一版參數也附上）："]
        lines += [f"- {c['item']}：{c.get('from') or ''} → {c['to']}（{c['reason']}）" for c in prop.get("changes") or []]
        lines += [f"- 診斷：{d}" for d in prop.get("diagnosis") or []]
        lines += [f"- 照片觀察：{d}" for d in prop.get("photo_observations") or []]
        qw = prop.get("qwen") or {}
        if qw and not qw.get("error"):
            lines.append(f"- Qwen 的看法（{'同意' if qw.get('agree_with_claude') else '不完全同意'} Claude）：{qw.get('comments', '')}")
            lines += [f"- Qwen 建議：{c.get('item')} → {c.get('to')}（{c.get('reason')}）" for c in qw.get("changes") or []]
        lines += [f"- 討論（{'使用者' if d['by'] == 'user' else 'Claude'}）：{d['text']}" for d in p["discussion"][-6:]]
        if extra:
            lines.append(f"- 使用者補充：{extra}")
        lines.append("- 上一版參數：" + json.dumps(last["settings"], ensure_ascii=False))
        src_m = self._q("SELECT source_url, notes, spool_id FROM models WHERE id=?", (last["id"],), one=True)
        mid = self._q("INSERT INTO models(created_at,updated_at,source_url,notes,feedback,stage,project_id,title,category,"
                      "spool_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (self.now(), self.now(), src_m["source_url"], src_m["notes"], "\n".join(lines),
                       "排隊等待切下一版", pid, p["title"], p["category"],
                       src_m["spool_id"] or self.flow.default_spool_id()), write=True)
        src = self.flow.work_root / str(last["id"])
        inp = self.flow.work_root / str(mid) / "input"
        inp.mkdir(parents=True, exist_ok=True)
        for f in sorted((src / "stl").glob("*.stl")):
            if not f.stem.endswith("_oriented"):
                shutil.copy2(f, inp / f.name)
        if (src / "author_notes.txt").exists():
            shutil.copy2(src / "author_notes.txt", self.flow.work_root / str(mid) / "author_notes.txt")
        self._q("UPDATE projects SET proposal_status='used', updated_at=? WHERE id=?", (self.now(), pid), write=True)
        self.flow.wake.set()
        return mid

    # ------------------------------------------------------------ routes
    def _routes(self):
        app = self.app

        @app.get("/api/projects")
        def projects_list():
            rows = self._q("SELECT * FROM projects ORDER BY updated_at DESC LIMIT 100")
            for p in rows:
                vs = self._q("SELECT id, version, status FROM models WHERE project_id=? ORDER BY version", (p["id"],))
                fb = self._q("SELECT result, photos FROM project_feedback WHERE project_id=? ORDER BY id DESC", (p["id"],))
                p["versions"] = len([v for v in vs if v["version"]])
                p["slicing"] = any(v["status"] in ("pending", "running") for v in vs)
                p["last_result"] = fb[0]["result"] if fb else None
                photos = [x for f in fb for x in json.loads(f["photos"] or "[]")]
                p["cover"] = photos[0] if photos else None
                p["cover_model"] = next((v["id"] for v in reversed(vs) if v["version"]), None)
                p.pop("proposal", None)
                p.pop("discussion", None)
            return jsonify(projects=rows)

        @app.get("/api/projects/<int:pid>")
        def project_get(pid):
            p = self.project_detail(pid)
            if not p:
                abort(404)
            p["pending"] = self._q("SELECT id, status, stage, error FROM models WHERE project_id=? AND version IS NULL"
                                   " AND status NOT IN ('discarded') ORDER BY id DESC LIMIT 1", (pid,), one=True)
            return jsonify(project=p)

        @app.post("/api/projects/<int:pid>/feedback")
        def project_feedback(pid):
            """上傳照片與回饋；fid 有給就把照片加到既有那筆回饋。"""
            if not self._q("SELECT id FROM projects WHERE id=?", (pid,), one=True):
                abort(404)
            photos_dir = self.root / str(pid) / "photos"
            photos_dir.mkdir(parents=True, exist_ok=True)
            saved = []
            for f in request.files.getlist("photos"):
                if not f or not f.filename:
                    continue
                if not f.filename.lower().endswith(PHOTO_EXT):
                    return jsonify(error=f"不支援的照片格式：{f.filename}"), 400
                name = f"{int(time.time() * 1000)}_{secure_filename(f.filename) or 'photo.jpg'}"
                f.save(photos_dir / name)
                saved.append(name)
            fid = request.form.get("fid", type=int)
            model_id = request.form.get("model_id", type=int)
            if fid:
                fb = self._q("SELECT * FROM project_feedback WHERE id=? AND project_id=?", (fid, pid), one=True)
                if not fb:
                    abort(404)
                photos = json.loads(fb["photos"] or "[]") + saved
                notes = request.form.get("notes")
                self._q("UPDATE project_feedback SET photos=?, notes=COALESCE(?, notes), result=COALESCE(?, result) WHERE id=?",
                        (json.dumps(photos), notes or None, request.form.get("result") or None, fid), write=True)
                model_id = fb["model_id"]
            else:
                if not saved and not (request.form.get("notes") or "").strip():
                    return jsonify(error="請上傳照片或寫回饋"), 400
                fid = self._q("INSERT INTO project_feedback(project_id,model_id,result,notes,photos,created_at,source)"
                              " VALUES(?,?,?,?,?,?,?)", (pid, model_id, request.form.get("result") or "failed",
                                                         request.form.get("notes", ""), json.dumps(saved), self.now(),
                                                         "專案頁"), write=True)
            # 照片也複製一份到該版本的資料夾，方便在本機整理
            m = self._q("SELECT folder FROM models WHERE id=?", (model_id,), one=True) if model_id else None
            if m and m["folder"] and Path(m["folder"]).exists():
                (Path(m["folder"]) / "photos").mkdir(exist_ok=True)
                for n in saved:
                    shutil.copy2(photos_dir / n, Path(m["folder"]) / "photos" / n)
            self._q("UPDATE projects SET updated_at=? WHERE id=?", (self.now(), pid), write=True)
            return jsonify(ok=True, id=fid, photos=saved)

        @app.get("/projects/<int:pid>/photos/<name>")
        def project_photo(pid, name):
            p = self.root / str(pid) / "photos" / secure_filename(name)
            if not p.exists():
                abort(404)
            return send_file(p)

        @app.post("/api/projects/<int:pid>/analyse")
        def project_analyse(pid):
            p = self.project_detail(pid)
            if not p:
                abort(404)
            if p["proposal_status"] == "analysing":
                return jsonify(error="正在分析中"), 409
            msg = ((request.get_json(silent=True) or {}).get("message") or "").strip()
            if msg:
                disc = p["discussion"] + [{"by": "user", "at": self.now(), "text": msg}]
                self._q("UPDATE projects SET discussion=? WHERE id=?", (json.dumps(disc, ensure_ascii=False), pid), write=True)
            self.start_analyse(pid)
            return jsonify(ok=True)

        @app.post("/api/projects/<int:pid>/reslice")
        def project_reslice(pid):
            p = self.project_detail(pid)
            if not p or not p["versions"]:
                abort(404)
            busy = self._q("SELECT id FROM models WHERE project_id=? AND status IN ('pending','running')", (pid,), one=True)
            if busy:
                return jsonify(error="這個專案已經有一版在切片中"), 409
            mid = self.reslice(pid, ((request.get_json(silent=True) or {}).get("extra") or "").strip())
            return jsonify(ok=True, model_id=mid)
