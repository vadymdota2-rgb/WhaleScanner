# Номер блока BSC по WebSocket (ws_heads) — проверка на сервере (для Claude на сервере)

Только чтение: без sudo, без правки файлов, без перезапуска служб, без
`git pull`. Временные файлы — в `T=$(mktemp -d)`, в конце `rm -rf "$T"`.
Файлы окружения службы (`/etc/*.env`, `/proc/<pid>/environ`) не печатать:
там ключи. Адреса узлов — только имя сервера (так их пишет и журнал).

Что делает модуль — `docs/ws-heads.md`: поток бота держит подписку
`newHeads` у узла WebSocket (по умолчанию `bsc-rpc.publicnode.com`, запасной
`rpc-bsc.blockmachine.io`), основной цикл берёт номер блока оттуда; нет
живого узла — номер по HTTP, сканирование не страдает.

## 1. Выкат и служба

```bash
git -C ~/WhaleScanner log --oneline -5
ls -l --time-style=+%F\ %T ~/WhaleScanner/whale_bot
systemctl show whalescanner -p ActiveEnterTimestamp -p NRestarts -p Result
P=$(pgrep -o -x whale_bot); echo "pid=$P"; pgrep -c -x whale_bot     # один процесс
```

Ожидаю: в журнале git есть коммит `ws_heads: журнал не засоряется узлом…`
или новее; бот собран позже этого коммита; `NRestarts` не растёт.

## 2. Журнал модуля

```bash
journalctl -u whalescanner --since "-24h" --no-pager -o short-iso | grep -E '\[WS\]|\[CHAIN\]' | tail -n 40
echo "строк [WS] за сутки: $(journalctl -u whalescanner --since -24h --no-pager | grep -c '\[WS\]')"
journalctl -u whalescanner --since -24h --no-pager | grep '\[WS\]' \
  | sed -E 's/^.*\[WS\]/[WS]/; s/[0-9]+/N/g' | sort | uniq -c | sort -rn | head -n 15
```

Ожидаю:

- после запуска — «[WS] узлов: 2: bsc-rpc.publicnode.com rpc-bsc.blockmachine.io»
  и «соединено, жду сеть и подписку»; дальше — тишина (блоки не пишутся);
- строк `[WS]` за сутки — десятки, не тысячи: одна и та же строка (узел и вид
  причины) — не чаще раза в 10 минут, с «(случаев с прошлой записи: N)»;
- «узел отказал», «нет новых блоков», «не подтвердил сеть и подписку» и т. п. —
  переход на другой узел; редкие — норма, без конца — узлы надо менять.

## 3. Падений нет

```bash
journalctl -u whalescanner --since "-7d" --no-pager -o short-iso \
  | grep -E 'terminate called|SIGABRT|core dumped|Aborted|\[WS\] сбой в сессии|\[WS\] поток не запущен|\[WS\] выключено' | tail -n 20
journalctl -u whalescanner --since "-7d" --no-pager -o short-iso | grep -E 'Started|Stopped|Main process exited' | tail -n 10
```

Ожидаю: пусто в первом списке. «сбой в сессии» — исключение внутри
модуля: бот жив, но строку — дословно в отчёт. «выключено» — значит задан
пустой или негодный `WHALE_WS_URL` (значение не печатать — только сам факт).

## 4. Ресурсы процесса

```bash
ps -o pid,etimes,rss,nlwp,pcpu -p "$P"
ls /proc/"$P"/fd 2>/dev/null | wc -l
ss -tnp 2>/dev/null | grep "pid=$P," | awk '{print $1, $5}' | sort | uniq -c | sort -rn | head
journalctl --disk-usage
```

Ожидаю: память (`rss`) и число открытых файлов не растут от проверки к
проверке (сравнить с прошлым отчётом); соединение с узлом WebSocket — одно
(`ESTAB` на порт 443, среди прочих соединений бота по HTTP).

## 5. Тесты модуля во временной копии (Debian 13, настоящий libcurl)

```bash
T=$(mktemp -d)
git -C ~/WhaleScanner archive HEAD | tar -x -C "$T"
cd "$T"
g++ -std=c++20 -O0 -pthread -I. -Wall -Wextra -Werror tests/ws_heads_test.cpp -o "$T/u" && "$T/u"
python3 -B tests/ws_heads_policy.py 2>&1 | tail -n 3
WS_HEADS_LIVE_REQUIRED=1 nice -n 19 python3 -B tests/ws_heads_live_test.py 2>&1 | tail -n 5
cd ~; rm -rf "$T"
```

Живой тест (около двух минут) поднимает узлы-обманщики только на
127.0.0.1 и собирает модуль с libcurl сервера; наружу не ходит.
Ожидаю: «ws_heads: все проверки прошли», `OK` у правил кода и у живого
теста (17 проверок).

## 6. У владельца в боте

`/stats` — строка «🔌 WS: ✅ <узел> · блок N»: номер N сверить с
bscscan.com (разница — секунды, то есть единицы блоков). Если «❌ HTTP
fallback» — ниже строка «последний отказ: узел: причина (N с назад)».

## Что доложить

Коммит и время сборки бота, время запуска службы и `NRestarts`; строки
`[WS]` за сутки дословно с временем (и сколько их); есть ли падения;
память, потоки, открытые файлы и соединения процесса; итог тестов
(последние строки вывода). Что не так — отдельным списком.
