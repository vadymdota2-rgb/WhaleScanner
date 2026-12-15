# Копирование трейдеров — полная проверка модуля на сервере (для Claude на сервере)

Правило для этого сервера — **только чтение**:
- без sudo, без правок файлов бота и API, без перезапуска служб;
- `git pull` вручную **не делать**: код обновляет только автодеплой (иначе
  бот не пересобирается);
- боевые базы на запись не открываются;
- ключи (`/etc/whale-api.env`, `/etc/whale-autotrade.env`) не печатаются ни
  целиком, ни частями; значения переменных окружения служб не выводятся;
- всё, что создаётся, — только во временном каталоге (`mktemp -d`), в конце
  он удаляется.

В модуле — реальная торговля на OKX (служба `whale-autotrade`, ключи — только
в `/etc/whale-autotrade.env`, root 600) и закрытая вкладка владельца. Бэктеста
нет — удалён 06.12.2026 (правило владельца: «с него толку 0»).

Части модуля:
- `~/WhaleScanner/tools/autotrade_core.py` — правила (база только на чтение, отбор трейдеров, размер копии, учёт OKX);
- `~/WhaleScanner/tools/autotrade_live.py` — служба `whale-autotrade`:
  реальная торговля на OKX — со своим пределом памяти, не в API;
- `~/WalletTracker/wt_autotrade.py` — в API только кнопки «Старт», «Стоп»,
  сохранённые и бан (файлы-запросы) и показ состояния; процессов не запускает;
- `~/WalletTracker/whale_api.py` — маршруты `/api/owner/autotrade…`;
- `~/WalletTracker/wt_hl_budget.py`, `wt_okx_budget.py` — общий учёт запросов
  Hyperliquid и OKX сервера (автоторговля — в первую очередь);
- вкладка «Автоторговля» в приложении (`~/WalletTracker/html/`).

Устройство — `docs/autotrade-how-it-works.md`.

---

## 0. Подготовка

```bash
T=$(mktemp -d)
export PYTHONDONTWRITEBYTECODE=1        # никакого __pycache__ в каталогах бота и API
```

## 1. Версии — дошёл ли автодеплой

```bash
git -C ~/WhaleScanner log --oneline -1     # ожидается «Автоторговля: WebSocket Hyperliquid — сделки сохранённых трейдеров сразу» или новее
git -C ~/WalletTracker log --oneline -1    # ожидается «Автоторговля: у сохранённых, прошедших сверку с Hyperliquid, — галочка и дата следующей» или новее
systemctl show whale-autotrade -p ActiveEnterTimestamp   # служба перезапускается сама, когда меняется её код
git -C ~/WhaleScanner log -1 --format=%ci -- tools/autotrade_live.py tools/autotrade_core.py
git -C ~/WhaleScanner status --short | head; git -C ~/WalletTracker status --short | head   # изменённых файлов нет (?? — данные бота, это нормально)
systemctl is-active whale-api; systemctl show whale-api -p ActiveEnterTimestamp
git -C ~/WalletTracker log -1 --format=%ci
```

Если версии старее — ничего не тянуть руками, доложить и подождать
автодеплой. API перезапускается только когда менялся его Python-код (`*.py`
в корне Wallet-Tracker); правки одного приложения (`html/`, `src/`, тесты)
перезапуска не требуют. Проверить: `git -C ~/WalletTracker log --format='%h %ci' -1 -- ':(top,glob)*.py'`
(только `*.py` в корне — тесты в `tests/` API не перезапускают) — это время
должно быть раньше запуска службы.

## 2. Ограничения службы API — хватает ли модулю прав и памяти

```bash
systemctl show whale-api -p User -p ProtectHome -p ReadWritePaths -p MemoryMax -p MemoryCurrent
grep -c 'subprocess\|threading' ~/WalletTracker/wt_autotrade.py   # ожидается 0 — API ничего не запускает
systemctl show whale-autotrade -p ActiveState -p MemoryMax -p MemoryCurrent -p NRestarts
```

Ожидается: у `whale-api` — `ProtectHome=read-only`, в `ReadWritePaths` есть
`/home/<пользователь>/WalletTracker`, `MemoryMax` ≈ 1,5 ГБ. У
`whale-autotrade` — `MemoryMax` 768 МБ (805 306 368) после переустановки; старая
установка — 1,75 ГБ (запас бэктеста, больше не нужен): это не ошибка, служба
работает и так; уменьшить — владельцу `sudo bash
/home/vadymdota2/WhaleScanner/tools/autotrade-install.sh` (ключ не спросит — он уже
есть). `MemoryCurrent` — обычно 100–300 МБ.

## 3. Тесты — во временной копии

Торговля, правила кода и фаззинг (без сети, ключей и денег; база —
синтетическая; всё — во временной копии, каталоги бота не трогаются):

```bash
mkdir -p "$T/ws/tools" "$T/ws/tests"
cp ~/WhaleScanner/tools/autotrade_live.py ~/WhaleScanner/tools/autotrade_core.py "$T/ws/tools/"
cp ~/WhaleScanner/tests/autotrade_*_test.py ~/WhaleScanner/tests/hl_budget_cases.json ~/WhaleScanner/tests/okx_budget_cases.json "$T/ws/tests/"
cp -r ~/WhaleScanner/deploy "$T/ws/"
cd "$T/ws"
for t in live live_security live_props core live_edges policy fuzz; do
  echo "== $t"; nice -n 19 python3 "tests/autotrade_${t}_test.py" 2>&1 | tail -n 3
done
cd - >/dev/null
```

Ожидается у каждого — `OK` (у `live_props` — «… случаев свойств и … —
фаззинга: инварианты соблюдены»; `core` — несколько быстрых проверок, за
секунды: большой базы в нём больше нет — время и память отбора за полгода
смотрит раздел 4г). `policy` — правила кода (что модулю можно: сеть только к OKX и
Hyperliquid через «открывалку» без прокси и перенаправлений, TLS ≥ 1.2,
запросов вывода и перевода нет, ключи — ни в журнал); `fuzz` — враждебные
ответы бирж и многотрейдерные сценарии со сбоями. `core` на сервере идёт
около 100 с при пределе 120 (рядом работает бот): больше 120 — не сбой кода,
а нагрузка сервера; доложить время.

Модуль API (без сети, без настоящих баз и ключей — всё подменено в тесте):

```bash
mkdir -p "$T/wt"
cp ~/WalletTracker/*.py ~/WalletTracker/whale-api.service ~/WalletTracker/nginx.conf "$T/wt/"
cp -r ~/WalletTracker/tests ~/WalletTracker/src "$T/wt/"
cd "$T/wt"
for t in test_autotrade test_hl_budget test_okx_budget test_autotrade_policy; do
  echo "== $t"; env -u WHALE_API_KEY python3 -m unittest "tests.$t" 2>&1 | tail -n 2
done
command -v node >/dev/null && { echo "== test_autotrade_contract"; env -u WHALE_API_KEY python3 -m unittest tests.test_autotrade_contract 2>&1 | tail -n 2; } \
  || echo "node нет — договор сервера и вкладки (test_autotrade_contract) не проверить здесь, его гоняет CI"
cd - >/dev/null
```

## 4. Правила владельца — в коде

```bash
(cd "$T/ws/tools" && python3 - <<'EOF'
import autotrade_live as lv
want = {"SHORT_CONFIRM_MS": 60_000, "HL_DOWN_ALERT_MS": 180_000, "HOT_TTL_MS": 600_000, "SYNC_SEC": 15, "MATCH_TOL": 0.10, "COPY_WAIT_MS": 600_000, "SCAN_DEXES": ("", "xyz"), "MARGIN_FRAC": 0.05, "LEVERAGE": 10,
        "MAX_OPEN": 3, "SCAN_SEC": 12, "OPENS_KEEP": 12, "MAKER_WAIT_MS": 20_000, "COPY_CHASE": 0.007,
        "COPY_MIN_STEP": 0.05, "COPY_POLL_SEC": 30}
gone = [k for k in ("ON_LOG_KEEP", "DOWN_MS", "FRESH_MS", "ENTRY_WAIT_MS", "MAX_SLIP", "COPY_MAX_MARGIN", "COPY_MAX_HOLD_MS", "HOLD_WHY", "FILTERS", "LEADERS_ONLY", "WHALE_EXIT", "COPY", "TP", "CHASE", "MA_REQUIRED", "MIN_WHALE_USD",
                    "COIN_PAUSE_MS", "LOSS_STREAK", "SIGNAL_MS", "WINDOW_MS", "KEPT_MIN_WINS",
                    "Backtests", "BT_MEM_MB", "next_run", "FEE_TTL") if hasattr(lv, k)]
gone += [k for k in ("COPY_RISK", "copy_notional", "his_leverage", "STOP_PCT", "Rating", "Window", "ma_ok", "fixed_stop", "MA_BARS", "margin_share", "FLIP", "CLOSE_SHORT", "LIQ_SHORT", "liq_price", "COPY_MMR") if hasattr(lv.core, k)]
assert not gone, f"прежних стратегий в коде быть не должно: {gone}"
bad = {k: (getattr(lv, k), v) for k, v in want.items() if getattr(lv, k) != v}
c = lv.core
copy = (c.COPY_CLOSE_PCT, c.COPY_MAX_LEV, c.COPY_CROSS_SHARE, c.ISO_MAX_SHARE, c.ISO_MAX_LEV)
if copy != (90, 10, 0.5, 0.5, 5):
    bad["копия — закрыл 90 % — всё; кросс: плечо 10, половина стойла; изолированная: до половины стойла, плечо до 5×"] = copy
lead = (c.LEADER_DAYS, c.TRADER_MIN_POSITIONS, c.TRADER_MIN_AGE_DAYS, c.TRADER_ACTIVE_DAYS, c.TRADER_SHORT_MS,
        c.TRADER_SHORT_PCT, c.TRADER_MIN_EDGE_PCT, c.TRADER_MAX_LOSS_PCT, c.TRADER_AVGDOWN_PART,
        c.TRADER_MAX_DEPOSITS, c.TRADER_MAX_TURNOVER, c.TRADER_MIN_PF, c.TRADER_MIN_DSR, c.TRADER_TWIN_CORR)
want_lead = (180, 25, 60, 14, 1_200_000, 50, 0.3, 25, 3, 2, 50, 1.5, 50, 0.6)
if lead != want_lead or hasattr(c, "TRADER_WINRATE") or hasattr(c, "TRADER_MAX_HOLD_MS"):
    bad["отбор трейдеров (11.12.2026: полгода, умение, без винрейта)"] = (lead, want_lead)
if (c.BRAKE_TOL, c.MIN_VOLUME_USD, c.MAX_VOLUME_SHARE) != (0.10, 3_000_000, 0.001):
    bad["стоп-кран 10 %, ликвидность 3 млн $, вход до 0,1 % оборота"] = (c.BRAKE_TOL, c.MIN_VOLUME_USD, c.MAX_VOLUME_SHARE)
if (lv.AMBIGUOUS_CODES, lv.TRANSIENT_CODES) != ({"50004", "50026"}, {"50001", "50011", "50013", "50061"}):
    bad["коды OKX: неясный ответ и перегрузка"] = (lv.AMBIGUOUS_CODES, lv.TRANSIENT_CODES)
import ssl, urllib.request
https = [h for h in lv._OPENER.handlers if isinstance(h, urllib.request.HTTPSHandler)]
if not (https and https[0]._context.minimum_version >= ssl.TLSVersion.TLSv1_2 and https[0]._context.check_hostname
        and not any(getattr(h, "proxies", None) for h in lv._OPENER.handlers)):
    bad["транспорт: TLS ≥ 1.2, проверка имени, без прокси"] = "нет"
print("правила — как у владельца" if not bad else f"РАСХОЖДЕНИЕ: {bad}")
EOF
)
```

«Позиции не дольше 14 дней» — только фильтр ОТБОРА трейдеров: в торговле
выхода по времени нет — трейдер держит дольше (и из-за этого выпадает из
отбора), бот сидит с ним до упора и выходит только вместе с ним.

Ожидается «правила — как у владельца» (28.11.2026, ночь — копирование
трейдеров; 29.11, 30.11, 03.12, 06.12, 11.12): кандидаты — отбор за 180 дней до
начала суток (UTC), раз в сутки, в фоне (11.12): от 25 закрытых позиций,
торгует от 60 дней и торговал за последние 14, не скальпер (позиций короче
20 минут — меньше половины), запас на опоздание (ход цены в его пользу от
0,3 % за позицию), без ликвидаций (долгие позиции — можно: правило «не дольше
14 дней» снято 11.12.2026), убыток позиции не больше 25 % капитала,
доливал в минус реже чем в каждой третьей позиции, пополнял счёт в убытке не
больше 2 раз, оборот не больше 50 капиталов в сутки, профит-фактор от 1,5,
умение доказано (дефлированный Шарп от 50 %); винрейта в правилах нет; порядок
кандидатов — по умению, похожий на стоящего выше — с пометкой; забаненные
боты — нет; каждую позицию закрывает полностью в течение 14 дней (06.12; было 7, потом
10; сейчас нет открытой старше 14 дней); сохранённых владелец добавляет из
кандидатов или вручную по адресу (11.12); торгуем ТОЛЬКО с сохранёнными (06.12):
отобранные — кандидаты, владелец сохраняет их во вкладке (kept_added.json) и
удаляет (kept_removed.json), других правил сохранения нет; забаненных им
кандидатов (kept_banned.json) не опрашиваем и не показываем; сохранённые —
с Hyperliquid по кругу, пять кошельков в минуту (трейдеры с открытыми копиями
на любом счёте — мимо круга, каждые 30 с: этот же ответ ведёт и копии);
трейдер ушёл из сохранённых (удалён или забанен), а его копия у счёта
открыта — ведём её до конца, новых его позиций не берём (06.12); три стойла по трети капитала,
одно стойло — на трейдера (его следующие позиции — в том же стойле, вместе не
больше стойла), по одной позиции на бумагу; трейдер открыл новую позицию —
вход сразу в его сторону рыночным ордером, когда цена не хуже 0,7 % от его
цены входа (цена дальше — ждём до 10 минут за всеми трейдерами сразу, входим
в первую бумагу, где цена дошла), без фильтров, кроме ликвидности (04.12:
крипта — оборот монеты на OKX за сутки от 3 млн $ (06.12; было 10), вход
по рынку — не больше 0,1 % этого оборота (больше — урезан); акции и золото xyz — без
этого правила); маржа — как у него:
изолированная — та же доля стойла, какую он вложил от своего капитала, но не
больше половины стойла, плечо — его, не выше 5×; кросс — его капитал =
половина стойла, плечо 10; выхода по времени нет — держим, сколько держит
он; его доливки — в его пропорции, пока маржа позиции меньше половины
стойла, частичные закрытия — в той же доле
(доливы и частичные закрытия — лимитом мейкера post_only по своей стороне стакана,
не исполнился за 20 с — заново по новой цене)
(разница от 5 %), закрыл 90 % и больше, закрыл всё или развернул —
закрываем всё: копия в плюсе — сначала лимитом мейкера (метка `wtxm…`) до
20 с, остаток по рынку; в минусе (его стоп, ликвидация) и стоп-кран — сразу
по рынку (06.12); зеркало — по времени: раз в 30
секунд его позиция прямо с Hyperliquid (только по трейдеру открытой
копии) — сработал его тейк или стоп, закрыл, долил — мы так же сразу;
своих тейка и стопа нет; стоп-кран (05.12): убыток всех кросс-копий трейдера
больше половины стойла + 10 % (столько дала бы его полная ликвидация) —
зеркало сломано, закрываем их по рынку. Прежних стратегий (сильная сторона китов,
MA30, свой тейк и стоп, рейтинг, паузы) в коде нет.
Трейдеры дня — в state.json («leaders»: сколько и первые 30, с самой долгой
позицией).

## 4а. Живая торговля — что делает бот сейчас и почему нет входов

```bash
python3 - <<'PY'
import json, os, time
d = os.environ.get("WT_AUTOTRADE_DIR") or os.path.expanduser("~/WalletTracker/autotrade_data")
st = json.load(open(os.path.join(d, "live", "state.json"), encoding="utf-8"))
now = time.time() * 1000
try:
    on = json.load(open(os.path.join(d, "switch.json"))).get("on") is True
except (OSError, ValueError):
    on = False
print("модуль:", "включён" if on else "ОСТАНОВЛЕН")
print("сигнал жизни:", round((now - st.get("heartbeat", 0)) / 1000), "с назад; демо:", st.get("simulated"))
print("ошибка:", st.get("error") or "нет")
print("ключ OKX:", st.get("key_problem") or "в порядке")
print("капитал:", st.get("equity"))
try:
    kept = json.load(open(os.path.join(d, "kept.json"), encoding="utf-8")).get("kept", [])
except (OSError, ValueError):
    kept = []
print("сохранённые трейдеры (добавил владелец, мимо фильтров):",
      [(k.get("wallet"), k.get("wins"), k.get("pnl")) for k in kept] or "нет")
jan = st.get("janitor") or {}
print("память службы:", jan.get("rss_mb"), "МБ (предел 550 — перезапуск), очистка",
      round((now - jan.get("at", now)) / 60000), "мин назад")
lead = st.get("leaders") or {}
print("трейдеров на сутки:", lead.get("count"), "из", lead.get("wallets"), "; в бане владельца:", lead.get("banned", 0))
print("позиции бота (бумага, сторона, вход, объём, трейдер, его позиция, ликвидация OKX, выход):",
      [(o.get("inst"), "лонг" if o.get("side") == 1 else "шорт", o.get("px"), o.get("size"), o.get("wallet"),
        (o.get("copy") or {}).get("his_now"), o.get("liq"), (o.get("exit") or {}).get("why")) for o in st.get("opens", [])])
sc = st.get("scan") or {}
print("опрос:", f"в круге {sc.get('wallets')}, с открытыми копиями (каждые 30 с) {sc.get('hot')}, последний {str(sc.get('wallet'))[:10]}…",
      "ответил" if sc.get("ok") else "НЕ ОТВЕТИЛ", round((now - sc.get("at", now)) / 1000), "с назад")
ws = sc.get("ws") or {}   # WebSocket Hyperliquid (раздел 178): нет ключа — служба старее выката 15.12.2026
print("WebSocket:", "на связи" if ws.get("on") else "НЕТ СВЯЗИ", "| подписан на сделки:", ws.get("users"), "трейдеров",
      "| на связи с", round((now - ws.get("since", now)) / 60000) if ws.get("since") else "—", "мин",
      "| последняя сделка трейдера:", round((now - ws["event"]) / 60000) if ws.get("event") else "—", "мин назад",
      "| ошибка:", ws.get("err") or "нет")
print("ордер входа ждёт:", st.get("entering") or "нет")
print("своя без записи:", st.get("own_unknown") or "нет")
print("рынок закрыт ключу:", st.get("market_block") or "нет")
print("бумаги исключены:", list((st.get("blocked") or {}).keys()) or "нет")
sk = st.get("last_skip") or {}
print("последний пропуск:", sk, f"({round((now - sk.get('at', now)) / 60000)} мин назад)")
tot = {}
for h, b in (st.get("skips") or {}).items():
    if isinstance(b, dict) and now - int(h) < 24 * 3_600_000:
        for k, n in b.items():
            tot[k] = tot.get(k, 0) + n
print("пропуски за сутки:", dict(sorted(tot.items(), key=lambda kv: -kv[1])))
print("\n".join(st.get("events", [])[-25:]))
PY
D=~/WalletTracker/autotrade_data
tail -n 15 "$D/live/trades.jsonl" 2>/dev/null   # закрытые сделки: why — трейдер вышел / ликвидация / закрыта (руками)
journalctl -u whale-autotrade --since "-6 hour" --no-pager | grep -v -iE 'key|secret|pass' \
  | grep -iE 'сбой|ошибк|не принят|отказ|traceback|error' | tail -n 20
# Защиты, которые должны срабатывать редко: каждая строка — доложить с временем.
journalctl -u whale-autotrade --since "-24 hour" --no-pager | grep -E 'WebSocket Hyperliquid' | tail -n 10   # связь, обрывы, отказы — дословно
grep -hE 'Hyperliquid не отвечает|снова отвечает|другой размер контракта|позиция меньше записи бота|своя позиция без записи|не принимаю|стоп-кран|ответ на ордер не получен|не сверена|сопровождение не удалось|повторный запрос — позиция есть' \
  "$D/live/live.log" "$D"/accounts/*/live/live.log 2>/dev/null | tail -n 30
```

Счета друзей — состояние каждого (ключи не открывать):

```bash
python3 - <<'PY'
import json, os, time
d = os.environ.get("WT_AUTOTRADE_DIR") or os.path.expanduser("~/WalletTracker/autotrade_data")
now = time.time() * 1000
try:
    reg = json.load(open(os.path.join(d, "accounts.json"), encoding="utf-8"))
except (OSError, ValueError):
    reg = []
rows = reg if isinstance(reg, list) else reg.get("accounts", []) if isinstance(reg, dict) else []
print("счетов друзей:", len(rows))
for r in rows:
    acc = r.get("id") if isinstance(r, dict) else None
    if not acc:
        continue
    try:
        st = json.load(open(os.path.join(d, "accounts", acc, "live", "state.json"), encoding="utf-8"))
    except (OSError, ValueError):
        print(acc, "— состояния нет (ключ ещё не принят?)"); continue
    print(acc, "| жив:", round((now - st.get("heartbeat", 0)) / 1000), "с назад | ошибка:", (st.get("error") or "нет")[:120],
          "| капитал:", st.get("equity"), "| позиций:", len(st.get("opens", [])),
          "| ликвидация ближе 10 % (None у кросса — OKX не даёт оценку, это норма):", [o.get("inst") for o in st.get("opens", [])
                                       if o.get("liq") and o.get("px") and abs(o["liq"] / o["px"] - 1) < 0.10])
PY
```

Пропуски по кодам (вкладка показывает их по-русски): `chase` — цена хуже
его входа больше чем на 0,7 % (сигнал ждёт до 10 минут); `whale_out` — трейдер
уже закрыл, развернулся или закрыл 90 %; `own_open` — все 3 стойла заняты другими трейдерами; `slot_full` — стойло трейдера
занято его позициями целиком; `own_same` — на бумаге уже позиция бота;
`illiquid` — неликвидная крипта (оборот OKX за сутки меньше 3 млн $);
`manual_same` — на бумаге ваша позиция; `market` —
ключу закрыт рынок; `blocked` — OKX не даёт торговать бумагой; `unverified`,
`own_unknown`, `entering`, `unconfirmed` — бот ждёт сверку счёта;
`limit_miss` — рыночный ордер входа не исполнился (биржа сняла без сделки); `net` — OKX не ответил (сеть, перегрузка, частота) до ордера или отказал по частоте: сигнал ждёт, повтор на следующем шаге, бумага не исключается; `no_inst`, `other_asset`,
`no_price`, `bad_params`, `min_size`, `tick`, `no_equity` — бумага или счёт
не подходят.

## 4б. Бюджет Hyperliquid сервера — кто сколько тратит

```bash
python3 - <<'PY'
import json, os, time
d = os.environ.get("WT_AUTOTRADE_DIR") or os.path.expanduser("~/WalletTracker/autotrade_data")
led = json.load(open(os.path.join(d, "hl_budget.json"), encoding="utf-8"))
now = int(time.time())
cells = [v for k, v in led.get("sec", {}).items() if now - 60 < int(k) <= now]
total, auto = sum(v[0] for v in cells), sum(v[1] for v in cells)
print("за минуту: всего", total, "из 1150; автоторговля", auto, "; бот и API", total - auto)
print("служба жива:", time.time() * 1000 - led.get("auto_at", 0) < 120_000)
PY
```

Ожидается: служба жива; всего — не больше 1150. Файла нет — бот пишет в
журнал «общий учёт бюджета недоступен» и живёт на своём пределе 850.

## 4в. Запросы OKX с адреса сервера — торговле в первую очередь

```bash
python3 - <<'PY'
import json, os, time
d = os.environ.get("WT_AUTOTRADE_DIR") or os.path.expanduser("~/WalletTracker/autotrade_data")
led = json.load(open(os.path.join(d, "okx_budget.json"), encoding="utf-8"))
now = int(time.time())
print("служба жива:", time.time() * 1000 - led.get("auto_at", 0) < 120_000)
for ep, cells in sorted(led.get("ep", {}).items()):
    c = [v for k, v in cells.items() if now - 2 < int(k) <= now]
    print(f"{ep}: за 2 с всего {sum(v[0] for v in c)}, торговли {sum(v[1] for v in c)}")
PY
```

Ожидается: служба жива. Путей может не быть (окно — 2 секунды, запросы
редкие) — это норма. Файла нет — служба не запущена или каталог без прав.

## 4г. Отбор за 180 дней — шаги, время и память (только чтение)

Отбор кандидатов — правила владельца 11.12.2026 (раздел 155 устройства):
полгода базы, умение (дефлированный Шарп), без винрейта. Служба считает его
в фоне, раз в сутки. Здесь — тот же расчёт вручную: сколько отсеяло каждое
правило, сколько он идёт и сколько памяти берёт. База — только на чтение,
ничего не пишется. Кошельки не печатаются.

```bash
cd "$T" && python3 -I - <<'PY'
import os, resource, sys, time
sys.path.insert(0, os.path.expanduser("~/WhaleScanner/tools"))
import autotrade_core as core, autotrade_live as live
db = os.path.expanduser("~/WhaleScanner/hyperliquid.db")
start = int(time.time() * 1000) // core.DAY_MS * core.DAY_MS
since = start - core.LEADER_DAYS * core.DAY_MS
con = core.open_ro(db)
banned = con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hl_banned'").fetchone()
t0 = time.time()
daily, btc = {}, {}
res = core.trader_results(con.execute(live.LEADER_SQL_BAN if banned else live.LEADER_SQL, (since, start)), start, since, None, btc)
pool = core.skill_pool(res, start)   # дневной доход — вторым проходом, как у службы
for w in pool:
    core.trader_results(con.execute(live.WALLET_SQL, (w, since, start)), start, since, daily)
con.close()
t1 = time.time()
twins = core.score(res, daily, btc, start)
picked = core.pick_traders(res, start)
funnel = core.trader_funnel(res, start)
print(f"окно {core.LEADER_DAYS} дней; база {t1 - t0:.0f} с, умение и правила {time.time() - t1:.0f} с; "
      f"память процесса до {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024} МБ; суток с ценой BTC {len(btc)}; "
      f"кошельков в окне {len(res)}, умение считали у {len(pool)}")
for name, n in funnel["steps"]:
    print(f"  {n:>7}  {name}")
for name, n in funnel["without"]:
    print(f"  без «{name}» — {n}")
print(f"отобрано {len(picked)}, из них «похожих» {sum(w in twins for w in picked)}")
top = sorted(picked.values(), key=lambda r: -r[21])[:10]
print("лучшие (позиций, умение %, ход %, ROI %, худшая позиция %):",
      [(int(r[12]), round(100 * r[21]), round(100 * r[15] / r[16], 2), round(100 * r[2] / r[10]), round(100 * r[17], 1))
       for r in top])
PY
```

Ожидается: шаги идут по убыванию; последняя строка шагов — «умение
доказано: дефлированный Шарп от 50 %»; суток с ценой BTC — около 180; время
и память — доложить как есть (служба считает это в своём потоке, торговлю
не держит; предел службы — 768 МБ).

## 4д. Профили трейдеров — раз в сутки (только чтение)

Служба снимает по каждому отобранному всё, что отдаёт Hyperliquid (раздел 137
устройства), — один трейдер в минуту, и при «Стопе» (кандидатов смотрят до «Старта»).

```bash
python3 -B - <<'PY'
import json, os, re, time
d = os.environ.get("WT_AUTOTRADE_DIR") or os.path.expanduser("~/WalletTracker/autotrade_data")
p = os.path.join(d, "profiles.json")
V = int(re.search(r"^PROFILE_V = (\d+)", open(os.path.expanduser("~/WhaleScanner/tools/autotrade_live.py"), encoding="utf-8").read(), re.M).group(1))
try:
    got = json.load(open(p, encoding="utf-8")).get("traders", {})
except (OSError, ValueError) as e:
    print("profiles.json нет или испорчен:", e); raise SystemExit
day = int(time.time() * 1000) // 86_400_000 * 86_400_000
print("профилей:", len(got), "права файла:", oct(os.stat(p).st_mode & 0o777))
print("сняты сегодня (UTC):", sum(1 for x in got.values() if x.get("at", 0) >= day))
for w, x in sorted(got.items(), key=lambda kv: -kv[1].get("at", 0))[:5]:
    f = x.get("fills", {})
    print(w[:10] + "…", time.strftime("%H:%M", time.gmtime(x.get("at", 0) / 1000)),
          "вид", x.get("v"), "первая фьючерсная", time.strftime("%Y-%m-%d", time.gmtime(x.get("first", 0) / 1000)) if x.get("first") else "—",
          "фьючерсных сделок", f.get("n"), "винрейт", f.get("win_pct"), "капитал", (x.get("perp", {}).get("main") or {}).get("acct"))
print(f"нынешний вид (PROFILE_V в коде службы): {V}; прежнего вида:", sum(1 for x in got.values() if x.get("v") != V))
PY
```

Ожидается: права 600; сегодняшние профили у сохранённых и кандидатов
(новые сутки — за ~минуту на трейдера); у всех — нынешний вид (из кода) и первая фьючерсная
сделка (прежнего вида — 0 через час после обновления: служба переснимает
их сразу, сохранённых первыми); профилей — только у сохранённых и
кандидатов (забаненных и выбывших служба стирает из файла). Кошельки —
только первые 10 знаков.

## 4е. Сохранённые: рейтинг за весь период, история, возраст счёта (только чтение)

Рейтинг сохранённых (разделы 147–148 устройства): служба собирает историю
фьючерсных сделок каждого сохранённого (`perp_history.json`, страница в
минуту), API ставит места по винрейту, ROI и профит-фактору. Скрипт только
читает файлы модуля через `wt_autotrade` (он ничего не пишет).

```bash
cd "$T" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=~/WalletTracker python3 - <<'PY'
import json, os, time
import wt_autotrade as at   # из временного каталога и без __pycache__: в каталоге API ничего не пишется
d = at.DATA_DIR
day = int(time.time() * 1000) // 86_400_000 * 86_400_000
p = os.path.join(d, "perp_history.json")
try:
    hist = json.load(open(p, encoding="utf-8")).get("traders", {})
    print("perp_history.json: права", oct(os.stat(p).st_mode & 0o777), "трейдеров", len(hist))
except (OSError, ValueError) as e:
    hist = {}
    print("perp_history.json нет или испорчен:", e)
kept = at.kept(d)
ban = {b["wallet"] for b in at.banned(d)}
print("сохранённых:", len(kept), "в бане:", len(ban), "сохранённых в бане (должно быть 0):", sum(k["wallet"] in ban for k in kept))
for k in kept:
    h, r = hist.get(k["wallet"], {}), k.get("perp")
    state = ("готова" if h.get("done") else "собирается") if h else "нет"
    fresh = ("сегодня" if h.get("at", 0) >= day else "не сегодня") if h else ""
    rate = (f"#{r['place']} винрейт {r['wr']}% ({r['closes']} закр. с {time.strftime('%Y-%m-%d', time.gmtime(r['from'] / 1000)) if r['from'] else '—'})"
            f" ROI {r['roi']}% PF {'∞' if r['pf'] is None else r['pf']}") if r else "без места"
    age = f"{(time.time() * 1000 - k['first']) // 86_400_000:.0f} дн." if k.get("first") else "возраст —"
    last = f"{(time.time() * 1000 - k['last']) / 3_600_000:.0f} ч назад" if k.get("last") else "посл. сделка —"
    print(k["wallet"][:10] + "…", "история:", state, fresh, "|", rate, "|", age, "|", last)
print("лишние в истории (не сохранённые, должно быть 0):", len(set(hist) - {k["wallet"] for k in kept}))
PY
```

Ожидается: права 600; у каждого сохранённого история «готова» (первая
сборка — до часа после обновления, дальше — «сегодня» каждые сутки), место
`#1…#N` без пропусков, винрейт не больше 100 %; «без места» — только пока
история собирается; сохранённых в бане — 0; лишних в истории — 0 (удалённых
и забаненных служба не подтягивает и стирает их записи при следующей
странице). Кошельки — только первые 10 знаков.

## 4ж. Карточки отбора у сохранённых — с Hyperliquid (только чтение)

Служба раз в сутки считает каждому сохранённому карточку отбора по его
сделкам с Hyperliquid (раздел 157 устройства) и пишет `kept_cards.json`.
Скрипт только читает файл.

```bash
cd "$T" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=~/WalletTracker python3 - <<'PY'
import json, os, re, time
import wt_autotrade as at   # из временного каталога и без __pycache__: в каталоге API ничего не пишется
d = at.DATA_DIR
p = os.path.join(d, "kept_cards.json")
try:
    cards = json.load(open(p, encoding="utf-8")).get("traders", {})
    print("kept_cards.json: права", oct(os.stat(p).st_mode & 0o777), "карточек", len(cards))
except (OSError, ValueError) as e:
    cards = {}
    print("kept_cards.json нет или испорчен:", e)
kept = {k["wallet"] for k in at.kept(d)}
ld = json.load(open(os.path.join(d, "live", "state.json"), encoding="utf-8")).get("leaders") or {}
cand = {r["wallet"] for r in ld.get("top", [])} | {o["wallet"] for o in ld.get("hl_out", [])}
rest = set(cards) - kept - cand
print("сохранённых:", len(kept), "без карточки:", len(kept - set(cards)), "| карточек кандидатов и отсеянных:", len(set(cards) & cand),
      "| прочих (пограничные и выбывшие — сверка один раз, раздел 172):", len(rest))
now_day = int(time.time() * 1000) // 86_400_000 * 86_400_000
ok = [w for w in kept if cards.get(w, {}).get("day") and cards[w].get("fails") == [] and not cards[w].get("unsure")]
V = int(re.search(r"^CARD_V = (\d+)", open(os.path.expanduser("~/WhaleScanner/tools/autotrade_live.py"), encoding="utf-8").read(), re.M).group(1))
print("нынешний вид карточки (CARD_V в коде службы):", V, "| прежнего вида:", sum(1 for c in cards.values() if c.get("v") != V),
      "(после смены вида служба сверяет заново: кандидаты, сохранённые, затем пограничные — 1–3 минуты на трейдера)")
print("сохранённых со сверкой ✓ (раздел 166):", len(ok), "| без карточки нынешнего вида:",
      [w[:10] + "…" for w in kept if cards.get(w, {}).get("v") != V])
for w, c in sorted(((w, c) for w, c in cards.items() if w in kept or w in cand), key=lambda kv: (kv[0] not in kept, kv[0])):
    print("сохранённый" + (" ✓" if w in ok else "") if w in kept else "кандидат/отсеян", end=" ")
    if c.get("day") is not None:
        print("| сверке", (now_day - c["day"]) // 86_400_000, "сут.", end=" ")
    day = time.strftime("%Y-%m-%d", time.gmtime(c.get("day", 0) / 1000))
    fr = time.strftime("%Y-%m-%d", time.gmtime(c["from"] / 1000)) if c.get("from") else "—"
    span = (c.get("day", 0) - c.get("from", 0)) // 86_400_000 if c.get("from") else "—"
    last = time.strftime("%Y-%m-%d", time.gmtime(c["last"] / 1000)) if c.get("last") else "—"
    print(w[:10] + "…", "вид", c.get("v"), "| сутки", day, "| сделки с", fr, f"({span} дн.)", "| последняя", last,
          "| позиций", c.get("entries"), "| умение", c.get("dsr"), "% | Шарп", c.get("sr"), "| ход", c.get("edge"),
          "% | ROI", c.get("roi"), "% | худшая", c.get("worst"), "% | оборот", c.get("turn"), "| капитал", c.get("acct"),
          "| не всё окно" if c.get("capped") else "", "|", ("не прошёл бы: " + "; ".join(c["fails"])) if c.get("fails")
          else "проверяемые правила прошёл бы" if c.get("unsure") else "прошёл бы",
          "| не проверить: " + "; ".join(c.get("unsure") or []) if c.get("unsure") else "")
PY
journalctl -u whale-autotrade --since '-1 day' --no-pager | grep -c 'для карточки не получены'
# Перепроверка кандидатов по полным сделкам Hyperliquid (раздел 159): что во вкладке
cd "$T" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=~/WalletTracker python3 -B - <<'PY'
import json, os
import wt_autotrade as at
d = os.path.join(at.DATA_DIR, "live", "state.json")
ld = json.load(open(d, encoding="utf-8")).get("leaders") or {}
print("отобрано по базе:", ld.get("count"), "| подтверждены по Hyperliquid:", ld.get("hl_ok"), "| проверяются:", ld.get("hl_wait"),
      "| пограничных:", ld.get("near_total"), "найдено:", ld.get("hl_near"), "ещё проверяем:", ld.get("near_wait"))
for r in ld.get("top", []):
    print("кандидат", r["wallet"][:10] + "…", r.get("hl"), "| позиций", r.get("entries"), "| умение", r.get("dsr"), "| ROI", r.get("roi"),
          "| худшая", r.get("worst"), ("| найден среди пограничных, по базе не прошёл: " + r["near"]) if r.get("near") else "")
for o in ld.get("hl_out", []):
    print("отсеян по Hyperliquid", o["wallet"][:10] + "…", "—", "; ".join(o["fails"]))
PY
```

Перепроверка (раздел 164 — сверка строгая): сумма «подтверждены + проверяются
+ отсеяны» = «отобрано по базе»; подтверждён — только с пустыми «не прошёл
бы» и «не проверить» в его карточке; у отсеянного причины — правила и «не
проверить: …»; в карточках — «пополнений» (по истории счёта) — число;
«пополнял в убытке» — не больше этого числа; у кандидата «ok» цифры — из его карточки выше (полные сделки), у
«wait» — из базы; пограничные (раздел 160) — до 20, «ещё проверяем» к концу
первого-второго часа суток — 0, найденные — в кандидатах с правилом, которое
они не прошли по базе, и их карточка выше — без «не прошёл бы» и «не
проверить»; через час после начала суток «проверяются» — 0 (кандидаты — первыми,
до 10 минут на каждого после его профиля); у каждого отсеянного — правило
из карточки этого кошелька выше. Капитал карточки — свой у каждой сделки
(раздел 162: история капитала в профиле, по прямой между точками); «капитал»
в строке карточки — на её первую сделку: сравнить с капиталом на первой
сделке у отбора по базе (4г) — близки; ROI близок, когда близко и число
позиций (расходятся позиции — расходится и ROI: это и есть причина
перепроверки).

Карточки у сохранённых, кандидатов и пограничных; сверка — один раз (раздел
172): карточка нынешнего вида хранится и у выбывших («прочих» может быть
много — до 1000), заново — только при смене вида. Ожидается: права 600;
карточка у каждого сохранённого, нынешнего вида — из кода (после смены вида
служба сверяет заново: кандидаты, сохранённые, пограничные — страница раз в
20 с, на трейдера — 1–3 минуты); «сверке N сут.» — сколько суток назад
сверен (сверка одна, не повторяется); «✓» — у тех, у кого нет ни «не прошёл
бы», ни «не проверить» — так же во вкладке; у
каждого «последняя» — его свежая сделка (не раньше, чем он на самом деле
торговал: сделки берутся от новых к старым); «не всё окно» — только у
частых, и тогда «сделки с» — дата, с которой сделки сплошь до сегодня, а
правила «от 25 позиций», «торгует от 60 дней» и умение (меньше 30 суток) —
в «не проверить», не в «не прошёл бы» (окно короче 14 дней — и «торговал за
последние 14 дней»; позиций меньше 25 — и доли: скальпер, запас, доливы,
профит-фактор); «проверяемые правила прошёл бы» — когда «не прошёл бы» пусто,
а «не проверить» — нет; умение — число или пусто (пусто — не посчитано); ROI,
худшая позиция и оборот — пусто, а не 0, когда капитал на сделке меньше 10 $
(нет данных); «худшая» — и открытая сейчас в минусе (раздел 169), — абсурдных ROI в тысячи процентов и выше быть не должно (раздел 168:
ROI — от капитала на каждую сделку, пополнения его не раздувают; близок к ROI базы в 4г);
у частых (тысячи сделок в сутки) — «не всё окно», и «сделки с» — его самая ранняя
доступная сделка, а не начало 180 дней;
«пополнял счёт в убытке» теперь виден и у карточки (не всегда 0). У кандидатов, которых владелец
сохранил, с полным окном умение близко к тому, что было у кандидата
(сделки с Hyperliquid, а не из базы бота — небольшая разница нормальна);
сравнить с шагом 4г и доложить расхождения. Строк «для карточки не получены»
— единицы (Hyperliquid иногда молчит); много — доложить. Кошельки — только
первые 10 знаков.

## 4з. Bitget — портфель элитного трейдера (только чтение; раздел 176 устройства)

Подключён, только если владелец добавил ключ в окружение службы —
`/etc/whale-autotrade.env` НЕ открывать: есть ли портфель — по каталогу модуля
`bitget_elite`. Каталог `bitget` (обычный счёт, удалён 15.12.2026) служба
больше не ведёт: если он есть — доложить, есть ли в его `live/state.json`
открытые позиции (`opens`) — их владелец закрывает сам.

```bash
cd "$T" && python3 -B - <<'PY'
import json, os, time
root = os.environ.get("WT_AUTOTRADE_DIR") or os.path.expanduser("~/WalletTracker/autotrade_data")
for sub in ("bitget_elite", "bitget"):
    d = os.path.join(root, sub)
    print("===", sub)
    if not os.path.isdir(d):
        print("не подключён (каталога нет) — так и должно быть, пока владелец не добавил ключ"); continue
    print("каталог:", oct(os.stat(d).st_mode & 0o777))
    try:
        sw = json.load(open(os.path.join(d, "switch.json"), encoding="utf-8"))
    except (OSError, ValueError):
        sw = {}
    print("«Старт»:", sw.get("on") is True)
    try:
        st = json.load(open(os.path.join(d, "live", "state.json"), encoding="utf-8"))
    except (OSError, ValueError) as e:
        print("состояния нет:", e); continue
    print("права state.json:", oct(os.stat(os.path.join(d, "live", "state.json")).st_mode & 0o777))
    beat = st.get("heartbeat") or 0
    print("площадка:", st.get("venue"), "| демо:", st.get("simulated"), "| сигнал жизни", round(time.time() - beat / 1000), "с назад",
          "| капитал:", st.get("equity"), "| ошибка:", st.get("error") or "нет")
    for o in st.get("opens") or []:
        print("позиция бота:", o.get("inst"), "сторона", o.get("side"), "объём", o.get("size"), "режим", o.get("td"),
              "трейдер", str(o.get("wallet") or "")[:10] + "…")
    for e in (st.get("events") or [])[-15:]:
        print("событие:", e if isinstance(e, str) else e)
PY
journalctl -u whale-autotrade --since '-1 day' --no-pager | grep -iE 'bitget' | tail -20
```

Ожидается (если владелец подключил): права 700/600; сигнал жизни —
секунды; после «Старт портфеля» — входы вслед за сохранёнными, как на OKX.
Доложить ДОСЛОВНО каждую строку отказа Bitget из событий и журнала (их коды в
документации Bitget не описаны — служба переводит их по тексту): код Bitget,
текст и в какой код OKX переведён (в строке события: «Bitget 5xxxx: текст
[код Bitget …]»).

Портфель элитного трейдера (`bitget_elite`, если подключён): «ключ Bitget
принят (портфель элитного трейдера); позиции: long_short_mode; права
ключа: …» — доложить список прав дословно; бумаг в каталоге — только элитные
(десятки–сотни); нет строки «Bitget не считает счёт элитным трейдером»; все
позиции бота — режим `cross`. Капитал портфеля сверить с тем, что владелец
видит в приложении Bitget (портфель элитного трейдера): совпадает ли
(служба берёт `usdtEquity`, без права на счёт — свободное плюс маржа и итог
позиций копи-трейдинга). Ответы API v3 элитного портфеля проверены только по
документации — любой отказ Bitget доложить дословно.

## 5. Бэктеста нет — его файлы убраны

Бэктест удалён (06.12.2026); его прежние файлы служба убрала (проверено
07.12.2026 — автоочистка снята) и процессов не запускает:

```bash
D=~/WalletTracker/autotrade_data
ls -d "$D/latest" "$D/prev" "$D/run" "$D/cache" "$D/last_run.log" "$D/backtest_status.json" "$D/run.request" 2>/dev/null \
  || echo "файлов бэктеста нет"   # ожидается это
pgrep -af 'autotrade_(replay|backtest)' || echo "процессов бэктеста нет"
cat "$D/switch.json" 2>/dev/null || echo "switch.json нет — модуль выключен («Старт» не нажимали)"
journalctl -u whale-api --since "-2 day" --no-pager | grep '\[AUTO\]' | tail -n 20
journalctl -u whale-autotrade --since "-1 day" --no-pager | grep -v -iE 'key|secret|pass' | tail -n 30
journalctl -k --since "-1 day" --no-pager | grep -iE 'oom|killed process' | tail -n 5   # ожидается пусто
```

Что искать в журнале:
- после «Старт» — `[AUTO] старт (владелец)` и `switch.json` с `"on": true`;
- `[AUTO] старт: не записать …` — каталог закрыт на запись — **доложить сразу**;
- `[AUTO] чужой запрос` — кто-то, кроме владельца, стучался во вкладку
  (номер чата — доложить).

## 7. Закрытость вкладки

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8090/api/owner/autotrade               # без подписи
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8090/api/owner/autotrade/start   # без подписи
```

Ожидается **не 200** (401, 403 или 404). Ключ API не подставлять и не
читать. Что владельцу отвечает 200, а чужому с верной подписью — 404 и
строка `[AUTO] чужой запрос`, проверяют тесты шага 3.

## 8. Ключи — только у службы, торговые адреса — только в торговле

```bash
cd ~/WhaleScanner
grep -rnE 'OKX_(API_KEY|SECRET|PASSPHRASE)' --include=*.cpp --include=*.h --include=*.py . ~/WalletTracker/wt_autotrade.py | grep -v 'tools/autotrade_live.py' || echo "ключи читает только служба торговли (из окружения)"
grep -nE '/api/v5/(trade|account)' tools/autotrade_live.py | head -3   # торговые адреса OKX — только здесь
grep -noE 'https://[a-z0-9./-]+' tools/autotrade_core.py | sort -u   # только www.okx.com (адрес по умолчанию)
grep -nE '/api/v5/(trade|account|asset)' tools/autotrade_core.py || echo "в ядре торговых и счётных адресов OKX нет"
stat -c '%U %a' /etc/whale-autotrade.env 2>/dev/null || echo "/etc/whale-autotrade.env нет"   # если есть — root 600, не открывать
```

## 8а. Права на файлы модуля

```bash
D=~/WalletTracker/autotrade_data
stat -c '%a %U %n' "$D" "$D/live" "$D/live/state.json" "$D/live/trades.jsonl" "$D/hl_budget.json" "$D/okx_budget.json" "$D/kept.json" "$D/kept_cards.json" 2>/dev/null
find "$D/accounts" -maxdepth 2 \( -name 'key.*' -o -name live \) -printf '%m %u %p\n' 2>/dev/null | head -n 20
find "$D/accounts" -name key.inbox -mmin +1 2>/dev/null | head   # ожидается пусто: входящий ключ служба стирает сразу
```

Ожидается: `autotrade_data/`, `live/` и `accounts/` — 700 (служба закрывает
их сама при каждом запуске), `accounts.lock` — 600 (API закрывает при
следующем добавлении или «Старте» друга), `accounts.json`, `switch.json`, `kept_removed.json` — 600
(API пишет их так с 05.12; старые 644 закроются при следующей записи —
«Старт», «Стоп», добавление друга), файлы состояния и сделок, `kept_cards.json` — 600, `key.vault` и
`key.next` — 600; учёт бюджетов (`hl_budget.json`, `okx_budget.json`) — 660,
640 или 600 (если API под другим пользователем и не может их открыть — в его
журнале строка «общий учёт … недоступен»: доложить). Содержимое ключей не
открывать.

## 9. В каталоге бота — ничего от модуля

```bash
ls -la ~/WhaleScanner | grep -iE 'autotrade|report\.txt|summary\.json|candles_' || echo "в каталоге бота файлов модуля нет"
```

## 10. Уборка

```bash
rm -rf "$T"
```

---

## Что доложить владельцу

1. Версии обоих репозиториев и время перезапуска API; дошёл ли автодеплой.
2. Ограничения службы (ProtectHome, ReadWritePaths, MemoryMax) — хватает ли
   модулю прав на запись и памяти.
3. Тесты: торговля, атаки, свойства, общее, крайние случаи, правила кода, фаззинг; модуль API, учёт HL и
   OKX, правила кода API, договор с вкладкой (или «node нет») — прошли ли.
4. Правила в коде — «как у владельца» или расхождения.
5. Служба торговли (шаг 4а): жива ли, ошибка, ключ OKX, капитал; сколько
   трейдеров на сутки; опрос (в круге, с копиями, отвечает ли Hyperliquid);
   позиции бота (вход, объём, трейдер, его позиция, цена ликвидации,
   выходит ли); ордер входа, который ждёт; пропуски за сутки по причинам —
   **почему бот не входит** (главная причина и сколько раз); строки защит
   (Hyperliquid молчал, каталог прислал другой размер контракта, позиция на
   бирже меньше записи, стоп-кран, ответ на ордер не получен) — с временем;
   последние события журнала и закрытые сделки; сбои в журнале службы.
   Отбор за 180 дней (шаг 4г) — все строки вывода (шаги, время, память);
   в журнале службы — «отбор за 180 дней считается в фоне», затем «трейдеры
   на сутки: N из M кошельков (за 180 дней: …)» и время между ними; память
   службы (`systemctl show whale-autotrade -p MemoryCurrent`) после отбора; профили трейдеров (шаг 4д);
   сохранённые (шаг 4е) — все строки вывода: история, место, винрейт, ROI,
   профит-фактор, возраст счёта, последняя сделка.
   Карточки отбора у сохранённых (шаг 4ж) — все строки вывода и число строк
   «для карточки не получены».
   Счета друзей: у каждого — жив ли, ошибка, капитал, позиции, ликвидация
   ближе 10 %.
6. Бэктеста нет (шаг 5): его файлов и процессов нет (через 10 минут после
   обновления); строки `[AUTO]` журнала API.
7. Вкладка закрыта (коды ответа без подписи); чужие запросы — есть или нет.
8. Ключи — только у службы торговли (root 600), в коде их нет; в каталоге
   бота файлов модуля нет.
   Счета друзей: `accounts.json` (только id и имена), у каждого
   `accounts/<id>/key.vault` (600, зашифрован), `key.inbox` — нет (служба
   стирает сразу; висит дольше минуты — сообщить), `key.next` (600,
   зашифрован) — только пока новый ключ проверяется (дольше пары минут —
   OKX не отвечает: сообщить строку из журнала друга), их `live/state.json` —
   ошибка и капитал (нет ключа хранилища — там ошибка «нет
   AUTOTRADE_VAULT_KEY»; /etc/whale-autotrade.env не открывать, sudo — нет);
   сами ключи и содержимое хранилища не открывать и не выводить.
9. Права на файлы модуля (шаг 8а): состояние и ключи — 600, входящий ключ
   не висит; учёт бюджетов открывается API.
10. WebSocket Hyperliquid (шаг 4а, строка «WebSocket»): на связи ли, на скольких трейдеров подписан, последняя сделка; строки журнала «WebSocket Hyperliquid» — дословно.
11. Bitget — портфель элитного трейдера (шаг 4з): подключён ли, жив ли, старый каталог `bitget` и его позиции,
    капитал, позиции, ошибка; дословно — каждая строка отказа Bitget.
12. Что не так — отдельным списком, с точной строкой из журнала.
