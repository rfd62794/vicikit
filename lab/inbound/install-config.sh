#!/usr/bin/env bash
# Render the lab config from vicikit.modules.inbound.labgen into the pod's /etc/asterisk and reload Asterisk.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/../.." && pwd)"
IVR="${IVR_ROOT:-/opt/ivrlab}"; CRED="${IVR_CREDENTIALS:-/workspace/inbound-ivr-lab/credentials.env}"
PY="${VK_PYTHON:-/workspace/vicidial-framework/.venv/bin/python}"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
(cd "$REPO" && "$PY" -m vicikit.modules.inbound.labgen "$TMP" --credentials "$CRED") >/dev/null
sudo mkdir -p "$IVR/recordings/clinic" "$IVR/recordings/utility" "$IVR/recordings/vm"
sudo chown -R asterisk:asterisk "$IVR/recordings"
for f in manager.conf pjsip.conf queues.conf extensions.conf; do
  sudo install -o asterisk -g asterisk -m 640 "$TMP/$f" "$IVR/asterisk/etc/asterisk/$f"
done
if bash "$HERE/ns.sh" exec asterisk -rx "core show uptime" >/dev/null 2>&1; then
  for m in "dialplan reload" "module reload res_pjsip.so" "module reload app_queue.so" "manager reload"; do
    bash "$HERE/ns.sh" exec asterisk -rx "$m" >/dev/null 2>&1 || true
  done
  echo "config installed + reloaded"
else
  echo "config installed (asterisk not running: bash ns.sh exec asterisk -U asterisk -G asterisk)"
fi
