# 同花顺模拟炒股 Agent 量化系统
# 用法：
#   docker build -t ths-quant .
#   docker compose up -d          # 见 docker-compose.yml（挂载 var/memory/report/.env）
#
# 浏览器：容器里用 Playwright 自带 Chromium（无 channel），root 跑需 --no-sandbox。
# 首次登录需要 headful 过滑块时，见 README（本镜像默认 headless，滑块已能自动解）。

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    MPLCONFIGDIR=/tmp/mplconfig \
    # 容器里用 Playwright 自带 Chromium，不走系统 Chrome
    THS_BROWSER_CHANNEL="" \
    THS_BROWSER_HEADLESS=1 \
    THS_BROWSER_NO_SANDBOX=1

WORKDIR /app

# ---- 国内镜像（构建时可用 --build-arg 覆盖）----
# apt 源镜像：清华/中科大对数据中心 IP 403，deb.debian.org 慢，用阿里云
ARG APT_MIRROR=mirrors.aliyun.com
# pip 源镜像：清华对数据中心 IP 403，用阿里云
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple

# 时区 + 中文字体（matplotlib 报表用）
RUN if [ -n "$APT_MIRROR" ]; then \
        sed -i "s@deb.debian.org@$APT_MIRROR@g" /etc/apt/sources.list.d/*.sources 2>/dev/null || true; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        tzdata fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# --mount=type=cache 缓存 pip wheel，改 requirements 后重构建不会整包重下
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -i "$PIP_INDEX_URL" -r requirements.txt

# Playwright 自带 Chromium（含系统依赖）。
# 用 npmmirror 镜像下载浏览器，避免 cdn.playwright.dev 在国内/慢链路卡死。
# 服务器不在国内可 `docker build --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.playwright.dev`。
ARG PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright
ENV PLAYWRIGHT_DOWNLOAD_HOST=$PLAYWRIGHT_DOWNLOAD_HOST
RUN playwright install --with-deps chromium

COPY . .

# 运行态数据放挂载卷，代码只读
VOLUME ["/app/var", "/app/memory", "/app/report", "/app/data_cache"]

CMD ["python", "scripts/run.py", "--loop"]
