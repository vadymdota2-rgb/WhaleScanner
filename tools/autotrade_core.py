# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Общее для торговли (autotrade_live.py) и бэктеста-повтора
(autotrade_replay.py): база бота только на чтение, коды сделок, окно китов,
имя бумаги на OKX, публичный запрос к OKX, предел памяти.

Раньше это жило в бэктесте-сетке (autotrade_backtest.py) вместе с ~1500
строками, которые служба больше не запускает; сетка удалена, общее — здесь.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

OKX_API = "https://www.okx.com"
# Имена на OKX, которые отличаются от Hyperliquid (сверено по цене в ноябре
# 2026). Совпадение имени ничего не доказывает: xyz:STX — акции Seagate, а STX
# на OKX — токен Stacks; поэтому вход всё равно сверяет цену (±10 %, MATCH_TOL).
OKX_ALIASES = {"GOLD": "XAU", "SILVER": "XAG", "COPPER": "XCU", "PLATINUM": "XPT", "PALLADIUM": "XPD",
               "NATGAS": "NG", "BRENTOIL": "BZ", "SP500": "US500", "XYZ100": "US100", "ANTH": "ANTHROPIC",
               "OAI": "OPENAI", "SMSN": "SAMSUNG", "SKHX": "SKHYNIX", "TCNT": "TENCENT"}
NANOS = 1_000_000_000
DAY_MS = 86_400_000
HOUR_MS = 3_600_000

# dir_code в hl_fills (hyperliquid_core.cpp, dirCode).
OPEN_LONG, OPEN_SHORT, CLOSE_LONG, CLOSE_SHORT, FLIP, LIQ_LONG, LIQ_SHORT = 1, 2, 3, 4, 5, 6, 7
CLOSES_FOR = {1: (CLOSE_LONG, FLIP, LIQ_LONG), -1: (CLOSE_SHORT, FLIP, LIQ_SHORT)}


def open_ro(path: str) -> sqlite3.Connection:
    """База бота — только на чтение: запись в неё невозможна даже по ошибке."""
    if not os.path.isfile(path):
        raise OSError(f"нет базы бота: {path}")
    con = sqlite3.connect("file:" + os.path.abspath(path) + "?mode=ro", uri=True)
    con.execute("PRAGMA query_only=1")
    return con


def is_perp(coin: str) -> bool:
    """Фьючерс (бессрочный): основная площадка (BTC, ETH, …) и HIP-3
    (xyz:TSLA, …). Спот у Hyperliquid — «@107» или «PURR/USDC» — не берём."""
    return bool(coin) and not coin.startswith("@") and "/" not in coin


def okx_candidate(coin: str) -> tuple[str, float]:
    """Имя бумаги на OKX по имени на Hyperliquid и масштаб цены (сколько
    единиц OKX в одной единице Hyperliquid): kPEPE — 1000 PEPE."""
    base = coin.split(":", 1)[1] if ":" in coin else coin
    if ":" not in coin and len(base) > 1 and base[0] == "k" and base[1:].isupper():
        return base[1:], 1000.0
    return (OKX_ALIASES.get(base, base) if ":" in coin else base), 1.0


# Своего стопа нет (правило владельца 28.11.2026, ночь — копирование лучших
# китов: выходим только вместе с китом). 0 — стопа нет; было 1 % от входа кита
# (стратегия «1 кит, сильная сторона»).
STOP_PCT = 0.0


# MA30 на 3-минутном графике в момент входа (правило владельца 28.11.2026,
# вечер; было 15 минут): средняя 30 закрытий 3-минутных свечей (идущая — по
# текущей цене). Лонг — только когда цена выше MA30, шорт — ниже.
MA_BARS = 30
MA_BAR = "3m"
MA_BAR_MS = 3 * 60_000
# И MA30 15-минутного графика — в ту же сторону (правило владельца
# 28.11.2026, вечер: «добавит чёткости торговли по тренду»): лонг — цена выше
# MA30 и 3м, и 15м; шорт — ниже обеих.
MA2_BAR = "15m"
MA2_BAR_MS = 15 * 60_000


def ma_ok(ma: float, px: float, side: int) -> bool | None:
    """Цена по ту сторону MA30, что и сделка? None — MA нет или цена ровно на
    ней (до погрешности округления): MA направления не даёт — как без неё."""
    if not (math.isfinite(ma) and math.isfinite(px)) or ma <= 0 or px <= 0 or abs(px / ma - 1) < 1e-9:
        return None
    return px > ma if side > 0 else px < ma


# Рейтинг китов по нашим сделкам (правило владельца 27.11.2026): сделка бота
# засчитывается киту её сигнала. Винрейт кита — от RATING_MIN_TRADES сделок;
# выше — его сигнал раньше; от PRIORITY_WINRATE — приоритетный кит: его
# сигнал первым и с ним входим, даже если его сторона не сильная (правило
# владельца 28.11.2026: порог 75 %, было «выше 90 %»).
RATING_MIN_TRADES = 5
PRIORITY_WINRATE = 0.75


class Rating:
    """Наш винрейт с каждым китом: кошелёк → [плюсовых, всего]."""

    def __init__(self) -> None:
        self.per: dict[str, list[int]] = {}

    def add(self, wallets: object, win: bool) -> None:
        for w in wallets if isinstance(wallets, (list, tuple, dict, set)) else ():
            if isinstance(w, str):
                v = self.per.setdefault(w, [0, 0])
                v[0] += int(win)
                v[1] += 1

    def rate(self, wallet: str) -> float | None:
        v = self.per.get(wallet)
        return v[0] / v[1] if v is not None and v[1] >= RATING_MIN_TRADES else None

    def best(self, wallets: object) -> float:
        """Лучший винрейт среди китов сигнала; оценённых нет — −1."""
        rates = [r for w in (wallets if isinstance(wallets, (list, tuple, dict, set)) else ())
                 if isinstance(w, str) and (r := self.rate(w)) is not None]
        return max(rates, default=-1.0)

    def priority(self) -> set[str]:
        return {w for w in self.per if (r := self.rate(w)) is not None and r >= PRIORITY_WINRATE}


def fixed_stop(px: float, side: int, pct: float | None = None) -> float:
    """Стоп входа: pct (по умолчанию STOP_PCT — на момент вызова) от цены
    входа px (лонг — ниже, шорт — выше); цена — мусор — 0 (вызывающий такое
    не открывает)."""
    pct = STOP_PCT if pct is None else pct
    if not math.isfinite(px) or px <= 0 or pct <= 0:
        return 0.0   # стопа нет (STOP_PCT 0) или цена — мусор
    return px * (1 - side * pct)


# Трейдеры для копирования (правило владельца 28.11.2026, ночь: «у нас есть
# рейтинг, там сотни трейдеров с винрейтом 100 % — взять всех до 80 %, …
# сделка проходила не дольше суток»; позже — «берём всех только со 100 %
# винрейтом, которые закрывают сделку полностью в течение дня»). Отбор — как рейтинг Hyperliquid во
# вкладке (Wallet-Tracker whale_api.load_perp_rank): сделка — каждая строка
# закрытия (closed_pnl не 0, flat или код 3–7), плюсовая — closed_pnl > 0;
# от TRADER_MIN_TRADES до TRADER_MAX_TRADES сделок (больше — бот), винрейт
# от TRADER_WINRATE % — точно, без округления (100 % — ни одной сделки в
# минус или в ноль), забаненные боты — нет.
# Плюс стиль: ни одна его позиция не держалась дольше TRADER_MAX_HOLD_MS, и
# сейчас нет открытой старше. Окно — LEADER_DAYS до начала суток (UTC), без
# будущего; список — раз в сутки.
LEADER_DAYS = 30
TRADER_MIN_TRADES = 5
TRADER_MAX_TRADES = 200
TRADER_WINRATE = 100
TRADER_MAX_HOLD_MS = 24 * 3_600_000


def size_nanos(sz: Any) -> int | None:
    """Размер сделки (строка десятичная) — в нано-единицах монеты; мусор — None."""
    try:
        d = Decimal(str(sz)) * NANOS
    except (InvalidOperation, ValueError):
        return None
    return abs(int(d)) if d.is_finite() else None


def position_after(start: Any, sz: Any, side: Any) -> int | None:
    """Позиция кошелька после сделки, нано-единиц (лонг > 0): позиция до
    сделки (start_pos_nanos) плюс сделка по стороне (B — покупка). Чего-то
    нет — None."""
    n = size_nanos(sz)
    if start is None or n is None or side not in ("A", "B"):
        return None
    return int(start) + (n if side == "B" else -n)


def trader_results(rows: Iterable[Any], until: int) -> dict[str, list[float]]:
    """Сделки кошельков (кошелёк, бумага, время, код, flat, closed_pnl,
    start_pos, размер, сторона) по кошельку, бумаге и времени → {кошелёк:
    [сделок, плюсовых, итог $, самая долгая позиция мс]}. Длительность — от
    сделки, открывшей позицию (было 0), до сделки, после которой 0 или
    разворот; открытая к until — до until. Откуда позиция — не видно (кошелёк
    в наблюдении позже) — её длительность не считается."""
    out: dict[str, list[float]] = {}
    key: tuple[str, str] | None = None
    pos: int | None = None
    opened: int | None = None

    def hold(r: list[float], till: int) -> None:
        if opened is not None and pos:
            r[3] = max(r[3], till - opened)

    for wallet, coin, ts, code, flat, nanos, start, sz, side in rows:
        r = out.setdefault(str(wallet), [0, 0, 0.0, 0])
        if (str(wallet), str(coin)) != key:
            if key is not None:
                hold(out[key[0]], until)
            key, pos, opened = (str(wallet), str(coin)), None, None
        pnl = int(nanos or 0)
        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:
            r[0] += 1
            r[1] += pnl > 0
            r[2] += pnl / NANOS
        was = int(start) if start is not None else pos if pos is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None
        after = position_after(was, sz, side)
        if was is None or after is None:
            pos, opened = None, None
            continue
        if was != 0 and (after == 0 or (after > 0) != (was > 0)):
            if opened is not None:
                r[3] = max(r[3], int(ts) - opened)        # закрыта или развёрнута
            opened = int(ts) if after != 0 else None
        elif was == 0 and after != 0:
            opened = int(ts)
        pos = after
    if key is not None:
        hold(out[key[0]], until)
    return out


def pick_traders(res: dict[str, list[float]]) -> dict[str, list[float]]:
    """Отобранные из trader_results: сделок от TRADER_MIN_TRADES до
    TRADER_MAX_TRADES, винрейт от TRADER_WINRATE (точно: 100 — все сделки
    в плюс), позиции не дольше TRADER_MAX_HOLD_MS."""
    return {w: r for w, r in res.items()
            if TRADER_MIN_TRADES <= r[0] <= TRADER_MAX_TRADES and 100 * r[1] >= TRADER_WINRATE * r[0]
            and r[3] <= TRADER_MAX_HOLD_MS}


COPY_CLOSE_PCT = 90   # трейдер закрыл 90 % позиции (от самой большой за копию) и больше — закрываем всё


def copy_closed(his: int, peak: int) -> bool:
    """Трейдер закрыл COPY_CLOSE_PCT % позиции и больше: его позиция сейчас
    (по модулю) — не больше остатка от самой большой (целыми, без погрешности)."""
    return abs(his) * 100 <= abs(peak) * (100 - COPY_CLOSE_PCT)


COPY_MMR = 0.005   # поддерживающая маржа OKX (оценка; у бумаг 0,4–1 %) — в расчёте нашей ликвидации


def his_leverage(pos: int, px: float, acct_nanos: int) -> float | None:
    """Фактическое плечо кошелька по позиции: |позиция| × цена / капитал.
    Капитала или цены нет — None."""
    if acct_nanos <= 0 or not (math.isfinite(px) and px > 0):
        return None
    return abs(pos) / NANOS * px / (acct_nanos / NANOS)


def liq_price(equity: float, price: float, coins: float, side: int) -> float:
    """Цена нашей ликвидации: кросс, весь капитал equity — за одну позицию
    coins монет по цене price; ликвидация — капитал дошёл до поддерживающей
    маржи (COPY_MMR). Позиции нет — 0."""
    if not coins > 0:
        return 0.0
    return (price - side * equity / coins) / (1 - side * COPY_MMR)


def copy_notional(equity: float, price: float, side: int, liq: float, his_lev: float | None, cap_lev: float) -> float:
    """Размер копии в $ — чтобы наша ликвидация (кросс, весь капитал на
    одну позицию) совпала с его: по его цене ликвидации liq; её нет или она
    не с той стороны — по его фактическому плечу his_lev (капитал × плечо);
    не больше капитал × cap_lev (наше плечо 10× и запас на комиссию). Ничего
    не известно — 0."""
    n = 0.0
    if liq > 0 and math.isfinite(price) and price > 0:
        d = side * (price - liq * (1 - side * COPY_MMR))
        if d > 0:
            n = equity * price / d
    if n <= 0 and his_lev is not None and math.isfinite(his_lev) and his_lev > 0:
        n = equity * his_lev
    return min(n, equity * cap_lev) if n > 0 else 0.0


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def okx_public(path: str, params: dict[str, Any]) -> object:
    """GET публичного API OKX (ключ не нужен) → data; ошибка OKX — None."""
    url = OKX_API + path + "?" + urllib.parse.urlencode(params)
    # Без своего User-Agent OKX отвечает 403 стандартному urllib.
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; backtest)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        got = json.loads(r.read(16 << 20))
    return got.get("data") if isinstance(got, dict) and str(got.get("code")) == "0" else None


class Window:
    """Окно китов одной бумаги и стороны: сделки за последние 2 часа и суммы
    по кошелькам — по ходу (добавили — прибавили, вышла из окна — вычли), а
    не пересчётом на каждую сделку. Объём — в нано-долларах целыми: сумма и
    разность точны, сравнение с порогом не «плывёт» от округления.

    count — кошельков от порога (китов); whale_n — их нано $ (объём китов);
    big_n / big_u — нано $ и штуки китов, у кого штуки известны, — для
    средней цены китов."""
    __slots__ = ("big_k", "big_n", "big_u", "count", "limit", "orders", "per", "whale_n")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.orders: deque[tuple[int, str, int, float]] = deque()
        self.per: dict[str, list[Any]] = {}   # кошелёк → [нано $, штук, сделок, сделок со штуками]
        self.count = 0
        self.whale_n = 0
        self.big_n = 0
        self.big_u = 0.0
        self.big_k = 0

    def _change(self, wallet: str, dn: int, du: float, dk: int, dku: int) -> None:
        v = self.per.get(wallet)
        n0, u0, k0, ku0 = v if v is not None else (0, 0.0, 0, 0)
        k1, ku1 = k0 + dk, ku0 + dku
        n1 = n0 + dn if k1 else 0
        u1 = u0 + du if ku1 else 0.0
        was, now = k0 > 0 and n0 >= self.limit, k1 > 0 and n1 >= self.limit
        self.count += now - was
        self.whale_n += (n1 if now else 0) - (n0 if was else 0)
        if k0 and ku0 and n0 >= self.limit:
            self.big_n -= n0
            self.big_u -= u0
            self.big_k -= 1
        if k1 and ku1 and n1 >= self.limit:
            self.big_n += n1
            self.big_u += u1
            self.big_k += 1
        if not self.big_k:  # китов-со-штуками нет — сумма штук ровно 0 (без накопленной погрешности)
            self.big_n, self.big_u = 0, 0.0
        if k1:
            self.per[wallet] = [n1, u1, k1, ku1]
        else:
            self.per.pop(wallet, None)

    def add(self, ts: int, wallet: str, nanos: int, units: float) -> None:
        item = (ts, wallet, nanos, units)
        if self.orders and ts < self.orders[-1][0]:
            # Опоздавшая сделка (бот записал её позже) — на своё место по
            # времени: выброс старше окна идёт слева и требует порядка.
            i = len(self.orders)
            while i > 0 and self.orders[i - 1][0] > ts:
                i -= 1
            self.orders.insert(i, item)
        else:
            self.orders.append(item)
        self._change(wallet, nanos, units, 1, int(units > 0))

    def expire(self, before: int) -> None:
        while self.orders and self.orders[0][0] < before:
            _t, w, n, u = self.orders.popleft()
            self._change(w, -n, -u, -1, -int(u > 0))


def limit_memory(mb: int) -> None:
    """Жёсткий предел памяти процесса (RLIMIT_AS): дальше — MemoryError и
    понятный выход, а не съеденная память сервера, где живут бот и API."""
    if mb <= 0:
        return
    import resource  # noqa: PLC0415 — только Unix; нужен лишь при пределе памяти
    cap = mb * 1024 * 1024
    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        cap = min(cap, hard)
    resource.setrlimit(resource.RLIMIT_AS, (cap, hard))


def out_of_memory(e: BaseException, capped: bool) -> bool:
    """Упёрлись в предел памяти? Python говорит MemoryError, но SQLite на
    нехватке памяти — по-разному в разных сборках: sqlite3.Error «out of
    memory» или SystemError (функция вернула ошибку без исключения — так
    падает модуль sqlite3, когда malloc отказал). SystemError считаем
    нехваткой только под пределом памяти: без него это настоящая ошибка."""
    if isinstance(e, MemoryError):
        return True
    if isinstance(e, sqlite3.Error) and "memory" in str(e).lower():
        return True
    return capped and isinstance(e, SystemError)
