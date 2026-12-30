# 網站 + PrusaSlicer（命令列切片）+ Claude Code（自動分析模型）
ARG BASE_IMAGE=docker.io/library/python:3.12-slim-trixie
FROM ${BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PW_DATA_DIR=/data \
    PW_LIBRARY_DIR=/library \
    PW_PORT=8080 \
    DISABLE_AUTOUPDATER=1 \
    TZ=Asia/Taipei

# PrusaSlicer 用 Debian 套件（只用命令列，不需要螢幕）；Claude Code 用 npm 安裝
# （Sonnet 5.6／Opus 5.6 要 2.1.354 以上；改這個版本號也會讓 podman 不沿用舊的那一層）
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends prusa-slicer nodejs npm curl unzip ca-certificates tzdata \
 && npm install -g "@anthropic-ai/claude-code@>=2.1.354" \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/*

# 用文字描述產生零件的建模引擎（GPL-3.0，當成獨立指令執行）。還在快速改版，所以固定版本
RUN npm install -g --ignore-scripts sculta-3d@0.5.1 && npm cache clean --force

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py awake.py cvwatch.py dataset.py detectors.py difficulty.py exam.py examset.py leveling.py llm.py preflight.py modelflow.py qwenflow.py projects.py camera.py tracing.py errlog.py ./
COPY agent ./agent
COPY templates ./templates

RUN useradd --uid 1000 --create-home pw && mkdir -p /data /library && chown pw:pw /data /library
USER pw
VOLUME ["/data", "/library"]
EXPOSE 8080

# 只能 1 個 worker：背景監看列印狀態和切片工作的執行緒在每個 worker 裡都會啟動
CMD ["sh", "-c", "exec gunicorn -w 1 --threads 8 --timeout 300 -b 0.0.0.0:${PW_PORT} app:app"]
