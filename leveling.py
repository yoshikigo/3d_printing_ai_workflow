"""自動調平網格：從 OctoPrint 的序列埠紀錄讀出 G29 / M420 V 的網格，判斷平台是否不平。

Marlin 會用幾種格式印出網格，這裡都支援：

    Bilinear Leveling Grid:            （Ender-3 S1 原廠韌體，第一列是前方 Y=0）
          0      1      2      3
     0 +0.050 +0.025 -0.010 +0.040
     ...

    Bed Topography Report:             （UBL，第一列是後方）
    (  0,219)                 (219,219)
       0.123  0.110 [0.050]  0.020
     ...

解析後的網格一律是 grid[y][x]，y=0 是平台前方、x=0 是左側；數值是 Marlin 的 Z 補償量，
正值代表那一點的平台比較高（離噴嘴比較近）。
"""
import json
import re
import threading
import time

import requests

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    websocket = None

_NUM = r"[+-]?(?:\d+\.\d*|\.\d+|\d+)"
_ROW = re.compile(rf"^\s*(\d+\s+)?((?:[\[\(]?\s*{_NUM}\s*[\]\)]?\s+)+[\[\(]?\s*{_NUM}\s*[\]\)]?)\s*$")
_HEADER_IDX = re.compile(r"^\s*(\d+\s+)*\d+\s*$")
_COORD = re.compile(r"^\s*\(\s*\d+\s*,\s*\d+\s*\)")
_STARTS = {
    "bilinear leveling grid": False,   # False = 第一列是前方
    "measured points": False,         # MESH_BED_LEVELING
    "mesh bed leveling grid": False,
    "bed topography report": True,    # True = 第一列是後方（UBL）
}


def _strip_prefix(line):
    line = line.rstrip("\r\n")
    for p in ("Recv: ", "Recv:"):
        if line.startswith(p):
            return line[len(p):]
    return line


class MeshParser:
    """一行一行餵序列埠輸出，讀完一個完整網格時回傳 dict，否則回傳 None。"""

    def __init__(self):
        self._reset()

    def _reset(self):
        self.active = False
        self.back_first = False
        self.rows = []
        self.idle = 0

    def feed(self, raw):
        line = _strip_prefix(raw)
        low = line.strip().lower()
        for key, back_first in _STARTS.items():
            if low.startswith(key):
                done = self._finish()
                self.active, self.back_first, self.rows, self.idle = True, back_first, [], 0
                return done
        if not self.active:
            return None
        if not low and self.rows:
            return self._finish()
        if not low or _COORD.match(line) or _HEADER_IDX.match(line) or low.startswith(("num x", "z offset", "=")):
            self.idle += 1
            if self.idle > 8:  # 標題後面一直沒有網格，放棄
                self._reset()
            return None
        m = _ROW.match(line)
        if m:
            vals = [float(v) for v in re.findall(_NUM, m.group(2))]
            if self.rows and len(vals) != len(self.rows[0]):
                return self._finish()
            self.rows.append(vals)
            self.idle = 0
            return None
        return self._finish()

    def _finish(self):
        rows, back_first, active = self.rows, self.back_first, self.active
        self._reset()
        if not active or len(rows) < 2 or len(rows[0]) < 2:
            return None
        grid = list(reversed(rows)) if back_first else rows
        return analyse(grid)


def analyse(grid):
    flat = [v for r in grid for v in r]
    lo, hi = min(flat), max(flat)
    corners = {
        "front_left": grid[0][0], "front_right": grid[0][-1],
        "back_left": grid[-1][0], "back_right": grid[-1][-1],
    }
    mean = sum(corners.values()) / 4
    return {
        "grid": grid,
        "min": round(lo, 3),
        "max": round(hi, 3),
        "range": round(hi - lo, 3),
        "corners": {k: round(v - mean, 3) for k, v in corners.items()},
    }


CORNER_NAMES = {"front_left": "左前", "front_right": "右前", "back_left": "左後", "back_right": "右後"}


def _turns_text(turns):
    """把圈數換成好轉的說法，例如 1/4 圈、1 又 1/2 圈。"""
    quarters = max(1, round(turns * 8)) / 8  # 以 1/8 圈為單位
    whole, frac = int(quarters), quarters - int(quarters)
    frac_txt = {0.125: "1/8", 0.25: "1/4", 0.375: "3/8", 0.5: "1/2", 0.625: "5/8", 0.75: "3/4", 0.875: "7/8"}.get(frac, "")
    if whole and frac_txt:
        return f"{whole} 又 {frac_txt} 圈"
    return f"{whole} 圈" if whole else f"{frac_txt} 圈"


def knob_plan(mesh, threshold, pitch=0.7):
    """平台四角旋鈕要怎麼轉。

    以四角平均高度為目標：某個角偏高（數值為正）就旋緊旋鈕讓那角降低，偏低就放鬆讓它升高。
    pitch 是螺絲每轉一圈平台移動的 mm（Ender-3 S1 的調平螺絲是 M4，約 0.7 mm）。
    回傳 (steps, warp_only)：steps 依需要調整的量由大到小排；warp_only 表示四角已經平了，
    剩下的高低差來自平台本身變形，靠旋鈕調不掉。
    """
    tol = max(0.02, threshold / 4)
    steps = []
    for k, d in sorted(mesh["corners"].items(), key=lambda kv: -abs(kv[1])):
        if abs(d) < tol:
            continue
        steps.append({
            "corner": k,
            "name": CORNER_NAMES[k],
            "offset": d,
            "action": "tighten" if d > 0 else "loosen",
            "text": f"{CORNER_NAMES[k]}旋鈕{'旋緊' if d > 0 else '放鬆'}約 {_turns_text(abs(d) / pitch)}"
                    f"（這角{'偏高' if d > 0 else '偏低'} {abs(d):.2f} mm，{'旋緊讓平台降低' if d > 0 else '放鬆讓平台升高'}）",
        })
    warp_only = not steps and mesh["range"] > threshold
    return steps, warp_only


class OctoLogListener(threading.Thread):
    """連上 OctoPrint 的 push（websocket），持續讀序列埠紀錄並找網格。"""

    def __init__(self, base_url, api_key, on_mesh, logger=None):
        super().__init__(daemon=True)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.on_mesh = on_mesh
        self.log = logger
        self.parser = MeshParser()
        self.connected = False
        self.on_current = None   # 每個 current 訊息都會呼叫（攝影機用來拿 Z 高度）

    def _auth(self):
        r = requests.post(self.base_url + "/api/login", json={"passive": True},
                          headers={"X-Api-Key": self.api_key}, timeout=10)
        r.raise_for_status()
        d = r.json()
        return f"{d['name']}:{d['session']}"

    def handle_message(self, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        current = msg.get("current") or msg.get("history") or {}
        if current and self.on_current:
            self.on_current(current)
        for line in current.get("logs") or []:
            mesh = self.parser.feed(line)
            if mesh:
                self.on_mesh(mesh)

    def run(self):
        if websocket is None:
            return
        ws_url = re.sub(r"^http", "ws", self.base_url) + "/sockjs/websocket"
        delay = 5
        while True:
            try:
                auth = self._auth()
                ws = websocket.create_connection(ws_url, timeout=60)
                ws.send(json.dumps({"auth": auth}))
                self.connected, delay = True, 5
                while True:
                    self.handle_message(ws.recv())
            except Exception as e:  # 斷線就等一下重連
                if self.connected and self.log:
                    self.log.warning("OctoPrint websocket 斷線：%s", e)
                self.connected = False
                time.sleep(delay)
                delay = min(delay * 2, 60)
