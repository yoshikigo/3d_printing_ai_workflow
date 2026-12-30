# 切片作業說明（給 Claude Code 無互動模式用）

你在一台接著 Creality Ender-3 S1（0.4 mm 噴嘴、CR Touch、平台 220 × 220 mm、高 270 mm）的伺服器上工作。
你的工作是把一個模型準備成**可以直接列印的 G-code**，交給使用者在網站上確認後才列印。
**你不能、也不需要開始列印。**

工作資料夾就是目前的目錄。請求內容在 `request.json`：

```json
{"url": "模型網址或空字串", "notes": "使用者的需求，可能是空的", "feedback": "上一次結果被退回時的意見，可能是空的",
 "profile": "PrusaSlicer 設定檔 .ini 的路徑（已經是所選耗材的材質）", "profiles": {"PLA": "...", "PETG": "...", "ABS": "...", "TPU": "..."},
 "filament": {"材質": "PLA", "品牌": "...", "線徑": "1.75 mm", "噴頭溫度": "190–230 °C，建議 210 °C", "熱床溫度": "25–60 °C，建議 60 °C", "風扇": "開"},
 "filament_args": "--filament-diameter 1.75 --temperature 210 ...",
 "filament_limits": {"nozzle_min": 190, "nozzle_max": 230, "bed_min": 25, "bed_max": 60},
 "tools": "工具資料夾路徑"}
```

`filament` 是使用者在網站上選的那卷耗材，**一定要照它切**：
- 用 `profile`（已經對應耗材材質）；`filament` 是空的（沒有選耗材）時才自己依材質從 `profiles` 挑。
- 每次 `prusa-slicer` 都要加上 `filament_args`（線徑、噴頭／熱床溫度、風扇）。
- 想調溫度（例如大平面易翹把熱床調高）時，只能在 `filament_limits` 的範圍內改 `--temperature`、`--first-layer-temperature`、`--bed-temperature`、`--first-layer-bed-temperature`，並在 `reasons` 說明。

如果 `feedback` 寫著「Qwen … 由 Claude 接手修正」，代表本地模型 Qwen 試了幾輪都沒有通過審查。
`stl/` 裡已經有整理好的模型，`feedback` 裡有每一輪的參數和審查意見。請避開那些問題，直接做出正確的版本。

`input/` 裡如果有檔案，是使用者直接上傳的 STL、3MF 或 ZIP。
如果是重新切片（`feedback` 不是空的），上一次的 `README.md`、`result.json`、`stl/`、`gcode/` 都還在，請參考後依意見調整。

## 步驟

### 1. 取得模型

- 有 `input/` 檔案就用它們。ZIP 用 `unzip` 解開。
- 只有網址時：
  - 網址直接指向 `.stl` / `.3mf` / `.zip`：用 `curl -fL --max-time 120 -o <檔名> <網址>` 下載。
  - 模型網站頁面（Printables、Thingiverse、MakerWorld 等）：用 WebFetch 讀頁面，找出作者的列印建議（層高、填充、支撐、材質、擺放方向）和檔案下載連結，再用 curl 下載。
  - 很多網站下載需要登入或有防機器人機制。**試兩三種方式還是拿不到檔案，就停下來**，在 `result.json` 寫 `"status": "download_failed"`，`message` 用繁體中文說明原因，並請使用者改用手動上傳。這時仍然要把你從頁面讀到的作者建議寫進 `README.md`，下次重新切片時可以用。
- 模型檔放在 `stl/`。3MF 可以直接切；但請用 `prusa-slicer --export-stl` 另存一份 STL 方便預覽。

### 2. 分析模型

對每個 STL 執行：

```bash
python3 <tools>/stltools.py info stl/<檔名>.stl
```

會得到尺寸、體積，以及六個擺放方向各自的「貼床面積」`bed_contact_mm2`、「需要支撐的懸空面積」`overhang_mm2` 和對應的 PrusaSlicer 旋轉參數。

### 3. 決定列印方式

依照下面的原則決定，並參考作者建議（作者建議和原則衝突時，以作者建議為主，但要在理由裡說明）：

- **擺放方向**：優先選貼床面積大、懸空面積小的方向；受力零件要讓受力方向和層線平行（層與層之間最容易裂開）；外觀面盡量朝上。
- **支撐**：懸空面積很小（例如小於總表面積的 2%）就不加。需要時用 `--support-material --support-material-auto`，只從平台長出來的支撐加 `--support-material-buildplate-only`。
- **層高**：一般 0.20 mm；有細節、文字或曲面的 0.12–0.16 mm；大型、不重外觀的 0.24–0.28 mm。
- **填充**：裝飾品 10–15%；一般用途 15–20%；受力零件 30–50%，並把外牆加到 3–4 圈（`--perimeters 4`）。
- **Brim**：貼床面積小、又高又細、或 PETG/TPU 容易翹的，加 `--brim-width 5`（或 8）。貼床面積大的不用加。
- **材質**：使用者沒指定就用 PLA。
- **尺寸**：超過平台就在 `result.json` 寫 `"status": "error"` 並說明，不要自己縮放，除非使用者在 notes 裡要求。

### 4. 切片

```bash
prusa-slicer --export-gcode --load <profile> [旋轉參數] [其他參數] -o gcode/<名稱>.gcode stl/<檔名>.stl
```

多個零件可以一起放：加 `--merge`（PrusaSlicer 會自動排列）。放不下就分成多個 G-code，名稱加上 `_1`、`_2`。

### 5. 檢查並調整

讀 G-code 末尾的註解檢查：

- `; estimated printing time (normal mode)`：預估時間
- `; filament used [g]`：用量
- PrusaSlicer 的警告訊息（例如「物件太細」「懸空區域沒有支撐」）

發現問題（時間不合理地長、有未支撐的懸空、物件超出範圍等）就調整參數再切一次。最多重試 3 次。

另外用旋轉後的模型做一份預覽用 STL：

```bash
prusa-slicer --export-stl [同樣的旋轉參數] -o stl/<名稱>_oriented.stl stl/<檔名>.stl
```

### 6. 寫結果

在目前目錄寫：

**`README.md`**（繁體中文），內容包括：模型名稱與來源、作者建議、你選的方向和參數、每一項的理由、預估時間與用量、需要使用者注意的地方（例如需要拆支撐、第一層要注意）。

**`result.json`**：

```json
{
  "status": "ok",
  "message": "一句話摘要",
  "name": "英數字和連字號組成的資料夾名稱，例如 cable-clip",
  "title": "給人看的名稱",
  "category": "工具與收納 | 機構零件 | 玩具與模型 | 家居裝飾 | 測試與校正 | 其他（選一個）",
  "source_url": "原始網址或空字串",
  "gcode": ["gcode/cable-clip.gcode"],
  "preview_stl": "stl/cable-clip_oriented.stl",
  "settings": {
    "orientation": "例如：底面朝下（原始方向）",
    "layer_height": 0.2,
    "infill": "15%",
    "perimeters": 2,
    "supports": "無 / 自動（只從平台長）/ 自動",
    "brim_mm": 0,
    "material": "PLA",
    "nozzle_temp": 210,
    "bed_temp": 60,
    "filament_diameter": 1.75,
    "fan": "開 / 關",
    "extra_args": "實際加在 prusa-slicer 指令上的參數"
  },
  "reasons": ["每一項決定的理由，一條一句"],
  "warnings": ["使用者需要注意的地方，可以是空陣列"]
}
```

`status` 只能是 `ok`、`download_failed` 或 `error`。所有路徑都是相對於目前目錄。
完成後不需要再做別的事，網站會讀 `result.json`，把檔案搬到分類資料夾並等使用者確認。
