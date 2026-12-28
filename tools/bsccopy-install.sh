#!/usr/bin/env bash
# Копирование спота на BSC (docs/bsccopy.md) — ставит и обновляет только владелец:
#
#   sudo bash tools/bsccopy-install.sh         поставить или обновить код (всех кошельков)
#   sudo bash tools/bsccopy-install.sh key     ввести фразу/ключ НОВОГО кошелька (ввод не виден)
#   sudo bash tools/bsccopy-install.sh key 2   то же для второго своего кошелька (всего до 10)
#
# Сама служба ничего не покупает, пока владелец не скажет: «Старт» во вкладке или sudo bsccopy start
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "нужно через sudo"; exit 1; }
SRC=$(cd "$(dirname "$0")/.." && pwd)
APP=/opt/whale-bsccopy
ETC=/etc/whale-bsccopy
NAME=whale-bsccopy
N=${2:-1}
case "${1:-}:$N" in :1 | key:[1-9] | key:10) ;; *) echo "так: sudo bash tools/bsccopy-install.sh [key [2…10]]"; exit 1 ;; esac

id "$NAME" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$NAME"
install -d -o root -g root -m 755 "$APP"
install -d -o root -g root -m 700 "$ETC"
install -d -o "$NAME" -g "$NAME" -m 700 "/var/lib/$NAME"
install -o root -g root -m 644 "$SRC/tools/bsccopy_live.py" "$SRC/tools/bsccopy_core.py" "$APP/"
install -o root -g root -m 644 "$SRC/deploy/$NAME.service" "/etc/systemd/system/$NAME.service"
# Кошельки 2–10 — та же служба, но свои ключ, база и сокет вкладки.
sed -e 's/^StateDirectory=.*/&-%i/' -e 's/^RuntimeDirectory=.*/&-%i/' -e 's|^LoadCredential=.*|&-%i|' -e 's|^Description=.*|&, wallet %i|' \
    "$SRC/deploy/$NAME.service" >"/etc/systemd/system/$NAME@.service"
chmod 644 "/etc/systemd/system/$NAME@.service"
cat >/usr/local/bin/bsccopy <<'W'
#!/bin/sh
# Команды владельца: sudo bsccopy [2…10] status | start | stop | add | remove | set
d=/var/lib/whale-bsccopy
case "${1:-}" in [2-9] | 10) d=$d-$1; shift ;; esac
[ -d "$d" ] || { echo "такого кошелька нет: добавить — bsccopy-install.sh key НОМЕР"; exit 1; }
cd / && exec runuser -u whale-bsccopy -- env PYTHONDONTWRITEBYTECODE=1 STATE_DIRECTORY="$d" /usr/bin/python3 -I /opt/whale-bsccopy/bsccopy_live.py "$@"
W
chmod 755 /usr/local/bin/bsccopy
systemctl daemon-reload

if [ "${1:-}" = key ]; then
    F=$ETC/wallet_key
    [ "$N" = 1 ] || F=$F-$N
    PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -I "$APP/bsccopy_live.py" setkey "$F"
    if [ "$N" != 1 ]; then
        install -d -o "$NAME" -g "$NAME" -m 700 "/var/lib/$NAME-$N"
        bsccopy "$N" like "/var/lib/$NAME/bsccopy.db"
    fi
fi
[ -f "$ETC/wallet_key" ] || echo "Код поставлен. Дальше — ключ: sudo bash $SRC/tools/bsccopy-install.sh key"
for i in 1 2 3 4 5 6 7 8 9 10; do
    F=$ETC/wallet_key U=$NAME
    [ "$i" = 1 ] || F=$F-$i U=$NAME@$i
    [ -f "$F" ] || continue
    # Не поднялась одна — остальные всё равно обновить.
    { systemctl enable "$U" >/dev/null 2>&1 && systemctl restart "$U"; } || echo "кошелёк $i: служба не запустилась — journalctl -u $U -n 30"
done
sleep 3
for i in 1 2 3 4 5 6 7 8 9 10; do
    F=$ETC/wallet_key
    [ "$i" = 1 ] || F=$F-$i
    [ -f "$F" ] || continue
    echo "── кошелёк $i ──"
    { if [ "$i" = 1 ]; then bsccopy status; else bsccopy "$i" status; fi; } | sed '/^настройки:/,$d'
done
