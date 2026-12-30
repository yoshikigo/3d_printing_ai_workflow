#!/bin/bash
# 在 Arch NUC 上建立 3D 列印用的儲存空間（用 sudo 執行）：
#   /mnt/data/3d-print.img（ext4 映像檔，放在 exFAT 外接硬碟上）→ 掛載到 /mnt/data/3d-print
# exFAT 沒有 Unix 權限、owner 和 symlink，容器裡的 YOLO 訓練、Langfuse 的資料庫要用特定 uid 寫檔，
# 所以跟 couchdb 一樣，在 exFAT 上放一個 ext4 映像檔再掛起來。可以重複執行，已經做過的步驟會跳過。
# 中途按 Ctrl+C 也沒關係：映像檔先寫成 .partial，完成才改名，下次執行會刪掉重做。
#
# 用法：sudo ./setup-storage.sh [大小，預設 50G]
# 大小：Ollama 模型留在 NVMe 上（原生服務），Prometheus、Grafana 用你原本的；這裡只放 YOLO 資料集與權重、
# Langfuse 的資料庫、Obico 原始碼等。
set -euo pipefail
SIZE="${1:-50G}"
IMG=/mnt/data/3d-print.img
MNT=/mnt/data/3d-print
HERE="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" = 0 ] || { echo "請用 sudo 執行"; exit 1; }
mountpoint -q /mnt/data || { echo "/mnt/data 沒有掛載"; exit 1; }

if [ ! -f "$IMG" ]; then
  rm -f "$IMG.partial"
  echo "建立 $SIZE 的映像檔 $IMG（exFAT 不支援稀疏檔，會實際佔用空間，可能要幾分鐘）…"
  fallocate -l "$SIZE" "$IMG.partial" 2>/dev/null || truncate -s "$SIZE" "$IMG.partial"
  mkfs.ext4 -q -L 3d-print -m 0 "$IMG.partial"
  mv "$IMG.partial" "$IMG"
fi

mkdir -p "$MNT"
if ! grep -q " $MNT " /etc/fstab; then
  echo "$IMG $MNT ext4 loop,nofail,x-systemd.requires-mounts-for=/mnt/data 0 2" >> /etc/fstab
  systemctl daemon-reload
fi
mountpoint -q "$MNT" || mount "$MNT"

mkdir -p "$MNT"/{trainer/ultralytics-config,src}

mkdir -p /etc/3d-print
[ -f /etc/3d-print/secrets.env ] || { install -m 600 "$HERE/secrets.example.env" /etc/3d-print/secrets.env; echo "記得編輯 /etc/3d-print/secrets.env"; }

df -h "$MNT"
echo "完成：$MNT"
