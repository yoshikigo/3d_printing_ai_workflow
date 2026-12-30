"""把 PrusaSlicer 內建的 Creality 設定檔攤平成一個 .ini，給 PrusaSlicer CLI 用 --load 載入。

PrusaSlicer 的廠商設定檔用 inherits 串起很多片段，CLI 不能直接用預設名稱，所以這裡先解開。

用法：
  python agent/make_profile.py -o profiles/ender3s1.ini
  python agent/make_profile.py --print "0.16 mm OPTIMAL (0.4 mm nozzle) @CREALITY" --filament "Generic PETG @CREALITY" -o x.ini
  python agent/make_profile.py --list print      # 列出可用的列印設定

預設會在開始 G-code 的 G28 後面加上 G29（探測 16 點）和 M420 S1 V（把網格印出來給網站檢查）。
如果你在 PrusaSlicer 介面裡有自己調過的設定，也可以從介面「檔案 → 匯出 → 匯出設定」存成 .ini 直接用。
"""
import argparse
import configparser
import glob
import os
import re
import sys

PRINTER = "Creality Ender-3 S1 (0.4 mm nozzle)"
PRINT = "0.20 mm NORMAL (0.4 mm nozzle) @CREALITY"
FILAMENT = "Generic PLA @CREALITY"
LEVEL_LINES = "G29 ; probe 16 points (added by print-workflow)\\nM420 S1 V ; enable mesh and report it to the workflow site"


def find_vendor_ini():
    env = os.environ.get("PRUSASLICER_PROFILES")
    candidates = [env] if env else []
    candidates += ["/usr/share/PrusaSlicer/profiles", "/usr/share/prusa-slicer/profiles",
                   os.path.expanduser("~/.var/app/com.prusa3d.PrusaSlicer/config/PrusaSlicer/vendor"),
                   os.path.expanduser("~/.config/PrusaSlicer/vendor")]
    candidates += glob.glob("/var/lib/flatpak/app/com.prusa3d.PrusaSlicer/current/active/files/share/PrusaSlicer/profiles")
    candidates += glob.glob(os.path.expanduser(
        "~/.local/share/flatpak/app/com.prusa3d.PrusaSlicer/current/active/files/share/PrusaSlicer/profiles"))
    for d in candidates:
        if d and os.path.isfile(os.path.join(d, "Creality.ini")):
            return os.path.join(d, "Creality.ini")
    sys.exit("找不到 PrusaSlicer 的 Creality.ini，請用 PRUSASLICER_PROFILES 指定 profiles 資料夾")


def load(path):
    cp = configparser.RawConfigParser(strict=False, interpolation=None, delimiters=("=",))
    cp.optionxform = str
    with open(path, encoding="utf-8") as fh:
        cp.read_file(fh)
    return cp


def resolve(cp, kind, name, seen=None):
    seen = seen or set()
    sec = f"{kind}:{name}"
    if sec in seen:
        return {}
    seen.add(sec)
    if not cp.has_section(sec):
        sys.exit(f"找不到設定 [{sec}]")
    out = {}
    raw = dict(cp.items(sec))
    for parent in [p.strip() for p in raw.get("inherits", "").split(";") if p.strip()]:
        out.update(resolve(cp, kind, parent, seen))
    out.update({k: v for k, v in raw.items() if k not in ("inherits", "renamed_from", "alias")})
    return out


def build(printer, print_, filament, probe=True):
    cp = load(find_vendor_ini())
    cfg = {}
    for kind, name in (("print", print_), ("filament", filament), ("printer", printer)):
        part = resolve(cp, kind, name)
        part.pop("compatible_printers_condition", None)
        part.pop("compatible_prints_condition", None)
        part.pop("compatible_printers", None)
        part.pop("compatible_prints", None)
        cfg.update(part)
    if probe and "G29" not in cfg.get("start_gcode", ""):
        cfg["start_gcode"] = re.sub(r"(G28[^\\]*)", lambda m: m.group(1) + "\\n" + LEVEL_LINES,
                                    cfg["start_gcode"], count=1)
    cfg["thumbnails"] = "300x300/PNG"
    cfg["binary_gcode"] = "0"
    cfg["host_type"] = "octoprint"
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--printer", default=PRINTER)
    ap.add_argument("--print", dest="print_", default=PRINT)
    ap.add_argument("--filament", default=FILAMENT)
    ap.add_argument("--no-probe", action="store_true", help="不要在開始 G-code 加 G29")
    ap.add_argument("--list", choices=["print", "filament"])
    ap.add_argument("-o", "--output")
    a = ap.parse_args()
    if a.list:
        cp = load(find_vendor_ini())
        for s in cp.sections():
            if s.startswith(a.list + ":") and "*" not in s and "@CREALITY" in s:
                print(s.split(":", 1)[1])
        return
    cfg = build(a.printer, a.print_, a.filament, not a.no_probe)
    text = "".join(f"{k} = {v}\n" for k, v in sorted(cfg.items()))
    if a.output:
        os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
        with open(a.output, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"已寫入 {a.output}（{len(cfg)} 項設定）")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
