#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="${INSTALL_DIR:-/opt/plan-cube-community}"
while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir) INSTALL_DIR="$2"; shift 2;;
    *) echo "未知参数：$1" >&2; exit 2;;
  esac
done
cd "$INSTALL_DIR"
set -a; . ./.env; set +a
export CUBE_WEB_DIR="${CUBE_WEB_DIR:-$INSTALL_DIR/web}"
# 每次启动按当前工作树刷新部署指纹，/health 可直接核对实际版本与内容哈希。
.venv/bin/python scripts/stamp_build.py
exec .venv/bin/uvicorn cube.app:app --host "${CUBE_WEB_HOST:-127.0.0.1}" --port "${CUBE_WEB_PORT:-8000}"
