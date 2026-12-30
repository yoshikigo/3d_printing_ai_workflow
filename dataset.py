"""主動學習：把看圖模型（Qwen3-VL）或 Claude 判斷過的攝影機畫面，自動存成 YOLO 標註資料集。

- 標籤優先順序：使用者修正 > Claude > Qwen。只有偵測模型看過、沒有 LLM 判斷的畫面不收。
- 類別：spaghetti 炒麵、warping 翹邊、detached 脫板、blob 噴頭結塊、normal 正常。
  YOLO 只學「有框」的類別，所以 normal 是沒有框的背景圖（標註檔是空的），這是 YOLO 的標準做法，
  可以教模型「這種畫面不要亂報」。
- 框：Qwen 回的 box（0 到 1000）→ YOLO／Obico 的框 → 都沒有就用平台區域，並標成「要檢查」。
- 印完的回饋：成功的那一件，被 Qwen 判成失敗的畫面標成「要檢查，建議改成正常」；
  失敗而且備註寫了炒麵／翹邊／脫板／結塊，後半段被判正常的畫面標成「要檢查」並建議那個類別。
- 匯出：YOLO 格式 zip（images/、labels/、data.yaml）。累積到門檻（預設 300 張）網站提示可以訓練，
  按下去就把 zip 送到 Arch 上的訓練服務（trainer/server.py）。
"""
import io
import json
import os
import shutil
import time
import zipfile
from pathlib import Path

import requests
from flask import abort, jsonify, request, send_file

import detectors
import llm

SCHEMA = """
CREATE TABLE IF NOT EXISTS dataset_items (
  id INTEGER PRIMARY KEY, event_id INTEGER UNIQUE, job_id INTEGER, model_id INTEGER, created_at TEXT,
  image TEXT, width INTEGER, height INTEGER, label TEXT, source TEXT, boxes TEXT, box_source TEXT,
  needs_review INTEGER DEFAULT 0, suggest TEXT, note TEXT, reviewed INTEGER DEFAULT 0, updated_at TEXT);
"""
BOX_CLASSES = [c for c in detectors.CLASSES if c != "normal"]     # YOLO 的類別編號照這個順序
PROBLEM_TO_CLASS = {"spaghetti": "spaghetti", "warping": "warping", "detached": "detached", "blob": "blob",
                    "none": "normal"}
FEEDBACK_WORDS = {"spaghetti": ("炒麵", "亂絲", "拉絲成團", "spaghetti"), "warping": ("翹", "warp"),
                  "detached": ("脫板", "掉下", "飛走", "移位", "detach"), "blob": ("結塊", "包覆", "blob")}
NORMAL_EVERY = 600        # 一般的「正常」畫面每件每 10 分鐘最多收一張（觸發過的誤報畫面全收）
DEFAULTS = {"dataset_threshold": "300", "dataset_last_train_count": "0", "yolo_epochs": "80",
            "yolo_base_model": "auto"}   # auto：有公開資料集的基礎模型就從它接著微調


def _size(path):
    from PIL import Image
    with Image.open(path) as im:
        return im.size


class Dataset:
    def __init__(self, app, connect, now, data_dir, camera):
        self.app, self.connect, self.now, self.camera = app, connect, now, camera
        self.dir = Path(data_dir) / "dataset"
        (self.dir / "images").mkdir(parents=True, exist_ok=True)
        with connect() as con:
            con.executescript(SCHEMA)
        self._routes()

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

    def setting(self, key):
        r = self._q("SELECT value FROM settings WHERE key=?", (key,), one=True)
        return r["value"] if r else DEFAULTS[key]

    def set_setting(self, key, value):
        self._q("INSERT OR REPLACE INTO settings VALUES(?, ?)", (key, str(value)), write=True)

    # ------------------------------------------------------------ 收集
    def add_from_event(self, eid):
        e = self._q("SELECT * FROM camera_events WHERE id=?", (eid,), one=True)
        if not e or not e["image"] or not Path(e["image"]).exists():
            return None
        local = json.loads(e["local"] or "{}")
        claude = json.loads(e["claude"] or "null")
        layers = json.loads(e["layers"] or "[]") if "layers" in e else []
        if local.get("role") in ("opencv", "detector") and not claude:
            return None                       # 沒有 LLM 判斷過
        if claude:
            label = (claude.get("problem_class") or ("normal" if not claude.get("confirmed") else None))
            if not claude.get("confirmed"):
                label = "normal"
            source = "claude"
        elif local.get("status") == "error":
            return None
        else:
            label = PROBLEM_TO_CLASS.get(local.get("problem")) if local.get("status") != "ok" else "normal"
            if local.get("status") != "ok" and local.get("confidence", 0) < 0.5:
                label = "normal"
            source = "qwen"
        if label not in detectors.CLASSES:
            return None                       # 例如錯層、擠出中斷：不在 YOLO 類別裡
        triggered = e["kind"].startswith(("cv_", "det_"))
        if label == "normal" and not triggered:
            last = self._q("SELECT created_at FROM dataset_items WHERE job_id=? AND label='normal' ORDER BY id DESC LIMIT 1",
                           (e["job_id"],), one=True)
            if last and time.time() - time.mktime(time.strptime(last["created_at"][:19], "%Y-%m-%dT%H:%M:%S")) < NORMAL_EVERY:
                return None
        w, h = _size(e["image"])
        boxes, box_source = [], None
        if label != "normal":
            boxes, box_source = self._guess_boxes(label, local, layers, w, h)
        dest = self.dir / "images" / f"e{eid}.jpg"
        shutil.copyfile(e["image"], dest)
        needs = int(source == "qwen" and label != "normal" or box_source == "roi")
        return self._q("INSERT OR IGNORE INTO dataset_items(event_id,job_id,model_id,created_at,image,width,height,label,source,"
                       "boxes,box_source,needs_review,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (eid, e["job_id"], e["model_id"], self.now(), str(dest), w, h, label, source,
                        json.dumps(boxes), box_source, needs, self.now()), write=True)

    def _guess_boxes(self, label, local, layers, w, h):
        b = local.get("box")
        if isinstance(b, list) and len(b) == 4 and all(isinstance(x, (int, float)) for x in b):
            x1, y1, x2, y2 = [min(1, max(0, v / 1000)) for v in b]
            if x2 - x1 > 0.01 and y2 - y1 > 0.01:
                return [{"cls": label, "box": [x1, y1, x2, y2]}], "qwen"
        for r in layers:
            for bx in r.get("boxes") or []:
                if r["layer"] == "yolo" and bx.get("box"):
                    return [{"cls": label, "box": bx["box"]}], "yolo"
                if r["layer"] == "obico" and bx.get("cxcywh_px"):
                    cx, cy, bw, bh = bx["cxcywh_px"]
                    return [{"cls": label, "box": [max(0, (cx - bw / 2) / w), max(0, (cy - bh / 2) / h),
                                                   min(1, (cx + bw / 2) / w), min(1, (cy + bh / 2) / h)]}], "obico"
        try:
            x, y, rw, rh = json.loads(self.camera.settings()["cam_roi_bed"])
        except (ValueError, KeyError):
            x, y, rw, rh = 0.1, 0.5, 0.8, 0.45
        return [{"cls": label, "box": [x, y, x + rw, y + rh]}], "roi"

    def apply_feedback(self, job_id, result, notes):
        """印完的回饋：跟模型的判斷矛盾的畫面標成要檢查。"""
        items = self._q("SELECT * FROM dataset_items WHERE job_id=? AND reviewed=0 ORDER BY id", (job_id,))
        if not items:
            return 0
        n = 0
        if result == "success":
            for it in items:
                if it["label"] != "normal" and it["source"] == "qwen":
                    self._q("UPDATE dataset_items SET needs_review=1, suggest='normal', note=? WHERE id=?",
                            ("這件最後印成功，Qwen 可能誤判", it["id"]), write=True)
                    n += 1
        else:
            text = (notes or "").lower()
            hit = next((c for c, words in FEEDBACK_WORDS.items() if any(w in text for w in words)), None)
            if hit:
                for it in items[len(items) // 2:]:
                    if it["label"] == "normal":
                        self._q("UPDATE dataset_items SET needs_review=1, suggest=?, note=? WHERE id=?",
                                (hit, f"印完回報「{notes[:60]}」，這張可能其實是{detectors.CLASS_ZH[hit]}", it["id"]),
                                write=True)
                        n += 1
        return n

    # ------------------------------------------------------------ 統計與匯出
    def stats(self):
        rows = self._q("SELECT label, source, reviewed, needs_review FROM dataset_items")
        by_label = {c: 0 for c in detectors.CLASSES}
        by_source = {}
        for r in rows:
            by_label[r["label"]] = by_label.get(r["label"], 0) + 1
            by_source[r["source"]] = by_source.get(r["source"], 0) + 1
        total = len(rows)
        threshold = int(self.setting("dataset_threshold"))
        last = int(self.setting("dataset_last_train_count"))
        new = total - last
        ready = total >= threshold and (last == 0 or new >= max(50, threshold // 5))
        return {"total": total, "by_label": by_label, "by_source": by_source,
                "reviewed": sum(r["reviewed"] for r in rows), "needs_review": sum(r["needs_review"] for r in rows),
                "threshold": threshold, "new_since_train": new, "ready_to_train": ready,
                "classes": {c: detectors.CLASS_ZH[c] for c in detectors.CLASSES}}

    def export_zip(self):
        buf = io.BytesIO()
        items = self._q("SELECT * FROM dataset_items ORDER BY id")
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for it in items:
                if not Path(it["image"]).exists():
                    continue
                split = "val" if it["id"] % 7 == 0 else "train"
                name = f"e{it['event_id']}"
                z.write(it["image"], f"images/{split}/{name}.jpg")
                lines = []
                for b in json.loads(it["boxes"] or "[]"):
                    if b["cls"] not in BOX_CLASSES:
                        continue
                    x1, y1, x2, y2 = b["box"]
                    lines.append(f"{BOX_CLASSES.index(b['cls'])} {(x1 + x2) / 2:.6f} {(y1 + y2) / 2:.6f} "
                                 f"{x2 - x1:.6f} {y2 - y1:.6f}")
                z.writestr(f"labels/{split}/{name}.txt", "\n".join(lines) + ("\n" if lines else ""))
            z.writestr("data.yaml", "path: .\ntrain: images/train\nval: images/val\nnames:\n"
                       + "".join(f"  {i}: {c}\n" for i, c in enumerate(BOX_CLASSES)))
            z.writestr("README.txt", "3D 列印失敗偵測資料集（Ender-3 S1 攝影機畫面）。\n"
                       "類別：" + "、".join(f"{i} {c}（{detectors.CLASS_ZH[c]}）" for i, c in enumerate(BOX_CLASSES))
                       + "。正常（normal）是沒有框的背景圖。\n")
        return buf.getvalue(), len(items)

    # ------------------------------------------------------------ 訓練服務
    def trainer(self, method, path, **kw):
        url = self.camera.settings()["cam_trainer_url"].rstrip("/") + path
        headers = {"Authorization": f"Bearer {detectors.TRAINER_TOKEN}"} if detectors.TRAINER_TOKEN else {}
        try:
            r = requests.request(method, url, headers=headers, timeout=kw.pop("timeout", 30), **kw)
        except requests.ConnectionError:
            raise RuntimeError(f"連不上 {url.rsplit('/', 1)[0]}（確認訓練服務有開、Tailscale 有連線）")
        if not r.ok:
            raise RuntimeError(f"訓練服務回應 HTTP {r.status_code}：{r.text[:200]}")
        return r.json()

    def unload_vision_model(self):
        """訓練前把看圖模型從顯示記憶體卸載（Ollama keep_alive=0），讓 YOLO 用整張 3080 Ti。

        下一次攝影機要看圖時 Ollama 會自己再載入。回傳卸載的模型名稱，連不上就回 None。"""
        try:
            ep = self.camera.flow.llm.endpoints("vision")[0]
            requests.post(ep["url"].rstrip("/") + "/api/generate", json={"model": ep["model"], "keep_alive": 0},
                          timeout=30).raise_for_status()
            return ep["model"]
        except Exception:
            return None

    def agreement(self):
        """每個偵測模型（每一版 YOLO、Obico）跟 LLM 最後判斷的一致率。"""
        out = {}
        for e in self._q("SELECT layers FROM camera_events WHERE layers IS NOT NULL"):
            layers = json.loads(e["layers"] or "[]")
            final = next((r for r in reversed(layers) if r["layer"] in ("claude", "vision_model")
                          and r.get("failure") is not None), None)
            if not final:
                continue
            for r in layers:
                if r["layer"] in ("obico", "yolo") and r.get("failure") is not None:
                    key = "obico" if r["layer"] == "obico" else f"yolo:{r.get('version')}"
                    a = out.setdefault(key, {"n": 0, "agree": 0})
                    a["n"] += 1
                    a["agree"] += int(bool(r["failure"]) == bool(final["failure"]))
        for a in out.values():
            a["rate"] = round(a["agree"] / a["n"], 3) if a["n"] else None
        return out

    # ------------------------------------------------------------ routes
    def _routes(self):
        app = self.app

        @app.get("/api/dataset")
        def ds_list():
            where, args = [], []
            if request.args.get("label"):
                where.append("label=?")
                args.append(request.args["label"])
            if request.args.get("review") == "1":
                where.append("needs_review=1")
            sql = "SELECT * FROM dataset_items" + (" WHERE " + " AND ".join(where) if where else "") + \
                  " ORDER BY needs_review DESC, id DESC LIMIT ? OFFSET ?"
            items = self._q(sql, (*args, int(request.args.get("limit", 60)), int(request.args.get("offset", 0))))
            for it in items:
                it["boxes"] = json.loads(it["boxes"] or "[]")
                it.pop("image", None)
            return jsonify(items=items, stats=self.stats())

        @app.get("/api/dataset/<int:iid>/image.jpg")
        def ds_image(iid):
            it = self._q("SELECT image FROM dataset_items WHERE id=?", (iid,), one=True)
            if not it or not Path(it["image"]).exists():
                abort(404)
            return send_file(it["image"], mimetype="image/jpeg")

        @app.patch("/api/dataset/<int:iid>")
        def ds_update(iid):
            d = request.get_json(silent=True) or {}
            it = self._q("SELECT * FROM dataset_items WHERE id=?", (iid,), one=True)
            if not it:
                abort(404)
            label = d.get("label", it["label"])
            if label not in detectors.CLASSES:
                return jsonify(error="類別不對"), 400
            boxes = d.get("boxes", json.loads(it["boxes"] or "[]"))
            clean = []
            for b in boxes if label != "normal" else []:
                x1, y1, x2, y2 = [min(1, max(0, float(v))) for v in b["box"]]
                cls = b.get("cls", label)
                if cls not in BOX_CLASSES or x2 - x1 < 0.005 or y2 - y1 < 0.005:
                    return jsonify(error="框的類別或大小不對"), 400
                clean.append({"cls": cls, "box": [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]})
            if label != "normal" and not clean:
                return jsonify(error="不是「正常」的話至少要框一個地方"), 400
            self._q("UPDATE dataset_items SET label=?, boxes=?, source='user', box_source='user', reviewed=1, "
                    "needs_review=0, suggest=NULL, updated_at=? WHERE id=?",
                    (label, json.dumps(clean), self.now(), iid), write=True)
            return jsonify(ok=True)

        @app.delete("/api/dataset/<int:iid>")
        def ds_delete(iid):
            it = self._q("SELECT image FROM dataset_items WHERE id=?", (iid,), one=True)
            if it:
                Path(it["image"]).unlink(missing_ok=True)
                self._q("DELETE FROM dataset_items WHERE id=?", (iid,), write=True)
            return jsonify(ok=True)

        @app.get("/api/dataset/export.zip")
        def ds_export():
            data, n = self.export_zip()
            return send_file(io.BytesIO(data), mimetype="application/zip", as_attachment=True,
                             download_name=f"print-failure-dataset-{time.strftime('%Y%m%d')}.zip")

        @app.post("/api/dataset/settings")
        def ds_settings():
            d = request.get_json(silent=True) or {}
            if "dataset_threshold" in d:
                n = int(d["dataset_threshold"])
                if not 50 <= n <= 10000:
                    return jsonify(error="門檻要在 50 到 10000 之間"), 400
                self.set_setting("dataset_threshold", n)
            if "yolo_epochs" in d:
                n = int(d["yolo_epochs"])
                if not 5 <= n <= 500:
                    return jsonify(error="訓練輪數要在 5 到 500 之間"), 400
                self.set_setting("yolo_epochs", n)
            if d.get("yolo_base_model"):
                self.set_setting("yolo_base_model", str(d["yolo_base_model"]).strip())
            return jsonify(ok=True)

        @app.post("/api/dataset/train")
        def ds_train():
            force = bool((request.get_json(silent=True) or {}).get("force"))
            data, n = self.export_zip()
            if n < 20:
                return jsonify(error=f"資料太少（{n} 張），至少要 20 張才能試訓練"), 400
            # 訓練和看圖模型都在 3080 Ti 上：列印中攝影機要用看圖模型，預設不讓訓練搶顯示記憶體
            try:
                printing = bool(self.camera.octo_status().get("printing"))
            except Exception:
                printing = False
            if printing and not force:
                return jsonify(error="正在列印，攝影機要用 3080 Ti 上的看圖模型，訓練會跟它搶顯示記憶體。建議印完再訓練。",
                               printing=True), 409
            unloaded = None if printing else self.unload_vision_model()
            try:
                res = self.trainer("POST", "/train", files={"dataset": ("dataset.zip", data, "application/zip")},
                                   data={"epochs": self.setting("yolo_epochs"), "base_model": self.setting("yolo_base_model")},
                                   timeout=300)
            except Exception as e:
                return jsonify(error=f"送不到訓練服務：{e}"), 502
            self.set_setting("dataset_last_train_count", n)
            llm.metrics.inc("pw_yolo_trainings_total", {})
            return jsonify(ok=True, unloaded_vision_model=unloaded, **res)

        @app.post("/api/dataset/pretrain")
        def ds_pretrain():
            """還沒有自己的資料時，先用公開資料集（Roboflow／Hugging Face 的炒麵標註）訓練基礎模型。
            規則跟一般訓練一樣：列印中不訓練（除非 force），訓練前先卸載 3080 Ti 上的看圖模型。"""
            d = request.get_json(silent=True) or {}
            try:
                printing = bool(self.camera.octo_status().get("printing"))
            except Exception:
                printing = False
            if printing and not d.get("force"):
                return jsonify(error="正在列印，攝影機要用 3080 Ti 上的看圖模型，訓練會跟它搶顯示記憶體。建議印完再訓練。",
                               printing=True), 409
            sources = [s for s in (d.get("sources") or ["roboflow"]) if s in ("roboflow", "hf")]
            unloaded = None if printing else self.unload_vision_model()
            try:
                res = self.trainer("POST", "/pretrain", json={"sources": sources, "names": BOX_CLASSES,
                                                              "epochs": int(d.get("epochs") or 60)}, timeout=60)
            except Exception as e:
                return jsonify(error=str(e)), 502
            llm.metrics.inc("pw_yolo_trainings_total", {})
            return jsonify(ok=True, unloaded_vision_model=unloaded, **res)

        @app.get("/api/dataset/models")
        def ds_models():
            agree = self.agreement()
            try:
                st = self.trainer("GET", "/status", timeout=8)
                err = None
            except Exception as e:
                st, err = {"versions": [], "active": None, "job": None}, str(e)[:200]
            for v in st.get("versions") or []:
                v["agreement"] = agree.get(f"yolo:{v['version']}")
            return jsonify(trainer=st, trainer_error=err, obico_agreement=agree.get("obico"), stats=self.stats(),
                           settings={k: self.setting(k) for k in DEFAULTS})

        @app.post("/api/dataset/models/activate")
        def ds_activate():
            v = (request.get_json(silent=True) or {}).get("version")
            try:
                return jsonify(ok=True, **self.trainer("POST", "/activate", json={"version": v}))
            except Exception as e:
                return jsonify(error=str(e)), 502
