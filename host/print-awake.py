#!/usr/bin/env python3
"""主機上的防待機小服務（不放在容器裡，要直接跑在筆電上）。要能在 Python 3.6 跑（SLES 15 的系統 python3）。

每 10 秒問網站「現在要不要保持清醒」（也順便拿網站要它做的事，例如重啟 OctoPrint），要的話執行
  systemd-inhibit --what=sleep:idle:handle-lid-switch --mode=block sleep infinity
擋住待機、閒置休眠和闔蓋休眠；網站說不用了就結束它。順便回報有沒有接電源、logind 的闔蓋設定。

只用 Python 標準函式庫。設定（環境變數，或 /etc/print-awake.env）：
  PW_URL      網站網址，預設 http://127.0.0.1:8080
  PW_API_KEY  跟網站的 PW_API_KEY 一樣
  PW_AWAKE_INTERVAL  幾秒問一次，預設 10
  PW_HOST_USER       跑 OctoPrint（rootless Podman）的帳號；沒設就用唯一開了 linger 的帳號
  PW_OCTOPRINT_UNIT  OctoPrint 的 systemd --user 服務，預設 octoprint.service
  PW_AWAKE_OFFLINE_HOURS  網站連不上時，原本擋住的最多再擋幾小時，預設 6
"""
import glob
import json
import os
import signal
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request

URL = os.environ.get("PW_URL", "http://127.0.0.1:8080").rstrip("/")
KEY = os.environ.get("PW_API_KEY", "change-me")
INTERVAL = int(os.environ.get("PW_AWAKE_INTERVAL", "10"))
OFFLINE_MAX = float(os.environ.get("PW_AWAKE_OFFLINE_HOURS", "6")) * 3600
WHAT = "sleep:idle:handle-lid-switch"

proc = None
error = None


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return None


def power():
    ac, batt = None, None
    for d in glob.glob("/sys/class/power_supply/*"):
        typ = read(d + "/type")
        if typ == "Mains":
            v = read(d + "/online")
            if v is not None:
                ac = bool(ac) or v == "1"
        elif typ == "Battery":
            v = read(d + "/capacity")
            if v and v.isdigit():
                batt = int(v)
    return ac, batt


def lid_closed():
    for f in glob.glob("/proc/acpi/button/lid/*/state"):
        s = read(f) or ""
        return "closed" in s
    return None


def lid_settings():
    out = {}
    for prop in ("HandleLidSwitch", "HandleLidSwitchExternalPower", "HandleLidSwitchDocked"):
        try:
            r = subprocess.run(["busctl", "get-property", "org.freedesktop.login1", "/org/freedesktop/login1",
                                "org.freedesktop.login1.Manager", prop], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=5)
            if r.returncode == 0:   # 輸出像：s "suspend"
                out[prop] = r.stdout.split('"')[1] if '"' in r.stdout else r.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return out


def inhibiting():
    return proc is not None and proc.poll() is None


def start(why):
    global proc, error
    if inhibiting():
        return
    proc = subprocess.Popen(["systemd-inhibit", f"--what={WHAT}", "--who=print-workflow", f"--why={why}",
                             "--mode=block", "sleep", "infinity"], stderr=subprocess.PIPE, universal_newlines=True)
    time.sleep(1)
    if proc.poll() is not None:
        error = (proc.stderr.read() or f"systemd-inhibit 結束，代碼 {proc.returncode}").strip()[:200]
        report("無法擋住待機：" + error)
        proc = None
    else:
        error = None
        log("開始擋住待機：" + why)


def stop():
    global proc
    if inhibiting():
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log("解除擋住待機")
    proc = None


def post(path, body):
    req = urllib.request.Request(URL + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-Api-Key": KEY}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def report(message, detail=None):
    """把小服務自己的錯誤回報到網站的「錯誤紀錄」（網站會合併重複的）。"""
    log(message)
    try:
        post("/api/errors/report", {"source": "防待機小服務", "message": message, "detail": detail})
    except Exception:
        pass


def safe(fn, default):
    """讀電源、闔蓋設定時出錯不能讓整個回報失敗：回報錯誤，用預設值繼續。"""
    try:
        return fn()
    except Exception as e:
        report(f"{fn.__name__} 失敗：{type(e).__name__}: {e}", traceback.format_exc())
        return default


def heartbeat():
    ac, batt = safe(power, (None, None))
    body = {"host": socket.gethostname(), "inhibiting": inhibiting(), "can_inhibit": error is None, "error": error,
            "ac_online": ac, "battery_percent": batt, "lid": safe(lid_settings, {}),
            "lid_closed": safe(lid_closed, None)}
    return post("/api/awake/heartbeat", body)


def host_user():
    """跑 OctoPrint 的帳號：PW_HOST_USER，沒設就用唯一開了 linger 的帳號。"""
    u = os.environ.get("PW_HOST_USER")
    if u:
        return u
    users = os.listdir("/var/lib/systemd/linger") if os.path.isdir("/var/lib/systemd/linger") else []
    return users[0] if len(users) == 1 else None


def run_action(a):
    """網站要求的動作。只接受白名單裡的名字，不會執行網站傳來的任意指令。"""
    if a.get("name") != "restart_octoprint":
        return False, "不認得的動作：" + str(a.get("name"))
    user = host_user()
    if not user:
        return False, "不知道 OctoPrint 跑在哪個帳號，請在 /etc/print-awake.env 設定 PW_HOST_USER"
    unit = os.environ.get("PW_OCTOPRINT_UNIT", "octoprint.service")
    cmd = ["systemctl", "--user", "--machine=%s@.host" % user, "restart", unit]
    log("網站要求重啟 OctoPrint：" + " ".join(cmd))
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, "%s: %s" % (type(e).__name__, e)
    if r.returncode:
        return False, (r.stderr or r.stdout or "systemctl 結束代碼 %d" % r.returncode).strip()[:400]
    return True, "已重啟 %s（帳號 %s）" % (unit, user)


def do_actions(actions):
    for a in actions or []:
        try:
            ok, msg = run_action(a)
        except Exception as e:
            ok, msg = False, "%s: %s" % (type(e).__name__, e)
        if not ok:
            log("動作失敗：" + msg)
        try:
            post("/api/awake/action-result", {"id": a.get("id"), "ok": ok, "message": msg})
        except Exception as e:
            log("回報動作結果失敗：%s" % e)


def main():
    signal.signal(signal.SIGTERM, lambda *a: (stop(), sys.exit(0)))
    last_ok = time.time()
    log(f"print-awake 啟動，網站 {URL}")
    while True:
        try:
            d = heartbeat()
            last_ok = time.time()
            do_actions(d.get("actions"))
            if d.get("keep_awake"):
                start(d.get("why") or "3D 列印中")
            else:
                stop()
        except Exception as e:   # 網站連不上：原本有擋就繼續擋（印表機可能還在印），太久才放掉
            if not isinstance(e, (urllib.error.URLError, OSError, ValueError)):
                report(f"小服務本身出錯：{type(e).__name__}: {e}", traceback.format_exc())   # 程式錯誤，不是連線問題
            if inhibiting() and time.time() - last_ok > OFFLINE_MAX:
                log(f"網站連不上超過 {OFFLINE_MAX / 3600:g} 小時，解除擋住待機")
                stop()
            elif int(time.time()) % 300 < INTERVAL:
                log(f"網站連不上：{e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
