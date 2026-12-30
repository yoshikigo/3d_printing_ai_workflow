"""新模型流程：貼網址或上傳 STL → 伺服器上的 Claude Code 分析並用 PrusaSlicer 切片
→ 存到分類資料夾 → 網站上給使用者確認 → 使用者按下確認才進排隊或開印。

也可以只寫文字描述：Claude Code 先用 Sculta 建出零件（agent/designer.py），使用者看過預覽同意後才走上面的切片。

這個模組不會自己開始列印。
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from flask import abort, jsonify, request, send_file
from werkzeug.utils import secure_filename

BASE = Path(__file__).resolve().parent
AGENT_DIR = BASE / "agent"
sys.path.insert(0, str(AGENT_DIR))
import stltools  # noqa: E402
import qwenflow  # noqa: E402
import difficulty  # noqa: E402
import designer  # noqa: E402
import llm  # noqa: E402
import tracing  # noqa: E402
import errlog  # noqa: E402

CATEGORIES = ["工具與收納", "機構零件", "玩具與模型", "家居裝飾", "測試與校正", "其他"]
UPLOAD_EXT = (".stl", ".3mf", ".zip", ".obj")
CLAUDE_BIN = os.environ.get("PW_CLAUDE_BIN", "claude")
CLAUDE_BUDGET = os.environ.get("PW_CLAUDE_MAX_BUDGET_USD", "3")
CLAUDE_TIMEOUT = int(os.environ.get("PW_CLAUDE_TIMEOUT", "1800"))
ALLOWED_TOOLS = [
    "Read", "Write", "Edit", "Glob", "Grep", "WebFetch", "WebSearch",
    "Bash(prusa-slicer *)", "Bash(curl *)", "Bash(unzip *)", "Bash(python3 *)",
    "Bash(ls *)", "Bash(mkdir *)", "Bash(cp *)", "Bash(mv *)", "Bash(head *)", "Bash(tail *)", "Bash(grep *)",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
  id INTEGER PRIMARY KEY, created_at TEXT, updated_at TEXT,
  source_url TEXT, notes TEXT, feedback TEXT,
  status TEXT DEFAULT 'pending',   -- pending / running / design（等使用者看零件預覽）/ review / failed / confirmed / discarded
  stage TEXT, error TEXT, title TEXT, name TEXT, category TEXT, folder TEXT,
  result TEXT, readme TEXT, est_grams REAL, est_seconds INTEGER, cost_usd REAL, job_ids TEXT);
CREATE TABLE IF NOT EXISTS lessons_history (
  id INTEGER PRIMARY KEY, at TEXT, trigger TEXT, before TEXT, after TEXT, summary TEXT, removed TEXT,
  backup TEXT, cost_usd REAL);
"""
NEW_COLUMNS = {"pipeline": "TEXT", "rounds": "TEXT", "takeover": "INTEGER DEFAULT 0", "spool_id": "INTEGER",
               "hard": "TEXT",             # 難題原因（JSON 清單，空的 = 一般模型）
               "claude_model": "TEXT",     # 完整切片或接手時實際用的 Claude 模型
               # 用文字描述產生的零件：描述、使用者同意了沒、目前的設計（JSON）、歷次修改意見（JSON 清單）
               "design_prompt": "TEXT", "design_ok": "INTEGER DEFAULT 0", "design": "TEXT", "design_feedback": "TEXT"}

SETTING_DEFAULTS = {
    # qwen：Qwen 出參數、Claude 審查；claude：全部交給 Claude
    "flow_pipeline": os.environ.get("PW_PIPELINE", "qwen"),
    "flow_max_rounds": "3",          # Qwen 最多幾輪（第一次 + 重做），建議 3
    # Claude：平常用 claude_model，難題（difficulty.py）換 claude_hard_model。空白 = 不指定，由 Claude Code 決定
    "claude_model": os.environ.get("PW_CLAUDE_MODEL", "claude-sonnet-5-6"),
    "claude_hard_model": os.environ.get("PW_CLAUDE_HARD_MODEL", "claude-opus-5-6"),
    "claude_auto_hard": "1",
    # 切片模型／看圖模型：各有主要與備援端點（網址可填 Tailscale IP）
    **llm.defaults(),
    # lessons.md 上限與定期整理
    "lessons_max_items": "40",
    "lessons_max_bytes": "4096",
    "lessons_curate_days": "7",       # 0 = 不定期整理，只在超過上限時整理
    "lessons_last_curated": "",
}
SUPPORT_LABEL = {"none": "無", "buildplate": "自動（只從平台長）", "everywhere": "自動"}


def _slug(s, fallback):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s or "").strip("-.")[:60]
    return s or fallback


def _inside(root, rel):
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise ValueError(f"路徑超出工作資料夾：{rel}")
    return p


class ModelFlow:
    def __init__(self, app, connect, now, data_dir, parse_gcode_meta, add_job_from_path, start_job, octo_status):
        self.app, self.connect, self.now = app, connect, now
        self.parse_gcode_meta, self.add_job_from_path = parse_gcode_meta, add_job_from_path
        self.start_job, self.octo_status = start_job, octo_status
        self.work_root = Path(data_dir) / "models"
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.library = Path(os.environ.get("PW_LIBRARY_DIR", Path.home() / "3d")).expanduser()
        self.profile = Path(os.environ.get("PW_SLICER_PROFILE", Path(data_dir) / "profiles" / "ender3s1.ini"))
        self.wake = threading.Event()
        self.proc = None
        self.on_ready = None        # 切好時呼叫（專案模組用來編版本）
        self.dest_for = None        # 決定存放資料夾（專案的第二版以後放 v2、v3…）
        self.extra_tips_data = None
        self.lessons_path = Path(data_dir) / "lessons.md"
        self.llm = llm.LLM(self.settings)
        with connect() as con:
            con.executescript(SCHEMA)
            have = {r[1] for r in con.execute("PRAGMA table_info(models)")}
            for col, typ in NEW_COLUMNS.items():
                if col not in have:
                    con.execute(f"ALTER TABLE models ADD COLUMN {col} {typ}")
            # 伺服器重啟時中斷的工作重新排回去
            con.execute("UPDATE models SET status='pending', stage='伺服器重新啟動，重新處理' WHERE status='running'")
        self._routes()

    # ------------------------------------------------------------ helpers
    def spool(self, spool_id):
        """切片用的耗材（含線徑、溫度、風扇）；沒選或找不到回傳 None。"""
        if not spool_id:
            return None
        con = self.connect()
        try:
            r = con.execute("SELECT * FROM spools WHERE id=?", (spool_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        finally:
            con.close()
        return dict(r) if r else None

    def default_spool_id(self):
        """沒指定耗材時用第一卷還沒封存的。"""
        con = self.connect()
        try:
            r = con.execute("SELECT id FROM spools WHERE archived=0 ORDER BY id LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            return None
        finally:
            con.close()
        return r["id"] if r else None

    def _update(self, mid, **kw):
        if kw.get("status") == "failed" and kw.get("error"):
            errlog.report("自動切片", f"模型 #{mid}：{kw['error']}")
        kw["updated_at"] = self.now()
        cols = ", ".join(f"{k}=?" for k in kw)
        con = self.connect()
        try:
            con.execute(f"UPDATE models SET {cols} WHERE id=?", (*kw.values(), mid))
            con.commit()
        finally:
            con.close()

    def _row(self, mid):
        con = self.connect()
        try:
            r = con.execute("SELECT * FROM models WHERE id=?", (mid,)).fetchone()
            return dict(r) if r else None
        finally:
            con.close()

    @staticmethod
    def claude_bin():
        return CLAUDE_BIN

    def claude_model(self):
        """平常用的 Claude 模型（鏡頭確認、整理規則、使用建議、考題也用這個）。"""
        return self.settings()["claude_model"]

    def pick_model(self, hard):
        """回傳 (模型, 備援)：難題用難題模型，它不能用時退回平常的模型；一般情況沒有備援（None）。"""
        st = self.settings()
        if hard and st["claude_auto_hard"] == "1" and st["claude_hard_model"] not in ("", st["claude_model"]):
            return st["claude_hard_model"], st["claude_model"]
        return st["claude_model"], None

    def _assess(self, mid, stls, geo, m, author=""):
        """判定是不是難題並記到網站上。判定失敗只當一般模型，不影響切片。"""
        try:
            hard = difficulty.assess(stls, geo, m["notes"], m["feedback"], author)
        except Exception as e:
            self.app.logger.warning("difficulty %s: %s", mid, e)
            hard = []
        self._update(mid, hard=json.dumps(hard, ensure_ascii=False))
        return hard

    def settings(self):
        out = dict(SETTING_DEFAULTS)
        con = self.connect()
        try:
            for k in SETTING_DEFAULTS:
                r = con.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
                if r:
                    out[k] = r["value"]
        finally:
            con.close()
        return out

    def ensure_profile(self, material="PLA"):
        """每種材質一份攤平的 PrusaSlicer 設定檔；PW_SLICER_PROFILE 有設就一律用它。"""
        if os.environ.get("PW_SLICER_PROFILE"):
            return self.profile
        path = self.profile if material == "PLA" else self.profile.with_name(f"ender3s1-{material}.ini")
        if path.exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        out = subprocess.run([sys.executable, str(AGENT_DIR / "make_profile.py"), "-o", str(path),
                              "--filament", qwenflow.MATERIAL_PRESETS.get(material, qwenflow.MATERIAL_PRESETS["PLA"])],
                             capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            raise RuntimeError("產生 PrusaSlicer 設定檔失敗：" + (out.stderr or out.stdout)[-300:])
        return path

    # ------------------------------------------------------------ worker
    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            con = self.connect()
            try:
                r = con.execute("SELECT id FROM models WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
            finally:
                con.close()
            if not r:
                self.maybe_curate()
            if r:
                try:
                    self.process(r["id"])
                except Exception as e:  # 任何錯誤都要回報到網站上
                    self.app.logger.exception("model %s", r["id"])
                    self._update(r["id"], status="failed", stage=None, error=f"處理時發生錯誤：{e}")

    def process(self, mid):
        m = self._row(mid)
        work = self.work_root / str(mid)
        work.mkdir(parents=True, exist_ok=True)
        (work / "result.json").unlink(missing_ok=True)
        if m["design_prompt"] and not m["design_ok"]:
            return self.design_model(mid, work, m)
        pipeline = self.settings()["flow_pipeline"]
        self._update(mid, status="running", stage="準備中", error=None, pipeline=pipeline, takeover=0,
                     hard=None, claude_model=None,
                     rounds=json.dumps([]))
        # Langfuse：一個模型的每次處理是一條 trace，同一個模型（重做、調整後重切）歸在同一個 session
        with tracing.trace("slice_model", session_id=f"model-{mid}", tags=["slice", pipeline],
                           metadata={"model_id": mid, "pipeline": pipeline, "name": m["name"]},
                           input={"要求": m["notes"], "調整意見": m["feedback"], "來源網址": m["source_url"],
                                  "耗材": qwenflow.filament_info(self.spool(m.get("spool_id")))}) as tr:
            try:
                if pipeline == "qwen":
                    self.process_qwen(mid, work, m)
                else:
                    # 上傳的 STL 先判定難度；只有網址時檔案還沒下載，只看要求裡的文字
                    stls = sorted(p for p in (work / "input").glob("*") if p.suffix.lower() == ".stl")
                    try:
                        geo = qwenflow.geometry(stls)
                    except Exception:           # 讀不懂的檔案交給 Claude 處理
                        stls, geo = [], {}
                    self.run_claude_agent(mid, work, m, m["feedback"] or "", hard=bool(self._assess(mid, stls, geo, m)))
            finally:
                r = self._row(mid)
                tr.update(output={"status": r["status"], "error": r["error"], "takeover": bool(r["takeover"]),
                                  "rounds": len(json.loads(r["rounds"] or "[]")), "cost_usd_estimated": r["cost_usd"]},
                          level="ERROR" if r["status"] == "failed" else None)
        tracing.flush()

    # ------------------------------------------------------------ 用文字描述產生零件
    def design_model(self, mid, work, m):
        """Claude Code 用 Sculta 建模，網站檢查不過就請它修，最後停在 design 狀態等使用者同意。"""
        folder = work / "design"
        folder.mkdir(exist_ok=True)
        feedbacks = json.loads(m["design_feedback"] or "[]")
        hard = bool(difficulty.FIT_WORDS.search("\n".join([m["design_prompt"], *feedbacks])))
        model, fallback = self.pick_model(hard)
        self._update(mid, status="running", stage="準備建模", error=None, pipeline=None, takeover=0, hard=None,
                     claude_model=None, rounds="[]")
        with tracing.trace("design_model", session_id=f"model-{mid}", tags=["design"], metadata={"model_id": mid},
                           input={"描述": m["design_prompt"], "修改意見": feedbacks}) as tr:
            error, design, problems, cost = None, None, [], 0.0
            try:
                designer.ensure_installed(folder)
                for i in range(1, designer.MAX_ATTEMPTS + 1):
                    self._update(mid, stage="Claude 正在建模" if i == 1 else f"檢查沒通過，Claude 修正中（第 {i} 次）")
                    budget = float(CLAUDE_BUDGET) - cost
                    if budget < 0.05:
                        problems.append("這個零件的花費已經到上限")
                        break
                    (folder / "design.json").unlink(missing_ok=True)     # 不要把上一次的結果當成這次的
                    cmd = llm.with_model(
                        [CLAUDE_BIN, "-p", designer.build_prompt(m["design_prompt"], feedbacks, problems),
                         "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
                         "--max-budget-usd", f"{budget:.2f}", "--allowedTools", *designer.ALLOWED_TOOLS], model)
                    t0, final = time.time(), {}
                    try:
                        final = self._run_claude(mid, cmd, folder, fallback)
                    finally:
                        llm.record_claude("design", bool(final) and not final.get("is_error"), time.time() - t0)
                    cost += final.get("total_cost_usd") or 0
                    if final.get("is_error"):
                        raise designer.DesignError("Claude Code 回報錯誤：" + str(final.get("result", ""))[:300])
                    self._update(mid, stage="檢查零件", claude_model=llm.used_model(final, model))
                    design, problems = designer.check(folder)
                    if design:
                        break
                if not design:
                    error = "試了幾次，零件還是沒通過檢查：" + "；".join(problems) + "。可以把描述寫得更清楚再重試。"
            except designer.DesignError as e:
                error = str(e)
            if error:
                self._update(mid, status="failed", stage=None, error=error, cost_usd=round(cost, 4) or None)
            else:
                self._update(mid, status="design", stage=None, title=design["title"], cost_usd=round(cost, 4) or None,
                             design=json.dumps(design, ensure_ascii=False))
            tr.update(output={"design": design, "error": error, "cost_usd_estimated": cost}, level="ERROR" if error else None)
        tracing.flush()

    def _approve_design(self, mid, m):
        """使用者同意零件：換掉切片用的模型檔，接著走一般的切片流程。"""
        work = self.work_root / str(mid)
        for sub in ("input", "stl", "gcode"):       # 改過形狀的話，舊的模型和 G-code 都不能留
            shutil.rmtree(work / sub, ignore_errors=True)
        (work / "input").mkdir()
        for p in json.loads(m["design"])["parts"]:
            shutil.copy2(work / "design" / f"{p['file']}.stl", work / "input")
        self._update(mid, status="pending", stage="排隊等待切片", design_ok=1, feedback="", error=None)

    def _revise_design(self, mid, m, feedback, **extra):
        log = json.loads(m["design_feedback"] or "[]") + ([feedback] if feedback else [])
        self._update(mid, status="pending", stage="排隊等待修改零件", design_ok=0, error=None,
                     design_feedback=json.dumps(log, ensure_ascii=False), **extra)

    def run_claude_agent(self, mid, work, m, feedback, extra_cost=0.0, hard=False):
        """完整交給 Claude Code（照 SLICING_GUIDE.md）。也用在 Qwen 沒通過時接手。"""
        self.ensure_profile()
        (work / "result.json").unlink(missing_ok=True)
        spool = self.spool(m.get("spool_id"))
        fil = qwenflow.apply_filament({}, spool)
        (work / "request.json").write_text(json.dumps({
            "url": m["source_url"] or "", "notes": m["notes"] or "", "feedback": feedback,
            "profile": str(self.ensure_profile(fil["material"] if spool else "PLA")),
            "profiles": {mat: str(self.ensure_profile(mat)) for mat in qwenflow.MATERIAL_PRESETS},
            "filament": qwenflow.filament_info(spool),
            "filament_args": " ".join(qwenflow.filament_args(fil)) if spool else "",
            "filament_limits": {k: spool.get(k) for k in ("nozzle_min", "nozzle_max", "bed_min", "bed_max")} if spool else None,
            "tools": str(AGENT_DIR)}, ensure_ascii=False, indent=2))
        guide = (AGENT_DIR / "SLICING_GUIDE.md").read_text()
        prompt = ("請依照下面的作業說明，處理目前目錄 request.json 裡的模型，最後寫出 README.md 和 result.json。\n\n" + guide)
        cmd = [CLAUDE_BIN, "-p", prompt, "--output-format", "stream-json", "--verbose",
               "--permission-mode", "dontAsk", "--max-budget-usd", CLAUDE_BUDGET,
               "--allowedTools", *ALLOWED_TOOLS]
        model, fallback = self.pick_model(hard)
        cmd = llm.with_model(cmd, model)
        self._update(mid, stage="Claude Code 分析中")
        t0 = time.time()
        try:
            final = self._run_claude(mid, cmd, work, fallback)
        except Exception:
            llm.record_claude("agent", False, time.time() - t0)
            raise
        llm.record_claude("agent", bool(final) and not final.get("is_error"), time.time() - t0)
        self._update(mid, claude_model=llm.used_model(final, model))
        final["total_cost_usd"] = (final.get("total_cost_usd") or 0) + extra_cost
        self._finish(mid, work, final)

    # ------------------------------------------------------------ lessons.md 整理
    def _set(self, key, value):
        con = self.connect()
        try:
            con.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (key, str(value)))
            con.commit()
        finally:
            con.close()

    def maybe_curate(self, over_only=False):
        """超過上限就整理；over_only=False 時也檢查是否到了定期整理的時間。整理失敗只記錄，不影響切片。"""
        st = self.settings()
        text = qwenflow.read_lessons(self.lessons_path)
        if not qwenflow.lesson_rules(text):
            return None
        if qwenflow.over_limit(text, int(st["lessons_max_items"]), int(st["lessons_max_bytes"])):
            trigger = "超過上限"
        elif not over_only and int(st["lessons_curate_days"] or 0) > 0:
            last = st["lessons_last_curated"]
            if last and time.time() - time.mktime(time.strptime(last, "%Y-%m-%dT%H:%M:%S")) < int(st["lessons_curate_days"]) * 86400:
                return None
            if not last:  # 第一次：從現在開始算
                self._set("lessons_last_curated", self.now())
                return None
            trigger = "定期整理"
        else:
            return None
        try:
            return self.curate(trigger)
        except Exception as e:
            self.app.logger.warning("curate lessons: %s", e)
            self._set("lessons_last_curated", self.now())  # 避免一直重試
            return None

    def curate(self, trigger):
        st = self.settings()
        before = qwenflow.read_lessons(self.lessons_path)
        rules, removed, summary, cost = qwenflow.curate_lessons(
            CLAUDE_BIN, before, int(st["lessons_max_items"]), int(st["lessons_max_bytes"]), model=st["claude_model"])
        if not rules:
            raise RuntimeError("整理結果是空的，保留原本的規則")
        self.replace_lessons(trigger, rules, removed, summary, cost)
        try:
            self.update_tips("規則整理後更新")
        except Exception as e:
            self.app.logger.warning("tips: %s", e)
        return {"summary": summary, "before": len(qwenflow.lesson_rules(before)), "after": len(rules)}

    def replace_lessons(self, trigger, rules, removed, summary, cost):
        """換掉整份規則：先備份，再寫入並留下整理紀錄。"""
        before = qwenflow.read_lessons(self.lessons_path)
        backup_dir = self.lessons_path.parent / "lessons_backup"
        backup_dir.mkdir(exist_ok=True)
        backup = backup_dir / f"lessons-{time.strftime('%Y%m%d-%H%M%S')}.md"
        backup.write_text(before)
        after = qwenflow.render_lessons(rules)
        self.lessons_path.write_text(after)
        self._set("lessons_last_curated", self.now())
        con = self.connect()
        try:
            con.execute("INSERT INTO lessons_history(at,trigger,before,after,summary,removed,backup,cost_usd)"
                        " VALUES(?,?,?,?,?,?,?,?)", (self.now(), trigger, before, after, summary,
                                                     json.dumps(removed, ensure_ascii=False), str(backup), cost))
            con.commit()
        finally:
            con.close()

    def update_tips(self, reason):
        """根據 lessons.md 和列印紀錄，請 Claude 寫給使用者看的最佳使用建議（存成 tips.json）。"""
        con = self.connect()
        try:
            prints = [dict(r) for r in con.execute(
                "SELECT p.name, p.result, p.notes, p.grams, s.material FROM prints p "
                "LEFT JOIN spools s ON s.id=p.spool_id ORDER BY p.id DESC LIMIT 100")]
            flows = [dict(r) for r in con.execute(
                "SELECT title, category, pipeline, takeover, rounds FROM models "
                "WHERE status IN ('review','confirmed') ORDER BY id DESC LIMIT 50")]
        finally:
            con.close()
        review_issues = []
        for f in flows:
            for r in json.loads(f.pop("rounds") or "[]"):
                review_issues += (r.get("review") or {}).get("issues") or []
        data = {
            **(self.extra_tips_data() if self.extra_tips_data else {}),
            "切片規則（lessons.md）": qwenflow.lesson_rules(qwenflow.read_lessons(self.lessons_path)),
            "列印結果紀錄（新到舊）": prints,
            "自動切片統計": {"模型數": len(flows), "Claude 接手次數": sum(1 for f in flows if f["takeover"]),
                         "分類": [f["category"] for f in flows], "審查指出的問題": review_issues[-40:]},
        }
        tips, cost = qwenflow.write_tips(CLAUDE_BIN, data, model=self.claude_model())
        tips.update(updated_at=self.now(), reason=reason, based_on={
            "rules": len(data["切片規則（lessons.md）"]), "prints": len(prints), "models": len(flows)}, cost_usd=cost)
        (self.lessons_path.parent / "tips.json").write_text(json.dumps(tips, ensure_ascii=False, indent=1))
        return tips

    # ------------------------------------------------------------ Qwen + Claude 審查
    def process_qwen(self, mid, work, m):
        st = self.settings()
        max_rounds = max(1, min(6, int(st["flow_max_rounds"] or 3)))
        claude_budget = min(float(CLAUDE_BUDGET), 1.0)
        rounds, cost = [], 0.0

        def save():
            self._update(mid, rounds=json.dumps(rounds, ensure_ascii=False), cost_usd=round(cost, 4) or None)

        # 1. 取得模型和作者建議
        has_input = (work / "input").is_dir() and any((work / "input").iterdir())
        if m["source_url"] and not has_input:
            self._update(mid, stage="下載模型")
            try:
                qwenflow.fetch_source(m["source_url"], work)
            except qwenflow.StepError as e:
                self._update(mid, status="failed", stage=None,
                             error=f"下載不到模型檔案：{e}。請到模型頁面手動下載 STL，再用上傳的方式加入。")
                return
        self._update(mid, stage="分析模型形狀")
        try:
            stls = qwenflow.collect_stls(work)
        except qwenflow.StepError as e:
            self._update(mid, status="failed", stage=None, error=str(e))
            return
        geo = qwenflow.geometry(stls)
        author = (work / "author_notes.txt").read_text()[:4000] if (work / "author_notes.txt").exists() else ""
        spool = self.spool(m.get("spool_id"))
        info = qwenflow.request_info(geo, m["notes"], m["feedback"], m["source_url"], author, spool)
        hard = self._assess(mid, stls, geo, m, author)
        model, fallback = self.pick_model(bool(hard))

        # 2. Qwen 出參數 → 切片 → Claude 審查，最多 max_rounds 輪
        qwen_down = None
        for i in range(1, max_rounds + 1):
            with tracing.span(f"第 {i} 輪", metadata={"round": i, "max_rounds": max_rounds}) as rsp:
                self._update(mid, stage=f"第 {i}/{max_rounds} 輪：Qwen 決定參數")
                lessons = qwenflow.read_lessons(self.lessons_path)
                try:
                    params, _, ep = qwenflow.ask_qwen(self.llm, lessons, info, rounds)
                except qwenflow.StepError as e:
                    qwen_down = str(e)
                    break
                params = qwenflow.apply_filament(params, spool)
                rd = {"round": i, "by": "qwen", "params": params, "at": self.now(),
                      "llm": {"role": ep["role"], "model": ep["model"], "url": ep["url"]}}
                rounds.append(rd)
                save()
                self._update(mid, stage=f"第 {i}/{max_rounds} 輪：PrusaSlicer 切片")
                with tracing.span("PrusaSlicer 切片", input=params, as_type="tool") as ssp:
                    sl = qwenflow.slice_model(work, stls, params, self.ensure_profile(params["material"]),
                                              self.parse_gcode_meta)
                    ssp.update(output={k: v for k, v in sl.items() if k != "error"},
                               level=None if sl["ok"] else "ERROR", status_message=(sl.get("error") or "")[-300:] or None)
                rd["slice"] = sl
                if not sl["ok"]:
                    rd["review"] = {"pass": False, "issues": ["切片失敗：" + sl["error"][-300:]],
                                    "suggestions": ["調整擺放方向或參數，讓模型能放進平台並成功切片"], "lessons": []}
                else:
                    self._update(mid, stage=f"第 {i}/{max_rounds} 輪：Claude 審查")
                    review, c, used = qwenflow.claude_review(CLAUDE_BIN, work, info, params, sl, claude_budget,
                                                             model=model, fallback_model=fallback, hard=hard)
                    rd["claude_model"] = used
                    cost += c
                    rd["review"] = review
                    rd["added_lessons"] = qwenflow.add_lessons(self.lessons_path, review["lessons"])
                    if rd["added_lessons"]:
                        self.maybe_curate(over_only=True)
                save()
                rsp.update(output={"pass": rd["review"]["pass"], "issues": rd["review"].get("issues"),
                                   "qwen_model": ep["model"]})
                if rd["review"]["pass"]:
                    self._write_qwen_result(work, m, params, sl, rounds)
                    self._finish(mid, work, {"total_cost_usd": cost})
                    return

        # 3. 還是沒過（或 Qwen 不能用）→ Claude 接手修正
        reason = (f"本地切片模型無法使用（{qwen_down}）" if qwen_down
                  else f"Qwen {len(rounds)} 輪都沒有通過 Claude 審查")
        rounds.append({"round": len(rounds) + 1, "by": "claude", "at": self.now(), "note": reason + "，由 Claude 接手修正"})
        save()
        self._update(mid, stage=reason + "，Claude 接手修正中", takeover=1)
        history = [{"輪": r["round"], "參數": r.get("params"), "切片": {k: v for k, v in (r.get("slice") or {}).items()
                                                                 if k in ("ok", "error", "grams", "seconds", "args")},
                    "審查意見": r.get("review")} for r in rounds if r["by"] == "qwen"]
        feedback = "\n".join(filter(None, [
            m["feedback"] or "",
            f"{reason}，由 Claude 接手修正。stl/ 裡已經有整理好的模型檔。請參考下面每一輪的參數和審查意見，直接做出可以通過審查的版本：",
            json.dumps(history, ensure_ascii=False, indent=1)]))
        # Qwen 用完輪數還沒過，本身就是難題；只是本地模型連不上就照原本的判定
        if not qwen_down:
            hard = hard + [f"Qwen {len(rounds) - 1} 輪都沒有通過審查"]
            self._update(mid, hard=json.dumps(hard, ensure_ascii=False))
        self.run_claude_agent(mid, work, m, feedback, extra_cost=cost, hard=bool(hard))

    def _write_qwen_result(self, work, m, params, sl, rounds):
        settings = {
            "orientation": params["orientation"], "layer_height": params["layer_height"],
            "infill": f"{params['infill_percent']}%", "perimeters": params["perimeters"],
            "supports": SUPPORT_LABEL[params["supports"]], "brim_mm": params["brim_mm"],
            "material": params["material"], "extra_args": sl["args"]}
        if params.get("nozzle_temp"):
            settings["nozzle_temp"] = params["nozzle_temp"]
        if params.get("bed_temp") is not None:
            settings["bed_temp"] = params["bed_temp"]
        fil = params.get("filament") or {}
        if fil.get("diameter_mm"):
            settings["filament_diameter"] = fil["diameter_mm"]
        if fil.get("fan") is not None:
            settings["fan"] = "開" if fil["fan"] else "關"
        res = {"status": "ok", "message": "Qwen 參數通過 Claude 審查", "name": params["name"], "title": params["title"],
               "category": params["category"], "source_url": m["source_url"] or "", "gcode": [sl["gcode"]],
               "preview_stl": sl.get("preview_stl"), "settings": settings,
               "reasons": params["reasons"], "warnings": params["warnings"] + sl.get("warnings", [])[:3]}
        (work / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=2))
        lines = [f"# {params['title']}", "", f"- 來源：{m['source_url'] or '手動上傳'}",
                 f"- 預估：{sl.get('grams')} g，{round((sl.get('seconds') or 0) / 60)} 分鐘", "", "## 參數", ""]
        lines += [f"- {k}：{v}" for k, v in settings.items()]
        lines += ["", "## 理由", ""] + [f"- {r}" for r in params["reasons"]]
        if res["warnings"]:
            lines += ["", "## 注意", ""] + [f"- {w}" for w in res["warnings"]]
        lines += ["", "## 審查紀錄", ""]
        for r in rounds:
            rv = r.get("review") or {}
            lines.append(f"- 第 {r['round']} 輪（Qwen）：{'通過' if rv.get('pass') else '不通過'}"
                         + (f"：{'；'.join(rv.get('issues') or [])}" if rv.get("issues") else ""))
        (work / "README.md").write_text("\n".join(lines) + "\n")

    def _run_claude(self, mid, cmd, work, fallback_model=None):
        """執行 Claude Code（stream-json）。訂閱登入優先；登入失效或額度用完而且有 API key 時，改用 API key 再跑一次。"""
        cmd0, env, mode = llm.claude_auth(cmd)
        final = self._run_claude_once(mid, cmd0, env, mode, work)
        if fallback_model is not None and llm.should_downgrade(final):
            llm.report_downgrade("agent", tracing.claude_model(cmd), fallback_model, final.get("result"))
            self._update(mid, stage=f"難題模型不能用，改用 {fallback_model or '預設模型'}")
            return self._run_claude(mid, llm.with_model(cmd, fallback_model), work)
        if not final.get("is_error") or not llm.should_fallback(mode, str(final.get("result", ""))):
            return final
        llm.metrics.inc("pw_claude_auth_fallback_total", {"purpose": "agent"})
        errlog.report("Claude", "訂閱登入失敗（登入失效或額度用完），這次改用 API key：" + str(final.get("result", ""))[:200], "warning")
        self._update(mid, stage="訂閱登入無法使用，改用 API key")
        cmd0, env, mode = llm.claude_auth(cmd, mode="api")
        return self._run_claude_once(mid, cmd0, env, mode, work)

    def _run_claude_once(self, mid, cmd, env, mode, work):
        final, tools = {}, []
        with tracing.generation("claude:agent", model=tracing.claude_model(cmd) or "claude",
                                input=tracing.claude_prompt(cmd), metadata={"purpose": "agent", "auth": mode}) as gen:
            log = open(work / "claude.log", "a")
            try:
                self.proc = subprocess.Popen(cmd, cwd=work, stdout=subprocess.PIPE, stderr=log, text=True,
                                             stdin=subprocess.DEVNULL, env=tracing.with_traceparent(env))
            except FileNotFoundError:
                log.close()
                raise RuntimeError(f"找不到 Claude Code（{CLAUDE_BIN}），請確認已安裝")
            timer = threading.Timer(CLAUDE_TIMEOUT, self.proc.terminate)
            timer.start()
            try:
                for line in self.proc.stdout:
                    log.write(line)
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("type") == "result":
                        final = ev
                    elif ev.get("type") == "assistant":
                        for block in (ev.get("message") or {}).get("content") or []:
                            if block.get("type") == "tool_use":
                                tools.append(block.get("name"))
                                self._update(mid, stage=self._describe(block))
                self.proc.wait()
            finally:
                timer.cancel()
                log.close()
            tracing.claude_result(gen, final, estimated=mode != "api")
            gen.update(metadata={"tool_calls": len(tools), "tools": sorted(set(t for t in tools if t))})
            if self.proc.returncode == 143 or (self.proc.returncode and not final):
                raise RuntimeError(f"Claude Code 中途結束（代碼 {self.proc.returncode}），詳情見 {work / 'claude.log'}")
        return final

    @staticmethod
    def _describe(block):
        name, inp = block.get("name"), block.get("input") or {}
        if name == "Bash":
            c = inp.get("command", "")
            for key, txt in (("sculta", "Claude 正在建模"), ("prusa-slicer --export-gcode", "切片中"), ("prusa-slicer", "PrusaSlicer 處理模型"),
                             ("stltools.py info", "分析模型形狀"), ("curl", "下載檔案"), ("unzip", "解壓縮")):
                if key in c:
                    return txt
            return "執行指令"
        return {"WebFetch": "讀取模型頁面", "WebSearch": "搜尋資料", "Write": "寫結果", "Edit": "寫結果",
                "Read": "讀檔案"}.get(name, "分析中")

    def _finish(self, mid, work, final):
        cost = final.get("total_cost_usd")
        if final.get("is_error"):
            raise RuntimeError("Claude Code 回報錯誤：" + str(final.get("result", ""))[:300])
        rp = work / "result.json"
        if not rp.exists():
            raise RuntimeError("Claude Code 沒有寫出 result.json：" + str(final.get("result", ""))[:300])
        res = json.loads(rp.read_text())
        readme = (work / "README.md").read_text() if (work / "README.md").exists() else ""
        if res.get("status") != "ok":
            msg = res.get("message") or "處理失敗"
            if res.get("status") == "download_failed":
                msg = f"下載不到模型檔案：{msg}。請到模型頁面手動下載 STL，再用上傳的方式加入。"
            self._update(mid, status="failed", stage=None, error=msg, readme=readme, cost_usd=cost,
                         result=json.dumps(res, ensure_ascii=False))
            return
        gcodes = [_inside(work, g) for g in res.get("gcode") or []]
        if not gcodes or not all(g.exists() for g in gcodes):
            raise RuntimeError("result.json 列出的 G-code 不存在")
        grams = secs = 0
        for g in gcodes:
            meta = self.parse_gcode_meta(g)
            grams += meta["grams"] or 0
            secs += meta["seconds"] or 0
        # 預覽圖
        prev_src = res.get("preview_stl")
        stls = [_inside(work, prev_src)] if prev_src else sorted((work / "stl").glob("*.stl"))
        if stls and stls[0].exists():
            try:
                stltools.preview(stltools.read_stl(stls[0]), work / "preview.svg")
            except Exception as e:
                self.app.logger.warning("preview failed: %s", e)
        # 存到分類資料夾
        category = res.get("category") if res.get("category") in CATEGORIES else "其他"
        name = _slug(res.get("name"), f"model-{mid}")
        dest = self.library / category / name
        old = self._row(mid)
        versioned = self.dest_for(mid, category, name, self.library) if self.dest_for else None
        if versioned:
            dest = versioned
        elif dest.exists() and str(dest) != (old.get("folder") or ""):
            dest = self.library / category / f"{name}-{mid}"
        if (old.get("folder") and Path(old["folder"]).exists() and old["folder"] != str(dest)
                and Path(old["folder"]) not in dest.parents):
            shutil.rmtree(old["folder"], ignore_errors=True)  # 重新切片後分類或名稱變了
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        for sub in ("stl", "gcode"):
            if (work / sub).is_dir():
                shutil.copytree(work / sub, dest / sub)
        if old.get("design_prompt"):        # 留著原始檔，之後可以自己改尺寸
            (dest / "design").mkdir()
            for p in json.loads(old["design"])["parts"]:
                shutil.copy2(work / "design" / f"{p['file']}.sculta", dest / "design")
        for f in ("README.md", "result.json", "preview.svg"):
            if (work / f).exists():
                shutil.copy2(work / f, dest / f)
        self._update(mid, status="review", stage=None, error=None, title=res.get("title") or name, name=name,
                     category=category, folder=str(dest), result=json.dumps(res, ensure_ascii=False),
                     readme=readme, est_grams=round(grams, 2) or None, est_seconds=secs or None, cost_usd=cost)
        if self.on_ready:
            self.on_ready(mid)

    # ------------------------------------------------------------ routes
    def _routes(self):
        app = self.app

        @app.get("/api/models")
        def models_list():
            con = self.connect()
            try:
                rows = [dict(r) for r in con.execute(
                    "SELECT * FROM models WHERE status!='discarded' ORDER BY id DESC LIMIT 50")]
            finally:
                con.close()
            for r in rows:
                r["result"] = json.loads(r["result"]) if r["result"] else None
                r["rounds"] = json.loads(r["rounds"]) if r.get("rounds") else []
                r["hard"] = json.loads(r["hard"]) if r.get("hard") else []
                r["design"] = json.loads(r["design"]) if r.get("design") else None
                r["design_feedback"] = json.loads(r["design_feedback"]) if r.get("design_feedback") else []
                r["has_preview"] = (self.work_root / str(r["id"]) / "preview.svg").exists()
            return jsonify(models=rows, categories=CATEGORIES, library=str(self.library))

        @app.post("/api/models")
        def models_add():
            url = (request.form.get("url") or "").strip()
            files = [f for f in request.files.getlist("files") if f and f.filename]
            if url and not re.match(r"^https?://", url):
                return jsonify(error="網址要以 http:// 或 https:// 開頭"), 400
            if not url and not files:
                return jsonify(error="請貼上網址或上傳模型檔"), 400
            for f in files:
                if not f.filename.lower().endswith(UPLOAD_EXT):
                    return jsonify(error=f"不支援的檔案：{f.filename}（只收 STL、3MF、OBJ、ZIP）"), 400
            spool_id = request.form.get("spool_id", type=int) or self.default_spool_id()
            con = self.connect()
            try:
                cur = con.execute("INSERT INTO models(created_at,updated_at,source_url,notes,stage,spool_id)"
                                  " VALUES(?,?,?,?,?,?)",
                                  (self.now(), self.now(), url, request.form.get("notes", ""), "排隊等待處理", spool_id))
                con.commit()
                mid = cur.lastrowid
            finally:
                con.close()
            inp = self.work_root / str(mid) / "input"
            inp.mkdir(parents=True, exist_ok=True)
            for f in files:
                f.save(inp / (secure_filename(f.filename) or f"model{Path(f.filename).suffix}"))
            self.wake.set()
            return jsonify(id=mid)

        @app.post("/api/models/design")
        def models_design():
            """只有文字描述：先建出零件，使用者同意後才切片。"""
            body = request.get_json(silent=True) or {}
            text = str(body.get("text") or "").strip()
            if not text:
                return jsonify(error="請先描述想要的零件"), 400
            if len(text) > 4000:
                return jsonify(error="描述太長，請縮短到 4000 字以內"), 400
            try:
                spool_id = int(body.get("spool_id") or 0) or self.default_spool_id()
            except (TypeError, ValueError):
                return jsonify(error="耗材不正確"), 400
            con = self.connect()
            try:
                # 描述也當作切片的要求，決定擺放方向和填充時才知道用途
                cur = con.execute("INSERT INTO models(created_at,updated_at,source_url,notes,design_prompt,stage,spool_id)"
                                  " VALUES(?,?,'',?,?,?,?)", (self.now(), self.now(), text, text, "排隊等待建模", spool_id))
                con.commit()
                mid = cur.lastrowid
            finally:
                con.close()
            self.wake.set()
            return jsonify(id=mid)

        @app.post("/api/models/<int:mid>/design")
        def models_design_decide(mid):
            """action=approve：同意零件，開始切片；action=revise：附意見修改形狀（切好之後也可以）。"""
            m = self._row(mid)
            body = request.get_json(silent=True) or {}
            action = body.get("action")
            if not m or not m["design_prompt"]:
                return jsonify(error="這個模型不是用文字描述產生的"), 409
            if action == "approve" and m["status"] == "design":
                self._approve_design(mid, m)
            elif action == "revise" and m["status"] in ("design", "review", "failed"):
                fb = str(body.get("feedback") or "").strip()[:4000]
                if not fb:
                    return jsonify(error="請寫想改哪裡"), 400
                self._revise_design(mid, m, fb)
            else:
                return jsonify(error="目前不能這樣做，請重新整理頁面"), 409
            self.wake.set()
            return jsonify(ok=True)

        @app.get("/models/<int:mid>/design/<name>.png")
        def models_design_png(mid, name):
            p = self.work_root / str(mid) / "design" / f"{secure_filename(name)}.png"
            if not p.exists():
                abort(404)
            return send_file(p, mimetype="image/png")

        @app.get("/api/modelflow/settings")
        def flow_settings_get():
            return jsonify(settings=self.settings(), lessons=qwenflow.read_lessons(self.lessons_path),
                           llm_active=self.llm.active, llm_groups={k: v["label"] for k, v in llm.GROUPS.items()})

        @app.post("/api/modelflow/settings")
        def flow_settings_set():
            d = request.get_json(silent=True) or {}
            vals = {}
            if "flow_pipeline" in d:
                if d["flow_pipeline"] not in ("qwen", "claude"):
                    return jsonify(error="流程只能是 qwen 或 claude"), 400
                vals["flow_pipeline"] = d["flow_pipeline"]
            if "flow_max_rounds" in d:
                n = int(d["flow_max_rounds"])
                if not 1 <= n <= 6:
                    return jsonify(error="輪數要在 1 到 6 之間（建議 3）"), 400
                vals["flow_max_rounds"] = str(n)
            if "claude_auto_hard" in d:
                vals["claude_auto_hard"] = "1" if d["claude_auto_hard"] else "0"
            for k in ("claude_model", "claude_hard_model"):
                if k in d:
                    v = str(d[k] or "").strip()
                    if v and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]*", v):
                        return jsonify(error=f"模型名稱格式不對：{v}（例如 claude-sonnet-5-6）"), 400
                    vals[k] = v
            if "slice_num_ctx" in d:
                n = int(d["slice_num_ctx"] or 0)
                if n and not 2048 <= n <= 131072:
                    return jsonify(error="上下文長度要在 2048 到 131072 之間（0 = 用模型自己的設定，3090 上 qwen4-35b-a3b-64k 實測 65536 可行）"), 400
                vals["slice_num_ctx"] = str(n)
            for k in llm.defaults():
                if k in d and k != "slice_num_ctx":
                    v = str(d[k] or "").strip()
                    if v and k.endswith("url") and not v.startswith(("http://", "https://")):
                        return jsonify(error=f"網址要用 http:// 開頭，例如 http://100.64.0.10:11434（{v}）"), 400
                    if not v and not k.startswith(("slice_fallback", "vision_fallback")):
                        continue        # 主要端點不能清空
                    vals[k] = v.rstrip("/")
            for k, lo, hi in (("lessons_max_items", 5, 200), ("lessons_max_bytes", 1000, 32000), ("lessons_curate_days", 0, 90)):
                if k in d:
                    n = int(d[k])
                    if not lo <= n <= hi:
                        return jsonify(error=f"{k} 要在 {lo} 到 {hi} 之間"), 400
                    vals[k] = str(n)
            con = self.connect()
            try:
                for k, v in vals.items():
                    con.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (k, v))
                con.commit()
            finally:
                con.close()
            if "lessons" in d:
                self.lessons_path.write_text(d["lessons"])
            return jsonify(ok=True)

        @app.get("/api/modelflow/lessons-history")
        def flow_lessons_history():
            con = self.connect()
            try:
                rows = [dict(r) for r in con.execute(
                    "SELECT id, at, trigger, summary, removed, backup, cost_usd, before, after FROM lessons_history"
                    " ORDER BY id DESC LIMIT 20")]
            finally:
                con.close()
            for r in rows:
                r["removed"] = json.loads(r["removed"] or "[]")
                r["before_rules"] = qwenflow.lesson_rules(r.pop("before") or "")
                r["after_rules"] = qwenflow.lesson_rules(r.pop("after") or "")
            return jsonify(history=rows)

        @app.post("/api/modelflow/curate")
        def flow_curate():
            if not qwenflow.lesson_rules(qwenflow.read_lessons(self.lessons_path)):
                return jsonify(error="lessons.md 裡還沒有規則"), 400
            try:
                return jsonify(ok=True, **self.curate("手動整理"))
            except Exception as e:
                return jsonify(error=f"整理失敗：{e}"), 502

        @app.get("/api/tips")
        def tips_get():
            p = self.lessons_path.parent / "tips.json"
            return jsonify(tips=json.loads(p.read_text()) if p.exists() else None)

        @app.post("/api/tips/refresh")
        def tips_refresh():
            try:
                return jsonify(ok=True, tips=self.update_tips("手動更新"))
            except Exception as e:
                return jsonify(error=f"更新失敗：{e}"), 502

        @app.get("/api/modelflow/ollama-check")
        def flow_ollama_check():
            """測試切片模型或看圖模型（?group=slice|vision）的主要和備援端點。"""
            group = request.args.get("group", "slice")
            if group not in llm.GROUPS:
                abort(400)
            eps = self.llm.check(group)
            if not eps:
                return jsonify(ok=False, error="還沒有設定網址和模型", endpoints=[])
            primary_ok = eps[0]["ok"]
            msg = "；".join(f"{'主要' if e['role'] == 'primary' else '備援'} {e['model']}：{e['message']}" for e in eps)
            return jsonify(ok=primary_ok or any(e["ok"] for e in eps), primary_ok=primary_ok, endpoints=eps,
                           message=msg, error=None if any(e["ok"] for e in eps) else msg)

        @app.get("/models/<int:mid>/preview.svg")
        def models_preview(mid):
            p = self.work_root / str(mid) / "preview.svg"
            if not p.exists():
                abort(404)
            return send_file(p, mimetype="image/svg+xml")

        @app.post("/api/models/<int:mid>/confirm")
        def models_confirm(mid):
            """使用者確認：把 G-code 放進排隊；start=true 時接著開印第一個。"""
            m = self._row(mid)
            if not m or m["status"] != "review":
                return jsonify(error="這個模型目前不能確認"), 409
            res = json.loads(m["result"])
            folder = Path(m["folder"])
            ids = []
            for i, g in enumerate(res["gcode"]):
                path = folder / "gcode" / Path(g).name
                title = m["title"] + (f" ({i + 1})" if len(res["gcode"]) > 1 else "")
                ids.append(self.add_job_from_path(path, title, f"來自 {m['category']}/{m['name']}", model_id=mid,
                                                  spool_id=m.get("spool_id")))
            self._update(mid, status="confirmed", job_ids=json.dumps(ids))
            body = request.get_json(silent=True) or {}
            if body.get("start"):
                err, code = self.start_job(ids[0], body.get("preflight_id"))
                if err:
                    return jsonify(ok=True, queued=True, error=f"已加入排隊，但沒有開印：{err}"), 200
                return jsonify(ok=True, started=True)
            return jsonify(ok=True, queued=True)

        @app.post("/api/models/<int:mid>/reslice")
        def models_reslice(mid):
            m = self._row(mid)
            if not m or m["status"] not in ("review", "failed"):
                return jsonify(error="這個模型目前不能重新切片"), 409
            body = request.get_json(silent=True) or {}
            fb = (body.get("feedback") or "").strip()
            extra = {"spool_id": int(body["spool_id"]) or None} if body.get("spool_id") not in (None, "") else {}
            if m["design_prompt"] and not m["design_ok"]:       # 零件還沒做好就失敗：意見是給建模的
                self._revise_design(mid, m, fb, **extra)
            else:
                self._update(mid, status="pending", stage="排隊等待重新切片", feedback=fb, error=None, **extra)
            self.wake.set()
            return jsonify(ok=True)

        @app.post("/api/models/<int:mid>/discard")
        def models_discard(mid):
            m = self._row(mid)
            if not m or m["status"] == "running":
                return jsonify(error="處理中的模型不能捨棄"), 409
            self._update(mid, status="discarded")
            return jsonify(ok=True)
