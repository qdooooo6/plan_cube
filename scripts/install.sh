#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="${INSTALL_DIR:-/opt/plan-cube-community}"
ORG_ID=""; ORG_NAME=""; ADMIN_ACTOR=""; ADMIN_NAME=""
while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir) INSTALL_DIR="$2"; shift 2;;
    --org-id) ORG_ID="$2"; shift 2;;
    --org-name) ORG_NAME="$2"; shift 2;;
    --admin-actor) ADMIN_ACTOR="$2"; shift 2;;
    --admin-name) ADMIN_NAME="$2"; shift 2;;
    *) echo "未知参数：$1" >&2; exit 2;;
  esac
done
[ -n "$ORG_ID" ] && [ -n "$ORG_NAME" ] && [ -n "$ADMIN_ACTOR" ] || { echo "必须提供 --org-id --org-name --admin-actor" >&2; exit 2; }
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$INSTALL_DIR"
cp -a "$SRC_DIR/." "$INSTALL_DIR/"
cd "$INSTALL_DIR"
if [ ! -f .env ]; then
  cp .env.example .env
  PEPPER="$(python3 -c 'import secrets;print(secrets.token_hex(32))')"
  python3 - "$PEPPER" <<'PY'
import sys
from pathlib import Path
p=Path('.env'); s=p.read_text(encoding='utf-8')
s=s.replace('CHANGE_ME_GENERATE_WITH_openssl_rand_hex_32',sys.argv[1])
p.write_text(s,encoding='utf-8')
PY
  echo "已生成 .env 与随机 pepper，请填写独立 PostgreSQL 与 HTTPS 域名。"
fi
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e .
set -a; . ./.env; set +a
.venv/bin/python scripts/init_instance.py --org-id "$ORG_ID" --org-name "$ORG_NAME" --admin-actor "$ADMIN_ACTOR" --admin-name "${ADMIN_NAME:-$ADMIN_ACTOR}"
.venv/bin/python scripts/stamp_build.py
echo "INSTALL_OK dir=$INSTALL_DIR"
