#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="${INSTALL_DIR:-/opt/plan-cube-community}"
while [ $# -gt 0 ]; do
  case "$1" in
    --install-dir) INSTALL_DIR="$2"; shift 2;;
    *) echo "未知参数：$1" >&2; exit 2;;
  esac
done
BASE="${CUBE_BASE_URL:-http://127.0.0.1:8000}"
cd "$INSTALL_DIR"
.venv/bin/python scripts/secret_scan.py "$INSTALL_DIR"
.venv/bin/python tools/export_guides.py --check
.venv/bin/python tools/gen_overview.py --check
BASE_URL="$BASE" .venv/bin/python - <<'PY'
import json,os,urllib.request
url=os.environ['BASE_URL'].rstrip('/')+'/health'
with urllib.request.urlopen(url,timeout=5) as r: d=json.loads(r.read().decode())
print('HEALTH',d)
assert d.get('status')=='ok'
assert d.get('build_version'), '版本落戳缺失：请运行 scripts/stamp_build.py'
assert d.get('build_tree_sha256'), '内容哈希落戳缺失：请运行 scripts/stamp_build.py'
PY
echo "VERIFY_OK"
