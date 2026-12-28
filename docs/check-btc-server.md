# Сканер биткоина — проверка на сервере (для Claude на сервере)

Только чтение: без sudo, без правки файлов, без перезапуска служб, без
`git pull`. База — только `mode=ro`, Python — с `-B`, временные файлы — в
`T=$(mktemp -d)`, в конце `rm -rf "$T"`. Кошельки — первые 10 знаков.

Откуда блоки (`btc_chain.cpp`, по порядку):

1. Свой узел из `WHALE_BTC_RPC`, если задан, и `bitcoin-rpc.publicnode.com`
   (getblock 3). С 08.12.2026 полный блок publicnode без личного токена не
   отдаёт — он остался для высоты и хэша блока.
2. blockchain.info `/rawblock/<хэш>` — весь блок одним ответом (~8 МБ JSON),
   не чаще раза в 10 секунд; не отдал — 10 минут без него.
3. Запасной — обозреватель Esplora: blockstream.info и mempool.space по
   очереди, страницами по 25 транзакций (~140 страниц на блок), каждому не
   чаще запроса в 6 секунд (600 в час; лимит blockstream — 700 в час и
   500 000 в месяц с адреса). Отказавший — 10 минут не спрашивается вовсе.
   Недокачанный блок продолжается с той страницы, где оборвался.

До 28.12.2026 блоки шли только с обозревателя, страницами через 0,25 с
(~4 500 запросов в час каждому): оба отвечали 429, отказавшего всё равно
спрашивали, одна неудачная страница выбрасывала весь блок — сканер стоял
полтора суток. Надёжно и без чужих лимитов — свой узел Bitcoin Core 25+ в
`WHALE_BTC_RPC` (его ставит владелец).

## 1. Выкат и служба

```bash
git -C ~/WhaleScanner log --oneline -1
systemctl show whalescanner -p ActiveEnterTimestamp -p NRestarts
pgrep -c -f whale_bot      # один
```

## 2. Журнал

```bash
journalctl -u whalescanner --since -2h --no-pager | grep '\[BTC\]' | tail -n 40
journalctl -u whalescanner --since -24h --no-pager | grep -cE '\[BTC\] ни узлы, ни обозреватель не отдали блок'
journalctl -u whalescanner --since -24h --no-pager | grep -E '\[BTC\] https://(blockstream|mempool)[^ ]* не ответил' | tail -n 10
journalctl -u whalescanner --since -24h --no-pager | grep -cE '\[BTC\] https://blockchain.info не отдал блок'
journalctl -u whalescanner --since -24h --no-pager | grep -E '\[BTC\] https://blockchain.info не отдал блок' | tail -n 5
```

Строки «не отдали блок» сериями — сканер стоит; «blockchain.info не отдал
блок … (код N)» — 10 минут блоки идут с обозревателя (медленно, минуты на
блок); «… не ответил (код 429)» — обозреватель просит реже, 10 минут его не
спрашиваем. В `/statsbtc` строка «🧱 blockchain.info: блоков N · сбоев M»:
блоков должно прибавляться ~144 в сутки, страниц обозревателя — почти нет.

## 3. База

```bash
T=$(mktemp -d); cat > "$T/btc.py" <<'EOF'
import sqlite3, sys, time
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=10); now = int(time.time())
def q(t, sql, *a):
    print("--", t)
    for r in con.execute(sql, a).fetchall(): print("  ", r)
q("сейчас UTC", "SELECT datetime(?, 'unixepoch')", now)
q("последние блоки: высота, время блока, записан, txs, moves",
  "SELECT height, datetime(ts,'unixepoch'), datetime(at,'unixepoch'), txs, moves FROM btc_blocks ORDER BY height DESC LIMIT 5")
q("блоков по дням (10 дней)", "SELECT date(ts,'unixepoch') d, COUNT(*), SUM(moves) FROM btc_blocks WHERE ts > ? GROUP BY d ORDER BY d", now - 10*86400)
q("высота в состоянии", "SELECT v FROM btc_state WHERE k='height'")
q("движения 7 дней: сторона, с биржей?, число, BTC",
  "SELECT kind, ex != '', COUNT(*), ROUND(SUM(sats)/1e8,2) FROM btc_moves WHERE ts > ? GROUP BY kind, ex != ''", now - 7*86400)
q("потоки 24 ч по биржам (завод, вывод BTC)",
  "SELECT ex, ROUND(SUM(in_sats)/1e8,2) i, ROUND(SUM(out_sats)/1e8,2) o FROM btc_flow WHERE ts > ? GROUP BY ex ORDER BY i+o DESC LIMIT 10", now - 86400)
EOF
nice -n 19 python3 -B "$T/btc.py" ~/WhaleScanner/btc.db; rm -rf "$T"
```

Ожидаю: последний блок моложе часа (блок — раз в ~10 минут), около 144
блоков в сутки, движения с биржей (`ex != ''`) и потоки за сутки есть.
После простоя меньше недели сканер догоняет блок за блоком (с blockchain.info —
блок в 10–15 секунд, с обозревателя — минуты на блок), алерты старых блоков
не шлёт; простой дольше
недели — прыжок к свежим со строкой «простой дольше недели: блоки … пропущены».

## Что доложить

Коммит, последний блок и его возраст, блоков за сутки, отставание (догоняет
или нет), строки журнала про сбои дословно с временем, движения и потоки за
сутки. Что не так — отдельным списком.
