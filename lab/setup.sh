#!/usr/bin/env bash
# Rebuild a LOCAL-ONLY VICIdial lab (web/admin + APIs + MariaDB; no Asterisk).
# Idempotent-ish: safe to re-run; it reloads code and resets the lab database
# only when RESET_DB=1 (or on first run).
#
#   bash /workspace/vicidial-lab/setup.sh          # install/start
#   RESET_DB=1 bash /workspace/vicidial-lab/setup.sh
#   bash /workspace/vicidial-lab/start.sh          # just (re)start services after a box restart
#
# Source: official nightly SVN trunk snapshot from https://www.vicidial.org/svn_trunk_nightly/
# (svn:// port 3690 does not work from this box). Everything listens on 127.0.0.1 only.
set -euo pipefail
LAB="${VICI_LAB_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
SNAP=${SNAP:-vicidial-trunk-2026-11-29.zip}
PORT=${PORT:-8088}
WEBROOT=/var/www/vicilab
CRED=$LAB/credentials.env
cd "$LAB"

echo "== packages"
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq subversion apache2 libapache2-mod-php php php-mysql \
  php-mbstring php-gd php-curl php-xml mariadb-server unzip wget rsync libdbi-perl libdbd-mysql-perl python3-requests >/dev/null

echo "== source snapshot ($SNAP)"
mkdir -p downloads src
[ -f "downloads/$SNAP" ] || curl -sS -o "downloads/$SNAP" "https://www.vicidial.org/svn_trunk_nightly/$SNAP"
if [ ! -d src/trunk ]; then
  (cd src && unzip -q "../downloads/$SNAP" && mv "$(ls -d 20*/ | head -1)" trunk)
fi
T=$LAB/src/trunk

echo "== throwaway credentials ($CRED)"
if [ ! -f "$CRED" ]; then
  rnd() { tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"; }
  umask 077
  cat > "$CRED" <<C
# Throwaway credentials for the LOCAL VICIdial lab only (127.0.0.1). Not real systems.
VICI_LAB_URL=http://127.0.0.1:$PORT
VICI_LAB_DB_USER=cron
VICI_LAB_DB_PASS=$(rnd 20)
VICI_LAB_ADMIN_USER=6666
VICI_LAB_ADMIN_PASS=$(rnd 16)
VICI_LAB_USER=apiuser
VICI_LAB_PASS=$(rnd 16)
VICI_LAB_AGENT_USER=labagent1
VICI_LAB_AGENT_PASS=$(rnd 12)
C
fi
# shellcheck disable=SC1090
source "$CRED"

echo "== mariadb (127.0.0.1 only)"
echo -e "[mysqld]\nbind-address=127.0.0.1\nsql_mode=NO_ENGINE_SUBSTITUTION\n" | sudo tee /etc/mysql/mariadb.conf.d/99-vicilab.cnf >/dev/null; sudo chmod 644 /etc/mysql/mariadb.conf.d/99-vicilab.cnf
bash "$LAB/start.sh" db
FRESH=0
if ! sudo mariadb -e "use asterisk" 2>/dev/null; then FRESH=1; fi
if [ "${RESET_DB:-0}" = 1 ] || [ $FRESH = 1 ]; then
  echo "   loading schema"
  sudo mariadb -e "DROP DATABASE IF EXISTS asterisk; CREATE DATABASE asterisk DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
  sudo mariadb -e "CREATE USER IF NOT EXISTS '$VICI_LAB_DB_USER'@'localhost' IDENTIFIED BY '$VICI_LAB_DB_PASS';
                   ALTER USER '$VICI_LAB_DB_USER'@'localhost' IDENTIFIED BY '$VICI_LAB_DB_PASS';
                   GRANT ALL ON asterisk.* TO '$VICI_LAB_DB_USER'@'localhost'; FLUSH PRIVILEGES;"
  sudo mariadb -f asterisk < "$T/extras/MySQL_AST_CREATE_tables.sql" 2>"$LAB/schema-warnings.log" || true
  sudo mariadb -f asterisk < "$T/extras/first_server_install.sql" 2>>"$LAB/schema-warnings.log" || true
  bash "$LAB/seed.sh"
  SEED_DATA=1
fi

echo "== /etc/astguiclient.conf"
sudo tee /etc/astguiclient.conf >/dev/null <<A
PATHhome => /usr/share/astguiclient
PATHlogs => /var/log/astguiclient
PATHagi => /var/lib/asterisk/agi-bin
PATHweb => $WEBROOT
PATHsounds => /var/lib/asterisk/sounds
PATHmonitor => /var/spool/asterisk/monitor
PATHDONEmonitor => /var/spool/asterisk/monitorDONE
VARserver_ip => 127.0.0.1
VARDB_server => localhost
VARDB_database => asterisk
VARDB_user => $VICI_LAB_DB_USER
VARDB_pass => $VICI_LAB_DB_PASS
VARDB_custom_user => $VICI_LAB_DB_USER
VARDB_custom_pass => $VICI_LAB_DB_PASS
VARDB_port => 3306
VARactive_keepalives => X
VARasterisk_version => 13.X
VARFTP_host => 127.0.0.1
VARFTP_user => none
VARFTP_pass => none
VARFTP_port => 21
VARFTP_dir => none
VARHTTP_path => http://127.0.0.1:$PORT
VARREPORT_host => 127.0.0.1
VARREPORT_user => none
VARREPORT_pass => none
VARREPORT_port => 21
VARREPORT_dir => none
VARfastagi_log_min_servers => 3
VARfastagi_log_max_servers => 16
VARfastagi_log_min_spare_servers => 2
VARfastagi_log_max_spare_servers => 8
VARfastagi_log_max_requests => 1000
VARfastagi_log_checkfordead => 30
VARfastagi_log_checkforwait => 60
ExpectedDBSchema => 1748
A
sudo chmod 640 /etc/astguiclient.conf && sudo chown root:www-data /etc/astguiclient.conf
sudo mkdir -p /var/log/astguiclient /usr/share/astguiclient && sudo chown www-data /var/log/astguiclient

echo "== web root $WEBROOT"
sudo mkdir -p "$WEBROOT"
sudo rsync -a --delete "$T/www/" "$WEBROOT/" 2>/dev/null || sudo cp -a "$T/www/." "$WEBROOT/"
sudo chown -R www-data:www-data "$WEBROOT"

echo "== apache (127.0.0.1:$PORT only)"
sudo tee /etc/apache2/ports.conf >/dev/null <<P
Listen 127.0.0.1:$PORT
P
sudo tee /etc/apache2/sites-available/vicilab.conf >/dev/null <<V
<VirtualHost 127.0.0.1:$PORT>
  ServerName localhost
  DocumentRoot $WEBROOT
  <Directory $WEBROOT>
    Options -Indexes +FollowSymLinks
    AllowOverride None
    Require local
  </Directory>
  ErrorLog /var/log/apache2/vicilab-error.log
  CustomLog /var/log/apache2/vicilab-access.log combined
</VirtualHost>
V
sudo a2dissite -q 000-default >/dev/null 2>&1 || true
sudo a2ensite -q vicilab >/dev/null
PHPINI=$(ls /etc/php/*/apache2/php.ini | head -1)
sudo sed -i 's/^;\?max_execution_time.*/max_execution_time = 360/; s/^;\?memory_limit.*/memory_limit = 512M/; s/^;\?date.timezone.*/date.timezone = America\/New_York/' "$PHPINI"
bash "$LAB/start.sh" web

if [ "${SEED_DATA:-0}" = 1 ]; then
  echo "== phone codes / time zones (official files, via https)"
  mkdir -p downloads/phonecodes
  for f in phone_codes_GMT-latest-24.txt GMT_USA_zip-latest.txt country_ISO_TLD-latest.txt; do
    [ -s "downloads/phonecodes/$f" ] || curl -sS -o "downloads/phonecodes/$f" "https://phonecodes.vicidial.com/$f"
    sudo cp "downloads/phonecodes/$f" /usr/share/astguiclient/
  done
  sudo cp "$T/bin/ADMIN_area_code_populate.pl" /usr/share/astguiclient/
  (cd /usr/share/astguiclient && sudo perl ADMIN_area_code_populate.pl -q --purge-table --use-local-files >/dev/null)
  echo "== synthetic lab data"
  python3 "$LAB/lab_seed.py"
fi

echo "== check"
curl -s -o /dev/null -w "admin.php (no auth): HTTP %{http_code}\n" "http://127.0.0.1:$PORT/vicidial/admin.php"
curl -s "http://127.0.0.1:$PORT/vicidial/non_agent_api.php?function=version"; echo
echo "Lab ready at http://127.0.0.1:$PORT/vicidial/admin.php (creds in $CRED)"
