#!/bin/bash
# 青龙容器重建后的一键恢复脚本（Camoufox 签到通道）
# 用法：bash /ql/data/scripts/ql_restore_camoufox.sh
#
# 背景：pip 包与系统库装在容器可写层，容器重建会丢失；而浏览器本体在 /ql/data/camoufox
# 是持久化的，不需要重新下载。这个脚本只补装丢失的部分，约 2-3 分钟。

set -e

echo "[1/4] 安装系统库（Firefox 运行 + 虚拟显示）..."
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  libgtk-3-0 libdbus-glib-1-2 libxt6 libx11-xcb1 \
  libglib2.0-0 libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
  libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 \
  libpango-1.0-0 libcairo2 libasound2 libatspi2.0-0 libx11-6 libxcb1 libxext6 \
  fonts-liberation xvfb xauth

echo "[2/4] 安装 Python 依赖..."
python3 -m pip install "camoufox[geoip]" \
  -i https://pypi.tuna.tsinghua.edu.cn/simple --no-cache-dir

echo "[3/4] 挂接浏览器目录..."
mkdir -p /root/.cache
rm -rf /root/.cache/camoufox
ln -sfn /ql/data/camoufox /root/.cache/camoufox

echo "[4/4] 自检..."
python3 - <<'PY'
import os
os.environ["HOME"] = "/root"
os.environ["MOZ_DISABLE_CONTENT_SANDBOX"] = "1"
from camoufox.sync_api import Camoufox
print("camoufox 模块: OK")
print("浏览器可执行:", os.path.exists("/ql/data/camoufox/camoufox-bin"))
PY

echo "恢复完成。可以运行: task glados_browser.py"
