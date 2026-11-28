#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест-повтор по актуальным правилам живого бота: история сделок китов из
базы бота (только чтение) прогоняется через ТОТ ЖЕ код сигналов, что у
службы торговли (autotrade_live.Signals: окна китов, момент — сделка кита,
«крупные против толпы»), и через те же правила входа и выхода:

- от 2 китов в одну сторону за 2 часа, у каждого от 1000 $; сделка — против
  китов (lv.AGAINST: обратная сторона; цена входа —
  lv.CHASE по стороне сделки: шорт — от +1 % выше средней китов, лонг — от 1 %
  ниже; MA30 — по стороне сделки); на момент входа —
  тоже от 2; против — киты крупнее или поровну — не входим, крупных от 2 —
  входим с ними (с крупными против толпы — без разворота);
- MA30 15-минутного графика: лонг — цена выше MA30, шорт — ниже (уровней
  4ч нет — убраны 27.11.2026);
- рейтинг китов — по сделкам повтора, закрытым к моменту решения: выше наш
  винрейт с китами сигнала — раньше; кит выше 90 % (от 5 сделок) — с ним и в
  одиночку, без «против крупнее» и MA30;
- бумага есть на OKX (USDT-SWAP), цена сходится с китами (±10 %), цена входа —
  lv.CHASE от их средней; в бумагу — не чаще раза в 3 часа; своих
  позиций — до lv.MAX_OPEN, на разных бумагах (капитал и рейтинг — по сделкам,
  закрытым к моменту входа);
- маржа 5 % капитала × 10×, объём — по контракту и шагу OKX (меньше
  минимума — пропуск); вход — по рынку (тейкер, проскальзывание), но не хуже
  границы lv.CHASE от средней цены китов (как IOC с границей у живого бота);
- 2 стопа подряд — новых входов нет 2 часа (lv.LOSS_STREAK, lv.LOSS_PAUSE_MS);
- выход: лимитный тейк от цены входа (lv.TP); по рынку — стоп (core.STOP_PCT
  от цены входа) или замедление (прибыль была от +0,8 %, 15 минут без нового
  максимума — выход не меньше +0,8 %); выхода вслед за китом нет; усреднения нет.

Один расчёт — по текущим правилам (вариантов нет: правило владельца
27.11.2026 — «улучшаем только один»); в итоге — комиссии и итог каждой
половины периода.

Цены — 5-минутные свечи OKX (публичное API, без ключа; история — годы, по
100 свечей за запрос), только под кандидатов и сделки, с кешем блоками по
100 свечей. Ход — в progress.json (служба показывает его во вкладке).
Итог — summary.json (его рисует вкладка) и report.txt.

Без взгляда назад (правило владельца 28.11.2026: «честный бэктест»): сигнал
ждёт цену 15 минут, как живой бот, и проверяется на открытии каждой
5-минутной свечи ПОСЛЕ сделки кита (+ задержка опроса) — раньше цена решения
была открытием свечи, в которую попала сделка кита, то есть ценой до 5 минут
РАНЬШЕ сигнала, а путь сделки шёл по всей этой свече (её максимум и минимум
до входа), — бэктест входил по ценам, которых у живого бота уже нет.
Открытие свечи не дотягивает до «на 1 % лучше китов», а внутри свечи цена
дошла — вход по границе (как IOC живого бота); порядок цен внутри этой свечи
неизвестен — в ней только стоп (хуже для нас), тейк и замедление — со
следующей. Проверка «на 1 % лучше китов» — по цене свечи (стакан не
смотрим, как и живой бот); исполнение — цена ± проскальзывание, но не хуже
границы IOC. Внутри свечи при одновременном тейке и стопе — стоп (хуже); фандинг
не учитывается. Решение — в среднем на ~2,5 минуты позже живого бота: оценка
скорее занижена.

    python3 tools/autotrade_replay.py --db ~/WhaleScanner/hyperliquid.db --since-days 30
"""
from __future__ import annotations

import argparse
import heapq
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
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autotrade_core as core
import autotrade_live as lv

BAR_MS = 300_000                  # 5-минутные свечи OKX
Fetch = Callable[[dict[str, Any]], object]


def okx_fetch(body: dict[str, Any]) -> object:
    return core.okx_public(str(body["okx"]), body.get("params") or {})


def candle_ok(r: object) -> bool:
    return isinstance(r, list) and len(r) == 5 and all(
        isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in r) and min(r[1:]) > 0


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
    """5-минутные свечи OKX по блокам из 100 (один запрос на блок), кеш на
    диске по бумагам; без сети (--offline) — только кеш. В кеш навсегда —
    только ответ OKX за уже закончившийся блок: сбой сети или незаконченный
    блок — лишь на этот прогон (иначе пустой блок от сбоя остался бы навсегда).

    С пулом (pool) — блок запрашивается вместе с соседними (предыдущий — для
    MA30, два следующих — повтор идёт вперёд) параллельно; частота
    — общий Limiter; сбой — до 3 попыток."""

    def __init__(self, cache: str, fetch: Fetch, pause: float, offline: bool, now_ms: int,
                 pool: ThreadPoolExecutor | None = None, limiter: Limiter | None = None) -> None:
        self.cache, self.fetch, self.pause, self.offline, self.now_ms = cache, fetch, pause, offline, now_ms
        self.pool, self.limiter = pool, limiter or Limiter(pause)
        self.pending: dict[tuple[str, int], Future[list[Any] | None]] = {}
        self.block_ms = 100 * BAR_MS   # 5-минутные свечи OKX, 100 на запрос
        self.blocks: dict[str, dict[int, list[list[float]]]] = {}
        self.fresh: dict[tuple[str, int], list[list[float]]] = {}
        self.dirty: set[str] = set()
        self.index: dict[tuple[str, int], dict[int, list[float]]] = {}   # свеча по времени начала — без перебора блока
        self.requests = 0
        self.errors = 0
        os.makedirs(cache, exist_ok=True)

    def _file(self, inst: str) -> str:
        return os.path.join(self.cache, f"replay_{core.safe_name(inst)}_5m.json")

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
                                   "params": {"instId": inst, "bar": "5m", "after": (b + 1) * self.block_ms,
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
        for nb in (b - 1, b + 1, b + 2):
            if nb < 0 or nb * self.block_ms >= self.now_ms or nb in have or (inst, nb) in self.fresh \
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
    entry_px: float     # цена первого входа (с проскальзыванием)
    tp: float           # тейк
    exit_px: float      # цена выхода; открытая — цена на конец данных
    notional: float     # $ по цене входа
    pnl: float          # $ с комиссиями
    why: str            # тейк / стоп / замедление / открыта
    mae: float          # худший ход против нас внутри сделки, $
    wallets: tuple[str, ...]        # киты сигнала — для рейтинга
    fees: float                     # $ комиссий входа и выхода (уже в pnl)

    @property
    def open(self) -> bool:
        return self.why == "открыта"


class Replay:
    """Повтор: строки сделок открытия по времени → Signals живого бота →
    правила входа; открытая позиция ведётся по свечам до выхода. Один
    расчёт — по текущим правилам живого бота (правило владельца 27.11.2026:
    вариантов нет, улучшаем один)."""

    def __init__(self, a: argparse.Namespace, prices: Prices, instr: dict[str, dict[str, Any]],
                 progress: Callable[[dict[str, Any]], None]) -> None:
        self.a, self.px, self.instr, self.progress = a, prices, instr, progress
        self.sig = lv.Signals(a.db, keep=True)   # одно соединение с базой на проход
        self.equity = float(a.deposit)
        self.trades: list[Trade] = []
        self.entered: dict[str, int] = {}
        self.busy: list[tuple[int, str]] = []          # свои позиции: (время выхода, бумага); открытая — 10^18
        self.closing: list[tuple[int, int]] = []       # куча (время выхода, № сделки): ещё не в капитале и рейтинге
        self.stops_row, self.pause_until = 0, 0         # стопы подряд и пауза входов (как живой бот)
        # Сигналы ждут цену 15 минут (как живой бот): бумага и сторона → сигнал,
        # его последняя причина пропуска и версия; куча — (время проверки, №,
        # бумага и сторона, версия): проверка — на открытии каждой свечи.
        self.watch: dict[tuple[str, int], dict[str, Any]] = {}
        self.wheap: list[tuple[int, int, tuple[str, int], int]] = []
        self.wseq = 0
        self.skips: defaultdict[str, int] = defaultdict(int)
        self.rating = core.Rating()   # наш винрейт с китами — по закрытым сделкам повтора

    # правила входа — как Trader.try_enter, без биржи
    def decide(self, s: dict[str, Any], now: int) -> str:
        self.settle(now)
        if now < self.pause_until:
            return "loss_pause"
        self.busy = [b for b in self.busy if b[0] > now]
        if len(self.busy) >= lv.MAX_OPEN:
            return "own_open"
        if now - self.entered.get(s["coin"], -10**15) < lv.COIN_PAUSE_MS:
            return "coin_pause"
        # Бумаги нет на OKX — сразу (живой бот проверяет это позже, итог тот же,
        # а повтор не тратит запрос к базе на каждый такой сигнал).
        base, scale = core.okx_candidate(s["coin"])
        inst = f"{base}-USDT-SWAP"
        ins = self.instr.get(inst)
        if not ins:
            return "no_inst"
        if any(b[1] == inst for b in self.busy):
            return "own_same"
        usd, against, count = self.sig.balance(s["coin"], s["side"], now)
        big = self.sig.crowd_big(self.sig.windows.get((s["coin"], -s["side"])), usd, against)   # на момент решения
        prio = self.sig.priority_in(s["coin"], s["side"], s.get("wallets"), now)   # приоритетный — без этих правил
        if against > 0 and against >= usd and not prio:
            return "bigger_against"
        if count < lv.MIN_WHALES and not prio:
            return "stale"
        c = self.px.candle(inst, now)   # now — открытие свечи после сигнала: без взгляда назад
        if c is None:
            return "no_price"
        o, h, lo = c[1], c[2], c[3]
        if abs(o * scale / s["ref_px"] - 1) > lv.MATCH_TOL:
            return "other_asset"
        # Сторона сделки: против китов (толпы) — обратная; крупные против толпы
        # (big) — с ними, как живой бот.
        side = -s["side"] if lv.AGAINST and not big else s["side"]
        # Проверка — по цене свечи (как живой бот — по последней сделке, без
        # стакана); исполнение — с проскальзыванием, но не хуже границы IOC.
        slip = self.a.slippage / 100
        bound = s["ref_px"] / scale * (1 + side * lv.CHASE)   # граница IOC живого бота
        if side * (o * scale / s["ref_px"] - 1) <= lv.CHASE + lv.PX_EPS:
            last, entry, touch = o, o * (1 + side * slip), False
            if side * (entry - bound) > 0:
                entry = bound   # IOC: за границу проскальзывание не идёт
        else:
            # Открытие не дотягивает; внутри свечи цена дошла до границы — вход
            # по границе (IOC), в этой свече — только стоп.
            if side * ((lo if side > 0 else h) - bound) > 0:
                return "chase"
            last, entry, touch = bound, bound, True
        # MA30 15м — по стороне сделки (как живой бот): шорт — не при цене выше MA30.
        if not prio and core.ma_ok(self.ma30_15m(inst, now, last), last, side) is False:
            return "ma30"
        if self.equity <= 0:
            return "no_equity"
        sz = lv.contract_size(ins, self.equity * lv.MARGIN_FRAC * lv.LEVERAGE, last)  # как у живого бота
        if sz <= 0:
            return "min_size"
        tick = lv.dec(ins.get("tickSz"))
        if tick is None:
            return "bad_params"
        tp_try = lv.round_step(last * (1 + side * lv.TP), tick, ROUND_CEILING if side > 0 else ROUND_FLOOR)
        if tp_try <= 0 or not lv.TP * 0.999 <= side * (float(tp_try) / last - 1) <= lv.TP + lv.TP_SLACK:
            return "tick"
        self.open_trade(s, inst, ins, sz, last, entry, now, side, touch)
        return ""

    def open_trade(self, s: dict[str, Any], inst: str, ins: dict[str, Any], sz: Decimal, last: float, entry: float,
                   now: int, side: int, touch: bool) -> None:
        """Сделка от входа до выхода по свечам: вход на открытии свечи now
        (touch — внутри неё, по границе IOC; тогда в этой свече только стоп)."""
        a = self.a
        slip = a.slippage / 100
        rnd = ROUND_CEILING if side > 0 else ROUND_FLOOR
        start = now
        tick = lv.dec(ins.get("tickSz")) or Decimal("0.0001")
        qty = float(sz) * coin_per_contract(ins, entry)      # монет в позиции
        avg_px = entry
        stop = core.fixed_stop(last, side)   # стоп — от цены решения, как у живого бота (правило владельца 28.11.2026)
        fees = qty * entry * a.fee_taker / 100
        tp = float(lv.round_step(avg_px * (1 + side * lv.TP), tick, rnd))
        mae = 0.0
        why, t_out, px_out = "открыта", self.px.now_ms, avg_px
        # Замедление (как живой бот): прибыль дошла до +LOCK_PCT — помним лучшую
        # цену; STALL_MS без нового максимума — выход по рынку, но не меньше
        # +LOCK_PCT (IOC с границей lock). Лучшая цена — по свечам: время
        # максимума — конец свечи (бот видит его на сверке, не раньше).
        lock = avg_px * (1 + side * lv.LOCK_PCT)
        peak, peak_at = 0.0, 0
        for tf, o, h, lo, cl in self.px.candles(inst, start, self.px.now_ms):
            t = int(tf)
            end = t + BAR_MS
            if touch and t == start:
                # Вошли внутри этой свечи: что было до входа, а что после —
                # неизвестно; хуже для нас — стоп, если свеча до него дошла.
                worst = lo if side > 0 else h
                if stop > 0 and side * (worst - stop) <= 0:
                    why, t_out, px_out = "стоп", t, stop * (1 - side * slip)
                    mae = max(mae, qty * side * (avg_px - px_out))
                    fees += qty * px_out * a.fee_taker / 100
                    break
                mae = max(mae, qty * side * (avg_px - worst))
                t_out, px_out = end, cl
                continue
            stalled = peak > 0 and t - peak_at >= lv.STALL_MS
            if stalled and side * (o - lock) >= 0:
                # Свеча открылась выше +0,8 % — по рынку на открытии, не хуже lock.
                px_out = o * (1 - side * slip)
                px_out = lock if side * (px_out - lock) < 0 else px_out
                why, t_out = "замедление", t
                fees += qty * px_out * a.fee_taker / 100
                break
            worst = lo if side > 0 else h
            # Стоп входа (STOP_PCT от входа) — по рынку (бот видит на сверке; цена —
            # стоп или хуже, если свеча открылась уже за ним). Раньше тейка в той
            # же свече — хуже для нас.
            if stop > 0 and side * (worst - stop) <= 0:
                why, t_out = "стоп", t
                px_out = (o if side * (o - stop) <= 0 else stop) * (1 - side * slip)
                mae = max(mae, qty * side * (avg_px - px_out))
                fees += qty * px_out * a.fee_taker / 100
                break
            mae = max(mae, qty * side * (avg_px - worst))
            best = h if side > 0 else lo
            if side * (best - tp) >= 0:
                why, t_out, px_out = "тейк", t, tp
                fees += qty * tp * a.fee_maker / 100
                break
            if stalled and side * (best - lock) >= 0:
                # Замедление, цена внутри свечи вернулась к +0,8 % — выход по границе.
                why, t_out, px_out = "замедление", t, lock
                fees += qty * lock * a.fee_taker / 100
                break
            if side * (best - lock) >= 0 and (peak <= 0 or side * (best - peak) > 0):
                peak, peak_at = best, end   # новый максимум прибыли от +0,8 % — отсчёт заново
            t_out, px_out = end, cl
        pnl = qty * side * (px_out - avg_px) - fees
        self.entered[s["coin"]] = start
        # Позиция занимает место до выхода; итог — в капитал и рейтинг только
        # к моменту выхода (settle): позиций до трёх, закрываются не по порядку.
        if why != "открыта":
            heapq.heappush(self.closing, (t_out, len(self.trades)))
        self.busy.append((t_out if why != "открыта" else 10**18, inst))
        self.trades.append(Trade(s["coin"], side, start, t_out, entry, tp, px_out, qty * avg_px, pnl, why, mae,
                                 tuple(sorted(w for w in s.get("wallets") or {} if isinstance(w, str))), fees))

    def add_watch(self, s: dict[str, Any]) -> None:
        """Сигнал — ждать цену 15 минут: первая проверка — открытие первой
        свечи после сделки кита и задержки опроса; новый сигнал той же бумаги и
        стороны заменяет прежний (его последняя причина — в счёт пропусков)."""
        key = (s["coin"], s["side"])
        old = self.watch.get(key)
        if old is not None and old["s"]["ts"] > s["ts"]:
            return
        if old is not None and old["why"]:
            self.skips[old["why"]] += 1
        v = old["v"] + 1 if old is not None else 0
        self.watch[key] = {"s": s, "why": "", "v": v}
        t0 = s["ts"] + self.a.delay * 1000
        self.wseq += 1
        heapq.heappush(self.wheap, (-(-t0 // BAR_MS) * BAR_MS, self.wseq, key, v))

    def check_watch(self, until: int) -> None:
        """Проверки ждущих сигналов раньше until — по времени: вошли — снять;
        нет — следующая свеча, пока сигнал свеж (lv.FRESH_MS от сделки кита)."""
        while self.wheap and self.wheap[0][0] < until:
            tt, _n, key, v = heapq.heappop(self.wheap)
            w = self.watch.get(key)
            if w is None or w["v"] != v:
                continue
            if tt - w["s"]["ts"] > lv.FRESH_MS:
                self.skips[w["why"] or "no_price"] += 1
                del self.watch[key]
                continue
            why = self.decide(w["s"], tt)
            if not why:
                self.skips["entered"] += 1
                del self.watch[key]
                continue
            w["why"] = why
            self.wseq += 1
            heapq.heappush(self.wheap, (tt + BAR_MS, self.wseq, key, v))

    def ma30_15m(self, inst: str, now: int, last: float) -> float:
        """MA30 15-минутного графика на момент now — как у живого бота: 29
        закрытых 15-минутных свечей (закрытие — у последней 5-минутки свечи) и
        идущая — по цене last. Свечи нет — 0 (MA нет)."""
        cur = now // core.MA_BAR_MS * core.MA_BAR_MS
        closes = []
        for k in range(1, core.MA_BARS):
            c = self.px.candle(inst, cur - (k - 1) * core.MA_BAR_MS - BAR_MS)
            if c is None:
                return 0.0
            closes.append(c[4])
        return (sum(closes) + last) / core.MA_BARS

    def requests(self) -> int:
        return self.px.requests

    def settle(self, now: int) -> None:
        """Сделки, закрытые к моменту now: итог — в капитал (размер следующих
        входов — от него), киты — в рейтинг (как у живого бота по
        trades.jsonl). Позиций до трёх — закрываются не по порядку входа."""
        while self.closing and self.closing[0][0] <= now:
            _t, i = heapq.heappop(self.closing)
            t = self.trades[i]
            self.equity += t.pnl
            self.rating.add(t.wallets, t.pnl > 0)
            self.sig.priority = self.rating.priority()   # одиночный сигнал — только приоритетного кита
            # Стопы подряд (по времени выхода) — пауза входов, как у живого бота.
            if t.why == "стоп":
                self.stops_row += 1
                if self.stops_row >= lv.LOSS_STREAK:
                    self.pause_until, self.stops_row = _t + lv.LOSS_PAUSE_MS, 0
            elif t.why in ("тейк", "замедление"):
                self.stops_row = 0

    def run(self, since: int, until: int) -> None:
        """Один проход по сделкам открытия китов за период."""
        sig = self.sig
        con = core.open_ro(self.a.db)
        try:
            total = con.execute("SELECT COUNT(*) FROM hl_fills WHERE dir_code IN (1, 2) AND ts >= ? AND ts <= ?",
                                (since, until)).fetchone()[0]
            cur = con.execute(
                "SELECT tid, wallet, coin, dir_code, ts, notional_nanos, ABS(CAST(sz AS REAL)) FROM hl_fills "
                "WHERE dir_code IN (1, 2) AND ts >= ? AND ts <= ? ORDER BY ts, tid", (since, until))
            done = 0
            last_save = time.time()
            last_note = 0.0
            while rows := cur.fetchmany(5000):
                for row in rows:
                    done += 1
                    # Проверки ждущих сигналов — до этой строки: окна китов знают
                    # только прошлое (строки до момента проверки).
                    self.check_watch(int(row[4]))
                    self.settle(int(row[4]))
                    for s in reversed(sig.feed([row])):  # как candidates: встречный «крупный» — первым
                        self.add_watch(s)
                sig.seen.clear()  # повтор идёт по строкам один раз — повторов нет, память не копим
                if time.time() - last_note > 2:
                    last_note = time.time()
                    self.progress({"stage": "повтор", "done": done, "total": total, "trades": len(self.trades),
                                   "requests": self.requests()})
                    sig.sweep(int(rows[-1][4]))
                if time.time() - last_save > 60:   # кеш свечей — на диск раз в минуту (не каждые 2 с)
                    last_save = time.time()
                    self.px.save()
        finally:
            con.close()
            sig.close()
        self.check_watch(10**17)   # ждущие сигналы — до конца их 15 минут
        self.settle(10**17)   # закрытые к концу данных — в капитал (открытые — нет)
        self.px.save()
        self.progress({"stage": "готово", "done": total, "total": total, "trades": len(self.trades),
                       "requests": self.requests()})


# ── итоги ────────────────────────────────────────────────────────────────────

def stats(trades: Sequence[Trade]) -> dict[str, Any]:
    """Итоги для вкладки: просадка — с провалами внутри сделок (позиция могла
    уйти против нас глубоко, прежде чем дошла до тейка или выхода)."""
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


def us_open(ms: int) -> bool:
    """Рынок США открыт (9:30–16:00 по Нью-Йорку, пн–пт; летнее время — со
    второго воскресенья марта до первого воскресенья ноября)."""
    t = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)

    def nth_sunday(month: int, n: int) -> datetime:
        d = datetime(t.year, month, 1, tzinfo=timezone.utc)
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    summer = nth_sunday(3, 2) + timedelta(hours=7) <= t < nth_sunday(11, 1) + timedelta(hours=6)
    ny = t - timedelta(hours=4 if summer else 5)
    return ny.weekday() < 5 and (9 * 60 + 30) <= ny.hour * 60 + ny.minute < 16 * 60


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
                "px_in": t.entry_px, "px_out": t.exit_px, "tp": t.tp, "usd": round(t.pnl, 2),
                "pct": round(t.pnl / t.notional * 100, 3) if t.notional else 0.0, "why": t.why,
                "mae": round(t.mae, 2),
                "held_h": round((t.exit_t - t.entry_t) / core.HOUR_MS, 1)}

    return {
        "generated_at": int(time.time()),
        "verdict": verdict,
        "criteria": crit,
        "period": {"from": since, "to": now},
        "sizing": {"deposit": a.deposit, "deposit_end": round(rp.equity, 2), "margin_pct": lv.MARGIN_FRAC * 100,
                   "leverage": lv.LEVERAGE, "fee_taker_pct": a.fee_taker, "fee_maker_pct": a.fee_maker,
                   "slippage_pct": a.slippage},
        "data": {"signals": sum(rp.skips.values()), "requests": rp.requests(), "errors": rp.px.errors},
        "full": st_all, "first": stats(first), "last": st_last,
        # Итог первой и второй половины периода: плюс в обеих — не случайность
        # одного удачного отрезка (комиссии — full.fees, итог до них — net + fees).
        "halves": halves(trades, since, now),
        "equity": curve,
        "by_coin": group(lambda t: t.coin),
        "by_session": group(lambda t: "open" if us_open(t.entry_t) else "closed"),
        "by_exit": group(lambda t: t.why),
        "skips": dict(sorted(rp.skips.items(), key=lambda kv: -kv[1])),
        "per_day": round(len(trades) / max(1.0, (now - since) / core.DAY_MS), 2),
        "trades": [row(t) for t in sorted(trades, key=lambda x: x.entry_t)[-100:]],
        # Открытая позиция модели (не дошла до выхода к концу данных — это «сейчас»).
        "active": [{**row(t), "to_tp_pct": round(t.side * (t.tp / t.exit_px - 1) * 100, 3) if t.exit_px else None}
                   for t in trades if t.open],
    }


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Бэктест-повтор по актуальным правилам живого бота (только чтение базы)")
    ap.add_argument("--db", default=os.environ.get("WHALE_HL_DB_FILE", "hyperliquid.db"), help="база бота (только чтение)")
    ap.add_argument("--out", default="", help="каталог отчёта")
    ap.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "whale-autotrade-cache"), help="кеш свечей")
    ap.add_argument("--offline", action="store_true", help="без сети: только кеш")
    ap.add_argument("--pause", type=float, default=0.15, help="пауза между запросами к OKX, с")
    ap.add_argument("--max-mem-mb", type=int, default=1200, help="предел памяти, МБ (0 — без предела)")
    ap.add_argument("--since-days", type=int, default=30, help="сколько последних дней повторить")
    ap.add_argument("--deposit", type=float, default=1000, help="капитал на начало, $")
    ap.add_argument("--delay", type=int, default=5, help="задержка решения после сделки кита, с (опрос базы)")
    ap.add_argument("--slippage", type=float, default=0.05, help="проскальзывание рыночного ордера, %%")
    ap.add_argument("--fee-taker", type=float, default=0.05, help="комиссия тейкера OKX, %%")
    ap.add_argument("--fee-maker", type=float, default=0.02, help="комиссия мейкера OKX (тейк лимитом), %%")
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
    prices = Prices(a.cache, f, a.pause, a.offline, now, pool=pool, limiter=Limiter(a.pause))
    instr = instruments(f, a.offline, a.cache)
    rp = Replay(a, prices, instr, progress)
    since = now - a.since_days * core.DAY_MS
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
        "Бэктест-повтор по актуальным правилам живого бота",
        f"Период: {fmt(since)} — {fmt(now)}; капитал {a.deposit:.2f} $ → {rp.equity:.2f} $ (закрытые сделки); "
        f"маржа {lv.MARGIN_FRAC * 100:g} % × {lv.LEVERAGE}×, тейк +{lv.TP * 100:g} %, "
        f"стоп {core.STOP_PCT * 100:g} % от входа, вход по рынку {lv.chase_rule()}, "
        + ("против китов (обратная сторона)." if lv.AGAINST else "по стороне китов.") + " Выхода вслед за китом нет.",
        "Весь период: " + line(s["full"]) + f"; комиссии {s['full']['fees']:.2f} $ "
        f"(до них {s['full']['net'] + s['full']['fees']:+.2f} $); половины периода: "
        f"{s['halves'][0]:+.2f} / {s['halves'][1]:+.2f} $",
        "Первые 3/4: " + line(s["first"]),
        "Последняя 1/4: " + line(s["last"]),
        "Сигналы: " + ", ".join(f"{k} — {v}" for k, v in s["skips"].items()),
        f"Запросов к OKX: {rp.requests()}" + (f", сбоев: {prices.errors}" if prices.errors else ""),
        "",
        "Сделки:",
        *(f"  {fmt(t.entry_t)} {t.coin} {'лонг' if t.side > 0 else 'шорт'} {t.entry_px:.6g} → {t.exit_px:.6g} "
          f"{t.why} {t.pnl:+.2f} $" for t in rp.trades),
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
        r = run(a)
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
