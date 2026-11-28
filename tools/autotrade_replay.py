#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест-повтор по актуальным правилам живого бота: история сделок китов из
базы бота (только чтение) прогоняется через ТОТ ЖЕ код сигналов, что у
службы торговли (autotrade_live.Signals), и через те же правила входа и
выхода.

Копирование лучших китов (правило владельца 28.11.2026, ночь; lv.LEADERS_ONLY,
lv.FILTERS = False, lv.WHALE_EXIT):
- лучшие киты — на каждые сутки (UTC) по их закрытым сделкам за 30 дней ДО
  начала суток (без взгляда в будущее, как живой бот): от 10 сделок, винрейт
  от 90 %, итог в плюсе;
- лучший кит открылся на 1000 $+ за 10 минут — вход на открытии следующей
  свечи по рынку (± проскальзывание), без фильтров; кит уже закрылся — нет;
- выход — на открытии свечи после первого закрытия позиции китом
  (закрытие, разворот, ликвидация; + задержка опроса); своего тейка и стопа
  нет (lv.TP = 0, core.STOP_PCT = 0).

Прежние правила (lv.FILTERS — стратегия 28.11.2026, вечер, «1 кит, сильная
сторона»):

- сигнал — один кит (от 1000 $ за 10 минут), его вход — средняя цена его
  сделок за эти 10 минут; сильная сторона — объём китов по бумаге за 2 часа:
  входим только с китом сильной стороны, в его сторону;
- цена входа — от входа кита до +0,8 % (lv.CHASE; не хуже его входа — кит
  не в минусе); сигнал ждёт её 10 минут (lv.FRESH_MS);
- MA30 3-минутного графика в момент входа — главное условие: пробита (лонг —
  цена выше, шорт — ниже); MA нет или цена на ней — не входим;
- рейтинг китов по сделкам повтора: приоритетный кит (наш винрейт от 75 %,
  от 5 сделок) — первым и даже со слабой стороны;
- стоп — 1 % от входа кита (core.STOP_PCT), тейк — +2 % от нашего входа
  (lv.TP, лимитный); замедления нет;
- в бумагу — не чаще раза в 3 часа; своих позиций — до lv.MAX_OPEN, на разных
  бумагах; 2 стопа подряд — 2 часа без входов; маржа 5 % капитала × 10×,
  объём — по контракту и шагу OKX (капитал — по сделкам, закрытым к моменту
  входа).

Цены — 3-минутные свечи OKX (публичное API, без ключа; по 100 свечей за
запрос) — те же, что у MA30 живого бота; только под кандидатов и сделки, с
кешем блоками. Ход — в progress.json. Итог — summary.json и report.txt.

Без взгляда назад: сигнал проверяется на открытии каждой свечи ПОСЛЕ сделки
кита (+ задержка опроса). Открытие в полосе «вход кита … +0,8 %» — вход по
нему (± проскальзывание, но не дальше границы IOC); открытие вне полосы, а
внутри свечи цена до неё дошла — вход по краю полосы; порядок цен внутри
этой свечи неизвестен — в ней только стоп (хуже для нас), тейк — со
следующей. Внутри свечи при одновременном тейке и стопе — стоп (хуже);
фандинг не учитывается. Решение — в среднем на ~1,5 минуты позже живого
бота.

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
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autotrade_core as core
import autotrade_live as lv

BAR_MS = 180_000                  # 3-минутные свечи OKX — те же, что у MA30 (core.MA_BAR)
BAR = "3m"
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
    why: str            # тейк / стоп / открыта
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
        self.free_at = 0   # копия: выход прошлой позиции — с него ждущие сигналы снова могут войти
        # Сигналы ждут цену 15 минут (как живой бот): бумага и сторона → сигнал,
        # его последняя причина пропуска и версия; куча — (время проверки, №,
        # бумага и сторона, версия): проверка — на открытии каждой свечи.
        self.watch: dict[tuple[str, int], dict[str, Any]] = {}
        self.wheap: list[tuple[int, int, tuple[str, int], int]] = []
        self.wseq = 0
        self.skips: defaultdict[str, int] = defaultdict(int)
        self.rating = core.Rating()   # наш винрейт с китами — по закрытым сделкам повтора
        self.leaders: dict[str, list[float]] = {}   # лучшие киты на текущие сутки (как живой бот)
        self.leaders_day = -1
        self.leader_days: list[list[int]] = []      # [начало суток, сколько лучших] — для отчёта
        self.priority: set[str] = set()   # приоритетные киты (наш винрейт от 75 %)

    # правила входа — как Trader.try_enter, без биржи
    def decide(self, s: dict[str, Any], now: int) -> str:
        self.settle(now)
        if lv.LEADERS_ONLY and s.get("wallet") not in self.leaders_at(now):
            return "not_leader"
        if now < self.pause_until:
            return "loss_pause"
        self.busy = [b for b in self.busy if b[0] > now]
        if len(self.busy) >= lv.MAX_OPEN:
            return "own_open"
        if lv.FILTERS and now - self.entered.get(s["coin"], -10**15) < lv.COIN_PAUSE_MS:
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
        usd, against, _count = self.sig.balance(s["coin"], s["side"], now)
        prio = s.get("wallet") in self.priority   # приоритетный кит (наш винрейт от 75 %) — и со слабой стороны
        if lv.FILTERS and against >= usd and not prio:
            return "bigger_against"   # кит не на сильной стороне (объём китов за 2 часа)
        if lv.WHALE_EXIT and s.get("wallet") and 0 < self.sig.whale_closed(s["wallet"], s["coin"], s["side"], s["ts"]) \
                <= now - self.a.delay * 1000:
            return "whale_out"   # кит уже закрыл эту позицию (живой бот узнал бы об этом к решению)
        c = self.px.candle(inst, now)   # now — открытие свечи после сигнала: без взгляда назад
        if c is None:
            return "no_price"
        o, h, lo = c[1], c[2], c[3]
        if abs(o * scale / s["ref_px"] - 1) > lv.MATCH_TOL:
            return "other_asset"
        side = s["side"]   # вместе с китом
        # Полоса входа: от входа кита до +CHASE (лонг — [вход, вход × 1,008],
        # шорт — зеркально); исполнение — с проскальзыванием, но не дальше
        # границы IOC.
        slip = self.a.slippage / 100
        ref = s["ref_px"] / scale
        bound = ref * (1 + side * lv.CHASE)
        gap = side * (o / ref - 1)
        if not lv.FILTERS:
            # Без фильтров — по рынку на открытии (IOC не дальше MAX_SLIP).
            bound = o * (1 + side * lv.MAX_SLIP)
            last, entry, touch = o, o * (1 + side * slip), False
        elif -lv.PX_EPS <= gap <= lv.CHASE + lv.PX_EPS:
            last, entry, touch = o, o * (1 + side * slip), False
        elif gap < 0:
            # Открылась хуже входа кита (он в минусе); внутри свечи цена дошла
            # до его входа — вход по нему (как живой бот на опросе).
            if side * ((h if side > 0 else lo) - ref) < 0:
                return "whale_loss"
            last, entry, touch = ref, ref * (1 + side * slip), True
        else:
            # Открылась дальше +CHASE; внутри свечи вернулась к границе — по ней.
            if side * ((lo if side > 0 else h) - bound) > 0:
                return "chase"
            last, entry, touch = bound, bound, True
        if side * (entry - bound) > 0:
            entry = bound   # IOC: за границу проскальзывание не идёт
        # MA30 3м — главное условие (как живой бот): MA30 пробита — лонг при
        # цене выше, шорт — ниже; MA нет или цена на ней — не входим.
        # И MA30 15м — в ту же сторону (тренд).
        for bar_ms in (core.MA_BAR_MS, core.MA2_BAR_MS) if lv.FILTERS else ():
            ma = core.ma_ok(self.ma30(inst, now, last, bar_ms), last, side)
            if ma is False or (ma is None and lv.MA_REQUIRED):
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
        if lv.TP > 0 and (tp_try <= 0 or not lv.TP * 0.999 <= side * (float(tp_try) / last - 1) <= lv.TP + lv.TP_SLACK):
            return "tick"
        self.open_trade(s, inst, ins, sz, entry, core.fixed_stop(ref, side), now, side, touch)
        return ""

    def open_trade(self, s: dict[str, Any], inst: str, ins: dict[str, Any], sz: Decimal, entry: float, stop: float,
                   now: int, side: int, touch: bool) -> None:
        """Сделка от входа до выхода по свечам: вход на открытии свечи now
        (touch — внутри неё, по краю полосы; тогда в этой свече только стоп);
        стоп — от входа кита (передан), тейк — от нашего входа."""
        a = self.a
        slip = a.slippage / 100
        rnd = ROUND_CEILING if side > 0 else ROUND_FLOOR
        start = now
        tick = lv.dec(ins.get("tickSz")) or Decimal("0.0001")
        qty = float(sz) * coin_per_contract(ins, entry)      # монет в позиции
        avg_px = entry
        fees = qty * entry * a.fee_taker / 100
        tp = float(lv.round_step(avg_px * (1 + side * lv.TP), tick, rnd)) if lv.TP > 0 else 0.0
        mae = 0.0
        why, t_out, px_out = "открыта", self.px.now_ms, avg_px
        # Кит закрыл позицию — выход на открытии свечи после этого (+ задержка
        # опроса), как живой бот на сверке.
        gone = self.sig.whale_closed(s["wallet"], s["coin"], side, s["ts"]) if lv.WHALE_EXIT and s.get("wallet") else 0
        exit_at = -(-(gone + a.delay * 1000) // BAR_MS) * BAR_MS if gone else 10**18
        for tf, o, h, lo, cl in self.px.candles(inst, start, self.px.now_ms):
            t = int(tf)
            end = t + BAR_MS
            if t >= exit_at:
                why, t_out, px_out = "кит вышел", t, o * (1 - side * slip)
                mae = max(mae, qty * side * (avg_px - px_out))
                fees += qty * px_out * a.fee_taker / 100
                break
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
            worst = lo if side > 0 else h
            # Стоп входа (STOP_PCT от входа кита) — по рынку (бот видит на сверке; цена —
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
            if tp > 0 and side * (best - tp) >= 0:
                why, t_out, px_out = "тейк", t, tp
                fees += qty * tp * a.fee_maker / 100
                break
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

    def leaders_at(self, now: int) -> dict[str, list[float]]:
        """Отобранные трейдеры на сутки момента now — по их сделкам за
        core.LEADER_DAYS до начала суток (как живой бот, без будущего)."""
        day = now // core.DAY_MS
        if day != self.leaders_day:
            start = day * core.DAY_MS
            self.leaders = core.pick_traders(self.sig.leader_results(start - core.LEADER_DAYS * core.DAY_MS, start))
            self.leaders_day = day
            self.leader_days.append([start, len(self.leaders)])
        return self.leaders

    # ── копирование трейдеров (lv.COPY) ──────────────────────────────────────
    def run_copy(self, since: int, until: int) -> None:
        """Копирование трейдеров по истории (как живой бот, lv.COPY): одна
        позиция за раз; новая позиция отобранного трейдера — ждущий сигнал
        (copy_signal) с его точкой входа; за всеми ждущими сразу, каждый до
        lv.COPY_WAIT_MS от его сделки (+ задержка опроса): первая свеча, где
        цена одного из них не хуже lv.COPY_CHASE от его входа, — вход
        (copy_wait), остальные сигналы снимаются; плечо lv.LEVERAGE, размер —
        чтобы наша ликвидация совпала с его (истории его цены ликвидации нет —
        по его фактическому плечу: позиция × цена / капитал из сделки); его
        следующие сделки по бумаге — на открытии свечи после каждой: долил —
        доливаем до его нового плеча, закрыл часть — закрываем ту же долю,
        закрыл 90 % позиции и больше (core.COPY_CLOSE_PCT), закрыл всё или
        развернул — закрываем всё; цена дошла до нашей ликвидации —
        позиция потеряна (как на бирже)."""
        con = core.open_ro(self.a.db)
        cur: dict[str, Any] | None = None
        pending: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            total = con.execute("SELECT COUNT(*) FROM hl_fills WHERE ts >= ? AND ts <= ?", (since, until)).fetchone()[0]
            rows = con.execute(
                "SELECT tid, wallet, coin, dir_code, ts, start_pos_nanos, sz, side, px, account_value_nanos "
                "FROM hl_fills WHERE ts >= ? AND ts <= ? ORDER BY ts, tid", (since, until))
            done, last_note = 0, 0.0
            while batch := rows.fetchmany(5000):
                for _tid, wallet, coin, code, ts, start, sz, side, px, acct in batch:
                    done += 1
                    was = start if start is not None else 0 if code in (core.OPEN_LONG, core.OPEN_SHORT) else None
                    after = core.position_after(was, sz, side)
                    if after is None or was is None:
                        continue
                    t_ev = -(-(int(ts) + self.a.delay * 1000) // BAR_MS) * BAR_MS   # свеча, когда бот это увидит
                    if cur is None and pending:
                        cur = self.copy_wait(pending, t_ev)   # цена дошла раньше этой сделки — вход
                    key = (str(wallet), str(coin))
                    if cur is not None and key == (cur["wallet"], cur["coin"]):
                        cur = self.copy_event(cur, after, lv.num(px), int(lv.num(acct)), t_ev)
                    sg = pending.get(key)
                    if sg is not None:
                        # Его сделка, пока ждём цену: вышел (или закрыл 90 %) — сигнал
                        # снят; иначе — его позиция и капитал сейчас (для размера).
                        sg["his_max"] = max(sg["his_max"], abs(after))
                        if after == 0 or (after > 0) != (sg["side"] > 0) or core.copy_closed(after, sg["his_max"]):
                            del pending[key]
                            self.skips["whale_out"] += 1
                        else:
                            sg.update(after=after, lev_px=lv.num(px), acct=int(lv.num(acct)))
                    if after == 0 or (was != 0 and (was > 0) == (after > 0)):
                        continue   # не новая позиция
                    sig = self.copy_signal(key[0], key[1], after, lv.num(px), int(lv.num(acct)), t_ev, int(ts))
                    if sig is not None:
                        pending[key] = sig
                if time.time() - last_note > 2:
                    last_note = time.time()
                    self.progress({"stage": "повтор", "done": done, "total": total, "trades": len(self.trades),
                                   "requests": self.requests()})
        finally:
            con.close()
            self.sig.close()
        if cur is None and pending:
            cur = self.copy_wait(pending, self.px.now_ms)
        if cur is not None:
            self.copy_close(cur, self.px.now_ms, "открыта")
        self.px.save()
        self.progress({"stage": "готово", "done": total, "total": total, "trades": len(self.trades),
                       "requests": self.requests()})

    def copy_signal(self, wallet: str, coin: str, after: int, px: float, acct: int, t: int, ts: int) -> dict[str, Any] | None:
        """Новая позиция трейдера (его сделка в ts, бот видит её на свече t) —
        ждущий сигнал с его точкой входа px; не отобран, бумаги нет на OKX или
        другой актив — причина пропуска в skips."""
        def skip(code: str) -> None:
            self.skips[code] += 1

        if wallet not in self.leaders_at(t):
            skip("not_leader")
            return None
        base, scale = core.okx_candidate(coin)
        inst = f"{base}-USDT-SWAP"
        ins = self.instr.get(inst)
        c = self.px.candle(inst, t) if ins else None
        if not ins or c is None:
            skip("no_inst" if not ins else "no_price")
            return None
        side = 1 if after > 0 else -1
        if not px > 0 or abs(c[1] * scale / px - 1) > lv.MATCH_TOL:
            skip("other_asset")
            return None
        return {"wallet": wallet, "coin": coin, "inst": inst, "ins": ins, "side": side, "after": after, "lev_px": px,
                "acct": acct, "ts": ts, "t": t, "lim": px / scale * (1 + side * lv.COPY_CHASE), "his_max": abs(after)}

    def copy_wait(self, pending: dict[tuple[str, str], dict[str, Any]], until: int) -> dict[str, Any] | None:
        """Ждущие сигналы — по свечам до until (не включая), с выхода прошлой
        позиции (free_at): первая свеча, где цена открытия одного из них не
        хуже lv.COPY_CHASE от входа его трейдера (лонг — не выше, шорт — не
        ниже), — вход по ней (copy_open), остальные сигналы снимаются. Сигнал
        старше lv.COPY_WAIT_MS от его сделки без такой цены — пропуск «chase»."""
        while pending:
            best: tuple[int, tuple[str, str], float] | None = None
            for key, sg in list(pending.items()):
                t, end = max(sg["t"], self.free_at), min(until, sg["ts"] + lv.COPY_WAIT_MS + 1)
                while t < end and (best is None or t < best[0]):
                    c = self.px.candle(sg["inst"], t)
                    if c is not None and sg["side"] * (c[1] - sg["lim"]) <= 0:
                        best = (t, key, c[1])
                        break
                    t += BAR_MS
                sg["t"] = t
                if best is not None and best[1] == key:
                    continue
                if t > sg["ts"] + lv.COPY_WAIT_MS:
                    del pending[key]   # окно вышло: цена не дошла или всё это время была своя позиция
                    self.skips["own_open" if self.free_at > sg["ts"] + lv.COPY_WAIT_MS else "chase"] += 1
            if best is None:
                return None
            sg = pending.pop(best[1])
            cur = self.copy_open(sg, best[0], best[2])
            if cur is not None:
                pending.clear()
                return cur
        return None

    def copy_open(self, sg: dict[str, Any], t: int, o: float) -> dict[str, Any] | None:
        """Вход по ждущему сигналу на открытии свечи t (цена o): с
        проскальзыванием, но не хуже границы IOC (его вход ± lv.COPY_CHASE);
        трейдер уже не отобран или объём меньше минимума — пропуск."""
        if sg["wallet"] not in self.leaders_at(t):
            self.skips["not_leader"] += 1
            return None
        ins, side, lim = sg["ins"], sg["side"], sg["lim"]
        entry = o * (1 + side * self.a.slippage / 100)
        entry = min(entry, lim) if side > 0 else max(entry, lim)
        n = core.copy_notional(self.equity, entry, side, 0.0, core.his_leverage(sg["after"], sg["lev_px"], sg["acct"]),
                               lv.LEVERAGE * lv.COPY_MAX_MARGIN)
        sz = lv.contract_size(ins, n or self.equity * lv.MARGIN_FRAC * lv.LEVERAGE, entry)
        if self.equity <= 0 or sz <= 0:
            self.skips["min_size"] += 1
            return None
        coins = float(sz) * coin_per_contract(ins, entry)
        self.skips["entered"] += 1
        return {"wallet": sg["wallet"], "coin": sg["coin"], "inst": sg["inst"], "ins": ins, "side": side,
                "his_prev": abs(sg["after"]), "his_max": sg["his_max"], "sz": sz, "coins": coins, "avg": entry,
                "entry_px": entry, "entry_t": t, "last_t": t, "fees": coins * entry * self.a.fee_taker / 100,
                "realized": 0.0, "mae": 0.0, "notional": coins * entry}

    def copy_mark(self, cur: dict[str, Any], until: int) -> float:
        """Провал внутри сделки до свечи until — по свечам с прошлого события;
        цена дошла до нашей ликвидации (кросс, весь капитал за позицию) —
        cur["liq"] = (время, цена) и дальше не смотрим; цена закрытия последней."""
        last = float(cur["avg"])
        if cur.get("liq"):
            return last
        side = cur["side"]
        liq = core.liq_price(self.equity + cur["realized"] - cur["fees"], cur["avg"], cur["coins"], side)
        for t, _o, h, lo, cl in self.px.candles(cur["inst"], cur["last_t"], until):
            worst = lo if side > 0 else h
            cur["mae"] = max(cur["mae"], cur["coins"] * side * (cur["avg"] - worst))
            if liq > 0 and side * (worst - liq) <= 0:
                cur["liq"] = (int(t), liq)
                break
            last = cl
        cur["last_t"] = until
        return last

    def copy_event(self, cur: dict[str, Any], after: int, px: float, acct: int, t: int) -> dict[str, Any] | None:
        """Сделка трейдера по его бумаге: закрыл или развернул — выходим на
        открытии свечи t; долил — наш объём до его нового плеча (ликвидация —
        как у него), только вверх; закрыл часть — та же доля нашего."""
        cur["his_max"] = max(cur["his_max"], abs(after))
        out = after == 0 or (after > 0) != (cur["side"] > 0) or core.copy_closed(after, cur["his_max"])
        if out:
            self.copy_close(cur, t, "кит вышел")
            return None
        c = self.px.candle(cur["inst"], t)
        if c is None:
            return cur
        self.copy_mark(cur, t)
        if cur.get("liq"):
            self.copy_close(cur, t, "ликвидация")
            return None
        ins, side, slip = cur["ins"], cur["side"], self.a.slippage / 100
        lot = lv.dec(ins.get("lotSz")) or Decimal(1)
        his, prev = abs(after), cur["his_prev"]
        target = (cur["sz"] * Decimal(his) / Decimal(prev) / lot).to_integral_value(rounding=ROUND_DOWN) * lot
        by_lev = False
        if his > prev:
            eq = self.equity + cur["realized"] - cur["fees"] + cur["coins"] * side * (c[1] - cur["avg"])
            n = core.copy_notional(eq, c[1], side, 0.0, core.his_leverage(after, px, acct), lv.LEVERAGE * lv.COPY_MAX_MARGIN)
            if n > 0:
                target, by_lev = max(cur["sz"], lv.contract_size(ins, n, c[1])), True
        diff = target - cur["sz"]
        min_sz = lv.dec(ins.get("minSz")) or lot
        if abs(diff) < max(lot, min_sz) or abs(diff) < cur["sz"] * Decimal(repr(lv.COPY_MIN_STEP)):
            if by_lev:
                cur["his_prev"] = his
            return cur
        cur["his_prev"] = his
        add = diff > 0
        px = c[1] * (1 + side * slip if add else 1 - side * slip)
        q = float(abs(diff)) * coin_per_contract(ins, px)
        cur["fees"] += q * px * self.a.fee_taker / 100
        if add:
            cur["avg"] = (cur["coins"] * cur["avg"] + q * px) / (cur["coins"] + q)
            cur["coins"] += q
        else:
            q = min(q, cur["coins"])
            cur["realized"] += q * side * (px - cur["avg"])
            cur["coins"] -= q
        cur["sz"] = target
        cur["notional"] = max(cur["notional"], cur["coins"] * cur["avg"])
        return cur

    def copy_close(self, cur: dict[str, Any], t: int, why: str) -> None:
        """Выход: на открытии свечи t (по рынку) или, если позиция осталась
        открытой к концу данных, — по последнему закрытию."""
        side = cur["side"]
        last = self.copy_mark(cur, self.px.now_ms if why == "открыта" else t)
        if cur.get("liq"):
            t, px = cur["liq"]
            why = "ликвидация"
        elif why == "открыта":
            px, t = last, self.px.now_ms
        else:
            c = self.px.candle(cur["inst"], t)
            px = (c[1] if c is not None else cur["avg"]) * (1 - side * self.a.slippage / 100)
            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100
        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"]
        self.trades.append(Trade(cur["coin"], side, cur["entry_t"], t, cur["entry_px"], 0.0, px, cur["notional"], pnl,
                                 why, cur["mae"], (cur["wallet"],), cur["fees"]))
        if why != "открыта":
            self.equity += pnl
            self.rating.add([cur["wallet"]], pnl > 0)
            self.free_at = t   # ждущие сигналы — с выхода

    def ma30(self, inst: str, now: int, last: float, bar_ms: int = core.MA_BAR_MS) -> float:
        """MA30 графика bar_ms (3 или 15 минут) на момент now — как у живого
        бота: 29 закрытых свечей и идущая — по цене last. Закрытие свечи
        графика — закрытие её последней 3-минутной (свой запрос 15м не нужен).
        Свечи нет — 0 (MA нет)."""
        cur = now // bar_ms * bar_ms
        closes = []
        for k in range(1, core.MA_BARS):
            c = self.px.candle(inst, cur - k * bar_ms + bar_ms - BAR_MS)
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
            self.priority = self.rating.priority()
            # Стопы подряд (по времени выхода) — пауза входов, как у живого бота.
            if t.why == "стоп":
                self.stops_row += 1
                if self.stops_row >= lv.LOSS_STREAK:
                    self.pause_until, self.stops_row = _t + lv.LOSS_PAUSE_MS, 0
            elif t.why == "тейк":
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
        self.check_watch(10**17)   # ждущие сигналы — до конца их 10 минут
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
        # Наш итог по каждому киту сигнала — кто нам нужен (копирование лучших).
        "by_wallet": group(lambda t: t.wallets[0] if t.wallets else "")[:50],
        "leaders": {"days": rp.leader_days, "last": [
            {"wallet": w, "trades": int(r[0]), "wins": int(r[1]), "pnl": round(r[2], 2), "hold_h": round(r[3] / core.HOUR_MS, 1)}
            for w, r in sorted(rp.leaders.items(), key=lambda kv: (-kv[1][1] / kv[1][0], -kv[1][0]))[:30]]},
        "skips": dict(sorted(rp.skips.items(), key=lambda kv: -kv[1])),
        "per_day": round(len(trades) / max(1.0, (now - since) / core.DAY_MS), 2),
        "trades": [row(t) for t in sorted(trades, key=lambda x: x.entry_t)[-100:]],
        # Открытая позиция модели (не дошла до выхода к концу данных — это «сейчас»).
        "active": [{**row(t), "to_tp_pct": round(t.side * (t.tp / t.exit_px - 1) * 100, 3) if t.exit_px and t.tp > 0 else None}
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
        if lv.COPY:
            rp.run_copy(since, now)
        else:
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
        f"маржа {lv.MARGIN_FRAC * 100:g} % × {lv.LEVERAGE}×, "
        + ("копирование трейдеров (за 30 дней до суток: "
           f"{core.TRADER_MIN_TRADES}–{core.TRADER_MAX_TRADES} закрытий, винрейт от {core.TRADER_WINRATE} %, позиции "
           f"не дольше {core.TRADER_MAX_HOLD_MS // core.HOUR_MS} ч): одна позиция за раз, плечо {lv.LEVERAGE}×, размер — "
           f"ликвидация как у него (по его плечу), повтор его доливок и закрытий, закрыл {core.COPY_CLOSE_PCT} % — "
           "закрываем всё"
           + (f"; трейдеров в сутки — от {min(d[1] for d in rp.leader_days)} до {max(d[1] for d in rp.leader_days)}"
              if rp.leader_days else "")
           if lv.COPY else
           f"копирование лучших китов: вход по рынку {lv.chase_rule()}, выход — вместе с китом"
           if lv.LEADERS_ONLY and not lv.FILTERS else
           f"тейк +{lv.TP * 100:g} % от входа, стоп {core.STOP_PCT * 100:g} % от входа кита, вход по рынку "
           f"{lv.chase_rule()}, один кит сильной стороны, в его сторону; MA30 3м и 15м.") + "",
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
