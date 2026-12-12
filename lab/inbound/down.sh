#!/usr/bin/env bash
# Stop the inbound lab pieces (dashboard, bridge, forwards). `--all` also stops Asterisk and the pod.
HERE="$(cd "$(dirname "$0")" && pwd)"
pkill -u "$(id -u)" -f "vicikit -c config/inbound-lab.yaml dashboard" 2>/dev/null
pkill -u "$(id -u)" -f "python.* -m vicikit.modules.inbound serve" 2>/dev/null
[ "${1:-}" = "--all" ] && bash "$HERE/ns.sh" down
echo stopped
