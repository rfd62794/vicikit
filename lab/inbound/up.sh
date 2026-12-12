#!/usr/bin/env bash
# One-shot lab start: pod -> Asterisk -> config -> bridge (AMI+AGI, in the pod) -> dashboard (host, 127.0.0.1:8190).
# Idempotent. Needs sudo for the pod (netns/mount namespaces). Credentials: /workspace/inbound-ivr-lab/credentials.env (mode 600).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/../.." && pwd)"
PY="${VK_PYTHON:-/workspace/vicidial-framework/.venv/bin/python}"
CFG="${VK_CONFIG:-config/inbound-lab.yaml}"
cd "$REPO"; export PYTHONPATH="$REPO"; mkdir -p state/inbound
bash "$HERE/ns.sh" up
bash "$HERE/ns.sh" exec bash -c 'pgrep -x asterisk >/dev/null || { mkdir -p /var/run/asterisk; chown asterisk:asterisk /var/run/asterisk; asterisk -U asterisk -G asterisk; sleep 3; }'
bash "$HERE/install-config.sh"
bash "$HERE/ns.sh" forward || true
if ! pgrep -u "$(id -u)" -f "python.* -m vicikit.modules.inbound serve" >/dev/null; then
  (bash "$HERE/ns.sh" runbox env PYTHONPATH="$REPO" "$PY" -m vicikit.modules.inbound serve --config "$CFG" >state/inbound/bridge.log 2>&1 &)
  sleep 4
fi
bash "$HERE/dashboard.sh"
bash "$HERE/ns.sh" exec asterisk -rx "queue show" 2>/dev/null | grep -cE "^[a-z-]+ has" | xargs echo "queues loaded:"
