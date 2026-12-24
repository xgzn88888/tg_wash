#!/usr/bin/env bash
# 默认入口：本机完整控制台（本地回环监听）。
# 用法：./start.sh 或 PORT=9000 ./start.sh
set -euo pipefail
cd "$(dirname "$0")"
export PORT="${PORT:-8080}"
# 反向代理共享令牌（本地文件，权限 0600）；不存在则不启用代理模式。
if [ -r .proxy.env ]; then set -a; . ./.proxy.env; set +a; fi
if [[ ! $PORT =~ ^[1-9][0-9]{0,4}$ ]] || (( PORT > 65535 )); then
  echo '[tg_wash] PORT 必须是 1 至 65535 的十进制整数。' >&2
  exit 2
fi
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import fastapi, uvicorn' 2>/dev/null; then
  .venv/bin/python -m pip install -r requirements.txt
fi
echo "[tg_wash] 完整控制台: http://127.0.0.1:${PORT}"
exec .venv/bin/python server.py
