#!/usr/bin/env bash
# Inbound IVR lab "pod": a private network + PID + mount namespace on the SAME filesystem.
#   * own loopback: FreePBX/Asterisk 22 use their DEFAULT ports (SIP 5060, AMI 5038, HTTP/ARI 8088, web 80)
#     without ever touching the VICIdial lab's 127.0.0.1:5060/5038/8088 in the host namespace.
#   * own PID space: FreePBX's `pidof asterisk` / `killall` only ever see this lab's processes.
#   * private bind mounts: /etc/asterisk, /var/lib/asterisk, /usr/sbin/asterisk, /etc/apache2, /var/www/html ...
#     point at /opt/ivrlab/* inside the pod only. Host files stay exactly as the VICIdial lab left them.
#   * no route out: the pod has only `lo` (no veth), so nothing in it can reach any network, real or fake.
#     Host access is via socat forwards bound to 127.0.0.1 (see `forward`).
# usage: ns.sh up | down | status | exec CMD... | runbox CMD... | sh | forward | unforward
set -euo pipefail
IVR="${IVR_ROOT:-/opt/ivrlab}"; AST="$IVR/asterisk"; NS=ivrlab
PIDF="$IVR/run/pod.pid"
# host 127.0.0.1:PORT -> pod 127.0.0.1:PORT
FWD="${IVR_FORWARDS:-8180:80 15038:5038 18188:8088}"

pod_pid() { [ -s "$PIDF" ] && sudo kill -0 "$(cat "$PIDF")" 2>/dev/null && cat "$PIDF"; }

binds() {  # target<-source pairs, applied inside the pod's mount namespace
cat <<B
/etc/asterisk $AST/etc/asterisk
/usr/lib/asterisk $AST/lib/asterisk
/var/lib/asterisk $AST/var/lib/asterisk
/var/spool/asterisk $AST/var/spool/asterisk
/var/log/asterisk $AST/var/log/asterisk
/run/asterisk $AST/var/run/asterisk
/var/cache/asterisk $AST/var/cache/asterisk
/usr/sbin/asterisk $AST/sbin/asterisk
/usr/sbin/safe_asterisk $AST/sbin/safe_asterisk
/usr/sbin/rasterisk $AST/sbin/rasterisk
/var/www/html $IVR/www
/var/www/cgi-bin $IVR/cgi-bin
/etc/apache2 $IVR/apache2
/run/apache2 $IVR/run/apache2
/var/log/apache2 $IVR/log/apache2
/run/lock/apache2 $IVR/run/lock-apache2
/etc/php $IVR/php
/etc/odbc.ini $IVR/odbc/odbc.ini
B
}

up() {
  if pid=$(pod_pid); then echo "pod already up (pid $pid)"; return; fi
  sudo mkdir -p "$IVR/run/apache2" "$IVR/log/apache2" "$IVR/run/lock-apache2" "$IVR/www" "$IVR/cgi-bin" "$IVR/odbc"
  for d in var/run/asterisk var/cache/asterisk var/log/asterisk var/spool/asterisk var/lib/asterisk; do sudo mkdir -p "$AST/$d"; done
  [ -d "$IVR/apache2" ] || sudo cp -a /etc/apache2 "$IVR/apache2"
  [ -d "$IVR/php" ] || sudo cp -a /etc/php "$IVR/php"
  [ -f "$IVR/odbc/odbc.ini" ] || sudo touch "$IVR/odbc/odbc.ini"
  sudo ip netns list | grep -qw "$NS" || sudo ip netns add "$NS"
  sudo ip netns exec "$NS" ip link set lo up
  local script="$IVR/run/pod-init.sh"
  { echo '#!/bin/bash'; echo 'set -e'
    echo 'mount --make-rprivate /'
    binds | while read -r tgt src; do
      echo "[ -e '$src' ] || exit 0" | sed 's/exit 0/true/' >/dev/null
      echo "if [ -e '$src' ]; then [ -e '$tgt' ] || { if [ -d '$src' ]; then mkdir -p '$tgt'; else mkdir -p \"\$(dirname '$tgt')\"; touch '$tgt'; fi; }; mount --bind '$src' '$tgt'; fi"
    done
    echo 'echo ready > '"$IVR/run/pod.ready"
    echo 'trap "exit 0" TERM INT'
    echo 'while true; do sleep 3600 & wait $! || true; done'; } | sudo tee "$script" >/dev/null
  sudo chmod 700 "$script"; sudo rm -f "$IVR/run/pod.ready"
  sudo setsid unshare --mount --pid --fork --mount-proc --net="/run/netns/$NS" "$script" >/dev/null 2>&1 < /dev/null &
  for i in $(seq 50); do [ -f "$IVR/run/pod.ready" ] && break; sleep 0.1; done
  # the unshare'd child is PID 1 inside; record its host pid
  local child; child=$(pgrep -f "^/bin/bash $script" | head -1)
  echo "$child" | sudo tee "$PIDF" >/dev/null
  sudo nsenter -t "$child" -n ip link set lo up
  echo "pod up (host pid $child)"
}

ex() { local pid; pid=$(pod_pid) || { echo "pod is down: run ns.sh up" >&2; exit 1; }
  sudo nsenter -t "$pid" -n -p -m --wd="$PWD" -- env PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$IVR/sbin" HOME=/root "$@"; }

# run a command inside the pod as the invoking (non-root) user: for the bridge, so state files stay owned by you
exb() { local pid; pid=$(pod_pid) || { echo "pod is down: run ns.sh up" >&2; exit 1; }
  sudo nsenter -t "$pid" -n -p -m --wd="$PWD" -- setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups \
    env PATH="$PATH" HOME="$HOME" "$@"; }

forward() {
  local pid; pid=$(pod_pid) || { echo "pod down" >&2; exit 1; }
  for pair in $FWD; do
    local h=${pair%%:*} p=${pair##*:}
    pgrep -f "socat TCP-LISTEN:$h,bind=127.0.0.1" >/dev/null && continue
    sudo setsid socat "TCP-LISTEN:$h,bind=127.0.0.1,reuseaddr,fork" "EXEC:nsenter -t $pid -n socat STDIO TCP\:127.0.0.1\:$p" >/dev/null 2>&1 < /dev/null &
  done
  sleep 0.3; echo "forwards: $FWD (host 127.0.0.1 only)"
}
unforward() { sudo pkill -f "socat TCP-LISTEN:.*bind=127.0.0.1.*nsenter -t" || true; }

down() {
  unforward
  if pid=$(pod_pid); then
    ex bash -c 'asterisk -rx "core stop now" 2>/dev/null; apachectl -k stop 2>/dev/null; true' || true
    sudo kill "$pid" 2>/dev/null || true; sleep 1
  fi
  sudo rm -f "$PIDF"; echo "pod down"
}

case "${1:-status}" in
  up) up ;;
  down) down ;;
  exec) shift; ex "$@" ;;
  runbox) shift; exb "$@" ;;
  sh) ex bash ;;
  forward) forward ;;
  unforward) unforward ;;
  status) if pid=$(pod_pid); then echo "pod up (pid $pid)"; ex ss -ltnu; else echo "pod down"; fi ;;
  *) echo "usage: $0 up|down|status|exec CMD|sh|forward|unforward"; exit 2 ;;
esac
