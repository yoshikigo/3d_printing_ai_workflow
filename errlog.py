"""錯誤紀錄：把各處的錯誤收進資料庫，網站「錯誤紀錄」分頁顯示，並在上方顯示未讀數。

任何模組都可以 `errlog.report("OctoPrint", "連不上")`；還沒初始化（例如單獨測試某個模組）時什麼都不做。
同一個來源、同一段訊息還沒標成已讀前只留一筆，次數加一，不會洗版。
另外裝一個 logging handler：app.logger 等記的 WARNING 以上也會進來。
"""
import logging
import re
import threading
import traceback

SCHEMA = """
CREATE TABLE IF NOT EXISTS errors (
  id INTEGER PRIMARY KEY, source TEXT, level TEXT, message TEXT, detail TEXT,
  count INTEGER DEFAULT 1, first_at TEXT, last_at TEXT, acked INTEGER DEFAULT 0);
"""
KEEP = 500          # 最多留幾筆
LEVELS = ("error", "warning")

# logger 名稱 → 顯示的來源
LOGGER_SOURCE = {"tracing": "Langfuse", "leveling": "OctoPrint", "werkzeug": None, "urllib3": None}

_sink = None
_lock = threading.Lock()


class ErrLog:
    def __init__(self, connect, now, on_report=None):
        self.connect, self.now, self.on_report = connect, now, on_report
        con = connect()
        try:
            con.executescript(SCHEMA)
            con.commit()
        finally:
            con.close()

    def report(self, source, message, level="error", detail=None):
        message = re.sub(r"\s+", " ", str(message or "")).strip()[:500] or "（沒有訊息）"
        level = level if level in LEVELS else "error"
        detail = (str(detail)[-4000:] if detail else None)
        with _lock:
            con = self.connect()
            try:
                r = con.execute("SELECT id FROM errors WHERE source=? AND message=? AND acked=0", (source, message)).fetchone()
                if r:
                    con.execute("UPDATE errors SET count=count+1, last_at=?, level=?, detail=COALESCE(?, detail) WHERE id=?",
                                (self.now(), level, detail, r[0]))
                else:
                    con.execute("INSERT INTO errors(source,level,message,detail,first_at,last_at) VALUES(?,?,?,?,?,?)",
                                (source, level, message, detail, self.now(), self.now()))
                    con.execute("DELETE FROM errors WHERE id NOT IN (SELECT id FROM errors ORDER BY id DESC LIMIT ?)", (KEEP,))
                con.commit()
            finally:
                con.close()
        if self.on_report:
            self.on_report(source, level)

    def unread(self, con):
        return con.execute("SELECT COUNT(*) FROM errors WHERE acked=0").fetchone()[0]


class Handler(logging.Handler):
    """logging 的 WARNING 以上寫進錯誤紀錄。"""

    def __init__(self):
        super().__init__(logging.WARNING)

    def emit(self, record):
        if getattr(record, "errlog_skip", False):
            return
        source = LOGGER_SOURCE.get(record.name.split(".")[0], "網站")
        if source is None:
            return
        try:
            detail = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else None
            report(source, record.getMessage(), "error" if record.levelno >= logging.ERROR else "warning", detail)
        except Exception:   # 記錯誤失敗不能讓原本的程式掛掉
            pass


def init(connect, now, on_report=None):
    global _sink
    _sink = ErrLog(connect, now, on_report)
    return _sink


def report(source, message, level="error", detail=None):
    if _sink is not None:
        try:
            _sink.report(source, message, level, detail)
        except Exception:
            pass


class Transition:
    """狀態類的錯誤（例如 OctoPrint 斷線）：從好變壞、或換了一種錯誤時才記一次，不會每次輪詢都記。"""

    def __init__(self, source):
        self.source, self.bad = source, None

    def update(self, problem):
        if problem and problem != self.bad:
            report(self.source, problem)
        self.bad = problem or None
