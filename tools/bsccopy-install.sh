#!/usr/bin/env bash
# Копирование спота на BSC (docs/bsccopy.md) — ставит и обновляет только владелец:
#
#   sudo bash tools/bsccopy-install.sh       поставить или обновить код
#   sudo bash tools/bsccopy-install.sh key   ввести фразу/ключ НОВОГО кошелька (ввод не виден)
#
# Сама служба ничего не покупает, пока владелец не скажет: sudo bsccopy start
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "нужно через sudo"; exit 1; }
SRC=$(cd "$(dirname "$0")/.." && pwd)
APP=/opt/whale-bsccopy
ETC=/etc/whale-bsccopy
NAME=whale-bsccopy

id "$NAME" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$NAME"
install -d -o root -g root -m 755 "$APP"
install -d -o root -g root -m 700 "$ETC"
install -d -o "$NAME" -g "$NAME" -m 700 "/var/lib/$NAME"
install -o root -g root -m 644 "$SRC/tools/bsccopy_live.py" "$SRC/tools/bsccopy_core.py" "$APP/"
install -o root -g root -m 644 "$SRC/deploy/$NAME.service" "/etc/systemd/system/$NAME.service"
cat >/usr/local/bin/bsccopy <<'W'
#!/bin/sh
# Команды владельца: sudo bsccopy status | start | stop | add | remove | set
cd / && exec runuser -u whale-bsccopy -- env PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -I /opt/whale-bsccopy/bsccopy_live.py "$@"
W
chmod 755 /usr/local/bin/bsccopy
systemctl daemon-reload

if [ "${1:-}" = key ]; then
    PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -I "$APP/bsccopy_live.py" setkey "$ETC/wallet_key"
fi
if [ -f "$ETC/wallet_key" ]; then
    systemctl enable "$NAME" >/dev/null 2>&1
    systemctl restart "$NAME"
    sleep 3
    bsccopy status
else
    echo "Код поставлен. Дальше — ключ: sudo bash tools/bsccopy-install.sh key"
fi
