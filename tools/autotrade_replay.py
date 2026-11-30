#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест: сделки отобранных трейдеров, наложенные на бота (правило
владельца 29.11.2026: «просто наложить их сделки на моего бота, как будто мы
зашли с каждым в каждую сделку, с логикой кросс-маржи, изолированной,
доливов, фиксаций») по истории сделок из базы бота (только чтение).

- трейдеры — те же, что у живого бота сегодня (core.pick_traders по их
  сделкам за 30 дней до начала текущих суток, UTC); за период — все их сделки;
- каждая новая позиция отобранного трейдера (с нуля или разворот) — наша, по
  его цене в момент его сделки; бумаги — бессрочные основной площадки и xyz
  (их видит опрос живого бота, lv.scanned), есть на OKX (как у счёта живого
  бота, --live-dir) и цена OKX сходится с его (±10 %);
- у каждого трейдера — своё стойло (треть капитала по закрытым сделкам, когда
  он открыл первую позицию; правило владельца 30.11.2026: «одно стойло на
  трейдера»): все его позиции — в нём, в тех же пропорциях к его капиталу:
  кросс — его капитал — наше стойло, изолированная — его доля капитала и
  плечо (core.copy_size; режима его маржи в базе нет —
  --margin, по умолчанию кросс, как у Hyperliquid); плечо не выше 10×;
- его доливы и частичные закрытия — по его ценам в моменты его сделок, в его
  пропорции (доливы — пока маржа позиции меньше 95 % её стойла); закрыл
  всё, развернул или закрыл 90 % — закрываем всё по его цене; его выход не
  попал в базу (следующая его сделка — уже с нуля) — выходим на ней по цене
  OKX;
- наша ликвидация — стойло как отдельный счёт, по ценам Hyperliquid (сделки
  всех кошельков базы, check_slot): кросс — стойло плюс итог позиций
  трейдера против поддерживающей маржи 0,5 % (кончилось — закрыты все его
  кросс-позиции; другие стойла не трогает; убыток — не больше стойла),
  изолированная — маржа позиции;
- затраты: комиссии OKX (вход и выход — тейкер, подстройки — мейкер; как у
  счёта живого бота, если известны) и фандинг по истории ставок OKX; провал
  внутри сделки — по минутным свечам OKX.

Ход — в progress.json. Итог — summary.json и report.txt.

    python3 tools/autotrade_replay.py --db ~/WhaleScanner/hyperliquid.db --since-days 30
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sqlite3
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autotrade_core as core
import autotrade_live as lv

BAR_MS = 60_000                   # минутные свечи OKX: худший ход внутри сделки, проверка цены, конец данных
BAR = "1m"
MMR = 0.005                       # поддерживающая маржа OKX (оценка; у крупных позиций выше): ликвидация — check_slot
Fetch = Callable[[dict[str, Any]], object]


def okx_fetch(body: dict[str, Any]) -> object:
    return core.okx_public(str(body["okx"]), body.get("params") or {})


def candle_ok(r: object) -> bool:
    """Свеча [время, open, high, low, close] (в кеше прежних версий — и
    оборот: он не нужен, но не мешает)."""
    return isinstance(r, list) and len(r) in (5, 6) and all(
        isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in r) \
        and min(r[1:5]) > 0


class Limiter:
    """Запросов к OKX — не чаще одного в interval секунд на все потоки
    (публичные свечи OKX: 20 запросов за 2 с с адреса)."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.interval
        if at > now:
            time.sleep(at - now)


class Prices:
    """Минутные свечи OKX по блокам из 100 (один запрос на блок) — кеш на
    диске по бумагам; без сети (--offline) — только кеш. В кеш навсегда —
    только ответ OKX за уже закончившийся блок: сбой сети или незаконченный
    блок — лишь на этот прогон (иначе пустой блок от сбоя остался бы навсегда).

    С пулом (pool) — блок запрашивается вместе с двумя следующими (повтор
    идёт вперёд) параллельно; частота
    — общий Limiter; сбой — до 3 попыток."""

    def __init__(self, cache: str, fetch: Fetch, pause: float, offline: bool, now_ms: int,
                 pool: ThreadPoolExecutor | None = None, limiter: Limiter | None = None) -> None:
        self.cache, self.fetch, self.offline, self.now_ms = cache, fetch, offline, now_ms
        self.pool, self.limiter = pool, limiter or Limiter(pause)
        self.pending: dict[tuple[str, int], Future[list[Any] | None]] = {}
        self.block_ms = 100 * BAR_MS   # свечи OKX, 100 на запрос
        self.blocks: dict[str, dict[int, list[list[float]]]] = {}
        self.fresh: dict[tuple[str, int], list[list[float]]] = {}
        self.dirty: set[str] = set()
        self.index: dict[tuple[str, int], dict[int, list[float]]] = {}   # свеча по времени начала — без перебора блока
        self.requests = 0
        self.errors = 0
        os.makedirs(cache, exist_ok=True)

    def _file(self, inst: str) -> str:
        return os.path.join(self.cache, f"replay_{core.safe_name(inst)}_{BAR}.json")

    def _load(self, inst: str) -> dict[int, list[list[float]]]:
        if inst not in self.blocks:
            got: dict[int, list[list[float]]] = {}
            try:
                with open(self._file(inst), encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(v, list) and str(k).isdigit():
                            got[int(k)] = [c for c in v if candle_ok(c)]  # испорченный кеш — без мусора
            except (OSError, ValueError):
                pass
            self.blocks[inst] = got
        return self.blocks[inst]

    def save(self) -> None:
        for inst in self.dirty:
            p = self._file(inst)
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                json.dump({str(k): v for k, v in self.blocks[inst].items()}, f)
            os.replace(p + ".tmp", p)
        self.dirty.clear()

    def block(self, inst: str, b: int) -> list[list[float]]:
        """Свечи блока b: [[время, open, high, low, close], …] по времени."""
        have = self._load(inst)
        end = (b + 1) * self.block_ms
        if b in have:
            return have[b]
        if (inst, b) in self.fresh:
            return self.fresh[(inst, b)]
        if self.offline:
            return []
        fut = self.pending.pop((inst, b), None)
        if fut is None:
            self.requests += 1
            rows = self._get(inst, b)
        else:
            rows = fut.result()
        self._prefetch(inst, b)
        if not isinstance(rows, list):
            self.errors += 1
        out: list[list[float]] = []
        for r in rows if isinstance(rows, list) else []:
            try:
                c = [int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])]
            except (IndexError, TypeError, ValueError):
                continue
            if b * self.block_ms <= c[0] < end and candle_ok(c):
                out.append(c)
        out.sort()
        if isinstance(rows, list) and end <= self.now_ms:
            have[b] = out
            self.dirty.add(inst)
        else:
            self.fresh[(inst, b)] = out
        return out

    def _get(self, inst: str, b: int) -> list[Any] | None:
        """Запрос блока к OKX (и из потока пула): сбой или не список — ещё
        попытка (до 3, пауза 1 и 2 с); не вышло — None."""
        for attempt in range(3):
            if attempt:
                time.sleep(attempt)
            self.limiter.wait()
            try:
                rows = self.fetch({"okx": "/api/v5/market/history-candles",
                                   "params": {"instId": inst, "bar": BAR, "after": (b + 1) * self.block_ms,
                                              "limit": 100}})
            except Exception:  # noqa: BLE001 — сеть: сбой — ещё попытка, потом блок без свечей
                rows = None
            if isinstance(rows, list):
                return rows
        return None

    def _prefetch(self, inst: str, b: int) -> None:
        """Соседние блоки — заранее, параллельно (только с пулом)."""
        if self.pool is None:
            return
        have = self.blocks.get(inst, {})
        for nb in (b + 1, b + 2):
            if nb * self.block_ms >= self.now_ms or nb in have or (inst, nb) in self.fresh \
                    or (inst, nb) in self.pending:
                continue
            self.requests += 1
            self.pending[(inst, nb)] = self.pool.submit(self._get, inst, nb)

    def candle(self, inst: str, t: int) -> list[float] | None:
        """Свеча, в которую попадает момент t."""
        b = t // self.block_ms
        idx = self.index.get((inst, b))
        if idx is None:
            idx = self.index[(inst, b)] = {int(c[0]): c for c in self.block(inst, b)}
        return idx.get(t // BAR_MS * BAR_MS)

    def candles(self, inst: str, start: int, end: int) -> Iterator[list[float]]:
        """Свечи с момента start до end — по блокам, по мере надобности."""
        b = start // self.block_ms
        while b * self.block_ms < end:
            for c in self.block(inst, b):
                if c[0] + BAR_MS > start and c[0] < end:
                    yield c
            b += 1


def instruments(fetch: Fetch, offline: bool, cache: str) -> dict[str, dict[str, Any]]:
    """Каталог USDT-SWAP OKX (публичный): контракт, шаг, минимум, шаг цены."""
    os.makedirs(cache, exist_ok=True)
    path = os.path.join(cache, "replay_instruments.json")
    got: object = None
    if not offline:
        try:
            got = fetch({"okx": "/api/v5/public/instruments", "params": {"instType": "SWAP"}})
        except Exception:  # noqa: BLE001 — нет сети — кеш
            got = None
    if isinstance(got, list) and got:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(got, f)
        os.replace(path + ".tmp", path)
    else:
        try:
            with open(path, encoding="utf-8") as f:
                got = json.load(f)
        except (OSError, ValueError):
            got = []
    return {str(r["instId"]): r for r in got if isinstance(r, dict) and str(r.get("instId", "")).endswith("-USDT-SWAP")
            and r.get("state", "live") == "live"} if isinstance(got, list) else {}


class Funding:
    """Ставки фандинга OKX (публичное API, до 3 месяцев назад) по бумаге —
    с кешем на диске; без сети — только кеш. Ставка — в момент fundingTime:
    лонг платит rate × номинал (при rate > 0), шорт получает. Кеш
    дописывается только целым проходом (сбой посреди — не в кеш, иначе
    пропуск старых ставок остался бы навсегда)."""

    def __init__(self, cache: str, fetch: Fetch, limiter: Limiter, offline: bool, since: int) -> None:
        self.cache, self.fetch, self.limiter, self.offline, self.since = cache, fetch, limiter, offline, since
        self.rates: dict[str, list[tuple[int, float]]] = {}
        os.makedirs(cache, exist_ok=True)
        self.requests = 0
        self.errors = 0

    def _file(self, inst: str) -> str:
        return os.path.join(self.cache, f"replay_funding_{core.safe_name(inst)}.json")

    def of(self, inst: str) -> list[tuple[int, float]]:
        """Ставки бумаги [(время, ставка)] по времени."""
        if inst in self.rates:
            return self.rates[inst]
        have: dict[int, float] = {}
        try:
            with open(self._file(inst), encoding="utf-8") as f:
                raw = json.load(f)
            for r in raw if isinstance(raw, list) else []:
                if isinstance(r, list) and len(r) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                              and math.isfinite(x) for x in r):
                    have[int(r[0])] = float(r[1])
        except (OSError, ValueError):
            pass
        if not self.offline:
            newest, after, whole = max(have, default=0), 0, False
            for _ in range(30):   # по 100 ставок: 30 дней почасовых — 8 запросов
                self.limiter.wait()
                self.requests += 1
                try:
                    rows = self.fetch({"okx": "/api/v5/public/funding-rate-history",
                                       "params": {"instId": inst, "limit": 100, **({"after": after} if after else {})}})
                except Exception:  # noqa: BLE001 — сеть: без новых ставок, кеш — как был
                    rows = None
                if not isinstance(rows, list):
                    self.errors += 1
                    break
                got = [x for x in (funding_row(r) for r in rows) if x is not None]
                have.update(got)
                if len(rows) < 100 or not got or min(t for t, _ in got) <= max(newest, self.since):
                    whole = True
                    break
                after = min(t for t, _ in got)
            if whole:
                with open(self._file(inst) + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(sorted([t, x] for t, x in have.items()), f)
                os.replace(self._file(inst) + ".tmp", self._file(inst))
        self.rates[inst] = sorted(have.items())
        return self.rates[inst]

    def between(self, inst: str, start: int, end: int) -> list[tuple[int, float]]:
        """Ставки с момента start (включая) до end (не включая)."""
        rows = self.of(inst)
        i = bisect.bisect_left(rows, (start, -math.inf))
        j = bisect.bisect_left(rows, (end, -math.inf))
        return rows[i:j]


def funding_row(r: object) -> tuple[int, float] | None:
    """Ставка из ответа OKX: (fundingTime, realizedRate или fundingRate); мусор
    и абсурд (больше 10 % за раз) — None."""
    if not isinstance(r, dict):
        return None
    try:
        t, x = int(r["fundingTime"]), float(r.get("realizedRate") or r["fundingRate"])
    except (KeyError, TypeError, ValueError):
        return None
    return (t, x) if t > 0 and math.isfinite(x) and abs(x) < 0.1 else None


def account(live_dir: str) -> tuple[dict[str, dict[str, Any]] | None, set[str], str]:
    """Бумаги счёта живого бота (live/catalog.json — пишет служба): на
    европейском OKX торгуются только его бессрочные XPERP — {бумага:
    параметры контракта}; на глобальном или без каталога — все USDT-SWAP
    (None). Исключённые OKX для этого счёта бумаги (live/state.json,
    blocked с permanent) — множество. И имя площадки для отчёта."""
    if not live_dir:
        return None, set(), "all"
    venue: dict[str, dict[str, Any]] | None = None
    name = "all"
    try:
        with open(os.path.join(live_dir, "catalog.json"), encoding="utf-8") as f:
            cat = json.load(f)
        xp = cat.get("xperp") if isinstance(cat, dict) else None
        if isinstance(xp, dict):
            got = {b: v for b, v in xp.items() if isinstance(b, str) and isinstance(v, dict) and isinstance(v.get("instId"), str)}
            venue, name = (got, "eea") if got else (None, "global")
    except (OSError, ValueError):
        pass
    blocked: set[str] = set()
    try:
        with open(os.path.join(live_dir, "state.json"), encoding="utf-8") as f:
            st = json.load(f)
        bl = st.get("blocked") if isinstance(st, dict) else None
        blocked = {k for k, v in bl.items() if isinstance(v, dict) and v.get("permanent") is True} \
            if isinstance(bl, dict) else set()
    except (OSError, ValueError):
        pass
    return venue, blocked, name


def account_fee(live_dir: str) -> tuple[float, float] | None:
    """Комиссии счёта OKX живого бота (live/state.json, fee_rate: тейкер,
    мейкер, % от объёма; плюс — платим); нет или мусор — None."""
    try:
        with open(os.path.join(live_dir, "state.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    fr = st.get("fee_rate") if isinstance(st, dict) else None
    if isinstance(fr, dict) and all(abs(lv.num(fr.get(k), 99.0)) < 1 for k in ("taker", "maker")):
        return lv.num(fr["taker"]), lv.num(fr["maker"])
    return None


def coin_per_contract(ins: dict[str, Any], px: float) -> float:
    """Монет в одном контракте: размер в монете — как есть, в долларах — по цене."""
    ct = lv.num(ins.get("ctVal")) * lv.num(ins.get("ctMult"), 1.0)
    return ct / px if str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT") and px > 0 else ct


@dataclass
class Trade:
    coin: str
    side: int
    entry_t: int
    exit_t: int
    entry_px: float     # цена входа — его (в единицах OKX)
    exit_px: float      # цена выхода — его; открытая — цена на конец данных
    notional: float     # $ — самая большая позиция за сделку
    pnl: float          # $ с комиссиями и фандингом
    why: str            # трейдер вышел / трейдер ликвидирован / ликвидация (наша) / открыта
    mae: float          # худший ход против нас внутри сделки, $
    wallet: str         # трейдер
    fees: float         # $ комиссий входа, подстроек и выхода (уже в pnl)
    funding: float = 0.0  # $ фандинга: плюс — заплатили, минус — получили (уже в pnl)
    td: str = "cross"     # режим маржи: cross — его капитал — наше стойло; isolated — его доля и плечо

    @property
    def open(self) -> bool:
        return self.why == "открыта"


class Replay:
    """Сделки отобранных трейдеров (как у бота сегодня), наложенные на бота
    (правило владельца 29.11.2026): каждая его новая позиция за период —
    наша, по его цене в момент его сделки; доливы, частичные закрытия и
    выход — по его ценам в моменты его сделок; у каждого трейдера — своё
    стойло (треть капитала), все его позиции — в нём, как отдельный счёт
    (ликвидация — по ценам Hyperliquid, check_slot); минус комиссии OKX и
    фандинг."""

    def __init__(self, a: argparse.Namespace, prices: Prices, instr: dict[str, dict[str, Any]],
                 progress: Callable[[dict[str, Any]], None], funding: Funding | None = None,
                 venue: dict[str, dict[str, Any]] | None = None, blocked: set[str] | None = None) -> None:
        self.a, self.px, self.instr, self.progress = a, prices, instr, progress
        self.funding = funding                       # ставки фандинга OKX
        self.venue, self.blocked = venue, blocked or set()   # бумаги счёта живого бота (account)
        self.venue_name = "all"
        self.sig = lv.Signals(a.db, keep=True)   # одно соединение с базой на проход
        self.equity = float(a.deposit)           # капитал по закрытым сделкам
        self.trades: list[Trade] = []
        self.opens: dict[tuple[str, str], dict[str, Any]] = {}   # (трейдер, бумага) → наша копия
        self.skips: defaultdict[str, int] = defaultdict(int)
        self.leaders: dict[str, list[float]] = {}   # трейдеры — как у живого бота сегодня (pick)
        self.leaders_at = 0                          # начало суток отбора
        self.slots: dict[str, dict[str, Any]] = {}   # трейдер → его стойло: cap, cash (cap + закрытые), coins
        self.hl: dict[str, float] = {}               # бумага → последняя цена Hyperliquid (сделки базы)

    def pick(self, now: int) -> None:
        """Трейдеры — как у живого бота на сутки момента now: по их сделкам за
        core.LEADER_DAYS до начала этих суток (core.pick_traders)."""
        start = now // core.DAY_MS * core.DAY_MS
        self.leaders = core.pick_traders(self.sig.leader_results(start - core.LEADER_DAYS * core.DAY_MS, start), start)
        self.leaders_at = start

    def run(self, since: int, until: int) -> None:
        """Трейдеры — как у бота на сутки until (pick); сделки базы по времени:
        у нашей копии его бумаги — его сделка (copy_event); новая позиция
        отобранного трейдера (с нуля или разворот) — наша копия по его цене
        (copy_open). Бумаги — бессрочные основной площадки и xyz (их видит
        опрос бота, lv.scanned)."""
        self.pick(until)
        con = core.open_ro(self.a.db)
        try:
            total = con.execute("SELECT COUNT(*) FROM hl_fills WHERE ts >= ? AND ts <= ?", (since, until)).fetchone()[0]
            rows = con.execute(
                "SELECT wallet, coin, dir_code, ts, start_pos_nanos, sz, side, px, leverage, account_value_nanos "
                "FROM hl_fills WHERE ts >= ? AND ts <= ? ORDER BY ts, tid", (since, until))
            done, last_note, last_save = 0, 0.0, time.time()
            while batch := rows.fetchmany(5000):
                for wallet, coin, code, ts, start, sz, side, px, lev, acct in batch:
                    done += 1
                    if not lv.scanned(str(coin)) or not lv.num(px) > 0:
                        continue   # спот и HIP-3 не из опроса бот не видит
                    self.hl[str(coin)] = lv.num(px)   # цена Hyperliquid — по сделке любого кошелька
                    was = start if start is not None else 0 if code in (core.OPEN_LONG, core.OPEN_SHORT) else None
                    after = core.position_after(was, sz, side)
                    key = (str(wallet), str(coin))
                    cur = self.opens.get(key)
                    if cur is not None and after is not None and was is not None:
                        self.copy_event(cur, after, lv.num(px), int(ts), int(was), int(code or 0))
                    if after and was is not None and (was == 0 or (was > 0) != (after > 0)) and key not in self.opens:
                        self.copy_open(key, after, lv.num(px), int(ts), lv.num(lev), int(lv.num(acct)))
                    for w in [w for w, slot in self.slots.items() if str(coin) in slot["coins"]]:
                        self.check_slot(w, int(ts))
                if time.time() - last_note > 2:
                    last_note = time.time()
                    self.progress({"stage": "повтор", "done": done, "total": total, "trades": len(self.trades),
                                   "requests": self.requests()})
                if time.time() - last_save > 60:   # кеш свечей — на диск раз в минуту (не каждые 2 с)
                    last_save = time.time()
                    self.px.save()
        finally:
            con.close()
            self.sig.close()
        for cur in list(self.opens.values()):
            self.copy_close(cur, self.px.now_ms, None, "открыта")
        self.px.save()
        self.progress({"stage": "готово", "done": total, "total": total, "trades": len(self.trades),
                       "requests": self.requests()})

    def copy_open(self, key: tuple[str, str], after: int, px: float, ts: int, lev: float, acct: int) -> None:
        """Его новая позиция → наша копия по его цене px в момент ts. Не
        отобран — не наш трейдер (не считаем); бумаги нет на OKX (или исключена), нет цены OKX, цена OKX
        дальше lv.MATCH_TOL от его (другой актив) или объём меньше минимума —
        пропуск. Размер — core.copy_size от его стойла (одно на трейдера:
        треть капитала по закрытым сделкам, когда он открыл первую позицию;
        пока у него есть открытые — то же): кросс — его капитал — наше стойло;
        изолированная — его доля и плечо (режима его маржи в базе нет —
        --margin); его капитала нет — 5 % стойла × 10×, изолированная.
        Комиссия входа — тейкера."""
        wallet, coin = key
        if wallet not in self.leaders:
            return
        base, scale = core.okx_candidate(coin)
        inst = f"{base}-USDT-SWAP"   # цены — по USDT-SWAP; на европейском счёте контракт — его XPERP (venue)
        ins = self.venue.get(base) if self.venue is not None else self.instr.get(inst)
        if not ins or inst in self.blocked or ins.get("instId") in self.blocked:
            self.skips["no_inst" if not ins else "blocked"] += 1
            return
        c = self.px.candle(inst, ts)
        if c is None:
            self.skips["no_price"] += 1
            return
        if abs(c[1] * scale / px - 1) > lv.MATCH_TOL:
            self.skips["other_asset"] += 1
            return
        side, entry = (1 if after > 0 else -1), px / scale
        slot = self.slots.get(wallet)   # его стойло — треть капитала, когда он открыл первую позицию
        cap = self.equity / lv.MAX_OPEN if slot is None else slot["cap"]
        cross = self.a.margin == "cross"
        margin, our_lev = core.copy_size(cap, abs(after) / core.NANOS * px, lev, acct / core.NANOS, cross=cross)
        if margin <= 0:
            margin, our_lev, cross = cap * lv.MARGIN_FRAC, lv.LEVERAGE, False
        sz = lv.contract_size(ins, margin * our_lev, entry)
        if sz <= 0:
            self.skips["min_size"] += 1
            return
        self.skips["entered"] += 1
        coins = float(sz) * coin_per_contract(ins, entry)
        self.opens[key] = {"wallet": wallet, "coin": coin, "inst": inst, "ins": ins, "side": side, "scale": scale,
                           "his_prev": abs(after), "his_max": abs(after), "sz": sz, "coins": coins, "avg": entry,
                           "entry_px": entry, "entry_t": ts, "last_t": ts, "fees": coins * entry * self.a.fee_taker / 100,
                           "funding": 0.0, "realized": 0.0, "mae": 0.0, "notional": coins * entry,
                           "lev": our_lev, "margin": coins * entry / our_lev, "slot_cap": cap,
                           "td": "cross" if cross else "isolated"}
        if slot is None:
            slot = self.slots[wallet] = {"cap": cap, "cash": cap, "coins": set()}
        slot["coins"].add(coin)

    def copy_event(self, cur: dict[str, Any], after: int, px: float, ts: int, was: int, code: int) -> None:
        """Его сделка по бумаге нашей копии, в момент ts по его цене px: закрыл
        всё, развернул или закрыл core.COPY_CLOSE_PCT % — выходим всем по его
        цене (его ликвидация — «трейдер ликвидирован»); долил — доливаем в
        его пропорции, пока маржа позиции меньше core.COPY_ADD_MAX её стойла;
        закрыл часть — та же доля нашего (подстройки — лимитом мейкера:
        комиссия мейкера). Он уже был без позиции или в другую сторону до
        этой сделки — его выход в базу не попал: выходим сейчас по цене
        OKX."""
        side, price = cur["side"], px / cur["scale"]
        if was == 0 or (was > 0) != (side > 0):
            c = self.px.candle(cur["inst"], ts)
            self.copy_close(cur, ts, c[1] if c is not None else price, "трейдер вышел")
            self.skips["missed_exit"] += 1
            return
        cur["his_max"] = max(cur["his_max"], abs(after))
        if after == 0 or (after > 0) != (side > 0) or core.copy_closed(after, cur["his_max"]):
            self.copy_close(cur, ts, price, "трейдер ликвидирован" if code >= core.LIQ_LONG else "трейдер вышел")
            return
        ins = cur["ins"]
        lot = lv.dec(ins.get("lotSz")) or Decimal(1)
        his, prev = abs(after), cur["his_prev"]
        target = (cur["sz"] * Decimal(his) / Decimal(prev) / lot).to_integral_value(rounding=ROUND_DOWN) * lot
        if his > prev:   # долив — пока маржа позиции меньше core.COPY_ADD_MAX её стойла
            room = max(0.0, core.COPY_ADD_MAX * cur["slot_cap"] - cur["margin"])
            target = min(target, cur["sz"] + lv.contract_size(ins, room * cur["lev"], price))
        diff = target - cur["sz"]
        min_sz = lv.dec(ins.get("minSz")) or lot
        if abs(diff) < max(lot, min_sz) or abs(diff) < cur["sz"] * Decimal(repr(lv.COPY_MIN_STEP)):
            return
        self.copy_mark(cur, ts)
        cur["his_prev"] = his
        q = float(abs(diff)) * coin_per_contract(ins, price)
        cur["fees"] += q * price * self.a.fee_maker / 100
        if diff > 0:
            cur["avg"] = (cur["coins"] * cur["avg"] + q * price) / (cur["coins"] + q)
            cur["coins"] += q
            cur["margin"] += q * price / cur["lev"]
        else:
            q = min(q, cur["coins"])
            cur["realized"] += q * side * (price - cur["avg"])
            cur["margin"] *= (cur["coins"] - q) / cur["coins"]
            cur["coins"] -= q
        cur["sz"] = target
        cur["notional"] = max(cur["notional"], cur["coins"] * cur["avg"])

    def copy_mark(self, cur: dict[str, Any], until: int) -> float:
        """Позиция с прошлой отметки до момента until: худший ход против нас
        (по минутным свечам OKX) и фандинг по ставкам OKX в эти часы.
        Возвращает цену закрытия последней свечи (нет свечей — среднюю)."""
        side, inst, start, last = cur["side"], cur["inst"], cur["last_t"], float(cur["avg"])
        for _t, _o, h, lo, cl, *_ in self.px.candles(inst, start, until):
            cur["mae"] = max(cur["mae"], cur["coins"] * side * (cur["avg"] - (lo if side > 0 else h)))
            last = cl
        for ft, rate in self.funding.between(inst, start, until) if self.funding is not None else ():
            c = self.px.candle(inst, ft)
            cur["funding"] += side * rate * cur["coins"] * (c[1] if c is not None else last)
        cur["last_t"] = until
        return last

    def check_slot(self, wallet: str, t: int) -> None:
        """Наша ликвидация в стойле трейдера wallet — как отдельный счёт, по
        последним ценам Hyperliquid его бумаг (self.hl, сделки всех кошельков
        базы; правило владельца 30.11.2026: «нас ликвидирует ровно тогда, когда
        ликвидировало бы его»). Изолированная — её маржа (минус фандинг)
        кончилась до поддерживающей MMR: закрыта по цене ликвидации. Кросс —
        стойло (с закрытыми в нём сделками) плюс итог его открытых позиций
        (частичные фиксации минус комиссии и фандинг) без маржи изолированных
        плюс ход кросс-позиций; не больше MMR их номинала — закрыты все его
        кросс-позиции по этим ценам. Другие стойла не трогает. Фандинг — к
        моменту проверки."""
        slot = self.slots[wallet]
        mine = [self.opens[(wallet, coin)] for coin in sorted(slot["coins"])]
        price: dict[str, float] = {}
        for cur in mine:
            if self.funding is not None and self.funding.between(cur["inst"], cur["last_t"], t):
                self.copy_mark(cur, t)   # фандинг — до проверки
            price[cur["coin"]] = self.hl[cur["coin"]] / cur["scale"]
        for cur in mine:
            side, coins = cur["side"], cur["coins"]
            if cur["td"] == "isolated" and coins > 0:   # 0 — шаг лота съел всю копию
                liq = (cur["avg"] - side * (cur["margin"] - cur["funding"]) / coins) / (1 - side * MMR)
                if side * (price[cur["coin"]] - liq) <= 0:
                    self.copy_close(cur, t, liq, "ликвидация")
        mine = [o for o in mine if (wallet, o["coin"]) in self.opens]
        cross = [o for o in mine if o["td"] == "cross"]
        if not cross:
            return
        eq = slot["cash"] + sum(o["realized"] - o["fees"] - o["funding"] for o in mine) \
            - sum(o["margin"] for o in mine if o["td"] == "isolated") \
            + sum(o["coins"] * o["side"] * (price[o["coin"]] - o["avg"]) for o in cross)
        if eq <= MMR * sum(o["coins"] * price[o["coin"]] for o in cross):
            for o in cross:
                self.copy_close(o, t, price[o["coin"]], "ликвидация")

    def copy_close(self, cur: dict[str, Any], t: int, px: float | None, why: str) -> None:
        """Выход в момент t по цене px (его; комиссия тейкера) или, если
        позиция осталась открытой к концу данных (px None), — по последнему
        закрытию свечи (в итог капитала не идёт). Итог — и в стойло трейдера;
        его последняя позиция закрыта — стойло свободно. Ликвидация — убыток не
        больше того, что осталось в стойле (сверх — страховой фонд OKX)."""
        side = cur["side"]
        last = self.copy_mark(cur, t)
        if px is None:
            px = last
        else:
            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100
        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"] - cur["funding"]
        slot = self.slots[cur["wallet"]]
        if why == "ликвидация":
            pnl = max(pnl, -slot["cash"])
        slot["cash"] += pnl
        slot["coins"].discard(cur["coin"])
        if not slot["coins"]:
            del self.slots[cur["wallet"]]
        self.trades.append(Trade(cur["coin"], side, cur["entry_t"], t, cur["entry_px"], px, cur["notional"], pnl,
                                 why, cur["mae"], cur["wallet"], cur["fees"], cur["funding"], cur["td"]))
        self.opens.pop((cur["wallet"], cur["coin"]), None)
        if why != "открыта":
            self.equity += pnl

    def requests(self) -> int:
        return self.px.requests + (self.funding.requests if self.funding is not None else 0)


# ── итоги ────────────────────────────────────────────────────────────────────

def stats(trades: Sequence[Trade]) -> dict[str, Any]:
    """Итоги для вкладки: просадка — с провалами внутри сделок (позиция могла
    уйти против нас глубоко, прежде чем трейдер вышел)."""
    pnl = [t.pnl for t in trades]
    wins, losses = [x for x in pnl if x > 0], [x for x in pnl if x <= 0]
    eq = peak = dd = 0.0
    run = worst = 0
    run_usd = worst_usd = 0.0
    for t in sorted(trades, key=lambda x: (x.exit_t, x.entry_t)):
        dd = max(dd, peak - (eq - t.mae))
        eq += t.pnl
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        if t.pnl <= 0:
            run, run_usd = run + 1, run_usd + t.pnl
            if run > worst or (run == worst and run_usd < worst_usd):
                worst, worst_usd = run, run_usd
        else:
            run, run_usd = 0, 0.0
    gl = -sum(losses)
    return {"trades": len(pnl), "win_pct": round(100 * len(wins) / len(pnl), 1) if pnl else 0.0,
            "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
            "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
            "pf": round(sum(wins) / gl, 3) if gl > 0 else None, "net": round(sum(pnl), 2), "max_dd": round(dd, 2),
            "fees": round(sum(t.fees for t in trades), 2),
            "worst_streak": worst, "worst_streak_usd": round(worst_usd, 2),
            "open": sum(t.open for t in trades), "unrealized": round(sum(t.pnl for t in trades if t.open), 2),
            "max_mae": round(max((t.mae for t in trades), default=0.0), 2),
            "longest_h": round(max(((t.exit_t - t.entry_t) / core.HOUR_MS for t in trades), default=0.0), 1)}


def summary(a: argparse.Namespace, rp: Replay, since: int, now: int) -> dict[str, Any]:
    trades = rp.trades
    cut = since + (now - since) * 3 // 4
    first, last = [t for t in trades if t.entry_t < cut], [t for t in trades if t.entry_t >= cut]
    st_all, st_last = stats(trades), stats(last)
    crit = {"pf_ge": 1.3, "trades_ge": 100, "max_dd_le": round(0.15 * a.deposit, 2)}  # и итог > 0
    verdict = st_all["net"] > 0 and st_last["net"] > 0 and (st_last["pf"] is None or st_last["pf"] >= crit["pf_ge"]) \
        and st_last["trades"] >= crit["trades_ge"] and st_last["max_dd"] <= crit["max_dd_le"]

    def group(key: Callable[[Trade], str]) -> list[dict[str, Any]]:
        g: dict[str, list[Trade]] = defaultdict(list)
        for t in trades:
            g[key(t)].append(t)
        return [{"key": k, **stats(v)} for k, v in sorted(g.items(), key=lambda kv: -len(kv[1]))]

    eq, curve = 0.0, []
    for t in sorted(trades, key=lambda x: (x.exit_t, x.entry_t)):
        eq += t.pnl
        curve.append([t.exit_t, round(eq, 2)])
    if len(curve) > 500:  # для графика хватит 500 точек; последняя — всегда
        curve = [*curve[::len(curve) // 500 + 1], curve[-1]]

    def row(t: Trade) -> dict[str, Any]:
        return {"coin": t.coin, "side": t.side, "entry": t.entry_t, "exit": t.exit_t,
                "px_in": t.entry_px, "px_out": t.exit_px, "usd": round(t.pnl, 2),
                "pct": round(t.pnl / t.notional * 100, 3) if t.notional else 0.0, "why": t.why,
                "mae": round(t.mae, 2), "wallet": t.wallet,
                "held_h": round((t.exit_t - t.entry_t) / core.HOUR_MS, 1)}

    return {
        "generated_at": int(time.time()),
        "verdict": verdict,
        "criteria": crit,
        "period": {"from": since, "to": now},
        # У каждого трейдера — своё стойло (slot_pct % капитала), все его позиции — в нём: margin_mode — режим
        # маржи трейдеров (кросс — его капитал — стойло), плечо — не выше leverage; доливы — до max_margin_pct
        # % стойла; комиссии OKX — вход и выход тейкера, подстройки — мейкера.
        "sizing": {"deposit": a.deposit, "deposit_end": round(rp.equity, 2), "leverage": lv.LEVERAGE,
                   "max_margin_pct": core.COPY_ADD_MAX * 100, "margin_mode": a.margin,
                   "slot_pct": round(100 / lv.MAX_OPEN, 2),
                   "fee_taker_pct": a.fee_taker, "fee_maker_pct": a.fee_maker},
        # Фандинг за все сделки, $: плюс — заплатили (уже в итогах).
        "funding": round(sum(t.funding for t in trades), 2),
        # Бумаги: как у счёта живого бота (eea — только XPERP, global — все USDT-SWAP) или все (all).
        "venue": {"name": rp.venue_name, "coins": len(rp.venue) if rp.venue is not None else len(rp.instr),
                  "blocked": len(rp.blocked)},
        "data": {"signals": sum(rp.skips.values()), "requests": rp.requests(),
                 "errors": rp.px.errors + (rp.funding.errors if rp.funding is not None else 0)},
        "full": st_all, "first": stats(first), "last": st_last,
        # Итог первой и второй половины периода: плюс в обеих — не случайность
        # одного удачного отрезка (комиссии — full.fees, итог до них — net + fees).
        "halves": halves(trades, since, now),
        "equity": curve,
        "by_coin": group(lambda t: t.coin),
        "by_exit": group(lambda t: t.why),
        # Наш итог по каждому трейдеру — кто нам нужен.
        "by_wallet": group(lambda t: t.wallet)[:50],
        "leaders": {"days": [[rp.leaders_at, len(rp.leaders)]], "last": [
            {"wallet": w, "trades": int(r[0]), "wins": int(r[1]), "pnl": round(r[2], 2), "hold_h": round(r[3] / core.HOUR_MS, 1)}
            for w, r in sorted(rp.leaders.items(), key=lambda kv: (-kv[1][1] / kv[1][0], -kv[1][0]))[:30]]},
        "skips": dict(sorted(rp.skips.items(), key=lambda kv: -kv[1])),
        "per_day": round(len(trades) / max(1.0, (now - since) / core.DAY_MS), 2),
        "trades": [row(t) for t in sorted(trades, key=lambda x: x.entry_t)[-100:]],
        # Открытые позиции модели (не дошли до выхода к концу данных — это «сейчас»).
        "active": [row(t) for t in trades if t.open],
    }


VENUES = {"eea": "как у счёта: европейский OKX, бессрочные XPERP", "global": "как у счёта: глобальный OKX, USDT-SWAP",
          "all": "все USDT-SWAP OKX"}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Бэктест: копия всех сделок отобранных трейдеров по их ценам (только чтение базы)")
    ap.add_argument("--db", default=os.environ.get("WHALE_HL_DB_FILE", "hyperliquid.db"), help="база бота (только чтение)")
    ap.add_argument("--out", default="", help="каталог отчёта")
    ap.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "whale-autotrade-cache"), help="кеш свечей")
    ap.add_argument("--offline", action="store_true", help="без сети: только кеш")
    ap.add_argument("--pause", type=float, default=0.15, help="пауза между запросами к OKX, с")
    ap.add_argument("--max-mem-mb", type=int, default=1200, help="предел памяти, МБ (0 — без предела)")
    ap.add_argument("--since-days", type=int, default=30, help="сколько последних дней повторить")
    ap.add_argument("--deposit", type=float, default=1000, help="капитал на начало, $")
    ap.add_argument("--live-dir", default="", help="каталог живого бота: бумаги и комиссии его счёта OKX")
    ap.add_argument("--margin", choices=("cross", "isolated"), default="cross",
                    help="режим маржи трейдеров (в базе его нет): cross — по умолчанию у Hyperliquid, его капитал — "
                         "наше стойло; isolated — его доля капитала и плечо")
    ap.add_argument("--now", type=int, default=None, help="повтор на этот момент, мс UTC (нет — сейчас): воспроизводимый прогон")
    ap.add_argument("--fee-taker", type=float, default=None,
                    help="комиссия тейкера OKX (вход и выход), %% (нет — как у счёта живого бота, иначе 0,05)")
    ap.add_argument("--fee-maker", type=float, default=None,
                    help="комиссия мейкера OKX (доливы и частичные закрытия лимитом), %% (нет — как у счёта, иначе 0,02)")
    return ap


def halves(trades: Sequence[Trade], since: int, now: int) -> list[float]:
    """Итог первой и второй половины периода (по времени входа): плюс в
    обеих — не случайность одного удачного отрезка."""
    mid = since + (now - since) // 2
    return [round(sum((t.pnl for t in trades if t.entry_t < mid), 0.0), 2),
            round(sum((t.pnl for t in trades if t.entry_t >= mid), 0.0), 2)]


def run(a: argparse.Namespace, fetch: Fetch | None = None, now_ms: int | None = None) -> dict[str, Any]:
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    os.makedirs(a.out, exist_ok=True)

    def progress(p: dict[str, Any]) -> None:
        tmp = os.path.join(a.out, "progress.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({**p, "at": int(time.time())}, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(a.out, "progress.json"))

    progress({"stage": "каталог OKX", "done": 0, "total": 0, "trades": 0, "requests": 0})
    f = fetch or okx_fetch
    # Свечи — до 4 запросов сразу, общая частота — не чаще раза в --pause.
    pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="okx")
    limiter = Limiter(a.pause)
    prices = Prices(a.cache, f, a.pause, a.offline, now, pool=pool, limiter=limiter)
    since = now - a.since_days * core.DAY_MS
    instr = instruments(f, a.offline, a.cache)
    venue, blocked, venue_name = account(a.live_dir)
    fee = account_fee(a.live_dir) if a.live_dir else None
    src = "задано" if a.fee_taker is not None else "как у счёта OKX" if fee else "оценка"
    a.fee_taker = a.fee_taker if a.fee_taker is not None else fee[0] if fee else 0.05
    a.fee_maker = a.fee_maker if a.fee_maker is not None else fee[1] if fee else 0.02
    rp = Replay(a, prices, instr, progress, funding=Funding(a.cache, f, limiter, a.offline, since),
                venue=venue, blocked=blocked)
    rp.venue_name = venue_name
    try:
        rp.run(since, now)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    s = summary(a, rp, since, now)

    def fmt(ms: float) -> str:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def line(st: dict[str, Any]) -> str:
        return (f"сделок {st['trades']}, в плюс {st['win_pct']} %, итог {st['net']:+.2f} $, PF {st['pf']}, "
                f"просадка {st['max_dd']:.2f} $, открыто {st['open']}")

    text = "\n".join([
        "Бэктест: сделки отобранных трейдеров, наложенные на бота",
        f"Период: {fmt(since)} — {fmt(now)}; капитал {a.deposit:.2f} $ → {rp.equity:.2f} $ (закрытые сделки); "
        f"трейдеры — как у бота сегодня, {len(rp.leaders)} (за 30 дней до суток: {core.TRADER_MIN_TRADES}–{core.TRADER_MAX_TRADES} закрытий, "
        f"винрейт {core.TRADER_WINRATE} %, позиции не дольше {core.TRADER_MAX_HOLD_MS // core.DAY_MS} дней, торгуют от "
        f"{core.TRADER_MIN_AGE_DAYS} дней в {core.TRADER_MIN_DAYS} разных днях, без ликвидаций, плюсы ≥ "
        f"{core.TRADER_MIN_PF:g} × минусы); каждая его новая позиция — наша, по его цене в момент его сделки, "
        f"у каждого трейдера — своё стойло (треть капитала), все его позиции — в нём; маржа — "
        f"{'кросс: его капитал — наше стойло' if a.margin == 'cross' else 'изолированная: его доля капитала от стойла'} "
        f"(плечо не выше {lv.LEVERAGE}×); доливы (пока маржа меньше {core.COPY_ADD_MAX * 100:g} % стойла) и "
        f"частичные закрытия — по его ценам, закрыл {core.COPY_CLOSE_PCT} % — закрываем всё по его цене; "
        f"наша ликвидация — стойло как отдельный счёт, по ценам Hyperliquid (поддерживающая маржа {MMR * 100:g} %)",
        f"Бумаги — {VENUES[venue_name]} ({s['venue']['coins']}, исключено OKX — {s['venue']['blocked']}); "
        f"комиссии OKX {a.fee_taker} / {a.fee_maker} % ({src}); фандинг — {s['funding']:+.2f} $",
        "Весь период: " + line(s["full"]) + f"; комиссии {s['full']['fees']:.2f} $ "
        f"(до них {s['full']['net'] + s['full']['fees']:+.2f} $); половины периода: "
        f"{s['halves'][0]:+.2f} / {s['halves'][1]:+.2f} $",
        "Первые 3/4: " + line(s["first"]),
        "Последняя 1/4: " + line(s["last"]),
        "Сигналы: " + ", ".join(f"{k} — {v}" for k, v in s["skips"].items()),
        f"Запросов к OKX: {rp.requests()}" + (f", сбоев: {s['data']['errors']}" if s["data"]["errors"] else ""),
        "",
        "Сделки:",
        *(f"  {fmt(t.entry_t)} {t.coin} {'лонг' if t.side > 0 else 'шорт'} {t.entry_px:.6g} → {t.exit_px:.6g} "
          f"{t.why} {t.pnl:+.2f} $, {(t.exit_t - t.entry_t) / core.HOUR_MS:.1f} ч, трейдер {t.wallet}" for t in rp.trades),
    ]) + "\n"
    with open(os.path.join(a.out, "report.txt"), "w", encoding="utf-8") as fh:
        fh.write(text)
    tmp = os.path.join(a.out, "summary.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(s, fh, ensure_ascii=False)
    os.replace(tmp, os.path.join(a.out, "summary.json"))
    return {"summary": s, "text": text, "trades": rp.trades, "skips": dict(rp.skips)}


def main(argv: Sequence[str] | None = None) -> int:
    a = parser().parse_args(argv)
    if not a.out:
        a.out = tempfile.mkdtemp(prefix="autotrade-replay-")
    core.limit_memory(a.max_mem_mb)
    try:
        r = run(a, now_ms=a.now)
    except (MemoryError, SystemError, sqlite3.Error) as e:
        if not core.out_of_memory(e, a.max_mem_mb > 0):
            raise
        sys.stderr.write(f"бэктест: не хватило предела памяти {a.max_mem_mb} МБ — остановлен сам, сервер не тронут "
                         f"({type(e).__name__}). Уменьшите --since-days.\n")
        return 3
    sys.stdout.write(r["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
