"""YOLO 訓練與推論服務（跑在 Arch NUC 的 GPU 上，用 podman，見 README）。

網站把 YOLO 格式的資料集 zip 送來 → 用 Ultralytics 訓練 → 每一版存在 /data/runs/vN，
記下驗證集的 precision、recall、mAP50、mAP50-95。可以切換使用中的版本，/predict 用使用中的版本推論。

環境變數：
  TRAINER_TOKEN   設了就要 Authorization: Bearer <token>（網站那邊設 PW_TRAINER_TOKEN）
  TRAINER_DATA    存資料的地方，預設 /data
  TRAINER_DEVICE  訓練和推論用的裝置，預設 0（容器裡看到的第一張卡）
  TRAINER_IMGSZ   圖片大小，預設 640
  TRAINER_BATCH   批次大小，預設 -1（依剩下的顯示記憶體自動決定，跟 Ollama 共用顯卡時比較安全）
  ROBOFLOW_API_KEY  用公開資料集訓練基礎模型時，下載 Roboflow Universe 資料集要的 API key（免費帳號就有）

公開資料集（POST /pretrain）：還沒有自己的 300 張之前，先用網路上公開標註好的炒麵（spaghetti）資料
訓練一個基礎模型，YOLO 層就能先用；之後用自己畫面訓練時，自動從這個基礎模型接著微調（base_model=auto）。
"""
import json
import os
import random
import shutil
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

from flask import Flask, abort, jsonify, request

DATA = Path(os.environ.get("TRAINER_DATA", "/data"))
TOKEN = os.environ.get("TRAINER_TOKEN", "")
DEVICE = os.environ.get("TRAINER_DEVICE", "0")
IMGSZ = int(os.environ.get("TRAINER_IMGSZ", "640"))
BATCH = float(os.environ.get("TRAINER_BATCH", "-1"))   # -1 = 依剩下的顯示記憶體自動決定；0.5 = 用一半
STATE = DATA / "state.json"

app = Flask(__name__)
lock = threading.Lock()
job = {"state": "idle"}          # idle / training / done / failed
_models = {}


def load_yolo(path):
    """分開寫，測試可以換成假的。"""
    from ultralytics import YOLO
    return YOLO(path)


def state():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"versions": [], "active": None}


def save_state(st):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    tmp.replace(STATE)


@app.before_request
def auth():
    if TOKEN and request.path != "/hc" and request.headers.get("Authorization") != f"Bearer {TOKEN}":
        abort(401)


@app.get("/hc")
def hc():
    return "ok"


@app.get("/status")
def status():
    st = state()
    return jsonify(versions=st["versions"], active=st["active"], job=job)


def _metrics(res):
    d = getattr(res, "results_dict", None) or {}
    pick = {"precision": "metrics/precision(B)", "recall": "metrics/recall(B)", "map50": "metrics/mAP50(B)",
            "map50_95": "metrics/mAP50-95(B)"}
    return {k: round(float(d[v]), 4) for k, v in pick.items() if v in d}


def _train(version, ds_dir, epochs, base, extra=None):
    try:
        model = load_yolo(base)

        def on_epoch(trainer):
            job.update(epoch=int(trainer.epoch) + 1, epochs=int(trainer.epochs))
        if hasattr(model, "add_callback"):
            model.add_callback("on_train_epoch_end", on_epoch)
        res = model.train(data=str(ds_dir / "data.yaml"), epochs=epochs, imgsz=IMGSZ, device=DEVICE,
                          batch=int(BATCH) if BATCH >= 1 or BATCH == -1 else BATCH,
                          project=str(DATA / "runs"), name=version, exist_ok=True, verbose=False)
        best = DATA / "runs" / version / "weights" / "best.pt"
        counts = {s: len(list((ds_dir / "images" / s).glob("*.jpg"))) for s in ("train", "val")}
        with lock:
            st = state()
            st["versions"].append({"version": version, "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "base": base,
                                   "epochs": epochs, "images": counts, "metrics": _metrics(res), "weights": str(best),
                                   "kind": "own", **(extra or {})})
            if st["active"] is None:
                st["active"] = version          # 第一版直接啟用；之後由使用者在網站上切換
            save_state(st)
        job.update(state="done", finished=time.strftime("%Y-%m-%dT%H:%M:%S"))
    except Exception as e:
        job.update(state="failed", error=str(e)[:500])


# ------------------------------------------------------------------ 公開資料集
PUBLIC = {
    "roboflow": {
        "label": "Roboflow Universe：bu-engme500-vision-project / fdm-failures-spaghetti v1",
        "url": "https://universe.roboflow.com/bu-engme500-vision-project/fdm-failures-spaghetti",
        "license": "CC BY 4.0（使用時要標示來源）",
        "workspace": "bu-engme500-vision-project", "project": "fdm-failures-spaghetti", "version": 1,
    },
    "hf": {
        "label": "Hugging Face：Javiai/failures-3D-print（Javiai/3dprintfails-yolo5vs 的訓練資料）",
        "url": "https://huggingface.co/datasets/Javiai/failures-3D-print",
        "license": "資料集頁面寫 unknown（模型 Javiai/3dprintfails-yolo5vs 是 Apache-2.0），只建議個人使用",
        "dataset": "Javiai/failures-3D-print",
        # 類別：0 error、1 extrusor（噴頭）、2 part（模型）、3 spaghetti
        "spaghetti": 3, "ambiguous": 0,
    },
}
HTTP_TIMEOUT = 60


def _get(url, **kw):
    import requests
    r = requests.get(url, timeout=kw.pop("timeout", HTTP_TIMEOUT), **kw)
    r.raise_for_status()
    return r


def fetch_roboflow(dst):
    """下載 Roboflow 資料集（YOLOv8 格式）到 dst，回傳 dst。要 ROBOFLOW_API_KEY。"""
    key = os.environ.get("ROBOFLOW_API_KEY", "")
    if not key:
        raise RuntimeError("沒有設定 ROBOFLOW_API_KEY（在 /etc/3d-print/secrets.env 加上，重啟 print-trainer）")
    p = PUBLIC["roboflow"]
    api = f"https://api.roboflow.com/{p['workspace']}/{p['project']}/{p['version']}/yolov8"
    link = None
    for _ in range(30):                     # Roboflow 第一次要先產生匯出檔，可能要等一下
        d = _get(api, params={"api_key": key}).json()
        link = (d.get("export") or {}).get("link")
        if link:
            break
        time.sleep(5)
    if not link:
        raise RuntimeError("Roboflow 沒有給下載連結（匯出還沒準備好），稍後再試")
    import io
    with zipfile.ZipFile(io.BytesIO(_get(link, timeout=600).content)) as z:
        _safe_extract(z, dst)
    return dst


def fetch_hf(dst):
    """用 Hugging Face 的 datasets-server API 下載（不用另外裝套件），存成 YOLO 格式：dst/images、dst/labels。"""
    p = PUBLIC["hf"]
    (dst / "images").mkdir(parents=True, exist_ok=True)
    (dst / "labels").mkdir(parents=True, exist_ok=True)
    rows, offset = [], 0
    while True:
        d = _get("https://datasets-server.huggingface.co/rows",
                 params={"dataset": p["dataset"], "config": "default", "split": "train",
                         "offset": offset, "length": 100}).json()
        rows += [r["row"] for r in d.get("rows") or []]
        offset += 100
        if offset >= (d.get("num_rows_total") or 0):
            break
    kept = 0
    for row in rows:
        cats = row["objects"]["categories"]
        if p["ambiguous"] in cats and p["spaghetti"] not in cats:
            continue      # 只有 error（不知道是哪種失敗）的不要，免得當成正常的
        w, h = float(row["width"]), float(row["height"])
        lines = [f"0 {(x + bw / 2) / w:.6f} {(y + bh / 2) / h:.6f} {bw / w:.6f} {bh / h:.6f}"
                 for (x, y, bw, bh), c in zip(row["objects"]["bbox"], cats) if c == p["spaghetti"]]
        # 資料卡說 bbox 是 [x_center, y_center, w, h]，但實際值像左上角座標；兩種都檢查，超出圖外就改用中心解讀
        if any(float(v) > 1.0 for line in lines for v in line.split()[1:3]):
            lines = [f"0 {x / w:.6f} {y / h:.6f} {bw / w:.6f} {bh / h:.6f}"
                     for (x, y, bw, bh), c in zip(row["objects"]["bbox"], cats) if c == p["spaghetti"]]
        name = f"hf_{row['image_id']}"
        (dst / "images" / f"{name}.jpg").write_bytes(_get(row["image"]["src"]).content)
        (dst / "labels" / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
        kept += 1
    if not kept:
        raise RuntimeError("Hugging Face 資料集沒有可用的圖片")
    return dst


def _safe_extract(z, dst):
    for name in z.namelist():
        if name.startswith("/") or ".." in Path(name).parts:
            raise RuntimeError(f"zip 裡有不合法的路徑：{name}")
    z.extractall(dst)


def _yolo_pairs(root):
    """在下載下來的資料夾裡找 (圖片, 標註檔, 原本的 split)。"""
    out = []
    for img in root.rglob("*"):
        if img.suffix.lower() not in (".jpg", ".jpeg", ".png") or "images" not in img.parts:
            continue
        parts = list(img.parts)
        i = len(parts) - 1 - parts[::-1].index("images")
        lbl = Path(*parts[:i], "labels", *parts[i + 1:]).with_suffix(".txt")
        split = next((s for s in ("train", "valid", "val", "test") if s in img.parts), None)
        out.append((img, lbl if lbl.exists() else None, split))
    return out


def _class_map(root, want):
    """把來源資料集的類別編號對到我們的類別（只認得炒麵）；對不到的框丟掉。"""
    names = {}
    for y in root.rglob("data.yaml"):
        import re
        txt = y.read_text()
        m = re.search(r"names:\s*\[([^\]]*)\]", txt)
        if m:
            names = {i: n.strip().strip("'\"") for i, n in enumerate(m.group(1).split(","))}
        else:
            names = {int(k): v.strip().strip("'\"") for k, v in re.findall(r"^\s+(\d+):\s*(.+)$", txt, re.M)}
        break
    if not names:
        names = {0: "spaghetti"}
    return {i: want.index("spaghetti") for i, n in names.items() if "spaghetti" in n.lower() or "spagheti" in n.lower()}


def build_public_dataset(ds_dir, sources, names, fetchers=None):
    """下載公開資料集、轉成我們的類別，合併成一個 YOLO 資料集。回傳 (圖片數, 用到的來源說明)。"""
    fetchers = fetchers or {"roboflow": fetch_roboflow, "hf": fetch_hf}
    raw = ds_dir / "_raw"
    for s in ("train", "val"):
        (ds_dir / "images" / s).mkdir(parents=True, exist_ok=True)
        (ds_dir / "labels" / s).mkdir(parents=True, exist_ok=True)
    rnd = random.Random(0)
    n, used = 0, []
    for src in sources:
        root = raw / src
        fetchers[src](root)
        cmap = _class_map(root, names) if src == "roboflow" else {0: names.index("spaghetti")}
        for k, (img, lbl, split) in enumerate(_yolo_pairs(root)):
            lines = []
            for line in (lbl.read_text().splitlines() if lbl else []):
                f = line.split()
                if len(f) == 5 and int(f[0]) in cmap:
                    lines.append(" ".join([str(cmap[int(f[0])])] + f[1:]))
            s = "val" if split in ("valid", "val", "test") or (split is None and rnd.random() < 0.15) else "train"
            stem = f"{src}_{k:05d}"
            shutil.copy2(img, ds_dir / "images" / s / f"{stem}{img.suffix.lower().replace('.jpeg', '.jpg')}")
            (ds_dir / "labels" / s / f"{stem}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
            n += 1
        used.append({"source": src, **{k: PUBLIC[src][k] for k in ("label", "url", "license")}})
    shutil.rmtree(raw, ignore_errors=True)
    if not list((ds_dir / "images" / "val").iterdir()):       # 至少要有一張驗證圖
        first = next((ds_dir / "images" / "train").iterdir())
        shutil.move(str(first), ds_dir / "images" / "val" / first.name)
        lf = ds_dir / "labels" / "train" / (first.stem + ".txt")
        if lf.exists():
            shutil.move(str(lf), ds_dir / "labels" / "val" / lf.name)
    (ds_dir / "data.yaml").write_text(f"path: {ds_dir}\ntrain: images/train\nval: images/val\nnames:\n"
                                      + "".join(f"  {i}: {c}\n" for i, c in enumerate(names)))
    return n, used


def resolve_base(base):
    """base_model：auto＝有公開資料集的基礎模型就從它接著訓練，沒有就用 yolo26n.pt；version:vN＝某一版的權重。"""
    st = state()
    if base in (None, "", "auto"):
        pub = [v for v in st["versions"] if v.get("kind") == "public"]
        return pub[-1]["weights"] if pub else "yolo26n.pt"
    if base.startswith("version:"):
        v = next((x for x in st["versions"] if x["version"] == base.split(":", 1)[1]), None)
        if not v:
            raise ValueError(f"沒有 {base} 這一版")
        return v["weights"]
    return base


@app.post("/pretrain")
def pretrain():
    if job.get("state") in ("training", "downloading"):
        return jsonify(error="正在訓練另一版"), 409
    d = request.get_json(silent=True) or {}
    sources = [s for s in (d.get("sources") or ["roboflow"]) if s in PUBLIC]
    if not sources:
        return jsonify(error="sources 要有 roboflow 或 hf"), 400
    if "roboflow" in sources and not os.environ.get("ROBOFLOW_API_KEY"):
        return jsonify(error="沒有設定 ROBOFLOW_API_KEY（在 NUC 的 /etc/3d-print/secrets.env 加上，重啟 print-trainer）"), 400
    names = d.get("names") or ["spaghetti", "warping", "detached", "blob"]
    if "spaghetti" not in names:
        return jsonify(error="類別裡要有 spaghetti"), 400
    epochs = int(d.get("epochs") or 60)
    base = d.get("base_model") or "yolo26n.pt"
    version = f"v{len(state()['versions']) + 1}"
    ds_dir = DATA / "datasets" / version
    shutil.rmtree(ds_dir, ignore_errors=True)
    ds_dir.mkdir(parents=True)
    job.clear()
    job.update(state="downloading", version=version, kind="public", sources=sources, epoch=0, epochs=epochs,
               started=time.strftime("%Y-%m-%dT%H:%M:%S"))

    def run():
        try:
            n, used = build_public_dataset(ds_dir, sources, names, PUBLIC_FETCHERS)
            job.update(state="training", images=n)
            _train(version, ds_dir, epochs, base, extra={"kind": "public", "sources": used})
        except Exception as e:
            job.update(state="failed", error=str(e)[:500])
    threading.Thread(target=run, daemon=True).start()
    return jsonify(version=version, job=job)


PUBLIC_FETCHERS = None      # 測試時換成假的下載


@app.post("/train")
def train():
    if job.get("state") in ("training", "downloading"):
        return jsonify(error="正在訓練另一版"), 409
    f = request.files.get("dataset")
    if not f:
        return jsonify(error="要上傳 dataset（zip）"), 400
    epochs = int(request.form.get("epochs", 80))
    try:
        base = resolve_base(request.form.get("base_model", "auto"))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    version = f"v{len(state()['versions']) + 1}"
    ds_dir = DATA / "datasets" / version
    shutil.rmtree(ds_dir, ignore_errors=True)
    ds_dir.mkdir(parents=True)
    with zipfile.ZipFile(f.stream) as z:
        for name in z.namelist():           # 不接受跳出資料夾的路徑
            if name.startswith("/") or ".." in Path(name).parts:
                return jsonify(error=f"zip 裡有不合法的路徑：{name}"), 400
        z.extractall(ds_dir)
    yaml = ds_dir / "data.yaml"
    yaml.write_text(yaml.read_text().replace("path: .", f"path: {ds_dir}"))
    job.clear()
    job.update(state="training", version=version, epoch=0, epochs=epochs, started=time.strftime("%Y-%m-%dT%H:%M:%S"))
    threading.Thread(target=_train, args=(version, ds_dir, epochs, base), daemon=True).start()
    return jsonify(version=version, job=job)


@app.post("/activate")
def activate():
    v = (request.get_json(silent=True) or {}).get("version")
    with lock:
        st = state()
        if v not in [x["version"] for x in st["versions"]]:
            return jsonify(error=f"沒有 {v} 這一版"), 404
        st["active"] = v
        save_state(st)
    return jsonify(active=v)


@app.post("/predict")
def predict():
    st = state()
    if not st["active"]:
        return jsonify(error="還沒有訓練好的模型"), 503
    ver = next(x for x in st["versions"] if x["version"] == st["active"])
    if ver["version"] not in _models:
        _models.clear()
        _models[ver["version"]] = load_yolo(ver["weights"])
    model = _models[ver["version"]]
    f = request.files.get("file")
    if not f:
        return jsonify(error="要上傳 file"), 400
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(f.read())).convert("RGB")
    res = model.predict(img, conf=0.1, imgsz=IMGSZ, device=DEVICE, verbose=False)[0]
    names = res.names
    dets = []
    for xyxyn, cls, conf in zip(res.boxes.xyxyn.tolist(), res.boxes.cls.tolist(), res.boxes.conf.tolist()):
        dets.append({"name": names[int(cls)], "conf": round(float(conf), 3), "box": [round(v, 4) for v in xyxyn]})
    return jsonify(version=ver["version"], detections=dets)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("TRAINER_PORT", "8765")))
