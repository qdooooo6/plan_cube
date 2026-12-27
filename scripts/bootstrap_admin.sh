#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="${INSTALL_DIR:-/opt/plan-cube-community}"
ACTOR=""; LOGIN=""; ORG_ID=""; MACHINE_TOKEN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir) INSTALL_DIR="$2"; shift 2;;
    --actor-id) ACTOR="$2"; shift 2;;
    --login-name) LOGIN="$2"; shift 2;;
    --org-id) ORG_ID="$2"; shift 2;;
    --machine-token) MACHINE_TOKEN=1; shift;;
    *) echo "未知参数：$1" >&2; exit 2;;
  esac
done
[ -n "$ACTOR" ] || { echo "必须提供 --actor-id" >&2; exit 2; }
cd "$INSTALL_DIR"
set -a; . ./.env; set +a
if [ "$MACHINE_TOKEN" -eq 1 ]; then
  .venv/bin/python -m cube.cli bootstrap-admin --actor-id "$ACTOR" ${ORG_ID:+--org-id "$ORG_ID"}
else
  .venv/bin/python -m cube.cli bootstrap-web-admin --actor-id "$ACTOR" ${LOGIN:+--login-name "$LOGIN"} ${ORG_ID:+--org-id "$ORG_ID"}
fi
