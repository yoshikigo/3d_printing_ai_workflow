# Arch NUC：原生 Ollama＋少數幾個容器

NUC 上原本在跑的東西**都不動**：原生的 `ollama.service`、Prometheus、Grafana、Loki、node exporter、ollama-metrics-proxy（:9884）。這裡只加：

| 服務 | 怎麼跑 | 做什麼 | 顯示卡 | Port |
|---|---|---|---|---|
| `ollama.service`（原本的） | 原生 | 切片模型 `qwen4-35b-a3b-64k`（上下文 64K） | RTX 3090 | 11434 |
| `ollama-vision.service`（新增） | 原生 | 看圖模型 `qwen3-vl:8b`，跟上面共用 `/var/lib/ollama` 的模型 | RTX 3080 Ti | 11435 |
| `obico-ml` | Podman 容器 | Obico 失敗偵測（只用 ML API） | RTX 3080 Ti | 3333 |
| `print-trainer` | Podman 容器 | 自己訓練的 YOLO（訓練＋推論） | RTX 3080 Ti | 8765 |
| Langfuse | Podman 容器（選用，還沒有的話） | 追蹤每次模型呼叫 | – | 3100 |

只有 YOLO 資料、Langfuse 資料庫、原始碼放外接硬碟 `/mnt/data/3d-print`（ext4 映像檔，預設 50G）。模型留在 NVMe 上，載入比較快。

每一段指令都可以單獨複製貼上。**sudo 的指令請先跑一次 `sudo -v` 輸入密碼再貼**，不然一次貼多行時，後面幾行會被密碼提示吃掉。

## 0. 從舊版步驟恢復（照舊版貼過指令才需要）

舊版步驟會停掉原生的 Ollama，也會停掉、覆蓋名叫 `prometheus`、`grafana` 的服務，還會建立 600G 的映像檔。**你的 Grafana／Prometheus 可能是容器，所以不要照名字刪檔案，先看現況**（這段什麼都不會改）：

```bash
sudo podman ps -a --format '{{.Names}}  {{.Image}}  {{.Status}}'
podman ps -a --format '{{.Names}}  {{.Image}}  {{.Status}}'
sudo ls -l /etc/containers/systemd/ ~/.config/containers/systemd/ 2>/dev/null
systemctl list-units --all --no-pager | grep -iE 'grafana|prometheus|loki|ollama'
```

只有舊版步驟裝的 Quadlet 檔會含有 `3d-print` 或 `GPU-SLICE-UUID`／`GPU-VISION-UUID`，這樣找出來的才是要刪的：

```bash
sudo grep -l '3d-print\|GPU-SLICE-UUID\|GPU-VISION-UUID' /etc/containers/systemd/* 2>/dev/null
```

確認列出來的都是舊版裝的（沒列出東西就跳過），再刪掉：

```bash
sudo grep -l '3d-print\|GPU-SLICE-UUID\|GPU-VISION-UUID' /etc/containers/systemd/*.container 2>/dev/null | grep -v 'obico-ml\|print-trainer' | xargs -r sudo rm -v
sudo systemctl daemon-reload
```

原生 Ollama 被停掉的話（`systemctl is-active ollama` 不是 active），重新啟用：

```bash
sudo systemctl enable --now ollama
```

你自己的 Grafana、Prometheus 如果被停掉了，用原本的方式啟動（Quadlet 的話是 `sudo systemctl start <服務名稱>`，一般容器是 `sudo podman start <容器名稱>`）。

最後清掉建到一半的映像檔和 fstab 那一行：

```bash
ls -lh /mnt/data/3d-print.img* 2>/dev/null; grep 3d-print /etc/fstab; mountpoint /mnt/data/3d-print
```

```bash
sudo umount /mnt/data/3d-print 2>/dev/null
sudo rm -f /mnt/data/3d-print.img /mnt/data/3d-print.img.partial
sudo sed -i '\#/mnt/data/3d-print #d' /etc/fstab
sudo systemctl daemon-reload
```

然後從第 1 步開始。

## 1. 下載程式、建儲存空間（50G）

```bash
git clone https://github.com/yoshikigo/3d_printing_ai_workflow.git ~/3d_printing_workflow
```

```bash
sudo ~/3d_printing_workflow/nuc/setup-storage.sh 50G
```

- exFAT 不支援稀疏檔，設定的大小會真的佔掉（YOLO 資料幾千張圖也才幾 GB，50G 就夠；不夠時可以 truncate＋resize2fs 放大），要幾分鐘。中途按了 Ctrl+C 也沒關係，再跑一次會重做。
- 腳本會在 `/etc/fstab` 加一行（`loop,nofail`，等 `/mnt/data` 掛好才掛），建立 `trainer/`、`src/`，並建立 `/etc/3d-print/secrets.env`（權限 600）。

## 2. 第二個 Ollama：看圖模型（原生，3080 Ti）

原本的 `ollama.service` 照舊跑切片模型。先看兩張卡的 UUID：

```bash
nvidia-smi -L
```

**檢查原本的 override**：你的 `override.conf` 裡有 `CUDA_VISIBLE_DEVICES=0`，`gpu.conf` 裡是 3090 的 UUID。同一個服務的 drop-in 是照檔名順序套用，`override.conf` 排在 `gpu.conf` 後面，所以現在實際生效的是 `0`。CUDA 預設把最快的卡排第一，所以 `0` 現在剛好是 3090，但建議把 `override.conf` 那一行拿掉，讓 UUID 那行生效，以後才不會綁錯卡：

```bash
sudo sed -i '/CUDA_VISIBLE_DEVICES=0/d' /etc/systemd/system/ollama.service.d/override.conf
systemctl show ollama -p Environment | tr ' ' '\n' | grep CUDA     # 要看到 3090 的 GPU-UUID
```

**先確認 11435 沒被別的 Ollama 用掉**（例如你已經有跑 embedding 的 `ollama-embed.service`）。有的話，下面的 `11435` 改成沒用到的 port（例如 `11436`），網站的看圖模型網址和防火牆也跟著改：

```bash
for u in $(systemctl list-units --no-legend 'ollama*' | awk '{print $1}'); do echo "$u: $(systemctl show $u -p Environment | tr ' ' '\n' | grep -E 'OLLAMA_HOST|CUDA_VISIBLE' | tr '\n' ' ')"; done
sudo ss -ltnp | grep -E ':1143[0-9]'
```

同一張卡上已經有常駐的模型時，也要算一下顯示記憶體：3080 Ti 只有 12 GB，`qwen3-vl:8b` 約 6–8 GB，Obico 約 1–2 GB。不夠的話，看圖模型可以先不常駐（把服務檔的 `OLLAMA_KEEP_ALIVE=-1` 改成 `10m`）。

安裝看圖模型的服務（把 `<3080 Ti 的 UUID>` 換成上面看到的 `GPU-...`；port 不是 11435 的話第二行一起改）：

```bash
sudo install -m 644 ~/3d_printing_workflow/nuc/systemd/ollama-vision.service /etc/systemd/system/
sudo sed -i 's/GPU-VISION-UUID/<3080 Ti 的 UUID>/' /etc/systemd/system/ollama-vision.service
# sudo sed -i 's/0.0.0.0:11435/0.0.0.0:11436/' /etc/systemd/system/ollama-vision.service   # 11435 被用掉時
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart ollama
sudo systemctl enable --now ollama-vision
```

下載看圖模型（只要下載一次，兩個服務共用 `/var/lib/ollama`）：

```bash
OLLAMA_HOST=127.0.0.1:11435 ollama pull qwen3-vl:8b
```

- 兩個服務共用同一個模型目錄沒問題，各自載入到自己的卡。下載新模型時，用其中一個下載就好。
- `ollama-vision` 跟原本的服務一樣用 `ollama` 使用者執行，權限不用改。

## 3. 讓 Podman 用 GPU（給 Obico 和 YOLO）

已經有別的容器在用 GPU 的話，通常已經設定好了，先看看：

```bash
ls /etc/cdi/ && nvidia-ctk cdi list | grep GPU-
```

有列出兩張卡的 `nvidia.com/gpu=GPU-...` 就跳過這一步。沒有的話：

```bash
sudo pacman -S nvidia-container-toolkit
```

```bash
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
nvidia-ctk cdi list        # 會列出 nvidia.com/gpu=GPU-...（UUID）
```

更新 NVIDIA 驅動之後要再跑一次 `nvidia-ctk cdi generate`。

## 4. Obico、YOLO 容器

```bash
cd /mnt/data/3d-print/src && git clone https://github.com/TheSpaghettiDetective/obico-server.git
```

```bash
sudo podman build --from docker.io/thespaghettidetective/ml_api_base:1.4 -t localhost/obico-ml-api /mnt/data/3d-print/src/obico-server/ml_api
```

```bash
sudo podman build -t localhost/print-trainer -f ~/3d_printing_workflow/trainer/Containerfile ~/3d_printing_workflow/trainer
```

兩個 token 填進 `/etc/3d-print/secrets.env`（`ML_API_TOKEN`、`TRAINER_TOKEN`，各用 `openssl rand -hex 24` 產生；SLES 的 `PW_OBICO_TOKEN`、`PW_TRAINER_TOKEN` 要一樣）：

```bash
sudo nano /etc/3d-print/secrets.env
```

安裝 Quadlet（把 `<3080 Ti 的 UUID>` 換掉）：

```bash
sudo cp ~/3d_printing_workflow/nuc/quadlet/*.container /etc/containers/systemd/
sudo sed -i 's/GPU-VISION-UUID/<3080 Ti 的 UUID>/' /etc/containers/systemd/obico-ml.container /etc/containers/systemd/print-trainer.container
```

```bash
sudo systemctl daemon-reload
sudo systemctl start obico-ml print-trainer
```

Quadlet 產生的服務不用 `enable`，`[Install]` 那段已經讓它開機自動啟動。Obico 第一次載入模型要一兩分鐘：

```bash
sudo podman logs obico-ml 2>&1 | grep -i "use_gpu\|Succeeded"
```

## 5. 防火牆（只對 Tailscale 開）

先看用的是哪一套防火牆：

```bash
systemctl is-active ufw firewalld nftables 2>/dev/null
```

- **ufw**：`for p in 11434 11435 3333 8765; do sudo ufw allow in on tailscale0 to any port $p proto tcp; done`
- **firewalld**：`sudo firewall-cmd --permanent --zone=trusted --add-interface=tailscale0 && sudo firewall-cmd --reload`
- **nftables**：在既有規則的 input chain 加 `iifname "tailscale0" tcp dport { 11434, 11435, 3333, 8765 } accept`
- **都沒有**：這些 port 區網也連得到。Ollama 沒有密碼，建議讓它只聽 Tailscale IP（`OLLAMA_HOST=<NUC Tailscale IP>:port`）。

port 跟別的服務衝突時（例如 3333 被別的程式用掉），改 Quadlet 或服務檔裡的 port，這裡和網站上的網址也跟著改。Obico、YOLO 服務有 token，Ollama 本身沒有密碼，不要對外網開放。

## 6. 在你原本的 Prometheus 加上網站

不用另外裝 Prometheus，在你原本的 Prometheus 加一個 scrape job（[`prometheus-scrape.yml`](prometheus-scrape.yml)）。先找到它的設定檔在哪：

原生的 Prometheus：設定檔是 `/etc/prometheus/prometheus.yml`。

容器的 Prometheus：看它把哪個主機目錄掛成 `/etc/prometheus`。你自己帳號的 Quadlet（`~/.config/containers/systemd/`）用 `podman`，系統的用 `sudo podman`：

```bash
podman inspect prometheus --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'
```

把 `prometheus-scrape.yml` 那段加到該檔案的 `scrape_configs:` 底下，`SLES-HOST.TAILNET.ts.net` 換成 SLES 筆電 `tailscale serve status` 顯示的網址。然後檢查、重新載入：

```bash
# 原生
promtool check config /etc/prometheus/prometheus.yml && sudo systemctl reload prometheus
# 容器（自己帳號的 Quadlet；系統的就加 sudo）
podman exec prometheus promtool check config /etc/prometheus/prometheus.yml && podman kill -s HUP prometheus
```

到 `http://localhost:9090/targets` 確認 `print-workflow` 是 UP。如果顯示解析不到 `*.ts.net`（容器的 DNS 查不到 Tailscale 的 MagicDNS），target 改成 SLES 的 Tailscale IP 加 `:443`，並加上：

```yaml
    tls_config:
      server_name: SLES-HOST.TAILNET.ts.net
```

網站的指標都以 `pw_` 開頭，可以加到你 Grafana 的儀表板。兩張卡的狀態，你原本的 ollama-metrics-proxy 和 node exporter 已經有了，不用另外裝。

## 7. Langfuse（選用）

網站會把每個切片流程、攝影機檢查、重印分析送到 Langfuse（設定見主 README 的「Langfuse 追蹤」）。**如果 NUC 上已經有 Langfuse 在跑**，跳過安裝：用 `grep -h PublishPort ~/.config/containers/systemd/langfuse-web.container` 看它的網址和 port，到 Langfuse 網頁的專案設定建立 API keys（`pk-lf-...`、`sk-lf-...`），可以另外開一個 `3d-print` 專案，跟你其他的 trace 分開。

Port 衝突：Langfuse 官方的 compose 預設網頁用 **3000（跟你的 Grafana 撞）**、MinIO 用 **9090（跟你的 Prometheus 撞）**。下面把 Langfuse 網頁改到 3100、MinIO 改到 9190 而且只聽本機。

```bash
cd /mnt/data/3d-print/src
git clone --depth 1 https://github.com/langfuse/langfuse.git && cd langfuse
TSIP=$(tailscale ip -4)
# 網頁 3100，只聽 Tailscale IP（podman 發佈的 port 會繞過防火牆，所以直接綁 IP）；MinIO、AI gateway 只聽本機
sed -i "s/- 3000:3000/- ${TSIP}:3100:3000/; s/- 9090:9000/- 127.0.0.1:9190:9000/; s#localhost:9090#localhost:9190#g" docker-compose.yml
sed -i 's/- ${LANGFUSE_AI_GATEWAY_PORT:-3031}:/- 127.0.0.1:${LANGFUSE_AI_GATEWAY_PORT:-3031}:/' docker-compose.yml
# 資料放外接硬碟，不放 podman 預設的 volume
sudo mkdir -p /mnt/data/3d-print/langfuse/{postgres,clickhouse,minio,redis}
sudo chown 65532:65532 /mnt/data/3d-print/langfuse/minio      # chainguard minio 用 uid 65532
sudo chown 101:101 /mnt/data/3d-print/langfuse/clickhouse       # clickhouse 用 uid 101（postgres、redis 會自己改）
for v in postgres clickhouse minio redis; do
  sed -i "s#- langfuse_${v}_data:#- /mnt/data/3d-print/langfuse/${v}:#" docker-compose.yml
done
grep -n "3100\|9190\|3031\|/mnt/data" docker-compose.yml     # 確認改到了
# 密碼：每個都換成亂碼（compose 會讀同目錄的 .env；這個檔不要放進 git）
cat > .env <<ENV
NEXTAUTH_URL=http://${TSIP}:3100
NEXTAUTH_SECRET=$(openssl rand -hex 32)
SALT=$(openssl rand -hex 32)
ENCRYPTION_KEY=$(openssl rand -hex 32)
POSTGRES_PASSWORD=$(openssl rand -hex 16)
CLICKHOUSE_PASSWORD=$(openssl rand -hex 16)
REDIS_AUTH=$(openssl rand -hex 16)
MINIO_ROOT_PASSWORD=$(openssl rand -hex 16)
ENV
. ./.env
cat >> .env <<ENV
DATABASE_URL=postgresql://postgres:${POSTGRES_PASSWORD}@postgres:5432/postgres
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}
LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}
LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}
ENV
chmod 600 .env
sudo podman-compose up -d          # 沒有 podman-compose：sudo pacman -S podman-compose
sudo podman-compose ps             # 全部 Up；langfuse-web 第一次啟動要一兩分鐘
```

開 `http://<NUC Tailscale IP>:3100`，註冊帳號、建立組織和專案，在專案設定 → API Keys 產生 `pk-lf-...`、`sk-lf-...`，填到 SLES 的 `~/.config/print-workflow.env`：

```
LANGFUSE_BASE_URL=http://<NUC Tailscale IP>:3100
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
```

`systemctl --user restart print-workflow` 之後切一個模型，Langfuse 的 Traces 會出現 `slice_model`。

## 8. 驗證

```bash
systemctl is-active ollama ollama-vision
```

```bash
ollama ps                                                  # 切片模型：約 21 GB、100% GPU、CONTEXT 65536
OLLAMA_HOST=127.0.0.1:11435 ollama run qwen3-vl:8b "hi" && OLLAMA_HOST=127.0.0.1:11435 ollama ps
nvidia-smi --query-gpu=name,memory.used --format=csv
```

```bash
sudo podman ps                                             # obico-ml、print-trainer（有裝的話還有 Langfuse）
curl -sI https://<SLES 主機名稱>.<tailnet>.ts.net | head -1  # NUC 連得到網站（Obico 要靠這個抓圖）
```

### 怎麼看一個模型能不能看圖

```bash
ollama show qwen4-35b-a3b-ocr
ollama show glm-ocr
```

輸出裡 `Capabilities` 有 `vision` 才能看圖。`glm-ocr` 是專門讀文字的模型，不擅長判斷炒麵、翹邊；`qwen4-35b-a3b-ocr` 載入後要 20 GB 以上，放不進 3080 Ti。所以看圖模型用 `qwen3-vl:8b`。

### 網站這邊的設定

| 欄位 | 值 |
|---|---|
| 切片模型主要網址／模型 | `http://<NUC Tailscale IP>:11434`、`qwen4-35b-a3b-64k:latest` |
| 上下文長度 | `65536` |
| 看圖模型主要網址／模型 | `http://<NUC Tailscale IP>:11435`、`qwen3-vl:8b` |
| Obico ML API 網址 | `http://<NUC Tailscale IP>:3333` |
| YOLO 訓練服務網址 | `http://<NUC Tailscale IP>:8765` |

### 顯示卡怎麼分

- **3090：切片模型。** 你實測過：載入後 21 GB、上下文 65536、`100% GPU`，3090 用掉約 22.9 GB。`ollama list` 的 36 GB 不是載入後的大小，要看 `ollama ps`。備案是 `qwen3.8-27b-turbo-64k`（18 GB），在網站上換模型就好。
- **3080 Ti：看圖模型、Obico、YOLO 訓練。** 按「開始訓練」時，網站會先把看圖模型卸載，讓訓練用整張卡；攝影機下次要看圖時會自己再載入。列印中預設不讓訓練。
