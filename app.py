"""3D 列印工作流網站：列印排隊、耗材管理、列印紀錄，串接 OctoPrint。

執行：  python app.py      （設定見 config.example.env）
"""
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import json

import requests
from flask import Flask, abort, g, jsonify, render_template, request, send_from_directory
from werkzeug.utils import secure_filename

import errlog
import leveling
import modelflow
import projects as projects_mod
import camera as camera_mod
import preflight as preflight_mod
import awake as awake_mod
import dataset as dataset_mod
import exam as exam_mod

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("PW_DATA_DIR", BASE / "data"))
GCODE_DIR = DATA / "gcode"
DB_PATH = DATA / "workflow.db"
OCTO_URL = os.environ.get("OCTOPRINT_URL", "http://127.0.0.1:5000").rstrip("/")
OCTO_KEY = os.environ.get("OCTOPRINT_API_KEY", "")
# PrusaSlicer 把檔案送進本站排隊時用的 API key（在 PrusaSlicer 的實體印表機設定填這個）
SITE_KEY = os.environ.get("PW_API_KEY", "change-me")
POLL_SECONDS = 5

GCODE_DIR.mkdir(parents=True, exist_ok=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS spools (
  id INTEGER PRIMARY KEY, material TEXT, color TEXT, brand TEXT,
  total_g REAL DEFAULT 1000, remaining_g REAL DEFAULT 1000, price REAL DEFAULT 0,
  archived INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, name TEXT, filename TEXT, position INTEGER,
  status TEXT DEFAULT 'queued',          -- queued / printing / finished / logged
  spool_id INTEGER, est_grams REAL, est_seconds INTEGER, material TEXT,
  notes TEXT, created_at TEXT, started_at TEXT, ended_at TEXT, end_state TEXT);
CREATE TABLE IF NOT EXISTS prints (
  id INTEGER PRIMARY KEY, job_id INTEGER, name TEXT, spool_id INTEGER,
  result TEXT, grams REAL, duration_s INTEGER, notes TEXT,
  started_at TEXT, ended_at TEXT, logged_at TEXT);
CREATE TABLE IF NOT EXISTS meshes (
  id INTEGER PRIMARY KEY, created_at TEXT, grid TEXT, min REAL, max REAL, range REAL,
  threshold REAL, alert INTEGER, acked INTEGER DEFAULT 0, paused INTEGER DEFAULT 0, job_name TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""

DEFAULT_SETTINGS = {
    "level_threshold": "0.3",     # 網格最高與最低點差距超過幾 mm 就警示
    "level_pause": "0",           # 1 = 列印中量到超過門檻時自動暫停
    "knob_pitch": "0.7",          # 調平旋鈕每轉一圈平台移動幾 mm（M4 螺絲 0.7）
}


def now():
    """本機時間（容器設 TZ=Asia/Taipei，也就是台灣時間 UTC+8）。"""
    return datetime.now().isoformat(timespec="seconds")


def migrate_timezone(con):
    """舊版容器沒設時區，時間存成 UTC。第一次用有時區的版本啟動時，把所有 *_at 欄位一次換成本地時間。"""
    offset = datetime.now().astimezone().utcoffset()
    hours = round(offset.total_seconds() / 3600, 2) if offset else 0
    if con.execute("SELECT value FROM settings WHERE key='tz_migrated'").fetchone():
        return 0
    n = 0
    if hours:
        for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for col in [r[1] for r in con.execute(f"PRAGMA table_info({table})") if r[1] == "at" or r[1].endswith("_at")]:
                n += con.execute(
                    f"UPDATE {table} SET {col}=strftime('%Y-%m-%dT%H:%M:%S', {col}, '{hours:+g} hours') "
                    f"WHERE {col} GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]'").rowcount
    con.execute("INSERT INTO settings(key, value) VALUES('tz_migrated', ?)", (f"{hours:+g}",))
    con.commit()
    return n


def connect():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_):
    con = g.pop("db", None)
    if con:
        con.close()


# 耗材規格（線徑、溫度範圍與建議值、風扇）：切片時照所選耗材的值
SPOOL_SPEC = {"diameter_mm": "REAL DEFAULT 1.75", "nozzle_min": "REAL", "nozzle_max": "REAL", "nozzle_temp": "REAL",
              "bed_min": "REAL", "bed_max": "REAL", "bed_temp": "REAL", "fan": "INTEGER DEFAULT 1"}

with connect() as _c:
    _c.executescript(SCHEMA)
    if "warning" not in {r[1] for r in _c.execute("PRAGMA table_info(jobs)")}:
        _c.execute("ALTER TABLE jobs ADD COLUMN warning TEXT")
    _have = {r[1] for r in _c.execute("PRAGMA table_info(spools)")}
    for _col, _typ in SPOOL_SPEC.items():
        if _col not in _have:
            _c.execute(f"ALTER TABLE spools ADD COLUMN {_col} {_typ}")


def spool_spec(d, old=None):
    """檢查耗材規格欄位，回傳要寫進資料庫的 dict；不合理就丟 ValueError（訊息給使用者看）。
    空白代表不指定（切片時沿用 PrusaSlicer 材質預設值）。"""
    out = {}
    limits = {"diameter_mm": (1.0, 3.0), "nozzle_min": (150, 320), "nozzle_max": (150, 320), "nozzle_temp": (150, 320),
              "bed_min": (0, 120), "bed_max": (0, 120), "bed_temp": (0, 120)}
    names = {"diameter_mm": "線徑", "nozzle_min": "噴頭最低溫", "nozzle_max": "噴頭最高溫", "nozzle_temp": "噴頭建議溫度",
             "bed_min": "熱床最低溫", "bed_max": "熱床最高溫", "bed_temp": "熱床建議溫度"}
    for k, (lo, hi) in limits.items():
        if k not in d:
            continue
        v = d[k]
        if v in (None, ""):
            out[k] = 1.75 if k == "diameter_mm" else None
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{names[k]}要填數字")
        if not lo <= v <= hi:
            raise ValueError(f"{names[k]}要在 {lo} 到 {hi} 之間")
        out[k] = v
    if "fan" in d:
        out["fan"] = 0 if str(d["fan"]).lower() in ("0", "false", "off", "") else 1
    cur = {**(old or {}), **out}
    for part, label in (("nozzle", "噴頭"), ("bed", "熱床")):
        lo, hi, rec = cur.get(f"{part}_min"), cur.get(f"{part}_max"), cur.get(f"{part}_temp")
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f"{label}最低溫不能高於最高溫")
        if rec is not None and ((lo is not None and rec < lo) or (hi is not None and rec > hi)):
            raise ValueError(f"{label}建議溫度要在範圍內")
    return out


import logging as _logging

errbook = errlog.init(connect, now, lambda source, level: modelflow.llm.metrics.inc(
    "pw_errors_total", {"source": source, "level": level}))
app.logger.addHandler(errlog.Handler())
app.logger.setLevel(_logging.INFO)
_logging.getLogger("tracing").addHandler(errlog.Handler())


def get_settings(con=None):
    con = con or db()
    out = dict(DEFAULT_SETTINGS)
    out.update({r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")})
    return out


def rows(sql, args=()):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


# ---------------------------------------------------------------- OctoPrint
def octo(method, path, **kw):
    headers = kw.pop("headers", {})
    headers["X-Api-Key"] = OCTO_KEY
    return requests.request(method, OCTO_URL + path, headers=headers, timeout=kw.pop("timeout", 10), **kw)


def octo_status():
    out = {"online": False, "state": "OctoPrint 無法連線", "printing": False, "paused": False,
           "ready": False, "temps": {}, "job": None}
    try:
        r = octo("GET", "/api/printer", timeout=4)
        out["online"] = True
        if r.status_code == 409:
            out["state"] = "印表機未連線"
            try:   # OctoPrint 斷線的原因（例如 Offline after error、序列埠不見）
                c = octo("GET", "/api/connection", timeout=4).json().get("current") or {}
                if "rror" in (c.get("state") or ""):
                    out["error"] = c["state"]
            except (requests.RequestException, ValueError):
                pass
        elif r.ok:
            p = r.json()
            f = p["state"]["flags"]
            if p["state"].get("error"):
                out["error"] = p["state"]["error"]
            out.update(state=p["state"]["text"], printing=f.get("printing", False),
                       paused=f.get("paused", False) or f.get("pausing", False),
                       ready=f.get("ready", False) and f.get("operational", False))
            for k, v in (p.get("temperature") or {}).items():
                if k in ("tool0", "bed"):
                    out["temps"][k] = {"actual": v.get("actual"), "target": v.get("target")}
        elif r.status_code in (401, 403):
            out["state"] = "OctoPrint API key 錯誤"
        j = octo("GET", "/api/job", timeout=4)
        if j.ok:
            d = j.json()
            out["job"] = {"file": (d.get("job") or {}).get("file", {}).get("name"),
                          "completion": (d.get("progress") or {}).get("completion"),
                          "printTime": (d.get("progress") or {}).get("printTime"),
                          "printTimeLeft": (d.get("progress") or {}).get("printTimeLeft"),
                          "state": d.get("state")}
    except requests.RequestException as e:
        out["error"] = f"連不上 OctoPrint（{OCTO_URL}）：{type(e).__name__}"
    return out


# ---------------------------------------------------------------- G-code 資訊
def parse_gcode_meta(path):
    """從 PrusaSlicer 產生的 G-code 尾端讀出耗材重量、預估時間、材質。"""
    meta = {"grams": None, "seconds": None, "material": None}
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            tail = fh.read().decode("utf-8", "ignore")
            fh.seek(0)
            head = fh.read(16 * 1024).decode("utf-8", "ignore")
    except OSError:
        return meta
    text = head + "\n" + tail
    m = re.search(r";\s*(?:total )?filament used \[g\]\s*=\s*([\d.]+)", text)
    if m:
        meta["grams"] = float(m.group(1))
    m = re.search(r";\s*estimated printing time \(normal mode\)\s*=\s*(.+)", text)
    if m:
        secs = 0
        for num, unit in re.findall(r"(\d+)\s*([dhms])", m.group(1)):
            secs += int(num) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
        meta["seconds"] = secs or None
    m = re.search(r";\s*filament_type\s*=\s*([^;\n]+)", text)
    if m:
        meta["material"] = m.group(1).strip()
    return meta


PRINTER_RE = re.compile(r"ender[\s_-]*3[\s_-]*s1", re.I)


def check_gcode(path):
    """回傳 (錯誤, 警告)。錯誤＝OctoPrint 不能印，直接拒收；警告＝可能是給別台印表機切的，開印前要使用者確認。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64 * 1024)
    except OSError as e:
        return f"讀不到檔案：{e}", None
    if head[:4] == b"GCDE":
        return ("這是二進位 G-code（.bgcode，Prusa MK4／XL／MINI 用的格式），OctoPrint 和 Ender-3 S1 都不能印。"
                "請在 PrusaSlicer 用 Ender-3 S1 的設定重新切片，並在「印表機設定 → 一般」取消勾選「Binary G-code」。"), None
    if head[:2] == b"PK":
        return "這是壓縮檔（可能是 .3mf 或 .zip），不是 G-code。模型檔請用「自動切片」上傳。", None
    text = head.decode("utf-8", "ignore")
    if b"\0" in head[:4096] or not re.search(r"(?m)^\s*(G0|G1|G28|M10[49]|M1[49]0)\b", text):
        return "這個檔案看起來不是 G-code（找不到 G1、G28、M104 這類指令）。", None
    # 給哪台印表機切的：PrusaSlicer/SuperSlicer/Orca 寫 printer_model / printer_settings_id，Cura 寫 TARGET_MACHINE.NAME
    found = []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 256 * 1024))
            tail = fh.read().decode("utf-8", "ignore")
    except OSError:
        tail = ""
    for pat in (r";\s*printer_model\s*=\s*(.+)", r";\s*printer_settings_id\s*=\s*(.+)",
                r";TARGET_MACHINE\.NAME:\s*(.+)", r";\s*printer_notes\s*=.*PRINTER_MODEL_(\w+)"):
        m = re.search(pat, text) or re.search(pat, tail)
        if m and m.group(1).strip():
            found.append(m.group(1).strip()[:80])
    if found and not any(PRINTER_RE.search(f) for f in found):
        return None, (f"這個 G-code 是給「{found[0]}」切的，不是 Ender-3 S1。溫度、速度、起始 G-code 和平台大小都可能不對，"
                      "建議用 Ender-3 S1 的設定重新切片。")
    if re.search(r"(?m)^M862\.[0-9]", text):
        return None, "這個 G-code 有 Prusa 印表機專用的檢查指令（M862），可能是給 Prusa 印表機切的，建議用 Ender-3 S1 的設定重新切片。"
    return None, None


class GcodeRejected(ValueError):
    pass


def add_job(file_storage, name=None, spool_id=None, notes=""):
    fname = secure_filename(file_storage.filename or "") or "print.gcode"
    if fname.lower().endswith((".bgcode", ".3mf", ".stl")):
        fname += ".rejected"
    elif not fname.lower().endswith((".gcode", ".gco", ".g")):
        fname += ".gcode"
    stored = f"{int(time.time() * 1000)}_{fname}"
    file_storage.save(GCODE_DIR / stored)
    err, warn = check_gcode(GCODE_DIR / stored)
    if not err and fname.endswith(".rejected"):
        err = "只能上傳 .gcode 檔。模型檔（STL／3MF）請用「自動切片」上傳。"
    if err:
        (GCODE_DIR / stored).unlink(missing_ok=True)
        raise GcodeRejected(err)
    jid = _insert_job(stored, name or Path(fname).stem, spool_id, notes)
    if warn:
        db().execute("UPDATE jobs SET warning=? WHERE id=?", (warn, jid))
        db().commit()
    return jid


def add_job_from_path(src, name, notes="", model_id=None, spool_id=None):
    """把已經在硬碟上的 G-code（例如分類資料夾裡的）複製進排隊。"""
    import shutil
    stored = f"{int(time.time() * 1000)}_{secure_filename(Path(src).name) or 'print.gcode'}"
    shutil.copy2(src, GCODE_DIR / stored)
    jid = _insert_job(stored, name, spool_id, notes)
    if model_id:
        db().execute("UPDATE jobs SET model_id=? WHERE id=?", (model_id, jid))
        db().commit()
    return jid


def _insert_job(stored, name, spool_id, notes):
    path = GCODE_DIR / stored
    fname = stored.split("_", 1)[-1]
    meta = parse_gcode_meta(path)
    con = db()
    pos = con.execute("SELECT COALESCE(MAX(position),0)+1 FROM jobs").fetchone()[0]
    cur = con.execute(
        "INSERT INTO jobs(name,filename,position,spool_id,est_grams,est_seconds,material,notes,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (name or Path(fname).stem, stored, pos, spool_id or None, meta["grams"], meta["seconds"],
         meta["material"], notes, now()))
    con.commit()
    return cur.lastrowid


def start_job(job_id, preflight_id=None, force=False):
    job = db().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] != "queued":
        return "找不到這筆排隊工作", 404
    if job["warning"] and not force:
        return job["warning"], 412
    err = preflight.consume(preflight_id, "print", f"job {job_id}")
    if err:
        return err, 428
    st = octo_status()
    if not st["online"]:
        return "OctoPrint 無法連線", 503
    if not st["ready"]:
        return f"印表機目前不能開始列印（{st['state']}）", 409
    upload_name = job["filename"].split("_", 1)[-1]
    with open(GCODE_DIR / job["filename"], "rb") as fh:
        r = octo("POST", "/api/files/local", files={"file": (upload_name, fh)},
                 data={"select": "true", "print": "true"}, timeout=300)
    if not r.ok:
        return f"上傳到 OctoPrint 失敗：HTTP {r.status_code} {r.text[:200]}", 502
    db().execute("UPDATE jobs SET status='printing', started_at=? WHERE id=?", (now(), job_id))
    db().commit()
    return None, 200


# ---------------------------------------------------------------- 調平網格
def on_mesh(mesh):
    """OctoPrint 序列埠紀錄裡讀到網格時呼叫（在背景執行緒）。"""
    con = connect()
    try:
        st = get_settings(con)
        threshold = float(st["level_threshold"])
        alert = mesh["range"] > threshold
        paused = False
        printer = octo_status()
        job_name = (printer.get("job") or {}).get("file") if printer["printing"] else None
        if alert and st["level_pause"] == "1" and printer["printing"]:
            try:
                paused = octo("POST", "/api/job", json={"command": "pause", "action": "pause"}).ok
            except requests.RequestException:
                pass
        con.execute("INSERT INTO meshes(created_at,grid,min,max,range,threshold,alert,acked,paused,job_name)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (now(), json.dumps(mesh["grid"]), mesh["min"], mesh["max"], mesh["range"],
                     threshold, int(alert), int(not alert), int(paused), job_name))
        if not alert:  # 重新量到水平，之前的警示就算解決了
            con.execute("UPDATE meshes SET acked=1 WHERE alert=1 AND acked=0")
        con.commit()
        app.logger.info("leveling mesh range=%.3f alert=%s", mesh["range"], alert)
    finally:
        con.close()


def mesh_row(r):
    if not r:
        return None
    d = dict(r)
    d["grid"] = json.loads(d["grid"])
    a = leveling.analyse(d["grid"])
    d["corners"] = a["corners"]
    pitch = float(get_settings().get("knob_pitch") or 0.7)
    d["steps"], d["warp_only"] = leveling.knob_plan(a, d["threshold"] or 0.3, pitch)
    return d


_listener = None


# ---------------------------------------------------------------- 背景監看
_watcher_started = False


def start_watcher():
    global _watcher_started
    if not _watcher_started and os.environ.get("PW_WATCHER", "1") != "0":
        _watcher_started = True
        threading.Thread(target=watcher, daemon=True).start()
        threading.Thread(target=health_watch, daemon=True).start()
        global _listener
        if OCTO_KEY:
            _listener = leveling.OctoLogListener(OCTO_URL, OCTO_KEY, on_mesh, app.logger)
            _listener.on_current = lambda cur: setattr(camera, "current_z", cur.get("currentZ"))
            _listener.start()
        camera.start()


HEALTH_SECONDS = int(os.environ.get("PW_HEALTH_SECONDS", "30"))
_octo_health = errlog.Transition("OctoPrint")
_awake_health = errlog.Transition("防待機小服務")


def health_check():
    """定期檢查 OctoPrint 與防待機小服務，狀態變壞時寫進錯誤紀錄。"""
    st = octo_status()
    problem = None
    if not st["online"] or st["state"] in ("印表機未連線", "OctoPrint API key 錯誤") or st.get("error"):
        problem = st["state"] + (f"：{st['error']}" if st.get("error") and st["error"] not in st["state"] else "")
    _octo_health.update(problem)
    h = awake.helper_status()
    if h is None:
        problem = None   # 沒裝過（硬體檢查和首頁會提醒），不算錯誤
    elif not h["alive"]:
        problem = f"print-awake 已經 {h['age'] // 60} 分鐘沒有回報（看 sudo journalctl -u print-awake）"
    else:
        problem = h.get("error") and f"print-awake 回報錯誤：{h['error']}"
    _awake_health.update(problem)


def health_watch():
    while True:
        time.sleep(HEALTH_SECONDS)
        try:
            health_check()
        except Exception as e:
            app.logger.warning("health check: %s", e)


def watcher():
    """列印結束（完成、取消或出錯）時，把排隊工作標成「待記錄」。"""
    while True:
        time.sleep(POLL_SECONDS)
        try:
            with app.app_context():
                con = db()
                cur = con.execute("SELECT * FROM jobs WHERE status='printing'").fetchone()
                if not cur:
                    continue
                st = octo_status()
                if not st["online"] or st["printing"] or st["paused"]:
                    continue
                if st["state"] == "印表機未連線":
                    end_state = "印表機斷線"
                else:
                    jstate = (st["job"] or {}).get("state") or ""
                    comp = (st["job"] or {}).get("completion")
                    if "Cancel" in jstate:
                        end_state = "已取消"
                    elif "Error" in jstate or "Offline" in jstate:
                        end_state = "錯誤"
                    elif comp is not None and comp >= 99.9:
                        end_state = "完成"
                    else:
                        end_state = "已停止"
                con.execute("UPDATE jobs SET status='finished', ended_at=?, end_state=? WHERE id=?",
                            (now(), end_state, cur["id"]))
                con.commit()
        except Exception as e:  # 背景執行緒不能掛掉
            app.logger.warning("watcher: %s", e)


# ---------------------------------------------------------------- 頁面與 API
@app.get("/")
def index():
    return render_template("index.html")


STAGES = ["硬體檢查", "歸零調平", "加熱", "列印", "完成"]


def print_stage(st, job):
    """列印中卡片的階段指示燈。起始 G-code 的順序：噴頭 150 °C 防垂流 → G28／G29 歸零調平 → 等熱床、噴頭到列印溫度 → 列印。"""
    if not job:
        return None
    if job["status"] == "finished":
        return {"stages": STAGES, "current": 4, "done": job["end_state"] == "完成", "end_state": job["end_state"]}
    if not (st["printing"] or st["paused"]):
        return {"stages": STAGES, "current": 0}
    tool, bed = st["temps"].get("tool0") or {}, st["temps"].get("bed") or {}
    comp = (st["job"] or {}).get("completion") or 0
    leveled = db().execute("SELECT 1 FROM meshes WHERE created_at >= ? LIMIT 1", (job["started_at"] or "",)).fetchone()
    t_target, t_act = tool.get("target") or 0, tool.get("actual") or 0
    b_target, b_act = bed.get("target") or 0, bed.get("actual") or 0
    heating = (t_target and t_act < t_target - 3) or (b_target and b_act < b_target - 2)
    if comp >= 1 or (leveled and not heating and t_target >= 170):
        cur, detail = 3, None
    elif not leveled and t_target < 170:
        cur, detail = 1, "噴頭先加熱到 150 °C 防垂流，歸零後探測 16 點"
    else:
        cur, detail = 2, f"噴頭 {round(t_act)}/{round(t_target)} °C、熱床 {round(b_act)}/{round(b_target)} °C"
    return {"stages": STAGES, "current": cur, "detail": detail, "paused": st["paused"]}


@app.get("/api/state")
def api_state():
    jobs = rows("SELECT j.*, s.material AS spool_material, s.color AS spool_color FROM jobs j "
                "LEFT JOIN spools s ON s.id=j.spool_id WHERE j.status!='logged' ORDER BY j.position")
    spools = rows("SELECT * FROM spools WHERE archived=0 ORDER BY id")
    prints = rows("SELECT p.*, s.material, s.color FROM prints p LEFT JOIN spools s ON s.id=p.spool_id "
                  "ORDER BY p.id DESC LIMIT 200")
    stats = db().execute(
        "SELECT COUNT(*) n, SUM(result='success') ok, SUM(grams) grams, SUM(duration_s) secs FROM prints"
    ).fetchone()
    latest = mesh_row(db().execute("SELECT * FROM meshes ORDER BY id DESC LIMIT 1").fetchone())
    unacked = db().execute("SELECT COUNT(*) FROM meshes WHERE alert=1 AND acked=0").fetchone()[0]
    if latest:  # 這一輪校正量了幾次（上一次量到水平之後算起）
        latest["round"] = db().execute(
            "SELECT COUNT(*) FROM meshes WHERE id > COALESCE((SELECT MAX(id) FROM meshes WHERE alert=0 AND id < ?), 0)"
            " AND id <= ?", (latest["id"], latest["id"])).fetchone()[0]
        prev = db().execute("SELECT alert FROM meshes WHERE id < ? ORDER BY id DESC LIMIT 1", (latest["id"],)).fetchone()
        latest["fixed_after"] = bool(not latest["alert"] and prev and prev["alert"])
    st = octo_status()
    cur_job = next((j for j in jobs if j["status"] == "printing"), None)
    if not cur_job:   # 剛印完：最近 10 分鐘內結束的那一筆
        cur_job = next((j for j in sorted(jobs, key=lambda j: j["ended_at"] or "", reverse=True)
                        if j["status"] == "finished" and (j["ended_at"] or "") >= (datetime.now() - timedelta(minutes=10))
                        .isoformat(timespec="seconds")), None)
    st["stage"] = print_stage(st, cur_job)
    st["est_seconds"] = cur_job and cur_job["est_seconds"]
    try:
        detection = camera.detection_status()
    except Exception as e:
        app.logger.warning("detection status: %s", e)
        detection = None
    return jsonify(printer=st, jobs=jobs, spools=spools, prints=prints, stats=dict(stats),
                   leveling={"latest": latest, "unacked": unacked, "settings": get_settings(),
                             "listening": bool(_listener and _listener.connected)},
                   camera=camera.alert_state(), llm_active=flow.llm.active, errors_unread=errbook.unread(db()), detection=detection,
                   awake={"reasons": awake.reasons(), "helper": awake.helper_status()})


# ---------------------------------------------------------------- Prometheus
METRICS_TOKEN = os.environ.get("PW_METRICS_TOKEN", "")


def db_metrics():
    """從資料庫算出來的指標（每次被抓時計算，重啟也不會歸零）。"""
    con = db()
    out = []

    def q(sql, *a):
        return con.execute(sql, a).fetchall()

    out.append(("pw_models", "gauge", "自動切片的模型數（依狀態）",
                [({"status": r[0] or "unknown"}, r[1]) for r in q("SELECT status, COUNT(*) FROM models GROUP BY status")]))
    out.append(("pw_models_done", "gauge", "自動切片完成的模型數（依流程、是否由 Claude 接手）",
                [({"pipeline": r[0] or "claude", "takeover": str(r[1] or 0)}, r[2]) for r in q(
                    "SELECT pipeline, takeover, COUNT(*) FROM models WHERE status IN ('review','confirmed') "
                    "GROUP BY pipeline, takeover")]))
    takeovers = q("SELECT COUNT(*) FROM models WHERE takeover=1")[0][0]
    out.append(("pw_claude_takeovers", "gauge", "Qwen 沒通過或連不上、由 Claude 接手的模型數", [({}, takeovers)]))
    passed = failed = 0
    first_pass = qwen_models = 0
    for (rounds,) in q("SELECT rounds FROM models WHERE rounds IS NOT NULL AND rounds != ''"):
        try:
            rs = [r for r in json.loads(rounds) if r.get("by") == "qwen" and r.get("review")]
        except ValueError:
            continue
        if rs:
            qwen_models += 1
            first_pass += 1 if rs[0]["review"].get("pass") else 0
        for r in rs:
            if r["review"].get("pass"):
                passed += 1
            else:
                failed += 1
    out.append(("pw_review_rounds", "gauge", "Claude 審查 Qwen 參數的輪數（依結果）",
                [({"result": "pass"}, passed), ({"result": "fail"}, failed)]))
    out.append(("pw_review_pass_ratio", "gauge", "Claude 審查通過率（通過輪數 / 全部輪數）",
                [({}, round(passed / (passed + failed), 4) if passed + failed else 0)]))
    out.append(("pw_review_first_round_pass_ratio", "gauge", "Qwen 第一輪就通過的比例",
                [({}, round(first_pass / qwen_models, 4) if qwen_models else 0)]))
    prints = q("SELECT result, COUNT(*) FROM prints GROUP BY result")
    total = sum(r[1] for r in prints)
    ok = sum(r[1] for r in prints if r[0] == "success")
    out.append(("pw_prints", "gauge", "列印紀錄數（依結果）", [({"result": r[0] or "unknown"}, r[1]) for r in prints]))
    out.append(("pw_print_success_ratio", "gauge", "列印成功率", [({}, round(ok / total, 4) if total else 0)]))
    out.append(("pw_print_grams", "gauge", "累計耗材用量（克）",
                [({}, round(q("SELECT COALESCE(SUM(grams),0) FROM prints")[0][0], 1))]))
    out.append(("pw_camera_events", "gauge", "攝影機檢查次數（依種類、是否警示）",
                [({"kind": r[0], "alert": str(r[1])}, r[2]) for r in q(
                    "SELECT kind, alert, COUNT(*) FROM camera_events GROUP BY kind, alert")]))
    out.append(("pw_leveling_checks", "gauge", "平台調平量測次數（依是否超標）",
                [({"alert": str(r[0])}, r[1]) for r in q("SELECT alert, COUNT(*) FROM meshes GROUP BY alert")]))
    last = q("SELECT range FROM meshes ORDER BY id DESC LIMIT 1")
    if last:
        out.append(("pw_leveling_last_range_mm", "gauge", "最近一次平台高低差（mm）", [({}, last[0][0])]))
    out.append(("pw_queue_jobs", "gauge", "列印佇列（依狀態）",
                [({"status": r[0]}, r[1]) for r in q("SELECT status, COUNT(*) FROM jobs GROUP BY status")]))
    lessons = modelflow.qwenflow.lesson_rules(modelflow.qwenflow.read_lessons(flow.lessons_path))
    out.append(("pw_lessons_rules", "gauge", "lessons.md 規則數", [({}, len(lessons))]))
    ds = dataset.stats()
    out.append(("pw_dataset_items", "gauge", "攝影機資料集張數（依類別）",
                [({"label": k}, v) for k, v in ds["by_label"].items()]))
    out.append(("pw_dataset_needs_review", "gauge", "資料集裡要人工檢查的張數", [({}, ds["needs_review"])]))
    out.append(("pw_dataset_ready_to_train", "gauge", "資料集是否到了可以訓練的門檻", [({}, int(ds["ready_to_train"]))]))
    for key, a in dataset.agreement().items():
        out.append(("pw_detector_llm_agreement_ratio", "gauge", "偵測模型跟 LLM 最後判斷的一致率",
                    [({"detector": key}, a["rate"] or 0)]))
    h = awake.helper_status()
    out.append(("pw_awake_helper_up", "gauge", "筆電防待機小服務是否在回報", [({}, int(bool(h and h["alive"])))]))
    if h and h["alive"]:
        out.append(("pw_awake_inhibiting", "gauge", "目前是否擋住待機", [({}, int(bool(h.get("inhibiting"))))]))
        if h.get("ac_online") is not None:
            out.append(("pw_laptop_ac_online", "gauge", "筆電是否接電源", [({}, int(bool(h["ac_online"])))]))
        if h.get("battery_percent") is not None:
            out.append(("pw_laptop_battery_percent", "gauge", "筆電電量（%）", [({}, h["battery_percent"])]))
    try:
        p = octo_status()
        out.append(("pw_octoprint_up", "gauge", "OctoPrint 是否連得上", [({}, int(bool(p.get("online"))))]))
        out.append(("pw_printer_printing", "gauge", "印表機是否正在列印", [({}, int(bool(p.get("printing"))))]))
    except Exception:
        pass
    return out


@app.get("/metrics")
def metrics_endpoint():
    if METRICS_TOKEN and request.headers.get("Authorization", "") != f"Bearer {METRICS_TOKEN}":
        abort(401)
    body = modelflow.llm.metrics.render(db_metrics())
    return body, 200, {"Content-Type": "text/plain; version=0.0.4; charset=utf-8"}


@app.post("/api/jobs")
def api_add_job():
    f = request.files.get("file")
    if not f:
        abort(400, "沒有檔案")
    try:
        jid = add_job(f, request.form.get("name"), request.form.get("spool_id", type=int),
                      request.form.get("notes", ""))
    except GcodeRejected as e:
        return jsonify(error=f"{f.filename}：{e}"), 415
    return jsonify(id=jid)


@app.patch("/api/jobs/<int:jid>")
def api_edit_job(jid):
    d = request.get_json(force=True)
    for col in ("name", "spool_id", "notes"):
        if col in d:
            db().execute(f"UPDATE jobs SET {col}=? WHERE id=?", (d[col] or None, jid))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/jobs/order")
def api_order_jobs():
    """照 ids 重排排隊中的工作。沒列到的（例如拖曳時才進來的新工作）接在後面，不在排隊中的 id 忽略。"""
    ids = (request.get_json(silent=True) or {}).get("ids")
    if not isinstance(ids, list):
        return jsonify(error="ids 要是工作 id 的清單"), 400
    q = rows("SELECT id, position FROM jobs WHERE status='queued' ORDER BY position")
    have = [r["id"] for r in q]
    order = [i for i in dict.fromkeys(ids) if i in have]
    order += [i for i in have if i not in order]
    db().executemany("UPDATE jobs SET position=? WHERE id=?", [(r["position"], i) for r, i in zip(q, order)])
    db().commit()
    return jsonify(ok=True)


@app.delete("/api/jobs/<int:jid>")
def api_del_job(jid):
    job = db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if job and job["status"] == "queued":
        (GCODE_DIR / job["filename"]).unlink(missing_ok=True)
        db().execute("DELETE FROM jobs WHERE id=?", (jid,))
        db().commit()
    return jsonify(ok=True)


@app.post("/api/jobs/<int:jid>/start")
def api_start(jid):
    body = request.get_json(silent=True) or {}
    err, code = start_job(jid, body.get("preflight_id"), bool(body.get("force")))
    return (jsonify(error=err), code) if err else jsonify(ok=True)


@app.post("/api/jobs/start-next")
def api_start_next():
    nxt = db().execute("SELECT id FROM jobs WHERE status='queued' ORDER BY position LIMIT 1").fetchone()
    if not nxt:
        return jsonify(error="排隊清單是空的"), 404
    body = request.get_json(silent=True) or {}
    err, code = start_job(nxt["id"], body.get("preflight_id"), bool(body.get("force")))
    return (jsonify(error=err), code) if err else jsonify(ok=True)


@app.post("/api/jobs/<int:jid>/log")
def api_log(jid):
    """記錄列印結果，並從耗材扣掉用量。"""
    job = db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not job:
        abort(404)
    d = request.get_json(force=True)
    grams = float(d.get("grams") or 0)
    spool_id = d.get("spool_id") or job["spool_id"]
    dur = None
    if job["started_at"] and job["ended_at"]:
        dur = int((datetime.fromisoformat(job["ended_at"]) - datetime.fromisoformat(job["started_at"])).total_seconds())
    con = db()
    con.execute("INSERT INTO prints(job_id,name,spool_id,result,grams,duration_s,notes,started_at,ended_at,logged_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (jid, job["name"], spool_id, d.get("result", "success"), grams, dur,
                 d.get("notes", ""), job["started_at"], job["ended_at"], now()))
    if spool_id and grams:
        con.execute("UPDATE spools SET remaining_g=MAX(0, remaining_g-?) WHERE id=?", (grams, spool_id))
    con.execute("UPDATE jobs SET status='logged' WHERE id=?", (jid,))
    try:  # 印完的回饋拿來檢查攝影機資料集的標註
        dataset.apply_feedback(jid, d.get("result", "success"), d.get("notes", ""))
    except Exception as e:
        app.logger.warning("dataset feedback: %s", e)
    if "model_id" in job.keys() and job["model_id"]:  # 來自列印專案 → 寫進專案回饋
        con.commit()
        projects.record_print(job["model_id"], d.get("result", "success"), d.get("notes", ""))
    if d.get("requeue"):  # 失敗的話可以直接重新排隊
        pos = con.execute("SELECT COALESCE(MAX(position),0)+1 FROM jobs").fetchone()[0]
        con.execute("INSERT INTO jobs(name,filename,position,spool_id,est_grams,est_seconds,material,notes,created_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (job["name"], job["filename"], pos, spool_id, job["est_grams"], job["est_seconds"],
                     job["material"], job["notes"], now()))
    con.commit()
    return jsonify(ok=True)


@app.post("/api/printer/<action>")
def api_printer(action):
    try:
        if action == "pause":
            r = octo("POST", "/api/job", json={"command": "pause", "action": "toggle"})
        elif action == "cancel":
            r = octo("POST", "/api/job", json={"command": "cancel"})
        elif action == "connect":
            r = octo("POST", "/api/connection", json={"command": "connect"})
        else:
            abort(404)
    except requests.RequestException as e:
        return jsonify(error=f"OctoPrint 無法連線：{e}"), 503
    return (jsonify(ok=True) if r.ok else (jsonify(error=f"OctoPrint 回應 HTTP {r.status_code}"), 502))


# 沒填溫度的耗材用這些（噴頭, 熱床）
MATERIAL_TEMPS = {"PLA": (210, 60), "PETG": (235, 75), "ABS": (245, 95), "TPU": (225, 50)}
LOAD_MM, UNLOAD_MM = 60, 60     # Ender-3 S1 是近程擠出機，60 mm 足夠進到噴嘴／退出齒輪


def heat_targets(spool):
    mat = modelflow.qwenflow.material_key((spool or {}).get("material"))
    n, b = MATERIAL_TEMPS[mat]
    if spool:
        n = spool.get("nozzle_temp") or n
        b = spool["bed_temp"] if spool.get("bed_temp") is not None else b
    return int(n), int(b)


@app.post("/api/octoprint/restart")
def api_octoprint_restart():
    """請主機上的小服務執行 systemctl --user restart octoprint（網站在容器裡，不能自己重啟）。
    印表機重開機後 USB 序列埠換了一個，OctoPrint 容器常常就連不上，重啟一次就好。"""
    st = octo_status()
    if st["printing"] or st["paused"]:
        return jsonify(error="正在列印或暫停中，重啟 OctoPrint 會中斷列印。要重啟請先取消列印。"), 409
    h = awake.helper_status()
    if not h or not h["alive"]:
        return jsonify(error="主機上的防待機小服務（print-awake）沒有在回報，沒辦法代為重啟。"
                             "請 SSH 執行 systemctl --user restart octoprint，並確認 print-awake 有在跑。"), 503
    a = awake.request_action("restart_octoprint")
    return jsonify(ok=True, id=a["id"])


@app.get("/api/host/actions/<int:aid>")
def api_host_action(aid):
    a = awake.action_status(aid)
    if not a:
        abort(404)
    return jsonify(a)


@app.post("/api/printer/heat")
def api_printer_heat():
    """預熱、冷卻、進料、退料。進退料會先等噴頭到溫（M109）才擠出，避免冷擠出。"""
    d = request.get_json(silent=True) or {}
    action = d.get("action")
    spool = None
    if d.get("spool_id"):
        r = db().execute("SELECT * FROM spools WHERE id=?", (int(d["spool_id"]),)).fetchone()
        spool = dict(r) if r else None
    n, b = heat_targets(spool)
    cmds = {
        "preheat": [f"M104 S{n}", f"M140 S{b}"],
        "cool": ["M104 S0", "M140 S0"],
        "load": [f"M104 S{n}", f"M109 S{n}", "M83", f"G1 E{LOAD_MM} F150", "M400"],
        "unload": [f"M104 S{n}", f"M109 S{n}", "M83", "G1 E10 F150", f"G1 E-{UNLOAD_MM} F1500", "M400"],
    }.get(action)
    if not cmds:
        abort(404)
    st = octo_status()
    if not st["online"]:
        return jsonify(error="OctoPrint 無法連線"), 503
    if action != "cool" and (st["printing"] or st["paused"]):
        return jsonify(error="列印中不能預熱或進退料"), 409
    if action != "cool" and not st["ready"]:
        return jsonify(error=f"印表機目前不能操作（{st['state']}）"), 409
    r = octo("POST", "/api/printer/command", json={"commands": cmds})
    if not r.ok:
        return jsonify(error=f"OctoPrint 回應 HTTP {r.status_code}"), 502
    return jsonify(ok=True, nozzle=0 if action == "cool" else n, bed=0 if action == "cool" else b)


@app.post("/api/spools")
def api_add_spool():
    d = request.get_json(force=True)
    total = float(d.get("total_g") or 1000)
    try:
        spec = spool_spec({"diameter_mm": 1.75, "fan": 1, **d})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    cols = ["material", "color", "brand", "total_g", "remaining_g", "price", "created_at", *spec]
    vals = [d.get("material", "PLA"), d.get("color", ""), d.get("brand", ""), total,
            float(d.get("remaining_g") or total), float(d.get("price") or 0), now(), *spec.values()]
    cur = db().execute(f"INSERT INTO spools({','.join(cols)}) VALUES({','.join('?' * len(cols))})", vals)
    db().commit()
    return jsonify(id=cur.lastrowid)


@app.patch("/api/spools/<int:sid>")
def api_edit_spool(sid):
    d = request.get_json(force=True)
    old = db().execute("SELECT * FROM spools WHERE id=?", (sid,)).fetchone()
    if not old:
        abort(404)
    try:
        spec = spool_spec(d, dict(old))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    for col in ("material", "color", "brand", "total_g", "remaining_g", "price", "archived"):
        if col in d:
            db().execute(f"UPDATE spools SET {col}=? WHERE id=?", (d[col], sid))
    for col, v in spec.items():
        db().execute(f"UPDATE spools SET {col}=? WHERE id=?", (v, sid))
    db().commit()
    return jsonify(ok=True)


@app.delete("/api/prints/<int:pid>")
def api_del_print(pid):
    db().execute("DELETE FROM prints WHERE id=?", (pid,))
    db().commit()
    return jsonify(ok=True)


@app.get("/api/errors")
def api_errors():
    lst = rows("SELECT * FROM errors ORDER BY acked, last_at DESC LIMIT 200")
    return jsonify(errors=lst, unread=errbook.unread(db()))


@app.post("/api/errors/ack")
def api_errors_ack():
    d = request.get_json(silent=True) or {}
    if d.get("id"):
        db().execute("UPDATE errors SET acked=1 WHERE id=?", (int(d["id"]),))
    else:
        db().execute("UPDATE errors SET acked=1")
    db().commit()
    return jsonify(ok=True)


@app.delete("/api/errors")
def api_errors_clear():
    """刪掉已讀的紀錄。"""
    db().execute("DELETE FROM errors WHERE acked=1")
    db().commit()
    return jsonify(ok=True)


@app.post("/api/errors/report")
def api_errors_report():
    """主機上的小服務（print-awake 等）回報錯誤用，要帶 X-Api-Key。"""
    _check_site_key()
    d = request.get_json(silent=True) or {}
    errlog.report(str(d.get("source") or "主機")[:40], d.get("message"), d.get("level", "error"), d.get("detail"))
    return jsonify(ok=True)


@app.get("/gcode/<path:name>")
def download_gcode(name):
    return send_from_directory(GCODE_DIR, name, as_attachment=True)


@app.get("/api/leveling")
def api_leveling():
    hist = [mesh_row(r) for r in db().execute("SELECT * FROM meshes ORDER BY id DESC LIMIT 30")]
    return jsonify(history=hist, settings=get_settings())


@app.post("/api/leveling/settings")
def api_leveling_settings():
    d = request.get_json(force=True)
    if "level_threshold" in d:
        t = float(d["level_threshold"])
        if not 0 < t < 5:
            return jsonify(error="門檻要在 0 到 5 mm 之間"), 400
        db().execute("INSERT OR REPLACE INTO settings VALUES('level_threshold', ?)", (str(t),))
    if "knob_pitch" in d:
        db().execute("INSERT OR REPLACE INTO settings VALUES('knob_pitch', ?)", (str(float(d["knob_pitch"])),))
    if "level_pause" in d:
        db().execute("INSERT OR REPLACE INTO settings VALUES('level_pause', ?)", ("1" if d["level_pause"] else "0",))
    db().commit()
    return jsonify(ok=True)


@app.post("/api/leveling/ack")
def api_leveling_ack():
    db().execute("UPDATE meshes SET acked=1 WHERE alert=1 AND acked=0")
    db().commit()
    return jsonify(ok=True)


@app.post("/api/leveling/<mode>")
def api_leveling_run(mode):
    """read：讀印表機記憶的網格（M420 V，不會動）；probe：歸零後重新探測（G28、G29）。"""
    cmds = {"read": ["M420 V"], "probe": ["G28", "G29", "M420 S1 V"]}.get(mode)
    if not cmds:
        abort(404)
    st = octo_status()
    if not st["online"]:
        return jsonify(error="OctoPrint 無法連線"), 503
    if mode == "probe" and not st["ready"]:
        return jsonify(error=f"印表機目前不能探測（{st['state']}）"), 409
    if mode == "probe":
        err = preflight.consume((request.get_json(silent=True) or {}).get("preflight_id"), "level", "probe")
        if err:
            return jsonify(error=err), 428
    if mode == "read" and st["state"] == "印表機未連線":
        return jsonify(error="印表機未連線"), 409
    r = octo("POST", "/api/printer/command", json={"commands": cmds})
    return (jsonify(ok=True) if r.ok else (jsonify(error=f"OctoPrint 回應 HTTP {r.status_code}"), 502))


# ------------------------------------------- 給 PrusaSlicer 用的 OctoPrint 相容介面
# 在 PrusaSlicer「實體印表機」選 OctoPrint，網址填本站，API key 填 PW_API_KEY，
# 切片後按「傳送到印表機」，檔案就會進到本站的排隊清單（不會直接開印）。
def _check_site_key():
    if request.headers.get("X-Api-Key") != SITE_KEY:
        abort(401)


@app.get("/api/version")
def shim_version():
    _check_site_key()
    return jsonify(api="0.1", server="1.10.0", text="OctoPrint 1.10.0 (print-workflow queue)")


@app.post("/api/files/local")
def shim_upload():
    _check_site_key()
    f = request.files.get("file")
    if not f:
        abort(400)
    try:
        jid = add_job(f)
    except GcodeRejected as e:
        return jsonify(error=str(e)), 415
    return jsonify(done=True, files={"local": {"name": f.filename, "origin": "local", "queue_id": jid}}), 201


flow = modelflow.ModelFlow(app, connect, now, DATA, parse_gcode_meta, add_job_from_path, start_job, octo_status)
projects = projects_mod.Projects(app, connect, now, DATA, flow)
flow.extra_tips_data = projects.feedback_for_tips
exam = exam_mod.Exam(app, connect, now, DATA, flow)
camera = camera_mod.Camera(app, connect, now, DATA, octo, octo_status, flow, projects, OCTO_URL)
projects.camera = camera
dataset = dataset_mod.Dataset(app, connect, now, DATA, camera)
camera.dataset = dataset
awake = awake_mod.Awake(app, connect, octo_status, camera, SITE_KEY)
preflight = preflight_mod.Preflight(app, connect, now, DATA, octo, octo_status, camera, flow, awake)
if os.environ.get("TZ"):   # 只有容器（Containerfile 設了 TZ）才需要把舊的 UTC 時間換掉
    with connect() as _c:
        _n = migrate_timezone(_c)
        if _n:
            app.logger.info("時區：已把 %d 筆舊時間從 UTC 換成本地時間", _n)
if os.environ.get("PW_MODELFLOW", "1") != "0":
    flow.start()
    exam.start()

# 用 gunicorn 跑時請只開 1 個 worker（-w 1），背景監看才不會重複
start_watcher()

if __name__ == "__main__":
    app.run(host=os.environ.get("PW_HOST", "0.0.0.0"), port=int(os.environ.get("PW_PORT", "8080")))
