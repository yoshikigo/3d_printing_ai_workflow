# 3D Printing AI Workflow

A self-hosted agent workflow that takes a 3D model, or a plain-text description of a part, to a finished print. A local model does the routine work, Claude reviews it, and a person approves every print.

![Print queue (demo data)](docs/screenshots/queue.png)

## AI workflow

**From a model to a finished print**

```mermaid
flowchart TD
    TXT["Text description"]:::person --> CAD["Claude builds the part"]:::claude
    CAD --> OK{"Person approves<br/>the shape"}:::person
    OK --> GEO
    IN["Model file or link"]:::person --> GEO["Code measures geometry<br/>and scores difficulty"]:::code
    RULES[("Rules learned<br/>from past reviews")]:::code --> Q
    GEO --> Q["Local Qwen<br/>proposes print settings"]:::local
    Q --> S["PrusaSlicer slices"]:::code
    S --> C{"Claude reviews<br/>stronger model for hard parts"}:::claude
    C -- "rejected, with reasons<br/>(3 rounds by default)" --> Q
    C -- "new general rule" --> RULES
    C -- "still failing" --> T["Claude takes over"]:::claude
    C -- "approved" --> H{"Person approves"}:::person
    T --> H
    H --> P["Print"]:::code
    P --> F["Photo and notes"]:::person
    F --> N["Claude and Qwen<br/>suggest the next version"]:::claude
    N -- "person agrees" --> GEO

    classDef local fill:#d9f2e3,stroke:#1a7f4b,color:#0b2e1c
    classDef claude fill:#fde3d3,stroke:#c4562a,color:#4a1d0a
    classDef person fill:#dbe9ff,stroke:#2f6fdb,color:#0c2450
    classDef code fill:#eceff3,stroke:#6b7685,color:#1c232c
```

**While it prints:** cheap checks run often and call the vision model when something looks wrong. Claude is asked only if the vision model agrees. Intervals are the defaults.

```mermaid
flowchart LR
    CAM["Camera frame<br/>every 15 seconds"]:::code --> CV{"OpenCV"}:::code
    CAM --> DET{"Obico or YOLO<br/>if enabled"}:::local
    CV -- "suspicious" --> VLM{"Local vision<br/>model"}:::local
    DET -- "suspicious" --> VLM
    TM["Fixed check<br/>every 5 minutes"]:::code --> VLM
    VLM -- "suspicious" --> CL{"Claude<br/>confirms"}:::claude
    CL -- "confirmed" --> A["Alert, and pause<br/>if auto-pause is on"]:::person

    classDef local fill:#d9f2e3,stroke:#1a7f4b,color:#0b2e1c
    classDef claude fill:#fde3d3,stroke:#c4562a,color:#4a1d0a
    classDef person fill:#dbe9ff,stroke:#2f6fdb,color:#0c2450
    classDef code fill:#eceff3,stroke:#6b7685,color:#1c232c
```

Green = local model · orange = Claude · blue = person · grey = code or data

- **Draft and review loop:** Qwen drafts, Claude approves or rejects with reasons, up to 3 rounds by default. After that Claude takes over.
- **Model routing:** code scores how hard a part is and sends only the hard ones to a stronger model.
- **Evals:** a fixed set of slicing questions, each run 3 times and scored by code. New rules are adopted only after a before-and-after comparison.
- **Memory that stays small:** review findings become reusable rules, which are merged and pruned on a schedule with backups.
- **Layered vision checks:** OpenCV, then a detection model (Obico or YOLO), then a vision model, then Claude. Cheap checks run often and expensive ones rarely.
- **Human in the loop:** agents only create files. They cannot start a print.
- **Observability:** Langfuse traces for prompts, tokens, latency and cost, plus Prometheus metrics.

**Built with:** Python, Flask, Claude Code, Ollama, PrusaSlicer, OctoPrint, OpenCV, YOLO, Podman.

> The site has no login. Run it on a trusted network only, and stay near a printer that is running.

---

以下是完整的中文說明。主機名稱和路徑都是範例，請換成自己的。

## 3D 列印工作流網站（Ender-3 S1 + OctoPrint）

一個跑在 SLES 筆電上的小網站，接在 OctoPrint 後面，提供：

- **列印與排隊**：上傳 G-code 或從 PrusaSlicer 直接送進來排隊（也可以把檔案拖進頁面），拖曳左邊的把手調整順序、指定耗材，硬體檢查通過後滑動開印；即時看溫度、進度、剩餘時間，可暫停或取消。
- **耗材**：記錄每卷的材質、顏色、品牌、剩餘克數與價格，快用完會提醒；也記錄包裝上的線徑、噴頭／熱床溫度範圍與建議值、風扇開關。自動切片時選一卷耗材，Qwen 只能在這卷的溫度範圍內調整（沒理由就用建議值），PrusaSlicer 會帶入線徑、溫度與風扇設定。
- **新模型自動切片**：貼模型網址或上傳 STL，伺服器上的 Claude Code 會決定擺放方向、支撐、層高、填充和 Brim，用 PrusaSlicer 切片、檢查，依分類存到 `~/3d/<分類>/<模型>/`。網站顯示預覽、預估時間、用量和理由，**你按「確認開始列印」才會印**。
- **用文字描述零件**：寫「內部 76 × 46 mm 的盒子，側面有線孔」，Claude 會建出模型給你看預覽，同意後才切片，也可以附意見修改形狀。
- **列印專案**：同一個模型的每次列印都是一個版本。印完上傳照片、寫回饋，Claude 和本地 Qwen 會一起分析並提出修正，討論後切下一版。
- **攝影機監控**：第一層檢查和列印中定時檢查（本地模型先看，有問題才請 Claude 確認），縮時影片存進專案。
- **平台調平檢查**：讀 CR Touch 探測的 16 點網格，不平就警示，並一步步告訴你哪顆旋鈕要怎麼轉，再測一次直到水平。
- **列印紀錄**：每次列印結束後記錄成功／部分可用／失敗、用量和備註；耗材會自動扣掉用量；失敗的可以一鍵重新排隊。另外統計成功率、累計耗材和時數。

G-code 若是 PrusaSlicer 產生的，網站會自動讀出預估重量、時間和材質。

![列印與排隊](docs/screenshots/queue.png)

刪除工作、紀錄、封存耗材不會先問，畫面下方會出現「復原」，8 秒內可以反悔；離開頁面就會真的刪除。取消列印這種不能反悔的動作才會跳出確認。

手機也能用，深淺色跟著系統設定：

![手機畫面](docs/screenshots/phone.png)

滑動開印、刪除後復原、可以往下拖走的視窗：

![手機操作](docs/screenshots/interactions.png)

```
PrusaSlicer ──(傳送到印表機)──▶ 本網站 :8080（排隊、耗材、紀錄）
                                    │  OctoPrint API
                                    ▼
                               OctoPrint :5000 ──USB──▶ Ender-3 S1
```

## 用 Podman 執行（建議）

OctoPrint 和本網站各跑在一個容器裡（rootless podman＋Quadlet，開機自動啟動），OctoPrint 透過 `--device` 拿到印表機的 USB 序列埠。下面是在 SLES 15 SP6 筆電（ASUS UX330UA）上實際裝過的流程。

> **sudo 貼上多行指令的陷阱**：一次貼好幾行、第一行就要輸入 sudo 密碼時，後面幾行會被密碼提示吃掉。先跑一次 `sudo -v` 輸入密碼再貼，或把指令存成腳本再執行。

### 1. 套件、群組、crun

```bash
sudo zypper install podman git crun openssl
sudo usermod -aG dialout,video $USER     # 印表機 /dev/ttyUSB0、鏡頭 /dev/video0
sudo loginctl enable-linger $USER        # 沒登入也持續執行容器
mkdir -p ~/.config/containers
printf '[engine]\nruntime="crun"\n' >> ~/.config/containers/containers.conf
```

- **加完群組要重開機**。開了 linger，你的 user systemd 會一直在背景跑，登出再登入不會讓它拿到新群組。重開機後 `id` 要看得到 `dialout` 和 `video`。
- **Podman 版本**：SLES 15 SP6 是 podman 4.9（`podman --version`）。這裡的 Quadlet 檔只用 4.9 就支援的設定（例如群組用 `PodmanArgs=--group-add keep-groups`，不用 5.x 才有的 `GroupAdd=`）。設定檔有錯時，`systemctl --user start` 只會說找不到服務，要用 `/usr/lib/systemd/user-generators/podman-user-generator --dryrun 2>&1 | grep -i error` 看原因。
- **keep-groups 需要 crun**：重開機後 `podman info --format '{{.Host.OCIRuntime.Name}}'` 要是 `crun`。

### 2. 印表機的 USB

Ender-3 S1 用 USB-C，筆電這邊用 C 對 A 的線（要是能傳資料的線，不是只能充電的）。印表機開機、接上之後：

```bash
sudo dmesg | grep -i ch341      # 要看到 ch341-uart converter now attached to ttyUSB0
ls -l /dev/ttyUSB0 /dev/video0  # 群組是 dialout、video
```

之後在容器裡 `podman exec octoprint ls -l /dev/ttyUSB0` 看到擁有者是 `nobody nogroup` 是正常的（rootless 的 user namespace），keep-groups 會讓 OctoPrint 照樣用你的 dialout 權限開啟它。

### 3. 下載程式、建映像檔

```bash
git clone https://github.com/yoshikigo/3d_printing_ai_workflow.git ~/3d_printing_workflow
cd ~/3d_printing_workflow
podman build -f Containerfile -t localhost/print-workflow:latest .
```

### 4. 先建 env 檔，再啟動

`~/.config/print-workflow.env` 一定要在啟動前建好，不然 print-workflow 會因為找不到它一直重啟失敗。不要直接複製 `config.example.env`（那是不用容器時的設定，`OCTOPRINT_URL` 這些會蓋掉容器的值）。

```bash
mkdir -p ~/.config/containers/systemd ~/3d
cat > ~/.config/print-workflow.env <<ENV
OCTOPRINT_API_KEY=
PW_API_KEY=$(openssl rand -hex 24)
CLAUDE_CODE_OAUTH_TOKEN=
ENV
chmod 600 ~/.config/print-workflow.env
nano ~/.config/print-workflow.env        # 填 CLAUDE_CODE_OAUTH_TOKEN（見「Claude Code 認證」），其他設定見 config.example.env
cp quadlet/* ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start octoprint print-workflow
```

### 5. OctoPrint 設定精靈

開 http://localhost:5000：

| 步驟 | 怎麼選 |
|---|---|
| Restore backup | 跳過 |
| Access Control | 建立自己的帳號密碼 |
| Online Connectivity Check | 開 |
| Anonymous Usage Tracking | 自己決定 |
| Plugin Blocklist | 開 |
| Webcam | 跳過（網站自己抓圖） |
| Printer Profile | 名稱 Ender-3 S1；220 × 220 × 270 mm；噴嘴 0.4 mm；有熱床 |
| 最後三個安全確認 | 自己看過再勾 |

精靈跑完：

1. 左上 **Connection**：Serial Port `/dev/ttyUSB0`、Baudrate `115200`，勾 **Save connection settings** 和 **Auto-connect on server startup**，按 Connect。狀態要變成 **Operational**。
2. **設定（扳手）→ Application Keys**：名稱填 `print-workflow`，產生後按放大鏡顯示完整的 key，寫進 env 檔再重啟網站：

```bash
sed -i 's/^OCTOPRINT_API_KEY=.*/OCTOPRINT_API_KEY=<剛剛的 key>/' ~/.config/print-workflow.env
systemctl --user restart print-workflow
```

OctoPrint 如果顯示 Python 3.10 已經 EOL 的警告，可以先不管，那是容器映像檔的事，不影響列印。

### 6. Tailscale（只用 serve，不要用 funnel）

網站和 OctoPrint 只聽本機（`127.0.0.1`）。其他電腦（Arch NUC 的 Obico、Prometheus，或手機）用 Tailscale 的 https 網址連。**`tailscale serve` 只能用 443、8443、10000 這三個 port**：

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo systemctl enable --now tailscaled
sudo tailscale up            # 這台以前登入過、要換帳號或改名的話，先 sudo tailscale logout 再 up
sudo firewall-cmd --permanent --zone=trusted --add-interface=tailscale0 && sudo firewall-cmd --reload
sudo tailscale serve --bg 8080                                 # 網站：https://<SLES 主機名稱>.<tailnet>.ts.net
sudo tailscale serve --bg --https=8443 http://127.0.0.1:5000   # OctoPrint：https://<SLES 主機名稱>.<tailnet>.ts.net:8443
tailscale serve status
```

- 第一次用 serve 要在 Tailscale 管理頁開 MagicDNS 和 HTTPS 憑證（指令會給連結）。
- **不要用 `tailscale funnel`**，那會開到整個網際網路，網站本身沒有登入。
- `PW_PUBLIC_URL`（Obico 抓圖用）和 NUC 上 Prometheus 的目標都用網站那個 https 網址。

### 7. 防待機小服務

在 repo 目錄裡安裝，key 直接從 env 檔讀：

```bash
cd ~/3d_printing_workflow
sudo -v
KEY=$(sed -n 's/^PW_API_KEY=//p' ~/.config/print-workflow.env)
sudo install -m 755 host/print-awake.py /usr/local/bin/print-awake
sudo install -m 644 host/print-awake.service /etc/systemd/system/
printf 'PW_URL=http://127.0.0.1:8080\nPW_API_KEY=%s\nPW_HOST_USER=%s\n' "$KEY" "$USER" | sudo tee /etc/print-awake.env >/dev/null
sudo chmod 600 /etc/print-awake.env
sudo systemctl daemon-reload && sudo systemctl enable --now print-awake
```

闔蓋、閒置不休眠的設定見下方「列印時防止筆電待機」。

### 8. 驗證

```bash
podman ps                          # octoprint、print-workflow 都是 Up
systemctl is-active print-awake    # active
tailscale serve status             # 443 → 8080、8443 → 5000
```

開 http://localhost:8080，首頁要顯示「印表機待命中」和噴頭、熱床溫度。

### 資料與更新

- 資料存在 Podman volume：`octoprint`（OctoPrint 設定）和 `print-workflow-data`（網站資料庫與 G-code）；切好的模型在 `~/3d`。
- 更新網站：`git pull` 後重新 `podman build`，再 `systemctl --user restart print-workflow`。Quadlet 檔有改的話要再 `cp quadlet/* ~/.config/containers/systemd/` 和 `systemctl --user daemon-reload`。
- 也可以用 podman-compose（`compose.yaml`）手動跑，但不會開機自動啟動；建議用上面的 Quadlet。

## 不用容器，直接裝在筆電上

```bash
sudo zypper install python311 python311-pip
sudo usermod -aG dialout $USER
# OctoPrint
mkdir -p ~/OctoPrint && cd ~/OctoPrint
python3.11 -m venv venv && venv/bin/pip install octoprint
venv/bin/octoprint serve --port 5000 &
# 本網站
cd ~/3d_printing_workflow
python3.11 -m venv venv && venv/bin/pip install -r requirements.txt
cp config.example.env config.env && nano config.env
set -a; . ./config.env; set +a
venv/bin/python app.py
```

## PrusaSlicer 直接送到排隊清單

PrusaSlicer 新版在 Linux 上是透過 Flathub 發佈：

```bash
sudo zypper install flatpak
flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
flatpak install flathub com.prusa3d.PrusaSlicer
```

1. 設定精靈選 **Creality → Ender-3 S1**。
2. 印表機旁邊的齒輪圖示 → **新增實體印表機**，類型選 **OctoPrint**：
   - 主機：`http://127.0.0.1:8080`（是本網站，不是 OctoPrint）
     PrusaSlicer 的 Flatpak 版預設可以連本機網路，不用另外開權限。
   - API key：`config.env` 裡的 `PW_API_KEY`
   - 按「測試」應該顯示連線成功。
3. 切片後按 **傳送到印表機**，檔案就會出現在網站的排隊清單。這時不會直接開印，要在網站上按「開印」或「開始下一個排隊工作」。

如果想跳過網站直接開印，就另外建一台實體印表機指到 `http://127.0.0.1:5000` 和 OctoPrint 的 API key。

## 新模型自動切片（Claude Code）

```
網站貼網址／上傳 STL ─▶ Claude Code（無互動模式）讀作者建議、分析模型、決定參數
                        ─▶ PrusaSlicer CLI 切片並檢查，有問題就調整重切
                        ─▶ 存到 ~/3d/<分類>/<模型>/{stl,gcode,README.md}
                        ─▶ 網站「新模型」分頁：預覽、時間、用量、理由
                        ─▶ 你按「確認開始列印」或「確認，先排隊」
```

- Claude Code 照 [`agent/SLICING_GUIDE.md`](agent/SLICING_GUIDE.md) 這份固定的作業說明工作，只允許下載、讀寫工作資料夾、執行 PrusaSlicer 和分析工具，**不會也不能開始列印**。想改它的判斷原則，直接改這份文件。
- 不滿意可以按「附意見重新切片」，例如「不要支撐、層高改 0.12」。
- 分類：工具與收納、機構零件、玩具與模型、家居裝飾、測試與校正、其他。
- **下載限制**：Printables、Thingiverse、MakerWorld 等網站常常需要登入或有防機器人機制，下載不到時網站會直接說明，請到模型頁面手動下載後用上傳的方式加入（作者建議仍會被讀取）。
- PrusaSlicer 設定檔：第一次會從 PrusaSlicer 內建的 Creality 設定自動產生 Ender-3 S1（0.4 mm 噴嘴、0.20 mm NORMAL、Generic PLA）的設定，並在開始 G-code 加上 `G29` 和 `M420 S1 V`。想用自己在 PrusaSlicer 介面調好的設定，從介面「檔案 → 匯出 → 匯出設定」存成 `.ini`，用 `PW_SLICER_PROFILE` 指定路徑。也可以用 `python agent/make_profile.py --list print` 看其他內建設定。

### 用文字描述零件

「新模型 → 用文字描述零件」不需要模型檔，寫出尺寸和用途就好：

![零件預覽（示範資料）](docs/screenshots/design.png)

1. Claude Code 照 [`agent/DESIGN_GUIDE.md`](agent/DESIGN_GUIDE.md) 用 [Sculta](https://github.com/wrong-nebula/sculta) 寫出零件，有螺紋、卡扣等配合件時用難題模型。
2. 網站自己重建一次並檢查：模型要封閉、沒有分成幾塊、放得進印表機、沒有細到 0.4 mm 噴嘴印不出來的地方。沒通過就請 Claude 修，最多 3 次。
3. 你看四個角度的預覽、尺寸，以及你沒提到、由 Claude 決定的地方。可以「修改形狀」附意見重做，按「形狀可以，開始切片」才會進入下面的切片流程，切好後一樣要你確認才會列印。

- 適合盒子、支架、掛勾這類尺寸明確的零件，不適合公仔、人像。要配合實物的零件請先量好尺寸。
- 切好之後也能「修改形狀」，同意後會重新切片並取代原本那份。
- 零件的原始檔（`.sculta`）存在模型資料夾的 `design/`，尺寸寫在檔案最上面。
- 花費上限和切片一樣用 `PW_CLAUDE_MAX_BUDGET_USD`，建模和切片分開算。
- Sculta 內建在映像檔，**更新到這一版要重建映像檔**。它還在快速改版，所以版本固定在 `Containerfile`，升級前先跑 `tests/test_design.py`。授權是 GPL-3.0，網站把它當獨立指令執行。

### 本地 Qwen 先做、Claude 審查（預設流程）

```
程式算幾何（尺寸、六個方向的貼床面積與懸空面積）＋ 作者頁面文字 ＋ 你的要求
  ─▶ Qwen（Ollama 上的 qwen4-35b-a3b-64k:latest）輸出 JSON 切片參數
  ─▶ PrusaSlicer 切片
  ─▶ Claude 審查：通過／不通過＋具體原因＋通用規則
       不通過 → 意見交回 Qwen 重做（預設最多 3 輪：第一次 + 2 次重做）
       3 輪都沒過，或切片模型（主要和備援）都連不上 → Claude 直接接手修正，網站標示「已由 Claude 接手」
  ─▶ 網站顯示每一輪的參數、審查意見，你確認後才列印
```

- **建議最多 3 輪**：超過 3 輪通常改善有限，又要多等好幾分鐘，不如直接交給 Claude。輪數在網站「自動切片設定」可以改（1 到 6）。
- **難題自動換模型**：平常用 Sonnet 5.6，遇到難題自動換 Opus 5.6，網站會顯示判定原因和實際用的模型。模型和開關在「自動切片設定 → Claude 模型」改。
  - 程式先判定形狀（`difficulty.py`，不花額度）：方向難判斷（貼床最穩和懸空最少的方向不同，或沒有平底面）、懸空多（最省支撐的方向仍有 5% 以上表面懸空）、有薄壁（8% 以上表面厚度不到 1.2 mm）、有卡榫或配合件（要求、檔名或作者頁面提到）。
  - Qwen 用完輪數還沒通過，接手的 Claude 用難題模型；沒印成功後看照片找原因也用難題模型。
  - 難題模型額度用完或不能用時，自動改用平常的模型，錯誤紀錄會寫明。
  - 其他步驟（鏡頭確認、整理規則、使用建議、考題改規則）一律用平常的模型。
  - 網站會直接指定模型，所以 `ANTHROPIC_MODEL` 沒有作用，除非把網站上的「平常用」清空。
  - 流程選「全部交給 Claude」而且只貼網址時，切片前還沒有檔案可以算，只看你寫的要求判定。
- **lessons.md**：Claude 每次指出的問題會整理成通用規則存在 `data/lessons.md`，每次都放進 Qwen 的 system prompt，可以在網站上直接編輯。
- **lessons.md 定期整理**：規則太多或互相矛盾反而會讓 Qwen 變差。超過上限（預設 40 條或 4096 位元組）或到了整理週期（預設每 7 天），會由 Claude 合併重複、刪掉矛盾和過時的規則。整理前先備份到 `data/lessons_backup/`，網站「整理紀錄」可以看到每次刪了什麼、加了什麼和原因。上限和週期都能在網站設定。
- **最佳使用建議**：網站「使用建議」分頁會根據 lessons.md、列印結果紀錄（成功、失敗和備註）和自動切片的審查統計，用白話整理給你的建議，例如哪類模型用什麼材質、上傳前怎麼寫要求、常見失敗原因。每次整理規則後自動更新，也可以手動重新產生。
- **切片考題**：想知道規則有沒有真的讓 Qwen 變好，見下一節。
- 這個流程由程式自己下載模型（直接連結，或頁面上找得到的 STL/3MF/ZIP 連結），下載不到就請你手動上傳。

### 切片考題：確認規則真的讓 Qwen 變好

「模型 → 切片考題」用固定的題目反覆考 Qwen。做法參考 [skill-distill](https://github.com/sybil-solutions/skill-distill)：同一題跑好幾次，跟標準答案比，改完再考一次，最後由你決定要不要採用。

![切片考題（示範資料）](docs/screenshots/exam.png)

1. **加考題**：按「加入 8 題內建考題」（杯墊、收納盒、承重支架、方尖碑、線軸、四向掛架、PETG 掛板、細紋名牌，各考一兩個重點），也可以把「新模型」裡審查過的模型加進來，標準答案就是審查通過的參數。
2. **開始考試**：每題跑 3 次，提示和正式切片的第一輪完全一樣。評分用程式比對方向、支撐、Brim、層高（±0.04）、填充（±10）、外牆（±1）、溫度（±10）、材質，並用 PrusaSlicer 確認切得出來。評分不花 Claude 額度，也不會開印。
3. **請 Claude 依錯題改規則**：呼叫 Claude 一次，改出新的規則清單，自動用新規則重考。
4. **比較後採用或不採用**：看前後分數和規則差異。採用才會換掉 `lessons.md`（先備份，「整理紀錄」查得到）；考試期間正式切片新學到的規則會留著。

- 「不帶規則考一次」可以當對照，看現有的規則到底有沒有幫助。
- 每題要全部項目都對才算對。某一項不重要，就在「改標準答案」把它留白。改了答案，舊成績會一起重算。
- 考試會用到切片模型的顯示卡。有新模型要切片時，考試會先讓它；網站重啟會接著考。
- 主要切片模型連不上時整場中斷，不會用備援模型的回答混進成績。

### 本地模型：切片模型與看圖模型（可放在別台電腦，用 Tailscale 連）

網站「自動切片設定 → 本地模型」分兩組，**兩組同時使用、各做各的**：

| 組別 | 做什麼 | 建議放哪 | 預設 |
|---|---|---|---|
| 切片模型 | 決定切片參數、重印時給第二意見 | Arch NUC 的 RTX 3090（24 GB） | `qwen4-35b-a3b-64k:latest`，port 11434 |
| 看圖模型 | 看攝影機照片（第一層、列印中） | Arch NUC 的 RTX 3080 Ti（12 GB） | `qwen3-vl:8b`，port 11435 |

- 每組填**主要**網址和模型，可以再填一個**備援**（例如 Fedora 筆電 RTX 5060 8 GB 上的小模型）。網址可以直接填 Tailscale IP 或 MagicDNS 名稱，例如 `http://100.64.0.10:11434`、`http://nuc:11435`。
- 主要連不上（或逾時）就自動改用備援；兩個都連不上：切片交給 Claude 接手修正，攝影機照片直接請 Claude 看（比較花額度，間隔可以調長一點）。
- 網站上每組會顯示「目前使用：主要／備援／Claude」，每一輪切片和重印分析也會標示用的是哪個模型。「測試連線」會逐一檢查主要和備援：連不連得上、有沒有這個模型、看圖模型支不支援圖片。
- 兩組分開兩張卡、兩個 Ollama，模型就不會互相把對方擠出顯示記憶體，攝影機檢查不用等切片模型跑完。

**Arch NUC：兩張卡各跑一個原生 Ollama**

NUC 上原本的 `ollama.service`、Prometheus、Grafana 都照舊。另外新增一個原生的 `ollama-vision.service` 跑看圖模型，跟原本的共用 `/var/lib/ollama` 的模型；Obico 和 YOLO 訓練服務是 Podman 容器，資料放在 `/mnt/data/3d-print`。完整步驟在 [`nuc/README.md`](nuc/README.md)。重點：

- 3090：原本的 `ollama.service`，port 11434，切片模型 `qwen4-35b-a3b-64k:latest`。實測載入後 21 GB、上下文 65536、全部在 GPU 上（`ollama list` 的 36 GB 不是載入後的大小，看 `ollama ps`）。3090 幾乎滿了。
- 3080 Ti：新增的 `ollama-vision.service`，port 11435，看圖模型 `qwen3-vl:8b`，要先 `OLLAMA_HOST=127.0.0.1:11435 ollama pull qwen3-vl:8b`。Obico 和 YOLO 訓練也在這張卡；按「開始訓練」時網站會先卸載看圖模型，列印中預設不讓訓練。
- 網站每次呼叫切片模型都送 `num_ctx`，預設 `65536`，跟實測一樣（「本地模型 → 上下文長度」或 `PW_SLICE_NUM_CTX` 可以改，0 = 用模型自己的設定）。
- 備案：`qwen3.8-27b-turbo-64k:latest`（18 GB）。3090 要分給別的東西、或 `ollama ps` 出現 CPU 時，網站上把切片模型改成它就好。
- 想知道一個模型能不能看圖：`ollama show <模型>`，`Capabilities` 有 `vision` 才行。

**Fedora 筆電（RTX 5060 8 GB）當備援**：跑一個普通的 Ollama（`OLLAMA_HOST=0.0.0.0:11434`）就好，放小一點的模型，例如切片備援 `qwen3:8b`、看圖備援 `qwen3-vl:4b`。8 GB 放不下兩個同時常駐，這台不要設 `OLLAMA_KEEP_ALIVE=-1`。網站兩組的「備援網址」都填 `http://<筆電 Tailscale IP>:11434`，模型名稱各填各的。

**Ollama 就在跑網站的這台筆電上**：容器裡的 localhost 是容器自己，要用 `http://host.containers.internal:11434`，而且 Ollama 要聽所有介面（`sudo systemctl edit ollama` 加 `Environment="OLLAMA_HOST=0.0.0.0"`，再 restart），防火牆不要對外開放。

`compose.yaml`、`config.example.env` 裡的 `OLLAMA_URL`、`PW_QWEN_MODEL`、`PW_VISION_URL`、`PW_VISION_MODEL`、`PW_*_FALLBACK_*` 只是第一次啟動的預設值，之後以網站上的設定為準。

### 監控（Prometheus／Grafana）

網站提供 Prometheus 格式的 `GET /metrics`。想加密碼就設 `PW_METRICS_TOKEN`，Prometheus 用 Bearer token 抓。

在 Arch 上你原本的 Prometheus 加一個 scrape job 就好（[`nuc/prometheus-scrape.yml`](nuc/prometheus-scrape.yml)，步驟見 [`nuc/README.md`](nuc/README.md)）：

```yaml
scrape_configs:
  - job_name: print-workflow
    scrape_interval: 30s
    metrics_path: /metrics
    scheme: https
    static_configs:
      - targets: ["<SLES 主機名稱>.<tailnet>.ts.net"]   # tailscale serve 的網址
    # authorization:
    #   credentials: "<PW_METRICS_TOKEN>"
```

| 指標 | 說明 |
|---|---|
| `pw_llm_requests_total{group,role,endpoint,model,outcome}` | 本地模型呼叫次數（outcome：ok／error／no_vision） |
| `pw_llm_request_duration_seconds` | 本地模型延遲（histogram） |
| `pw_llm_fallback_total{group,to_endpoint,to_model}` | 主要失敗、改用備援的次數 |
| `pw_llm_all_failed_total{group}` | 主要和備援都失敗、交給 Claude 的次數 |
| `pw_llm_endpoint_up`、`pw_llm_active_endpoint` | 端點最近一次是否成功、各組目前用哪個端點 |
| `pw_claude_calls_total{purpose,outcome}`、`pw_claude_call_duration_seconds` | Claude Code 呼叫（purpose：agent／design／review／curate／tips／analyse／camera_confirm） |
| `pw_cv_triggers_total{kind}`、`pw_cv_false_alarms_total{kind,rejected_by}`、`pw_cv_confirmed_total{kind}` | OpenCV 觸發次數、被看圖模型或 Claude 否決的誤報、確認的異常 |
| `pw_claude_model_fallback_total{purpose}` | 難題模型額度用完或不能用，改用平常模型的次數 |
| `pw_claude_takeovers`、`pw_models_done{pipeline,takeover}` | 由 Claude 接手的模型數 |
| `pw_review_rounds{result}`、`pw_review_pass_ratio`、`pw_review_first_round_pass_ratio` | Claude 審查 Qwen 參數的結果與通過率 |
| `pw_prints{result}`、`pw_print_success_ratio`、`pw_print_grams` | 列印結果、成功率、耗材用量 |
| `pw_models{status}`、`pw_queue_jobs{status}`、`pw_camera_events{kind,alert}`、`pw_leveling_last_range_mm`、`pw_lessons_rules`、`pw_octoprint_up` | 其他狀態 |

前面幾個 `pw_llm_*`、`pw_claude_calls_*` 是網站重啟後從 0 開始的計數器（用 `rate()`／`increase()` 看）；其他是從資料庫算的，重啟不會歸零。

Grafana 常用查詢：

```promql
# 各模型每分鐘呼叫次數、失敗率
sum by (group, model) (rate(pw_llm_requests_total[5m])) * 60
sum by (group) (rate(pw_llm_requests_total{outcome="error"}[1h])) / sum by (group) (rate(pw_llm_requests_total[1h]))
# 延遲 p95
histogram_quantile(0.95, sum by (le, group, model) (rate(pw_llm_request_duration_seconds_bucket[15m])))
# 今天切到備援、交給 Claude 幾次
sum by (group) (increase(pw_llm_fallback_total[1d]))
sum by (group) (increase(pw_llm_all_failed_total[1d]))
# OpenCV 誤報率（被模型否決 / 觸發）
sum(increase(pw_cv_false_alarms_total[7d])) / sum(increase(pw_cv_triggers_total{kind!~"black|frozen|blur"}[7d]))
# 審查通過率、列印成功率
pw_review_pass_ratio
pw_print_success_ratio
```

GPU 本身的使用率和顯示記憶體可以在 Arch 上另外跑 `nvidia_gpu_exporter` 或 DCGM exporter，跟這些指標放在同一個 Grafana 面板。

### Claude Code 認證（主要用訂閱，API key 是選用的備援）

| 方式 | 怎麼拿 | 設定 |
|---|---|---|
| **訂閱帳號（Pro／Max），主要** | 在任何一台裝了 Claude Code 的電腦執行 `claude setup-token`，照指示登入，會印出一組長期 token | `CLAUDE_CODE_OAUTH_TOKEN=...` |
| API 金鑰（按用量計費），選用的備援 | [Claude Console](https://platform.claude.com) 建立 API key | `ANTHROPIC_API_KEY=...` |

- 兩個都設的時候，網站一律先用訂閱（Claude Code 本來會優先用 API key，所以網站會在呼叫時把 API key 拿掉）。訂閱那次因為登入失效、額度用完而失敗，才改用 API key 重跑一次；`/metrics` 的 `pw_claude_auth_fallback_total` 會記次數。沒設 API key 就不會有備援，直接顯示失敗。
- 用訂閱時不按用量計費，網站和 Langfuse 上的花費是 Claude Code 依 API 價格算的**估算值**。
- 用 podman-compose：啟動前 `export CLAUDE_CODE_OAUTH_TOKEN=...`（要備援再加 `ANTHROPIC_API_KEY`）。
- 用 Quadlet：寫進 `~/.config/print-workflow.env`。
- 不用容器：寫進 `config.env`，並確定 `claude`、`prusa-slicer` 和 `sculta`（`npm install -g sculta-3d@0.5.1`）指令都找得到（`PW_CLAUDE_BIN` 可指定 claude 的路徑）。PrusaSlicer 是 Flatpak 版的話，建一個 `~/bin/prusa-slicer`，內容為 `exec flatpak run com.prusa3d.PrusaSlicer "$@"` 並加執行權限。建議直接用容器版，比較省事。
- 每個模型的花費上限用 `PW_CLAUDE_MAX_BUDGET_USD` 設定（預設 3 美元）；網站會記錄每次的估計花費。
- token 和金鑰等同你的帳號密碼，不要放進 git。

容器版已經內建 PrusaSlicer（Debian 套件，只用命令列）和 Claude Code。切好的檔案透過 `~/3d:/library` 掛載存在你的家目錄，啟動前先 `mkdir -p ~/3d`。

## Langfuse 追蹤（選用）

設好下面三個環境變數（`~/.config/print-workflow.env`），網站就會用 Langfuse SDK 送 trace；沒設就完全不送。

```
LANGFUSE_BASE_URL=http://<NUC Tailscale IP>:3100
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```

Langfuse 上看到的內容：

| Trace | Session | 裡面有什麼 |
|---|---|---|
| `slice_model` | `model-<id>`（同一個模型重做、調整後重切都在一起） | 每一輪一個 span：Qwen 草稿（`ollama:slice`，含 prompt、輸出、token、`num_ctx`）、PrusaSlicer 切片結果、Claude 審查（`claude:review`，含 token、成本、實際模型）；Claude 接手時的 `claude:agent`（工具呼叫次數）；最後的狀態和總花費 |
| `camera_check` | `job-<id>`（同一件列印） | 看圖模型（`ollama:vision`，圖片只記張數）、Claude 確認（`claude:camera_confirm`）、各層判斷、有沒有警示 |
| `reprint_analysis` | `project-<id>` | Claude 看照片的修正建議、本地 Qwen 的第二意見 |

- 每次呼叫都記延遲；Ollama 另外記載入、讀 prompt、生成各花幾秒。主要端點失敗改用備援時，失敗的那次也會留下來（標成 ERROR）。
- 用訂閱登入時，成本會標成「估算」（metadata 的 `cost_usd_estimated`）。
- 整理 lessons.md、使用建議這類單獨的 Claude 呼叫，各自是一條小 trace。

**Claude Code 自己的 spans（選用）**：Claude Code 可以用 OpenTelemetry 送出每次 API 請求、每個工具呼叫的 span（目前是 beta）。網站呼叫 `claude -p` 時會帶 `TRACEPARENT`，所以這些 span 會直接掛在網站那次 `claude:*` 底下。Langfuse 的 OTel 端點只收 traces，metrics 和 logs 要關掉。把下面這些加進 `print-workflow.env`：

```
CLAUDE_CODE_ENABLE_TELEMETRY=1
CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1
OTEL_TRACES_EXPORTER=otlp
OTEL_METRICS_EXPORTER=none
OTEL_LOGS_EXPORTER=none
OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://<NUC Tailscale IP>:3100/api/public/otel/v1/traces
OTEL_EXPORTER_OTLP_TRACES_HEADERS=Authorization=Basic <echo -n 'pk-lf-...:sk-lf-...' | base64 -w0 的結果>
# 要在 Langfuse 看到 prompt 內容再加：
OTEL_LOG_USER_PROMPTS=1
```

用訂閱登入也一樣會送，這跟認證方式無關。Langfuse 本身裝在 Arch NUC 上，見 [`nuc/README.md`](nuc/README.md#7-langfuse選用)。**Langfuse 網頁預設用 3000 port，會跟 Grafana 撞到；MinIO 預設 9090 會跟 Prometheus 撞到**，這裡改用 3100 和 9190。

## 列印專案：照片回饋、依回饋再印

- 每個切好的模型都是一個「列印專案」，之後每次重印都是新版本（存在專案資料夾的 `v2/`、`v3/`…）。
- 排隊清單「記錄結果」會自動寫進專案；在「列印專案」頁可以替每一版上傳成品照片、寫哪裡不如預期。
- 按「分析並提出修正」：Claude 會打開照片（包含攝影機拍的）和回饋，寫出照片觀察、診斷、建議修改和想問你的問題；
  本地 Qwen 也會獨立判斷（模型支援圖片就直接看照片，不支援就看 Claude 的照片描述），網站並排顯示兩邊的看法。
- 你可以回覆討論、要求重新分析；滿意後按「照這些修正切下一版」，新版本照樣經過 Qwen 出參數、Claude 審查，切好一樣要你確認才列印。
- 版本比較表會標出每一版改了哪些設定、預估時間與用量、列印結果。
- 回饋整理出的通用規則會寫進 lessons.md，也會成為「使用建議」的資料。

## 攝影機監控

USB 攝影機接在筆電上，交給 OctoPrint 容器（`compose.yaml` 已經把 `/dev/video0` 傳進去並開啟 mjpg-streamer）。
到網站「攝影機監控」啟用，按「拍一張測試」確認拍得到、本地模型看得懂。

- **第一層檢查**：第一層印完（Z 高度超過約 0.4 mm；拿不到高度就在開印 4 分鐘後）拍一張，判斷有沒有黏好、間距對不對。
- **列印中監控**：每隔幾分鐘（預設 5）拍一張，偵測脫板、炒麵、擠出中斷、錯層、噴頭結塊。
- **分工省額度**：每張照片先給「看圖模型」判斷（預設 NUC 3080 Ti 上的 `qwen3-vl:8b`，主要不行就用備援）。只有本地模型覺得有問題，才請 Claude 看同一張確認；Claude 也確認才在網站上警示並發桌面通知。看圖模型主要和備援都連不上時，照片直接交給 Claude 判斷。
- **OpenCV 第一層篩選**（預設開啟）：每 10 到 30 秒（預設 15）用 OpenCV 看一次畫面，不花模型和 Claude 的額度：
  - 攝影機本身：畫面全黑、凍結（連續幾張一模一樣）、失焦 → 直接在網站提醒，不問模型。
  - 噴頭區域很久沒動，但 G-code 進度還在走 → 可能卡料或沒出料。
  - 平台區域突然大幅改變（跟最近幾張的中位數比，要連續兩次）→ 可能脫板、被撞走。
  - Z 一直升高，平台區域裡的模型輪廓卻沒長高 → 可能脫板或炒麵。
  
  OpenCV **只負責觸發**：發現異常馬上拍一張給看圖模型（Qwen3-VL）看，並告訴它 OpenCV 看到什麼；看圖模型也覺得有問題才請 Claude 確認，確認才警示，有開「自動暫停」才暫停。同一種異常 5 分鐘內只觸發一次。原本每幾分鐘一次的固定檢查照樣進行。
  在「攝影機監控」可以在照片上**框選噴頭區域和平台區域**、調整敏感度（低：少誤報；高：早發現），按「OpenCV 測試」會顯示亮度、清晰度、噴頭區域變化量和門檻，方便調整。
  Ender-3 S1 的平台會前後移動，所以平台區域的判斷比較保守；誤報多就把敏感度調低，或把平台區域框小一點。`/metrics` 的 `pw_cv_triggers_total`、`pw_cv_false_alarms_total{rejected_by}`、`pw_cv_confirmed_total` 可以看誤報比例。
- **自動暫停**：確認失敗時暫停列印，**預設關閉**，要的話在設定勾選。
- **縮時影片**：列印結束後從 OctoPrint 下載縮時影片（要先在 OctoPrint 的「縮時攝影」設定開啟），和照片一起存進列印專案，重印分析時 Claude 也會看攝影機照片。

## 開印、調平前的硬體檢查

每次按「開印」「確認開始列印」「開始下一個」或「重新探測平台」，網站會先跑一次硬體檢查（約 5 到 10 秒），通過並由你確認後才會送出：

| 項目 | 檢查什麼 | 沒通過時 |
|---|---|---|
| 印表機 | OctoPrint 連得上、印表機已連線（顯示序列埠和鮑率）、噴頭和熱床溫度有回報且合理、沒有正在列印 | 一定擋住，修好後按「重新檢查」 |
| 攝影機 | 實際拍兩張（間隔 1.5 秒）：不是全黑、不是一片同色（被擋住）、兩張不完全一樣（畫面沒卡住），並顯示照片讓你看鏡頭有沒有對準平台（滑動開始就表示確認過） | 擋住，可以打開「略過攝影機檢查」 |
| 本地模型 | 切片模型和看圖模型（主要或備援）至少一個有回應，也會顯示現在是不是在用備援 | 擋住，可以勾「略過」，需要時改由 Claude 處理 |

- 確認後拿到的通行證只能用一次，15 分鐘內有效，而且「開印」和「調平探測」分開，不能互用。
- 通過的項目收成一行，沒通過的才展開。全部處理好，視窗底部的「滑動開始列印」才會亮；不方便拖曳的話，點滑動鈕兩下（或鍵盤按兩次 Enter）也可以。
- 不想每次檢查，可以在「攝影機監控」取消勾選「開印、調平前先做硬體檢查」（或設 `PW_PREFLIGHT=0` 當預設值）。
- **用筆電內建鏡頭**：檢查時筆電螢幕要打開，有實體隱私遮罩或快捷鍵關鏡頭的要打開。很多筆電鏡頭會出現兩個裝置（例如 `/dev/video0` 和 `/dev/video1`，其中一個只是 metadata），拍不到時用 `v4l2-ctl --list-devices` 看哪一個才是畫面，再改 `compose.yaml` 的 `CAMERA_DEV`。比較新的 Intel 筆電如果是 MIPI 鏡頭（IPU6），Linux 可能沒有一般的 `/dev/video*`，那就要改接 USB 攝影機。
- 網站跑在容器裡看不到 `/dev/video*`，所以以 OctoPrint 實際拍到的照片為準。

## 偵測模型：Obico 和自己訓練的 YOLO（跑在 Arch NUC）

攝影機的判斷分四層，前面的便宜又快，後面的準但慢、花額度：

```
OpenCV（筆電上，每 15 秒）→ 偵測模型：Obico／自己訓練的 YOLO（NUC GPU）→ 看圖模型 Qwen3-VL（NUC）→ Claude
```

- 每一層都可以在「攝影機監控」關掉，關掉的就跳過，最後一層開著的判斷算數。
- OpenCV 觸發時先問偵測模型，它說沒問題就當作 OpenCV 誤報、到此為止；它說有問題才交給看圖模型，再由 Claude 確認。
- 偵測模型也可以「每張都看」（預設開啟）：Obico 本來就是設計成每幾秒看一張的，自己發現炒麵或脫板就往下送。
- 每一層的判斷都存在攝影機紀錄裡，`/metrics` 有 `pw_vision_layer_total{layer,verdict}`（各層判斷次數）、`pw_layer_false_alarms_total{layer}`（某一層喊有問題、最後沒警示）、`pw_cv_false_alarms_total{rejected_by}`、`pw_detector_llm_agreement_ratio{detector}`（偵測模型跟 LLM 一致率）、`pw_dataset_items{label}`。

### 在 Arch 上安裝

Obico（只用它的失敗偵測模型 `ml_api`，不用架整套網頁、帳號）和 YOLO 訓練服務都放在 3080 Ti，用 Quadlet 管，步驟在 [`nuc/README.md`](nuc/README.md)。兩個 token 放在 NUC 的 `/etc/3d-print/secrets.env`（`ML_API_TOKEN`、`TRAINER_TOKEN`）。Obico 啟動後 `sudo podman logs -f obico-ml` 看到 `use_gpu = True` 和 `Succeeded!` 就是用 GPU，模型載入要一兩分鐘。

網站這邊：
- 「Obico ML API 網址」填 `http://<NUC Tailscale IP>:3333`，`print-workflow.env` 加 `PW_OBICO_TOKEN=<同上>`。
- **「網站對外網址」一定要填**：Obico 的 API 是給網址、自己來抓圖，網站會給它一個 60 秒就失效的一次性圖片網址。
  Obico 的映像檔很舊（CA 憑證、OpenSSL 舊），連線逾時也只給 0.1 秒，抓 tailscale serve 的 https 網址常常失敗（錯誤紀錄會看到 `Obico 回應 HTTP 400：Failed to get image …`）。建議在 SLES 上**只把圖片路徑**另外用 http 開給 tailnet（WireGuard 本身已加密，也只有 tailnet 內連得到）：

  ```bash
  sudo tailscale serve --bg --http=8081 --set-path /api/camera/frame http://127.0.0.1:8080/api/camera/frame
  tailscale serve status        # 多一行 http://<主機>.<tailnet>.ts.net:8081/api/camera/frame
  ```

  網站「網站對外網址」填 `http://<SLES 主機名稱>.<tailnet>.ts.net:8081`，按 Obico 的「測試」：會真的請 Obico 抓一張本站的圖，失敗時直接顯示 Obico 回的原因。
- **YOLO 還沒有訓練好的模型時自動跳過**：每分鐘最多問一次訓練服務，不會每張圖都打 `/predict`，也不記成錯誤；偵測狀態顯示「尚無訓練模型」。
- 門檻預設 0.35（Obico 的信心值），誤報多就調高。按「測試」確認連得上。

### 主動學習資料集

看圖模型和 Claude 判斷過的畫面會自動存成 YOLO 格式的資料集（「偵測資料集」分頁）：

- 類別：炒麵（spaghetti）、翹邊（warping）、脫板（detached）、噴頭結塊（blob），以及正常（normal，沒有框的背景圖，教模型不要亂報）。
- 標籤：Claude 的判斷優先，其次是 Qwen。框的位置用 Qwen 回的座標，沒有就用 Obico／YOLO 的框，都沒有就先用平台區域並標成「要檢查」。
- 印完記錄結果時：成功的那一件，被 Qwen 判成失敗的畫面會標「要檢查，建議改成正常」；失敗而且備註寫了炒麵、翹邊、脫板、結塊等字，後半段被判正常的畫面會標「要檢查」並建議那個類別。
- 點圖片可以改類別、重畫框；你改過的最準。一般的正常畫面每件每 10 分鐘只收一張，觸發過但被否決的畫面全收（這種最有用）。
- 「下載 YOLO 資料集」可以拿去別的地方訓練。

### 自己訓練 YOLO（Ultralytics）

NUC 上的 `print-trainer` 容器（`trainer/`，用官方 `ultralytics/ultralytics` 映像檔，已經有 CUDA 版 PyTorch），資料在 `/mnt/data/3d-print/trainer`。

網站這邊「YOLO 訓練服務網址」填 `http://<NUC Tailscale IP>:8765`，`print-workflow.env` 加 `PW_TRAINER_TOKEN=<同上>`。

- 資料集累積到門檻（預設 300 張，可調）網站會提示可以訓練；建議先把「要檢查」的處理完再按「開始訓練」。網站把資料集打包送過去，服務用 Ultralytics 訓練（預設 `yolo26n.pt`、80 輪，可調），每一版存在 `/mnt/data/3d-print/trainer`。
- 顯示記憶體：3090 被常駐的切片模型佔滿（約 22.9 GB），訓練一定要用 3080 Ti，跟看圖模型共用。所以按「開始訓練」時網站會先把看圖模型從 3080 Ti 卸載（攝影機下次要看圖時 Ollama 會自己再載入）；正在列印時預設不讓訓練，一定要的話會再問一次，這時看圖模型可能變慢，放不下就改用備援或 Claude。批次大小預設自動（`TRAINER_BATCH=-1`，依訓練開始時剩下的記憶體決定）。
- 網站顯示每一版在驗證集（約 15% 的圖）的 Precision、Recall、mAP50、mAP50-95，以及實際使用時**跟 LLM 判斷的一致率**。第一版訓練好會自動啟用，之後要不要換版由你決定（「改用這版」）。
- **先用公開資料集起步**（不用等 300 張）：「偵測資料集」分頁 →「先用公開資料集訓練基礎模型」。NUC 上的訓練服務自己下載、轉成我們的類別（只學「炒麵」spaghetti，其他類別的框丟掉），訓練好的那一版標成「公開資料集」，沒有使用中的版本時直接啟用。之後用自己的畫面訓練時，基礎模型填 `auto`（預設）就會從這一版接著微調。列印中不訓練、訓練前先卸載看圖模型的規則一樣。
  | 來源 | 內容 | 授權 | 需要 |
  |---|---|---|---|
  | [Roboflow：fdm-failures-spaghetti v1](https://universe.roboflow.com/bu-engme500-vision-project/fdm-failures-spaghetti) | 336 張，類別 `fail_spaghetti` | CC BY 4.0（要標示來源，版本資訊裡有記） | 免費 Roboflow 帳號的 API key：在 NUC 的 `/etc/3d-print/secrets.env` 加 `ROBOFLOW_API_KEY=...`，重啟 `print-trainer` |
  | [Hugging Face：Javiai/failures-3D-print](https://huggingface.co/datasets/Javiai/failures-3D-print) | 73 張，類別 error／extrusor／part／spaghetti，只用 spaghetti（只有 error 的圖不用） | 資料集頁面寫 unknown，只建議個人使用，預設不勾 | 不用帳號 |

  [Javiai/3dprintfails-yolo5vs](https://huggingface.co/Javiai/3dprintfails-yolo5vs) 這個模型本身（Apache-2.0）是舊的 YOLOv5（torch.hub）格式，Ultralytics 新版不能直接拿來接著訓練，類別也跟我們的不同，所以改用它的訓練資料（上表第二列）。
- 勾「自己訓練的 YOLO」就會加進偵測模型那一層，可以單獨用，也可以跟 Obico 一起用（任何一個說有問題就往下送）。一致率夠高、誤報夠少之後，可以把 Obico 關掉，或把看圖模型那層的工作量降下來。

## 列印時防止筆電待機

筆電一待機，OctoPrint 跟印表機的 USB 連線會斷（印到一半停掉），攝影機監控和縮時影片也會中斷。網站跑在容器裡，沒辦法直接叫主機不要睡，所以在筆電上另外裝一個小服務 `host/print-awake.py`：

- 每 10 秒問網站「現在要不要保持清醒」。要的話在主機上執行 `systemd-inhibit --what=sleep:idle:handle-lid-switch --mode=block`，擋住待機、閒置休眠和闔蓋休眠；網站說不用了就自動解除。
- 要保持清醒的時候：正在列印、暫停中、硬體檢查確認後 15 分鐘內（加熱階段）、列印結束後還在等縮時影片。印完、取消、失敗都會自動解除。
- 網站暫時連不上時，原本擋著的會繼續擋（印表機可能還在印），超過 6 小時才放掉。
- 它也會回報有沒有接電源、電量、logind 闔蓋設定、螢幕有沒有闔上。網站首頁會顯示「☕ 防待機中」，硬體檢查多一項「防待機」（只提醒，不會擋住開印），`/metrics` 也有 `pw_awake_inhibiting`、`pw_laptop_ac_online`、`pw_laptop_battery_percent`。

- **網站的「重啟 OctoPrint」按鈕**也是交給它執行：網站在容器裡不能重啟主機服務，所以只把要求排隊，小服務下次回報時拿到，用 `systemctl --user --machine=<帳號>@.host restart octoprint.service` 重啟（只接受這一個固定動作，不會執行網站傳來的指令）。印表機重開機後 USB 序列埠會換一個，OctoPrint 容器常常就連不上，按一下就好，不用再 SSH。列印中或暫停中不能按；要求與結果都會記在「錯誤紀錄」。帳號用 `/etc/print-awake.env` 的 `PW_HOST_USER`，沒設就用唯一開了 linger 的帳號。

安裝步驟見上面「用 Podman 執行 → 7. 防待機小服務」（只用系統內建的 Python）。確認：

```bash
journalctl -u print-awake -f            # 看它有沒有連上網站
systemd-inhibit --list                  # 列印中應該看得到 print-workflow
```

小服務以 root 執行，擋闔蓋休眠才不需要另外設定 polkit。

**建議再加一層保險：logind 設定**。接電源時闔蓋不休眠（用電池時照舊）：

```bash
sudo mkdir -p /etc/systemd/logind.conf.d
sudo tee /etc/systemd/logind.conf.d/3d-print.conf <<'CONF'
[Login]
HandleLidSwitchExternalPower=ignore
HandleLidSwitchDocked=ignore
CONF
```

改完**重新開機**最保險（`systemctl restart systemd-logind` 會把你登出桌面）。確認：`busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager HandleLidSwitchExternalPower` 應該回 `s "ignore"`。

**GNOME 電源設定**（用你自己的帳號執行，不要 sudo）：

```bash
# 接電源時閒置不自動待機（用電池時保留原設定）
gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing'
# 螢幕可以關（省電，不影響鏡頭和 USB），只是不要待機
gsettings get org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type
```

也可以在「設定 → 電源 → 自動暫停」把「插上電源時」關掉，效果一樣。

注意：

- **用筆電內建鏡頭時螢幕不能闔上**。小服務能讓闔蓋時不休眠，但鏡頭會被蓋住、什麼都拍不到，硬體檢查會提醒你。
- 長時間列印請接變壓器；沒接電源時硬體檢查和首頁會提醒。
- 螢幕關掉或鎖定都沒關係，只有「待機／休眠」會中斷列印。

## 平台調平檢查

Ender-3 S1 的 CR Touch 每次 G29 會探測平台 4 × 4 共 16 個點。網站會透過 OctoPrint 的即時連線讀印表機回報的網格（`G29` 或 `M420 V` 的輸出），只要最高點和最低點相差超過門檻（預設 0.3 mm，可在「平台調平」頁調整）就會：

- 在網站最上方顯示紅色警示，「平台調平」分頁出現 16 點熱圖。
- 列出要轉哪幾顆旋鈕、旋緊還是放鬆、大約轉幾圈。以四角平均高度為目標：偏高的角旋緊（平台降低），偏低的角放鬆（平台升高）。圈數以 M4 螺絲每圈 0.7 mm 換算。
- 轉完按「我調好了，再測一次」，網站會送 `G28`、`G29`、`M420 S1 V` 重新探測，一直重複到高低差在門檻內，顯示「平台已確認水平」。
- 如果四角已經平了，只剩中間凸起或下凹，會告訴你這部分旋鈕調不掉，交給網格補償。
- 可以開啟桌面通知（瀏覽器要在筆電本機用 `http://localhost:8080` 開，透過 IP 連線的 http 網頁瀏覽器不允許通知）。
- 可以勾「列印中量到超過門檻時自動暫停」。暫停後建議取消這次列印，調好平台再重新開印。

**讓每次開印都自動檢查**：印表機要在開印時把網格印出來，網站才讀得到。在 PrusaSlicer 的
**印表機設定 → 自訂 G-code → 開始 G-code** 裡，找到 `G28`（歸零）那行，在它後面加上：

```gcode
G29        ; 探測 16 點
M420 S1 V  ; 啟用網格補償並把網格印出來給網站檢查
```

如果原本有 `M420 S1`（載入舊網格）就換成上面兩行。

## 日常流程

1. PrusaSlicer 切片 → 傳送到印表機（進排隊）。
2. 網站上幫它選要用哪卷耗材，排好順序。
3. 清好熱床後按「開始下一個排隊工作」。
4. 開印時的 16 點探測如果顯示平台不平，照「平台調平」頁的步驟轉旋鈕、再測一次。
5. 印完網站會自動把它放到「待記錄結果」，填結果和備註，耗材會自動扣量。

## 開發

```bash
pip install -r requirements.txt pytest websockets
pytest tests      # 新模型流程的測試需要 prusa-slicer，沒有會自動跳過
```

## 注意

- 網站沒有登入功能，請只在信任的區網使用，不要對外開放。
- 自動切片只會產生檔案，所有列印都要你在網站上按確認。
- 「開印」前網站會檢查 OctoPrint 是否待命，但不會檢查熱床上有沒有東西，開印前請自己確認。

## 授權 License

本 repo 的原始碼採用 [Apache-2.0](LICENSE)。第三方元件各自的授權不變：Ultralytics（只有 `trainer/` 使用）為 AGPL-3.0，Sculta 為 GPL-3.0，PrusaSlicer 和 OctoPrint 為 AGPL-3.0。散布包含它們的映像檔，或把 `trainer/` 做成對外服務時，需遵守它們的授權。

The source code here is Apache-2.0. Third-party components keep their own licenses. Ultralytics, used only by `trainer/`, is AGPL-3.0, so distributing it or offering it as a network service carries AGPL obligations.
