#!/usr/bin/env bash
# Build Asterisk 22 LTS into its OWN prefix (/opt/ivrlab/asterisk) so it never touches
# the VICIdial lab's Asterisk 18 (/usr/sbin/asterisk, /etc/asterisk). Idempotent.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="${IVR_AST_PREFIX:-/opt/ivrlab/asterisk}"
VER="${IVR_AST_VERSION:-22-current}"
DL="$HERE/downloads"; SRC="$HERE/src"
mkdir -p "$DL" "$SRC"
if [ -x "$PREFIX/sbin/asterisk" ]; then echo "asterisk already built: $("$PREFIX/sbin/asterisk" -V)"; exit 0; fi
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q build-essential pkg-config libedit-dev libjansson-dev \
  libxml2-dev uuid-dev libsqlite3-dev libssl-dev libcurl4-openssl-dev libsrtp2-dev libspeex-dev libspeexdsp-dev \
  libopus-dev libogg-dev libvorbis-dev libgsm1-dev unixodbc-dev odbc-mariadb libnewt-dev libpopt-dev \
  libical-dev libneon27-dev libgmime-3.0-dev liburiparser-dev libsndfile1-dev sox mpg123 lame wget subversion >/dev/null
T="$DL/asterisk-$VER.tar.gz"
[ -s "$T" ] || wget -q -O "$T" "https://downloads.asterisk.org/pub/telephony/asterisk/asterisk-$VER.tar.gz"
sha256sum "$T" > "$DL/asterisk.sha256"
rm -rf "$SRC"/asterisk-22*; tar -xzf "$T" -C "$SRC"
cd "$SRC"/asterisk-22*/
./configure --prefix="$PREFIX" --sysconfdir="$PREFIX/etc" --localstatedir="$PREFIX/var" --with-jansson-bundled --with-pjproject-bundled >/tmp/ivr-ast-configure.log 2>&1
make menuselect.makeopts >/dev/null
menuselect/menuselect --enable format_mp3 --enable app_macro --disable BUILD_NATIVE --enable CORE-SOUNDS-EN-ULAW --enable MOH-OPSOUND-ULAW --enable EXTRA-SOUNDS-EN-ULAW menuselect.makeopts || true
contrib/scripts/get_mp3_source.sh >/dev/null 2>&1 || true
make -j"${IVR_JOBS:-4}" >/tmp/ivr-ast-make.log 2>&1
sudo make install >/tmp/ivr-ast-install.log 2>&1
sudo make samples >/dev/null 2>&1 || true
echo "built: $("$PREFIX/sbin/asterisk" -V)"
