#!/usr/bin/env bash
# Start the vicikit dashboard (with the inbound module) on 127.0.0.1:8190 + the bundled mock dialer backend on 8099.
# Credentials are sourced from the mode-600 file; nothing is printed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/../.." && pwd)"
CRED="${IVR_CREDENTIALS:-/workspace/inbound-ivr-lab/credentials.env}"
PY="${VK_PYTHON:-/workspace/vicidial-framework/.venv/bin/python}"
cd "$REPO"; export PYTHONPATH="$REPO"
set -a; . "$CRED"; set +a
export VICI_MOCK_USER=6666 VICI_MOCK_PASS=1234 VICI_DASH_SECRET="$IVR_DASH_SECRET"
mkdir -p state/inbound
pgrep -f "vicikit.mock.server --port 8099" >/dev/null || (nohup "$PY" -m vicikit.mock.server --port 8099 >state/inbound/mock.log 2>&1 &)
pkill -f "vicikit -c config/inbound-lab.yaml dashboard" 2>/dev/null || true
sleep 1
(nohup "$PY" -m vicikit -c config/inbound-lab.yaml dashboard >state/inbound/dashboard.log 2>&1 &)
for i in $(seq 30); do curl -fs -o /dev/null http://127.0.0.1:8190/login && { echo "dashboard: http://127.0.0.1:8190 (users admin/viewer; passwords in $CRED)"; exit 0; }; sleep 0.5; done
echo "dashboard failed to start: see state/inbound/dashboard.log" >&2; exit 1
