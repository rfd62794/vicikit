#!/usr/bin/env bash
# (Re)start lab services; the box has no systemd, so start daemons directly.
set -e
what=${1:-all}
if [ "$what" = all ] || [ "$what" = db ]; then
  if ! sudo mariadb -e "select 1" >/dev/null 2>&1; then
    sudo mkdir -p /run/mysqld && sudo chown mysql:mysql /run/mysqld
    (sudo -u mysql nohup /usr/sbin/mariadbd >/tmp/mariadbd.log 2>&1 &)
    for i in $(seq 1 30); do sudo mariadb -e "select 1" >/dev/null 2>&1 && break; sleep 1; done
  fi
  echo "mariadb: up"
fi
if [ "$what" = all ] || [ "$what" = web ]; then
  sudo mkdir -p /run/lock/apache2 /run/apache2 && sudo chown www-data /run/lock/apache2
  sudo apache2ctl -k restart 2>/dev/null || sudo apache2ctl -k start
  echo "apache: up"
fi
