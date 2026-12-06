#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест: сделки отобранных трейдеров из базы бота, наложенные на нашу
модель (правило владельца 30.11.2026: «просто возьми сделки с базы и наложи
на нашу модель, как будто мы всегда зашли, всегда тейкались и выходили») —
только чтение базы.

- трейдеры — те же, что у живого бота сегодня (core.pick_traders по их
  сделкам за 30 дней до начала текущих суток, UTC, и сохранённые —
  lv.kept_rows по сделкам счетов бота); за период — все их сделки;
- каждая новая позиция отобранного трейдера (с нуля или разворот) — наша,
  по его цене в момент его сделки; бумаги — бессрочные основной площадки и
  xyz (их видит опрос живого бота, lv.scanned); кроме неликвидной крипты,
  как у бота: оборот OKX за прошлые сутки UTC меньше core.MIN_VOLUME_USD
  (Volumes; монеты нет на OKX — оборота нет), а вход — не больше
  core.volume_cap оборота (больше — урезаем);
- у каждого трейдера — своё стойло (треть капитала по закрытым сделкам, когда
  он открыл первую позицию; «одно стойло на трейдера»): все его позиции — в
  нём, в тех же пропорциях к его капиталу, вместе — не больше стойла:
  кросс — его капитал — половина стойла (вторая — запас против
  ликвидации), плечо 10; изолированная — его доля капитала, но не больше
  половины стойла, и его плечо, но не выше 5× (core.copy_size; режима его
  маржи в базе нет — --margin, по умолчанию кросс);
- его доливы и частичные закрытия — сразу, по его цене, точно в его пропорции
  (доливы — пока маржа позиции меньше половины её стойла); закрыл всё,
  развернул или закрыл 90 % — закрываем всё по его цене (его ликвидация —
  «трейдер ликвидирован»); его выход не попал в базу (следующая его сделка —
  уже с нуля) — выходим на ней по её цене; своей ликвидации и стопов нет —
  выходим с ним; стоп-кран, как у бота: убыток его кросс-копий больше его
  полной ликвидации (core.brake_limit) — выходим по ценам Hyperliquid;
- каждая наша сделка — тейкер (комиссия OKX как у счёта живого бота, если
  известна); фандинг — по истории ставок OKX (бумаги нет на OKX — без
  фандинга); провал внутри сделки и цена на конец данных — по ценам
  Hyperliquid из сделок всех кошельков базы.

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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autotrade_core as core
import autotrade_live as lv

Fetch = Callable[[dict[str, Any]], object]


def okx_fetch(body: dict[str, Any]) -> object:
    return core.okx_public(str(body["okx"]), body.get("params") or {})


class Limiter:
    """Запросов к OKX — не чаще одного в interval секунд (публичное API OKX:
    20 запросов за 2 с с адреса)."""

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


def instruments(fetch: Fetch, offline: bool, cache: str) -> dict[str, dict[str, Any]]:
    """Каталог USDT-SWAP OKX (публичный): у каких бумаг есть фандинг OKX."""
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


class Volumes:
    """Оборот монеты на OKX за сутки UTC в $ — дневные свечи
    (/market/history-candles, 1Dutc; volCcyQuote — в USDT), только
    закрытые сутки; кеш на диске, без сети — только кеш. Неликвидная
    крипта (core.MIN_VOLUME_USD) — не входим, как бот: бот смотрит оборот за
    последние 24 часа, бэктест — за прошлые сутки UTC. Кеш дописывается
    только целым проходом."""

    def __init__(self, cache: str, fetch: Fetch, limiter: Limiter, offline: bool, since: int) -> None:
        self.cache, self.fetch, self.limiter, self.offline, self.since = cache, fetch, limiter, offline, since
        self.days: dict[str, dict[int, float]] = {}
        os.makedirs(cache, exist_ok=True)
        self.requests = 0
        self.errors = 0

    def _file(self, inst: str) -> str:
        return os.path.join(self.cache, f"replay_volume_{core.safe_name(inst)}.json")

    def of(self, inst: str) -> dict[int, float]:
        """Обороты бумаги {начало суток UTC, мс: $}."""
        if inst in self.days:
            return self.days[inst]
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
            for _ in range(10):   # по 100 суток: 30 дней — один запрос
                self.limiter.wait()
                self.requests += 1
                try:
                    rows = self.fetch({"okx": "/api/v5/market/history-candles",
                                       "params": {"instId": inst, "bar": "1Dutc", "limit": 100,
                                                  **({"after": after} if after else {})}})
                except Exception:  # noqa: BLE001 — сеть: без новых оборотов, кеш — как был
                    rows = None
                if not isinstance(rows, list):
                    self.errors += 1
                    break
                got = [x for x in (volume_row(r) for r in rows) if x is not None]
                have.update(got)
                if len(rows) < 100 or not got or min(t for t, _ in got) <= max(newest, self.since - core.DAY_MS):
                    whole = True
                    break
                after = min(t for t, _ in got)
            if whole:
                with open(self._file(inst) + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(sorted([t, x] for t, x in have.items()), f)
                os.replace(self._file(inst) + ".tmp", self._file(inst))
        self.days[inst] = have
        return have

    def day_before(self, inst: str, ts: int) -> float:
        """Оборот прошлых суток UTC до момента ts ($); нет данных — 0."""
        return self.of(inst).get(ts // core.DAY_MS * core.DAY_MS - core.DAY_MS, 0.0)


def volume_row(r: object) -> tuple[int, float] | None:
    """Дневная свеча OKX [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]:
    (начало суток, оборот $); незакрытая, мусор, отрицательное — None."""
    if not isinstance(r, list) or len(r) < 9 or r[8] != "1":
        return None
    try:
        t, x = int(r[0]), float(r[7])
    except (TypeError, ValueError):
        return None
    return (t, x) if t > 0 and math.isfinite(x) and x >= 0 else None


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


@dataclass
class Trade:
    coin: str
    side: int
    entry_t: int
    exit_t: int
    entry_px: float     # цена входа — его (Hyperliquid)
    exit_px: float      # цена выхода — его; открытая — последняя цена Hyperliquid на конец данных
    notional: float     # $ — самая большая позиция за сделку
    pnl: float          # $ с комиссиями и фандингом
    why: str            # трейдер вышел / трейдер ликвидирован / открыта
    mae: float          # худший ход против нас внутри сделки, $
    wallet: str         # трейдер
    fees: float         # $ комиссий входа, подстроек и выхода (уже в pnl)
    funding: float = 0.0  # $ фандинга: плюс — заплатили, минус — получили (уже в pnl)
    td: str = "cross"     # режим маржи: cross — его капитал — половина стойла; isolated — его доля и плечо

    @property
    def open(self) -> bool:
        return self.why == "открыта"


class Replay:
    """Сделки отобранных трейдеров (как у бота сегодня) из базы, наложенные на
    нашу модель: каждая его новая позиция за период — наша, по его цене в
    момент его сделки; доливы, частичные закрытия и выход — по его ценам в
    моменты его сделок, каждая — тейкером; у каждого трейдера — своё стойло
    (треть капитала), все его позиции — в нём; неликвидную крипту не берём;
    выходим с ним (и по стоп-крану на кроссе); минус комиссии OKX и фандинг."""

    def __init__(self, a: argparse.Namespace, progress: Callable[[dict[str, Any]], None],
                 funding: Funding | None = None, instr: dict[str, dict[str, Any]] | None = None,
                 volumes: Volumes | None = None) -> None:
        self.a, self.progress = a, progress
        self.funding = funding                       # ставки фандинга OKX
        self.volumes = volumes                       # обороты OKX по суткам (неликвидная крипта — не входим)
        self.instr = instr or {}                     # бессрочные OKX (USDT-SWAP) — у каких есть фандинг
        self.sig = lv.Signals(a.db, keep=True)   # одно соединение с базой на проход
        self.equity = float(a.deposit)           # капитал по закрытым сделкам
        self.trades: list[Trade] = []
        self.opens: dict[tuple[str, str], dict[str, Any]] = {}   # (трейдер, бумага) → наша копия
        self.by_coin: defaultdict[str, set[str]] = defaultdict(set)   # бумага → трейдеры с нашей копией
        self.slots: dict[str, dict[str, Any]] = {}   # трейдер → его стойло: cap $, coins — бумаги копий
        self.hl: dict[str, float] = {}               # бумага → последняя цена Hyperliquid (сделки базы)
        self.skips: defaultdict[str, int] = defaultdict(int)
        self.capped = 0                              # входов, урезанных до доли суточного оборота монеты
        self.leaders: dict[str, list[float]] = {}   # трейдеры суток — как у живого бота в те сутки (pick)
        self.leaders_at = -1                         # начало суток отбора
        self.days: list[list[int]] = []              # [начало суток, отобрано] — по суткам периода
        self.now = 0                                 # конец данных

    def pick(self, now: int) -> None:
        """Трейдеры — как у живого бота на сутки момента now: по их сделкам за
        core.LEADER_DAYS до начала этих суток (core.pick_traders) — только
        прошлое: отбор по тому же отрезку, что повторяем, — взгляд в будущее
        (трейдер попал бы в отбор именно этими сделками, итог — хороший по
        построению). Забаненные владельцем до этих суток — нет; сохранённые
        владельцем до этих суток — тоже, мимо фильтров."""
        start = now // core.DAY_MS * core.DAY_MS
        self.leaders = core.pick_traders(self.sig.leader_results(start - core.LEADER_DAYS * core.DAY_MS, start), start)
        if self.a.live_dir:   # забаненные — нет; сохранённые трейдеры бота — тоже, мимо фильтров
            home = os.path.dirname(os.path.abspath(self.a.live_dir))
            ban = lv.banned(home, until=start)
            self.leaders = {w: r for w, r in self.leaders.items() if w not in ban}
            for w, r in lv.kept_rows(home, until=start).items():
                self.leaders.setdefault(w, [float(r["trades"]), float(r["wins"]), r["pnl"], 0.0])
        self.leaders_at = start
        self.days.append([start, len(self.leaders)])

    def run(self, since: int, until: int) -> None:
        """Трейдеры — на каждые сутки, как у бота в те сутки (pick); сделки базы по времени:
        каждая — цена Hyperliquid своей бумаги (наши копии этой бумаги —
        copy_mark); у нашей копии его бумаги — его сделка (copy_event); новая
        позиция отобранного трейдера (с нуля или разворот) — наша копия по его
        цене (copy_open). Бумаги — бессрочные основной площадки и xyz (их
        видит опрос бота, lv.scanned)."""
        self.pick(since)
        self.now = until
        con = core.open_ro(self.a.db)
        try:
            total = con.execute("SELECT COUNT(*) FROM hl_fills WHERE ts >= ? AND ts <= ?", (since, until)).fetchone()[0]
            rows = con.execute(
                "SELECT wallet, coin, dir_code, ts, start_pos_nanos, sz, side, px, leverage, account_value_nanos "
                "FROM hl_fills WHERE ts >= ? AND ts <= ? ORDER BY ts, tid", (since, until))
            done, last_note = 0, 0.0
            while batch := rows.fetchmany(5000):
                for wallet, coin, code, ts, start, sz, side, px, lev, acct in batch:
                    done += 1
                    name, price, t = str(coin), lv.num(px), int(ts)
                    if t - self.leaders_at >= core.DAY_MS:
                        self.pick(t)   # новые сутки — новый отбор (по 30 дням до них)
                    if not lv.scanned(name) or not price > 0:
                        continue   # спот и HIP-3 не из опроса бот не видит
                    self.hl[name] = price   # цена Hyperliquid — по сделке любого кошелька
                    for w in self.by_coin.get(name, ()):
                        self.copy_mark(self.opens[(w, name)], t)
                    for w in list(self.by_coin.get(name, ())):
                        self.copy_brake(w, t)
                    was = start if start is not None else 0 if code in (core.OPEN_LONG, core.OPEN_SHORT) else None
                    after = core.position_after(was, sz, side)
                    if after is None or was is None:
                        continue
                    key = (str(wallet), name)
                    cur = self.opens.get(key)
                    if cur is not None:
                        self.copy_event(cur, after, price, t, int(was), int(code or 0))
                    if after != 0 and (was == 0 or (was > 0) != (after > 0)) and key not in self.opens:
                        self.copy_open(key, after, price, t, lv.num(lev), int(lv.num(acct)))
                if time.time() - last_note > 2:
                    last_note = time.time()
                    self.progress({"stage": "повтор", "done": done, "total": total, "trades": len(self.trades),
                                   "requests": self.requests()})
        finally:
            con.close()
            self.sig.close()
        for cur in list(self.opens.values()):
            self.copy_close(cur, until, None, "открыта")
        self.progress({"stage": "готово", "done": total, "total": total, "trades": len(self.trades),
                       "requests": self.requests()})

    def copy_open(self, key: tuple[str, str], after: int, px: float, ts: int, lev: float, acct: int) -> None:
        """Его новая позиция → наша копия (кроме неликвидной крипты): по его цене px в момент ts,
        тейкером. Не отобран — не наш трейдер (не считаем). Размер —
        core.copy_size от его стойла (одно на трейдера: треть капитала по
        закрытым сделкам, когда он открыл первую позицию; пока у него есть
        наши копии — то же; все его позиции вместе — не больше стойла): кросс
        — его капитал — половина стойла; изолированная — его доля (до половины
        стойла) и плечо (до 5×; режима его маржи в базе нет — --margin); его
        капитала нет — 5 % стойла × 5×, изолированная. Объём — точно, без
        шага лота."""
        wallet, coin = key
        if wallet not in self.leaders and wallet not in self.slots:
            return   # не отобран в эти сутки и наших копий его нет (есть — его новые позиции в его стойло, как у бота)
        vol = math.inf   # оборот неизвестен (без данных) — без предела
        if self.volumes is not None and core.is_crypto(coin):
            # Неликвидная крипта — как бот, не входим: оборот OKX за прошлые
            # сутки меньше core.MIN_VOLUME_USD; монеты нет в каталоге OKX — у
            # неё нет оборота на OKX (и не спрашиваем).
            swap = f"{core.okx_candidate(coin)[0]}-USDT-SWAP"
            vol = self.volumes.day_before(swap, ts) if not self.instr or swap in self.instr else 0.0
            if vol < core.MIN_VOLUME_USD:
                self.skips["illiquid"] += 1
                return
        slot = self.slots.get(wallet)
        cap = self.equity / lv.MAX_OPEN if slot is None else slot["cap"]
        cross = self.a.margin == "cross"
        margin, our_lev = core.copy_size(cap, abs(after) / core.NANOS * px, lev, acct / core.NANOS, cross=cross)
        if margin <= 0:
            margin, our_lev, cross = cap * lv.MARGIN_FRAC, core.ISO_MAX_LEV, False
        if slot is not None:   # его стойло: все его позиции вместе — не больше стойла (как у бота)
            room = cap - sum(self.opens[(wallet, c)]["margin"] for c in slot["coins"])
            if room <= 0:
                self.skips["slot_full"] += 1
                return
            margin = min(margin, room)
        if margin * our_lev > core.volume_cap(vol):   # вход — не больше доли суточного оборота (как у бота)
            margin = core.volume_cap(vol) / our_lev
            self.capped += 1
        if not margin > 0:
            self.skips["no_equity"] += 1   # капитала не осталось
            return
        self.skips["entered"] += 1
        side, coins = (1 if after > 0 else -1), margin * our_lev / px
        inst = f"{core.okx_candidate(coin)[0]}-USDT-SWAP"
        self.opens[key] = {"wallet": wallet, "coin": coin, "inst": inst if inst in self.instr else "", "side": side,
                           "his_prev": abs(after), "his_max": abs(after), "coins": coins, "avg": px, "entry_px": px,
                           "entry_t": ts, "last_t": ts, "fees": coins * px * self.a.fee_taker / 100,
                           "funding": 0.0, "realized": 0.0, "mae": 0.0, "notional": coins * px,
                           "lev": our_lev, "margin": margin, "slot_cap": cap, "td": "cross" if cross else "isolated"}
        self.by_coin[coin].add(wallet)
        if slot is None:
            slot = self.slots[wallet] = {"cap": cap, "coins": set()}
        slot["coins"].add(coin)

    def copy_event(self, cur: dict[str, Any], after: int, px: float, ts: int, was: int, code: int) -> None:
        """Его сделка по бумаге нашей копии, в момент ts по его цене px
        (тейкером): закрыл всё, развернул или закрыл core.COPY_CLOSE_PCT % —
        выходим всем (его ликвидация — «трейдер ликвидирован»); долил —
        доливаем точно в его пропорции, пока маржа позиции меньше
        core.copy_add_max её стойла (половины), а все его позиции вместе — не
        больше стойла (как slot_room у бота);
        закрыл часть — та же доля нашего. Он уже
        был без позиции или в другую сторону до этой сделки — его выход в
        базу не попал: выходим сейчас по этой цене."""
        side = cur["side"]
        if was == 0 or (was > 0) != (side > 0):
            self.copy_close(cur, ts, px, "трейдер вышел")
            self.skips["missed_exit"] += 1
            return
        cur["his_max"] = max(cur["his_max"], abs(after))
        if after == 0 or (after > 0) != (side > 0) or core.copy_closed(after, cur["his_max"]):
            self.copy_close(cur, ts, px, "трейдер ликвидирован" if code >= core.LIQ_LONG else "трейдер вышел")
            return
        his, prev = abs(after), cur["his_prev"]
        cur["his_prev"] = his
        target = cur["coins"] * his / prev
        if his > prev:   # долив — пока маржа позиции меньше core.copy_add_max её стойла и всё стойло — не больше стойла
            used = sum(self.opens[(cur["wallet"], c)]["margin"] for c in self.slots[cur["wallet"]]["coins"])
            room = max(0.0, min(core.copy_add_max(cur["td"] == "cross") * cur["slot_cap"] - cur["margin"],
                                cur["slot_cap"] - used))
            target = min(target, cur["coins"] + room * cur["lev"] / px)
        q = abs(target - cur["coins"])
        if q <= 0:
            return
        cur["fees"] += q * px * self.a.fee_taker / 100
        if target > cur["coins"]:
            cur["avg"] = (cur["coins"] * cur["avg"] + q * px) / (cur["coins"] + q)
            cur["coins"] += q
            cur["margin"] += q * px / cur["lev"]
        else:
            cur["realized"] += q * side * (px - cur["avg"])
            cur["margin"] *= target / cur["coins"]
            cur["coins"] = target
        cur["notional"] = max(cur["notional"], cur["coins"] * cur["avg"])

    def copy_mark(self, cur: dict[str, Any], until: int) -> None:
        """Позиция с прошлой отметки до момента until по последней цене
        Hyperliquid её бумаги: худший ход против нас и фандинг по ставкам OKX
        в эти часы (по этой цене)."""
        px = self.hl[cur["coin"]]
        cur["mae"] = max(cur["mae"], cur["coins"] * cur["side"] * (cur["avg"] - px))
        if self.funding is not None and cur["inst"]:
            for _ft, rate in self.funding.between(cur["inst"], cur["last_t"], until):
                cur["funding"] += cur["side"] * rate * cur["coins"] * px
        cur["last_t"] = until

    def copy_brake(self, wallet: str, t: int) -> None:
        """Стоп-кран, как у бота: убыток всех наших кросс-копий трейдера по
        последним ценам Hyperliquid больше core.brake_limit его стойла —
        закрываем их по этим ценам («стоп-кран»)."""
        cross = [c for (w, _), c in self.opens.items() if w == wallet and c["td"] == "cross"]
        if not cross:
            return
        loss = -sum(c["coins"] * c["side"] * (self.hl[c["coin"]] - c["avg"]) for c in cross)
        if loss > core.brake_limit(cross[0]["slot_cap"]):
            for c in cross:
                self.copy_close(c, t, self.hl[c["coin"]], "стоп-кран")

    def copy_close(self, cur: dict[str, Any], t: int, px: float | None, why: str) -> None:
        """Выход в момент t по цене px (его; тейкером) или, если позиция
        осталась открытой к концу данных (px None), — по последней цене
        Hyperliquid (в итог капитала не идёт). Его последняя копия закрыта —
        стойло свободно."""
        side, coin, wallet = cur["side"], cur["coin"], cur["wallet"]
        self.copy_mark(cur, t)
        if px is None:
            px = self.hl[coin]
        else:
            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100
        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"] - cur["funding"]
        self.trades.append(Trade(coin, side, cur["entry_t"], t, cur["entry_px"], px,
                                 cur["notional"], pnl, why, cur["mae"], wallet, cur["fees"], cur["funding"], cur["td"]))
        self.opens.pop((wallet, coin), None)
        self.by_coin[coin].discard(wallet)
        slot = self.slots[wallet]
        slot["coins"].discard(coin)
        if not slot["coins"]:
            del self.slots[wallet]
        if why != "открыта":
            self.equity += pnl

    def requests(self) -> int:
        return (self.funding.requests if self.funding is not None else 0) \
            + (self.volumes.requests if self.volumes is not None else 0)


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
        # маржи трейдеров (кросс — его капитал — половина стойла), плечо — не выше leverage; доливы — до max_margin_pct
        # % стойла; каждая наша сделка — тейкер (fee_taker_pct % за сторону).
        "sizing": {"deposit": a.deposit, "deposit_end": round(rp.equity, 2),
                   "leverage": lv.LEVERAGE if a.margin == "cross" else core.ISO_MAX_LEV,
                   "max_margin_pct": core.copy_add_max(a.margin == "cross") * 100, "margin_mode": a.margin,
                   "slot_pct": round(100 / lv.MAX_OPEN, 2),
                   "fee_taker_pct": a.fee_taker},
        # Фандинг за все сделки, $: плюс — заплатили (уже в итогах).
        "funding": round(sum(t.funding for t in trades), 2),
        # Сигналы — его новые позиции; запросы к OKX и сбои — ставки фандинга и обороты.
        "data": {"signals": sum(rp.skips.values()), "requests": rp.requests(),
                 "errors": (rp.funding.errors if rp.funding is not None else 0)
                 + (rp.volumes.errors if rp.volumes is not None else 0)},
        "full": st_all, "first": stats(first), "last": st_last,
        # Итог первой и второй половины периода: плюс в обеих — не случайность
        # одного удачного отрезка (комиссии — full.fees, итог до них — net + fees).
        "halves": halves(trades, since, now),
        "equity": curve,
        "by_coin": group(lambda t: t.coin),
        "by_exit": group(lambda t: t.why),
        # Наш итог по каждому трейдеру — кто нам нужен.
        "by_wallet": group(lambda t: t.wallet)[:50],
        "leaders": {"days": rp.days, "last": [
            {"wallet": w, "trades": int(r[0]), "wins": int(r[1]), "pnl": round(r[2], 2), "hold_h": round(r[3] / core.HOUR_MS, 1)}
            for w, r in sorted(rp.leaders.items(), key=lambda kv: (-kv[1][1] / kv[1][0], -kv[1][0]))[:30]]},
        "skips": dict(sorted(rp.skips.items(), key=lambda kv: -kv[1])),
        "per_day": round(len(trades) / max(1.0, (now - since) / core.DAY_MS), 2),
        "trades": [row(t) for t in sorted(trades, key=lambda x: x.entry_t)[-100:]],
        # Открытые позиции модели (не дошли до выхода к концу данных — это «сейчас»).
        "active": [row(t) for t in trades if t.open],
    }


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Бэктест: сделки отобранных трейдеров из базы на нашей модели (только чтение базы)")
    ap.add_argument("--db", default=os.environ.get("WHALE_HL_DB_FILE", "hyperliquid.db"), help="база бота (только чтение)")
    ap.add_argument("--out", default="", help="каталог отчёта")
    ap.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "whale-autotrade-cache"), help="кеш каталога и ставок фандинга OKX")
    ap.add_argument("--offline", action="store_true", help="без сети: только кеш")
    ap.add_argument("--pause", type=float, default=0.15, help="пауза между запросами к OKX, с")
    ap.add_argument("--max-mem-mb", type=int, default=1200, help="предел памяти, МБ (0 — без предела)")
    ap.add_argument("--since-days", type=int, default=30, help="сколько последних дней повторить")
    ap.add_argument("--deposit", type=float, default=1000, help="капитал на начало, $")
    ap.add_argument("--live-dir", default="", help="каталог живого бота: комиссия его счёта OKX")
    ap.add_argument("--margin", choices=("cross", "isolated"), default="cross",
                    help="режим маржи трейдеров (в базе его нет): cross — по умолчанию у Hyperliquid, его капитал — "
                         "половина стойла; isolated — его доля капитала и плечо")
    ap.add_argument("--now", type=int, default=None, help="повтор на этот момент, мс UTC (нет — сейчас): воспроизводимый прогон")
    ap.add_argument("--okx-budget", default="", help="общий учёт запросов OKX сервера (служба: торговле — в первую очередь)")
    ap.add_argument("--nice", type=int, default=0, help="понизить приоритет процесса на столько (служба — 19)")
    ap.add_argument("--fee-taker", type=float, default=None,
                    help="комиссия тейкера OKX (каждая наша сделка), %% (нет — как у счёта живого бота, иначе 0,05)")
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
    since = now - a.since_days * core.DAY_MS
    fee = account_fee(a.live_dir) if a.live_dir else None
    src = "задано" if a.fee_taker is not None else "как у счёта OKX" if fee else "оценка"
    a.fee_taker = a.fee_taker if a.fee_taker is not None else fee[0] if fee else 0.05
    limiter = Limiter(a.pause)
    rp = Replay(a, progress, funding=Funding(a.cache, f, limiter, a.offline, since),
                instr=instruments(f, a.offline, a.cache), volumes=Volumes(a.cache, f, limiter, a.offline, since))
    rp.run(since, now)
    s = summary(a, rp, since, now)

    def fmt(ms: float) -> str:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def line(st: dict[str, Any]) -> str:
        return (f"сделок {st['trades']}, в плюс {st['win_pct']} %, итог {st['net']:+.2f} $, PF {st['pf']}, "
                f"просадка {st['max_dd']:.2f} $, открыто {st['open']}")

    text = "\n".join([
        "Бэктест: сделки отобранных трейдеров, наложенные на бота",
        f"Период: {fmt(since)} — {fmt(now)}; капитал {a.deposit:.2f} $ → {rp.equity:.2f} $ (закрытые сделки); "
        f"трейдеры — на каждые сутки, как у бота: по их сделкам за {core.LEADER_DAYS} дней до этих суток, без будущего "
        f"(в последние сутки — {len(rp.leaders)}; правила: "
        + "; ".join(name for name, _, _ in core.trader_rules(rp.leaders_at))
        + "); каждая его новая позиция — наша (кроме неликвидной крипты), по его цене в момент его сделки, "
        f"у каждого трейдера — своё стойло (треть капитала), все его позиции — в нём; маржа — "
        f"{'кросс: его капитал — половина стойла (вторая — запас)' if a.margin == 'cross' else 'изолированная: его доля капитала от стойла'} "
        f"(плечо не выше {lv.LEVERAGE if a.margin == 'cross' else core.ISO_MAX_LEV}×); доливы (пока маржа меньше "
        f"{core.copy_add_max(a.margin == 'cross') * 100:g} % стойла) и "
        f"частичные закрытия — по его ценам, закрыл {core.COPY_CLOSE_PCT} % — закрываем всё по его цене; "
        f"выходим с ним; стоп-кран — убыток его кросс-копий больше половины стойла + "
        f"{core.BRAKE_TOL * 100:g} % (его полная ликвидация): зеркало сломано — выходим",
        f"Бумаги — все бессрочные Hyperliquid из опроса бота (основная площадка и xyz; крипта — только с оборотом "
        f"OKX за прошлые сутки от {core.MIN_VOLUME_USD / 1e6:g} млн $); каждая сделка — тейкер, "
        f"комиссия OKX {a.fee_taker} % ({src}); фандинг OKX — {s['funding']:+.2f} $",
        "Весь период: " + line(s["full"]) + f"; комиссии {s['full']['fees']:.2f} $ "
        f"(до них {s['full']['net'] + s['full']['fees']:+.2f} $); половины периода: "
        f"{s['halves'][0]:+.2f} / {s['halves'][1]:+.2f} $",
        "Первые 3/4: " + line(s["first"]),
        "Последняя 1/4: " + line(s["last"]),
        "Сигналы: " + ", ".join(f"{k} — {v}" for k, v in s["skips"].items())
        + (f"; входов урезано до {core.MAX_VOLUME_SHARE * 100:g} % суточного оборота монеты — {rp.capped}" if rp.capped else ""),
        f"Запросов к OKX (ставки фандинга и обороты): {rp.requests()}" + (f", сбоев: {s['data']['errors']}" if s["data"]["errors"] else ""),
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
    if a.nice > 0:
        os.nice(a.nice)   # бэктест не отнимает процессор у торговли и бота
    core.limit_memory(a.max_mem_mb)
    core.okx_budget_path = a.okx_budget or None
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


if __name__ == "__main__":  # pragma: no cover — запуск службы из командной строки
    sys.exit(main())
