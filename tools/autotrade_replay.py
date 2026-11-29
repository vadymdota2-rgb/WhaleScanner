#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест-повтор по правилам живого бота (autotrade_live.py): копирование
трейдеров Hyperliquid по истории сделок из базы бота (только чтение).

- трейдеры — на каждые сутки (UTC) по их сделкам за 30 дней ДО начала суток
  (без взгляда в будущее, как живой бот): core.pick_traders;
- новую позицию отобранного трейдера бот видит на своём визите опроса по
  кругу (visit_at: в минуту m — номер m mod N из списка суток, «Стоп» и
  простой службы — визитов нет); открыта до первого визита к нему —
  только запомнить («baseline»), открыта и закрыта между визитами — бот её
  не видел («unseen»); бессрочные основной площадки и xyz (lv.scanned);
- увиденная позиция — ждущий сигнал с его точкой входа (средняя цена, как
  на Hyperliquid); за всеми ждущими сразу, каждый до lv.COPY_WAIT_MS от
  визита: первая свеча, где цена не хуже lv.COPY_CHASE от его входа (по
  открытию или по границе внутри свечи — touch), — вход рыночным ордером с
  проскальзыванием; стойл — lv.MAX_OPEN по трети капитала, в каждом одна
  позиция, по одной на бумагу;
- маржа — как у него (core.copy_size; режима его маржи в базе нет —
  --margin, по умолчанию кросс, как у Hyperliquid; входы живого бота — как у
  него): кросс — его капитал — наше стойло (позиция — стойло × его позиция /
  его капитал, не больше 10 стойл), ликвидацию держит весь счёт
  (cross_buffer); изолированная — та же доля стойла, какую он вложил в
  позицию от своего капитала, плечо — его, выше 10× — 10×, ликвидация — по
  марже позиции; по маркировочной цене; не больше доступной маржи;
- его следующие сделки по бумаге бот видит через задержку ведения копии
  (--delay: позиция трейдера с Hyperliquid раз в 30 с) и исполняет по цене
  внутри минуты (px_at): долил — доливаем в его пропорции, пока маржа
  позиции меньше 95 % её стойла, закрыл часть — та же доля (лимитом
  мейкера: без проскальзывания, комиссия мейкера); закрыл 90 %
  (core.COPY_CLOSE_PCT), всё или развернул — закрываем всё по рынку; его
  выход не попал в базу (следующая его сделка — уже с нуля) — выходим на
  ней; цена дошла до его ликвидации — выходим; до нашей — позиция потеряна;
  своего выхода по времени нет — держим, сколько держит он.

Цены — минутные свечи OKX (публичное API, без ключа; по 100 свечей за
запрос) с кешем блоками; маркировочная цена (ликвидация) и история ставок
фандинга OKX; проскальзывание — постоянное плюс влияние размера на оборот
свечи. Бумаги — как у счёта живого бота (--live-dir: его каталог и
исключённые OKX бумаги). Ход — в progress.json. Итог — summary.json и
report.txt.

Точность — по журналам живого бота (--live-dir, calibrate и LiveLog):
комиссии — как у счёта OKX; проскальзывание входа — против его цены на
решении; задержка ведения копии — по его выходам за трейдером; чего
бэктест знать не может, — как было у бота: «Стоп» и простой (on_log),
пропуски по внешним причинам (ручная позиция, отказ OKX, закрытый ключу
рынок…) и маржа с плечом его входа (данные Hyperliquid на тот момент).
Сверка — по сигналу (трейдер, бумага, сторона, когда бот увидел позицию):
совпадение решений, сделок и итога в % (reconcile, accuracy).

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

BAR_MS = 60_000                   # минутные свечи OKX: шаг повтора — не позже минуты после сделки
BAR = "1m"
BACK_DAYS = 7                     # визиты опроса по кругу — не дальше недели (бот выключен дольше — «off»)
Fetch = Callable[[dict[str, Any]], object]


def okx_fetch(body: dict[str, Any]) -> object:
    return core.okx_public(str(body["okx"]), body.get("params") or {})


def candle_ok(r: object) -> bool:
    """Свеча [время, open, high, low, close] и у свечей сделок — оборот за свечу, $."""
    return isinstance(r, list) and len(r) in (5, 6) and all(
        isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in r) \
        and min(r[1:5]) > 0 and (len(r) == 5 or r[5] >= 0)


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
    """Минутные свечи OKX по блокам из 100 (один запрос на блок): цены
    сделок (с оборотом в $) или маркировочной цены (mark) — кеш на
    диске по бумагам; без сети (--offline) — только кеш. В кеш навсегда —
    только ответ OKX за уже закончившийся блок: сбой сети или незаконченный
    блок — лишь на этот прогон (иначе пустой блок от сбоя остался бы навсегда).

    С пулом (pool) — блок запрашивается вместе с двумя следующими (повтор
    идёт вперёд) параллельно; частота
    — общий Limiter; сбой — до 3 попыток."""

    def __init__(self, cache: str, fetch: Fetch, pause: float, offline: bool, now_ms: int,
                 pool: ThreadPoolExecutor | None = None, limiter: Limiter | None = None, mark: bool = False) -> None:
        self.cache, self.fetch, self.offline, self.now_ms = cache, fetch, offline, now_ms
        self.mark = mark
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
        return os.path.join(self.cache, f"replay_{core.safe_name(inst)}_{BAR}{'_mark' if self.mark else ''}.json")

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
        """Свечи блока b: [[время, open, high, low, close(, оборот $)], …] по времени."""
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
                if not self.mark and len(r) > 7:
                    c.append(float(r[7]))   # volCcyQuote — оборот свечи в USDT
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
                rows = self.fetch({"okx": "/api/v5/market/history-mark-price-candles" if self.mark
                                   else "/api/v5/market/history-candles",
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


# Причины пропуска у живого бота, которых бэктест знать не может (окружение,
# а не правила): их решение по сигналу повторяется, а не считается заново.
ENV_CODES = frozenset({"manual_same", "blocked", "market", "rejected", "unverified", "own_unknown", "entering",
                       "unconfirmed", "no_inst", "no_price", "bad_params", "limit_miss", "no_equity", "other"})


LKey = tuple[str, str, int, int]   # сигнал живого бота: трейдер, бумага, сторона, когда бот увидел его позицию (мс)


@dataclass
class LiveLog:
    """Журналы живого бота за период (read_live): сделки, решение по каждому
    сигналу (LKey → «entered» или код пропуска), «Старт»/«Стоп», комиссии
    счёта, маржа и плечо его входов; seen — когда бот видел позиции трейдера
    (трейдер, бумага, сторона) → времена по порядку (для поиска пары)."""
    trades: list[dict[str, Any]]
    decided: dict[LKey, str]
    on_log: list[tuple[int, bool]]
    fee: tuple[float, float] | None          # тейкер, мейкер, %
    sizes: dict[LKey, tuple[float, int, bool]]   # (маржа % капитала, плечо, кросс ли)
    seen: dict[tuple[str, str, int], list[int]]


def read_live(live_dir: str, since: int) -> LiveLog | None:
    """Журналы живого бота (decisions.jsonl с прежней частью .1,
    state.json, trades.jsonl) с момента since; каталога нет — None.
    Испорченные строки — без них."""
    if not live_dir:
        return None
    rows: list[dict[str, Any]] = []
    for name in ("decisions.jsonl.1", "decisions.jsonl"):
        try:
            with open(os.path.join(live_dir, name), encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and all(isinstance(r.get(k), int) and not isinstance(r.get(k), bool)
                                                   for k in ("at", "ts")) and r.get("side") in (1, -1) \
                            and all(isinstance(r.get(k), str) for k in ("code", "wallet", "coin")) and r["at"] >= since:
                        rows.append(r)
        except OSError:
            pass
    decided: dict[LKey, str] = {}
    for r in sorted(rows, key=lambda x: x["at"]):
        key = (r["wallet"], r["coin"], r["side"], r["ts"])
        if decided.get(key) != "entered":
            decided[key] = r["code"]
    on_log: list[tuple[int, bool]] = []
    fee: tuple[float, float] | None = None
    try:
        with open(os.path.join(live_dir, "state.json"), encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict):
            on_log = sorted((int(x[0]), x[1]) for x in st.get("on_log") or []
                            if isinstance(x, list) and len(x) == 2 and lv.num(x[0]) > 0 and isinstance(x[1], bool))
            fr = st.get("fee_rate")
            if isinstance(fr, dict) and all(abs(lv.num(fr.get(k), 99.0)) < 1 for k in ("taker", "maker")):
                fee = (lv.num(fr["taker"]), lv.num(fr["maker"]))
    except (OSError, ValueError, TypeError):
        pass
    trades = live_trades(live_dir, since)
    sizes = {(t["wallet"], str(t["coin"]), int(t["side"]), int(t["sig_ts"])): (float(t["margin_pct"]), int(t["lev"]),
                                                                               t.get("td") == "cross")
             for t in trades if isinstance(t.get("sig_ts"), int) and isinstance(t.get("coin"), str)
             and lv.num(t.get("margin_pct")) > 0 and 1 <= lv.num(t.get("lev")) <= 125}
    seen: dict[tuple[str, str, int], list[int]] = defaultdict(list)
    for w, c, sd, ts in {*decided, *sizes}:
        seen[(w, c, sd)].append(ts)
    return LiveLog(trades, decided, on_log, fee, sizes, {k: sorted(v) for k, v in seen.items()})


def median(xs: Sequence[float]) -> float:
    s = sorted(xs)
    n = len(s)
    return (s[n // 2] + s[(n - 1) // 2]) / 2 if n else 0.0


def exit_lag(con: sqlite3.Connection, L: dict[str, Any]) -> float | None:
    """Задержка выхода живого бота за трейдером, с: закрытие его сделки
    (closed) минус сделка трейдера, после которой его позиции не стало,
    она развернулась или он закрыл core.COPY_CLOSE_PCT % (из базы). Не
    «трейдер вышел», сделки трейдера нет или задержка не в 0…10 мин — None."""
    if L.get("why") != "трейдер вышел" or not isinstance(L.get("coin"), str):
        return None
    rows = con.execute("SELECT ts, start_pos_nanos, sz, side FROM hl_fills WHERE wallet = ? AND coin = ? AND ts >= ? "
                       "AND ts <= ? ORDER BY ts, tid", (L["wallet"], L["coin"], int(L["opened"]), int(L["closed"])))
    peak = 0
    for ts, start, sz, side in rows:
        after = core.position_after(start, sz, side)
        if after is None:
            continue
        peak = max(peak, abs(int(start)), abs(after))
        if after == 0 or (after > 0) != (L["side"] > 0) or core.copy_closed(after, peak):
            lag = (int(L["closed"]) - int(ts)) / 1000
            return lag if 0 <= lag <= 600 else None
    return None


def calibrate(a: argparse.Namespace, lg: LiveLog | None, prices: Prices) -> dict[str, Any]:
    """Затраты и задержка — как у живого бота, если не заданы явно:
    комиссии — его счёта OKX; проскальзывание входа — медиана его цены входа
    против цены OKX на решении (px_dec; у прежних записей — против открытия
    минутной свечи; от 3 сделок; влияние размера тогда уже в нём — --impact 0); задержка ведения копии (--delay) — медиана его
    задержки выхода за трейдером (exit_lag, от 3 выходов). Нет данных —
    оценки: задержка — половина опроса позиции трейдера (раз в 30 с) и
    половина шага службы. Когда бот увидит новую позицию, считает модель
    опроса по кругу (Replay.visit_at)."""
    src: dict[str, str] = {}

    def pick(name: str, live: float | None, default: float) -> None:
        if getattr(a, name) is not None:
            src[name] = "задано"
        elif live is not None:
            setattr(a, name, live)
            src[name] = "живой бот"
        else:
            setattr(a, name, default)
            src[name] = "оценка"

    fee = lg.fee if lg is not None else None
    pick("fee_taker", fee[0] if fee else None, 0.05)
    pick("fee_maker", fee[1] if fee else None, 0.02)
    lags: list[float] = []
    if lg is not None and lg.trades and os.path.isfile(a.db):
        con = core.open_ro(a.db)
        try:
            lags = [x for x in (exit_lag(con, L) for L in lg.trades) if x is not None]
        finally:
            con.close()
    pick("delay", round(median(lags), 1) if len(lags) >= 3 else None, (lv.COPY_POLL_SEC + lv.POLL_SEC) / 2)
    slips: list[float] = []
    for L in lg.trades if lg is not None else []:
        dec_px = lv.num(L.get("px_dec"))
        c = prices.candle(f"{str(L['inst']).split('-', 1)[0]}-USDT-SWAP", int(L["opened"])) if dec_px <= 0 else None
        ref = dec_px if dec_px > 0 else c[1] if c is not None else 0.0
        if ref > 0:
            slips.append(L["side"] * (float(L["px_in"]) / ref - 1) * 100)
    pick("slippage", round(min(1.0, max(0.0, median(slips))), 4) if len(slips) >= 3 else None, 0.05)
    pick("impact", 0.0 if src["slippage"] == "живой бот" else None, 0.5)
    return {"fee_taker_pct": a.fee_taker, "fee_maker_pct": a.fee_maker, "delay_s": a.delay, "slippage_pct": a.slippage,
            "impact_pct": a.impact, "source": src, "samples": {"delay": len(lags), "slippage": len(slips)}}


def his_liq(pos: int, px: float, acct: int, side: int) -> float:
    """Его цена ликвидации (оценка: кросс-маржа Hyperliquid, весь его капитал
    за позицию) — по позиции, цене и капиталу из его сделки; капитала нет — 0."""
    if acct <= 0 or not pos or not px > 0:
        return 0.0
    return max(0.0, core.liq_price(acct / core.NANOS, px, abs(pos) / core.NANOS, side))


def touch(c: list[float], side: int, lim: float) -> float | None:
    """Цена, по которой бот увидит годную цену и войдёт по рынку, на свече c
    (бот смотрит цену каждые несколько секунд): открытие не хуже границы lim
    — по открытию; цена дошла до границы внутри свечи — по границе; не
    дошла — None."""
    if side * (c[1] - lim) <= 0:
        return c[1]
    if side * ((c[3] if side > 0 else c[2]) - lim) <= 0:
        return lim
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
    entry_px: float     # цена входа (с проскальзыванием)
    exit_px: float      # цена выхода; открытая — цена на конец данных
    notional: float     # $ — самая большая позиция за сделку
    pnl: float          # $ с комиссиями
    why: str            # трейдер вышел / трейдер ликвидирован / ликвидация (наша) / открыта
    mae: float          # худший ход против нас внутри сделки, $
    wallet: str         # трейдер
    fees: float         # $ комиссий входа, подстроек и выхода (уже в pnl)
    funding: float = 0.0  # $ фандинга: плюс — заплатили, минус — получили (уже в pnl)
    seen_t: int = 0       # пара в журнале живого бота: когда бот увидел эту позицию (0 — пары нет)
    margin_pct: float = 0.0   # наша маржа на входе, % капитала
    td: str = "cross"         # режим маржи: cross — его капитал — наше стойло; isolated — как у него

    @property
    def open(self) -> bool:
        return self.why == "открыта"


class Replay:
    """Повтор копирования по сделкам базы — те же правила, что у живого бота."""

    def __init__(self, a: argparse.Namespace, prices: Prices, instr: dict[str, dict[str, Any]],
                 progress: Callable[[dict[str, Any]], None], mark: Prices | None = None, funding: Funding | None = None,
                 venue: dict[str, dict[str, Any]] | None = None, blocked: set[str] | None = None,
                 live: LiveLog | None = None) -> None:
        self.a, self.px, self.instr, self.progress = a, prices, instr, progress
        self.mark, self.funding = mark, funding   # маркировочная цена (ликвидация) и ставки фандинга
        self.venue, self.blocked = venue, blocked or set()   # бумаги счёта живого бота (account)
        self.venue_name = "all"
        self.sig = lv.Signals(a.db, keep=True)   # одно соединение с базой на проход
        self.equity = float(a.deposit)
        self.trades: list[Trade] = []
        self.opens: list[dict[str, Any]] = []   # открытые копии (до lv.MAX_OPEN)
        self.free_at = 0   # выход последней позиции — с него ждущие сигналы снова могут войти
        self.liq_at = 0    # стойла заняты, сигналы ждут — ликвидации открытых проверены до этой минуты
        self.skips: defaultdict[str, int] = defaultdict(int)
        self.leaders: dict[str, list[float]] = {}   # трейдеры на текущие сутки (как живой бот)
        self.leaders_day = -1
        self.by_day: dict[int, tuple[dict[str, list[float]], dict[str, int]]] = {}   # сутки → отбор (последние BACK_DAYS + 1)
        self.leader_days: list[list[int]] = []      # [начало суток, сколько трейдеров] — для отчёта
        self.live = live                            # журналы живого бота (read_live) — то, чего бэктест не знает
        self.decided: dict[LKey, str] = {}          # сигнал из журнала бота → «entered» или код пропуска — для сверки
        self.live_sizes = 0                         # входов с маржой и плечом живого бота

    def skip(self, code: str, sg: dict[str, Any] | None = None) -> None:
        """Пропуск сигнала: счётчик и решение по сигналу, у которого есть пара
        в журнале живого бота (для сверки)."""
        self.skips[code] += 1
        if sg is not None and sg.get("lkey") is not None:
            self.decided[sg["lkey"]] = code

    def visit_at(self, wallet: str, ts: int) -> int | str:
        """Когда живой бот увидит позицию, открытую в ts (мс), — как его опрос
        по кругу (Trader.scan): в минуту m — отобранный номер m mod N из
        отсортированного списка суток этой минуты (после полуночи — новый
        список); бот был выключен или служба не работала (is_off) — визита
        нет, следующий. Не отобран в сутки визита — «not_leader»; бот
        выключен дольше BACK_DAYS суток — «off»."""
        step = lv.SCAN_SEC * 1000
        m = ts // step + 1
        while m * step <= ts + BACK_DAYS * core.DAY_MS:
            day = m * step // core.DAY_MS
            idx = self.day_pick(day)[1]
            i = idx.get(wallet)
            if i is None:
                return "not_leader"
            v = m + (i - m) % len(idx)
            if v * step // core.DAY_MS != day:
                m = (day + 1) * core.DAY_MS // step   # круг перешёл полночь — по списку новых суток
            elif self.is_off(v * step):
                m = v + 1
            else:
                return v * step
        return "off"

    def seen_before(self, wallet: str, ts: int) -> bool:
        """Был ли у живого бота визит к трейдеру до его сделки ts, пока тот
        отобран без перерыва (бот включён): первый визит только запоминает
        позиции — позиция, открытая до него, не сигнал (Trader.scan). Не
        дальше BACK_DAYS суток назад."""
        step = lv.SCAN_SEC * 1000
        m = (ts - 1) // step
        for _ in range(BACK_DAYS + 1):
            day = m * step // core.DAY_MS
            idx = self.day_pick(day)[1]
            i = idx.get(wallet)
            if i is None:
                return False   # в эти сутки не отобран — позиции его бот забыл
            v = m - (m - i) % len(idx)
            while v * step >= day * core.DAY_MS:
                if not self.is_off(v * step):
                    return True
                v -= len(idx)
            m = day * core.DAY_MS // step - 1
        return False

    def live_key(self, wallet: str, coin: str, side: int, ts: int, t: int) -> LKey | None:
        """Пара сигнала в журнале живого бота: та же позиция (трейдер, бумага,
        сторона), бот увидел её не раньше сделки ts и не позже lv.COPY_WAIT_MS
        после — ближайшая к визиту t по модели опроса."""
        if self.live is None:
            return None
        got = [x for x in self.live.seen.get((wallet, coin, side), []) if ts <= x <= ts + lv.COPY_WAIT_MS]
        return (wallet, coin, side, min(got, key=lambda x: abs(x - t))) if got else None

    def is_off(self, t: int) -> bool:
        """Живой бот был выключен («Стоп») в момент t (state.on_log); до
        первой записи — неизвестно: считаем включённым."""
        log = self.live.on_log if self.live is not None else []
        i = bisect.bisect_right(log, (t, True)) - 1
        return i >= 0 and not log[i][1]

    def eq_now(self, t: int) -> float:
        """Капитал в момент t, как totalEq у OKX: закрытые сделки плюс у
        открытых — частичные итоги, комиссии, фандинг и нереализованный итог
        по цене открытия свечи t."""
        e = self.equity
        for c in self.opens:
            k = self.px.candle(c["inst"], t)
            px = k[1] if k is not None else c["avg"]
            e += c["realized"] - c["fees"] - c["funding"] + c["coins"] * c["side"] * (px - c["avg"])
        return e

    def avail(self, t: int) -> float:
        """Доступная маржа в момент t (как у живого бота): капитал минус маржа открытых копий."""
        return max(0.0, self.eq_now(t) - float(sum(c["margin"] for c in self.opens)))

    def day_pick(self, day: int) -> tuple[dict[str, list[float]], dict[str, int]]:
        """Отобранные трейдеры на сутки day — по их сделкам за core.LEADER_DAYS
        до начала суток (как живой бот, без будущего) — и их номера в круге
        опроса (по порядку). Сутки визита, сделки и прошлых визитов
        чередуются — каждые считаем раз (кеш — BACK_DAYS + 1 последних)."""
        if day not in self.by_day:
            start = day * core.DAY_MS
            got = core.pick_traders(self.sig.leader_results(start - core.LEADER_DAYS * core.DAY_MS, start), start)
            top = max([day, *self.by_day])
            self.by_day = {d: v for d, v in self.by_day.items() if d >= top - BACK_DAYS}
            self.by_day[day] = (got, {w: i for i, w in enumerate(sorted(got))})
            if all(d[0] != start for d in self.leader_days):
                self.leader_days.append([start, len(got)])
        return self.by_day[day]

    def leaders_at(self, now: int) -> dict[str, list[float]]:
        """Отобранные трейдеры на сутки момента now (day_pick)."""
        day = now // core.DAY_MS
        if day != self.leaders_day:
            self.leaders = self.day_pick(day)[0]
            self.leaders_day = day
        return self.leaders

    def run(self, since: int, until: int) -> None:
        """Копирование трейдеров по истории (как живой бот): позиций — до
        lv.MAX_OPEN сразу; новая позиция отобранного трейдера — ждущий сигнал
        (copy_signal) с его точкой входа; за всеми ждущими сразу, каждый до
        lv.COPY_WAIT_MS от его сделки (+ задержка опроса): свеча, где цена не
        хуже lv.COPY_CHASE от его входа, — вход (copy_wait); размер — от стойла,
        кросс или изолированная, как у него (copy_open); его
        следующие сделки по бумаге — когда бот их видит (задержка ведения копии): долил —
        доливаем в его пропорции (до 95 % стойла), закрыл часть — закрываем ту же долю,
        закрыл 90 % позиции и больше (core.COPY_CLOSE_PCT), закрыл всё или
        развернул — закрываем всё; его выход не попал в базу — выходим, как
        увидим; цена дошла до его ликвидации — выходим; до нашей — позиция
        потеряна (как на бирже); своего выхода по времени нет."""
        con = core.open_ro(self.a.db)
        pending: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            total = con.execute("SELECT COUNT(*) FROM hl_fills WHERE ts >= ? AND ts <= ?", (since, until)).fetchone()[0]
            rows = con.execute(
                "SELECT tid, wallet, coin, dir_code, ts, start_pos_nanos, sz, side, px, leverage, account_value_nanos "
                "FROM hl_fills WHERE ts >= ? AND ts <= ? ORDER BY ts, tid", (since, until))
            done, last_note, last_save = 0, 0.0, time.time()
            while batch := rows.fetchmany(5000):
                for _tid, wallet, coin, code, ts, start, sz, side, px, lev, acct in batch:
                    done += 1
                    was = start if start is not None else 0 if code in (core.OPEN_LONG, core.OPEN_SHORT) else None
                    after = core.position_after(was, sz, side)
                    if after is None or was is None or not lv.scanned(str(coin)):
                        continue   # спот и HIP-3 не из опроса по кругу бот не видит
                    te = int(ts) + int(self.a.delay * 1000)   # бот видит его сделку (позиция с Hyperliquid раз в 30 с)
                    if pending and len(self.opens) >= lv.MAX_OPEN and te // BAR_MS * BAR_MS > self.liq_at:
                        self.free_liquidated(te // BAR_MS * BAR_MS)
                    if pending and len(self.opens) < lv.MAX_OPEN:
                        self.copy_wait(pending, te // BAR_MS * BAR_MS)   # цена дошла раньше этой сделки — вход
                    key = (str(wallet), str(coin))
                    for cur in [c for c in self.opens if (c["wallet"], c["coin"]) == key]:
                        self.copy_event(cur, after, lv.num(px), int(lv.num(acct)), te,
                                        int(start) if start is not None else None)   # позиция до сделки — только из базы
                    sg = pending.get(key)
                    if sg is not None:
                        # Его сделка, пока ждём цену: вышел (или закрыл 90 %) — сигнал
                        # снят; иначе — его позиция и капитал сейчас (для размера).
                        # До визита бот этой позиции ещё не видел: закрыл — бот
                        # её не увидит («unseen»); убавил — увидит меньшую.
                        seen = int(ts) >= sg["t"]
                        sg["his_max"] = max(sg["his_max"], abs(after)) if seen else abs(after)
                        if not seen and (after == 0 or (after > 0) != (sg["side"] > 0)):
                            del pending[key]
                            self.skip("unseen")
                        elif after == 0 or (after > 0) != (sg["side"] > 0) or core.copy_closed(after, sg["his_max"]):
                            del pending[key]
                            self.skip("whale_out", sg)
                        else:
                            if abs(after) > abs(sg["after"]) and lv.num(px) > 0:   # долил до визита — средняя, как на Hyperliquid
                                sg["avg"] = (abs(sg["after"]) * sg["avg"] + (abs(after) - abs(sg["after"])) * lv.num(px)) / abs(after)
                                sg["lim"] = sg["avg"] / sg["scale"] * (1 + sg["side"] * lv.COPY_CHASE)
                            sg.update(after=after, lev_px=lv.num(px), acct=int(lv.num(acct)), lev=lv.num(lev))
                    if after == 0 or (was != 0 and (was > 0) == (after > 0)):
                        continue   # не новая позиция
                    sig = self.copy_signal(key[0], key[1], after, lv.num(px), int(lv.num(acct)), int(ts), lv.num(lev))
                    if sig is not None:
                        pending[key] = sig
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
        if pending:
            self.copy_wait(pending, self.px.now_ms)
        for cur in list(self.opens):
            self.copy_close(cur, self.px.now_ms, "открыта")
        self.px.save()
        self.progress({"stage": "готово", "done": total, "total": total, "trades": len(self.trades),
                       "requests": self.requests()})

    def free_liquidated(self, t: int) -> None:
        """Стойла заняты, сигналы ждут: позиция, которую ликвидировала биржа
        (или трейдера — выходим), закрыта в свою минуту, а не на следующей
        сделке её трейдера, — стойло свободно с неё (раз в минуту t)."""
        self.liq_at = t
        for cur in list(self.opens):
            self.copy_mark(cur, t)
            if cur.get("liq"):
                self.copy_close(cur, t, "ликвидация")

    def copy_signal(self, wallet: str, coin: str, after: int, px: float, acct: int, ts: int,
                    lev: float = 0.0) -> dict[str, Any] | None:
        """Новая позиция трейдера (его сделка в ts; бот видит её на своём
        опросе по кругу — визит t, visit_at) — ждущий сигнал с его точкой
        входа px; не отобран, бот выключен, визита к нему до сделки не было
        (первый визит только запоминает позиции — «baseline»), живой бот
        пропустил его по внешней причине (ENV_CODES), бумаги нет на OKX или
        другой актив — причина пропуска в skips."""
        side = 1 if after > 0 else -1
        t = self.visit_at(wallet, ts)
        if isinstance(t, str):
            self.skip(t)
            return None
        if not self.seen_before(wallet, ts):
            self.skip("baseline")
            return None
        lkey = self.live_key(wallet, coin, side, ts, t)

        def skip(code: str) -> None:
            self.skip(code, {"lkey": lkey})

        env = self.live.decided.get(lkey) if self.live is not None and lkey is not None else None
        if env in ENV_CODES:
            skip(str(env))   # чего бэктест знать не может (ручная позиция, отказ OKX…) — как у бота
            return None
        base, scale = core.okx_candidate(coin)
        inst = f"{base}-USDT-SWAP"   # цены — по USDT-SWAP; на европейском счёте контракт — его XPERP (venue)
        ins = self.venue.get(base) if self.venue is not None else self.instr.get(inst)
        c = self.px.candle(inst, t) if ins else None
        if not ins or c is None:
            skip("no_inst" if not ins else "no_price")
            return None
        if inst in self.blocked or ins.get("instId") in self.blocked:
            skip("blocked")
            return None
        if not px > 0 or abs(c[1] * scale / px - 1) > lv.MATCH_TOL:
            skip("other_asset")
            return None
        return {"wallet": wallet, "coin": coin, "inst": inst, "ins": ins, "side": side, "after": after, "lev_px": px,
                # Ждём цену lv.COPY_WAIT_MS с тех пор, как бот увидел позицию (визит t), как живой бот.
                "acct": acct, "lev": lev, "ts": t, "t": t, "lim": px / scale * (1 + side * lv.COPY_CHASE),
                "his_max": abs(after), "scale": scale, "lkey": lkey, "avg": px}

    def copy_wait(self, pending: dict[tuple[str, str], dict[str, Any]], until: int) -> None:
        """Ждущие сигналы — по свечам до until (не включая), пока есть место
        (lv.MAX_OPEN), с выхода последней позиции (free_at): по порядку свечей —
        где цена дошла до границы lv.COPY_CHASE от входа его трейдера (лонг —
        не выше, шорт — не ниже; touch), — вход на ней (copy_open); бумага уже
        занята своей позицией — сигнал ждёт её выхода. Сигнал старше
        lv.COPY_WAIT_MS от его сделки без такой цены — пропуск «chase»;
        живой бот в это время был выключен («Стоп», is_off) — свечи не в счёт,
        окно вышло так — пропуск «off»."""
        while pending and len(self.opens) < lv.MAX_OPEN:
            held = {c["inst"] for c in self.opens}
            best: tuple[int, tuple[str, str], float] | None = None
            for key, sg in list(pending.items()):
                if sg["inst"] in held:
                    if until > sg["ts"] + lv.COPY_WAIT_MS:
                        del pending[key]   # окно вышло, а бумага всё это время была занята
                        self.skip("own_same", sg)
                    continue
                t, end = max(sg["t"], self.free_at), min(until, sg["ts"] + lv.COPY_WAIT_MS + 1)
                while t < end and (best is None or t < best[0]):
                    if self.is_off(t):
                        sg["off"] = True
                        t += BAR_MS
                        continue
                    c = self.px.candle(sg["inst"], t)
                    got = touch(c, sg["side"], sg["lim"]) if c is not None else None
                    if got is not None:
                        best = (t, key, got)
                        break
                    t += BAR_MS
                sg["t"] = t
                if best is not None and best[1] == key:
                    continue
                if t > sg["ts"] + lv.COPY_WAIT_MS:
                    del pending[key]   # окно вышло: цена не дошла или всё это время была своя позиция
                    self.skip("own_open" if self.free_at > sg["ts"] + lv.COPY_WAIT_MS
                              else "off" if sg.get("off") else "chase", sg)
            if best is None:
                return
            self.copy_open(pending.pop(best[1]), best[0], best[2])

    def copy_open(self, sg: dict[str, Any], t: int, o: float) -> dict[str, Any] | None:
        """Вход по ждущему сигналу на свече t по цене o (открытие или граница —
        touch) рыночным ордером: с проскальзыванием (slip) — может выйти и за
        границу (его вход ± lv.COPY_CHASE); трейдер уже не отобран или объём
        меньше минимума — пропуск. Размер — core.copy_size от стойла (трети
        капитала; для сигнала это весь депозит): кросс — его капитал — наше
        стойло (позиция — стойло × его позиция / его капитал, не больше 10
        стойл); изолированная — его доля капитала в позиции, плечо — его (не
        выше 10×); его данных нет — 5 % стойла × 10×, изолированная; не больше
        доступной маржи. Режима его маржи в базе нет — --margin (по умолчанию
        кросс, как у Hyperliquid). Живой бот входил по этому сигналу — маржа (% капитала),
        плечо и режим — как у него: он брал данные трейдера с Hyperliquid в тот
        момент, бэктест их не знает."""
        if sg["wallet"] not in self.leaders_at(t):
            self.skip("not_leader", sg)
            return None
        ins, side = sg["ins"], sg["side"]
        avail, eq = self.avail(t), self.eq_now(t)
        cap = eq / lv.MAX_OPEN   # стойло — треть капитала
        his = self.live.sizes.get(sg["lkey"]) if self.live is not None and sg["lkey"] is not None else None
        if his is not None:
            margin, lev, cross = eq * his[0] / 100, his[1], his[2]
            self.live_sizes += 1
        else:
            cross = self.a.margin == "cross"
            margin, lev = core.copy_size(cap, abs(sg["after"]) / core.NANOS * sg["lev_px"], sg["lev"],
                                         sg["acct"] / core.NANOS, cross=cross)
        if margin <= 0:
            margin, lev, cross = cap * lv.MARGIN_FRAC, lv.LEVERAGE, False
        margin = min(margin, avail)
        n = margin * lev
        entry = o * (1 + side * self.slip(sg["inst"], t, n))
        sz = lv.contract_size(ins, n, entry)
        if avail <= 0 or sz <= 0:
            self.skip("no_equity" if avail <= 0 else "min_size", sg)
            return None
        coins = float(sz) * coin_per_contract(ins, entry)
        self.skip("entered", sg)
        cur = {"wallet": sg["wallet"], "coin": sg["coin"], "inst": sg["inst"], "ins": ins, "side": side, "scale": sg["scale"],
               "his_liq": his_liq(sg["after"], sg["lev_px"], sg["acct"], side) / sg["scale"],
               "his_prev": abs(sg["after"]), "his_max": sg["his_max"], "sz": sz, "coins": coins, "avg": entry,
               "entry_px": entry, "entry_t": t, "last_t": t, "fees": coins * entry * self.a.fee_taker / 100,
               "funding": 0.0, "realized": 0.0, "mae": 0.0, "notional": coins * entry,
               "lev": lev, "margin": coins * entry / lev, "slot_cap": cap, "td": "cross" if cross else "isolated",
               "seen_t": sg["lkey"][3] if sg["lkey"] is not None else 0,
               "margin_pct": round(coins * entry / lev / eq * 100, 3) if eq > 0 else 0.0}
        self.opens.append(cur)
        return cur

    def slip(self, inst: str, t: int, notional: float) -> float:
        """Проскальзывание рыночного ордера на свече t, доля: --slippage плюс
        влияние размера (закон квадратного корня) --impact × √(наш объём /
        оборот свечи), не больше --impact; оборота нет — весь --impact."""
        base, impact = float(self.a.slippage) / 100, float(self.a.impact) / 100
        if impact <= 0:
            return base
        c = self.px.candle(inst, t)
        vq = c[5] if c is not None and len(c) > 5 else 0.0
        share = min(1.0, notional / vq) if vq > 0 else 1.0
        return base + impact * math.sqrt(share)

    def cross_buffer(self, cur: dict[str, Any], t: int) -> float:
        """Сколько капитала держит кросс-позицию cur в момент t (оценка, как
        у OKX: кросс держит весь счёт): капитал без её нереализованного итога
        минус маржа остальных позиций (изолированных — их, кросс — начальная)."""
        k = self.px.candle(cur["inst"], t)
        own = float(cur["coins"] * cur["side"] * ((k[1] if k is not None else cur["avg"]) - cur["avg"]))
        return self.eq_now(t) - own - float(sum(c["margin"] for c in self.opens if c is not cur))

    def copy_mark(self, cur: dict[str, Any], until: int) -> float:
        """Позиция с прошлого события до свечи until: цена дошла до его
        ликвидации (он ликвидирован — выходим по рынку) или до нашей
        (изолированная — маржа позиции, кросс — свободный капитал счёта,
        cross_buffer) — по маркировочной цене, как у биржи (её
        свечей нет — по цене сделок): cur["liq"] = (время, цена, причина) и
        дальше не смотрим; провал внутри сделки — по ценам сделок; фандинг —
        по ставкам OKX в эти часы. Возвращает цену закрытия последней свечи."""
        last = float(cur["avg"])
        if cur.get("liq"):
            return last
        side, inst, start = cur["side"], cur["inst"], cur["last_t"]
        liq = core.liq_price(self.cross_buffer(cur, start) if cur["td"] == "cross" else cur["margin"] - cur["funding"],
                             cur["avg"], cur["coins"], side)
        his = float(cur.get("his_liq") or 0.0)
        levels = [(x, why) for x, why in ((his, "трейдер ликвидирован"), (liq, "ликвидация"))
                  if x > 0 and (why == "ликвидация" or liq <= 0 or side * (x - liq) > 0)]   # его — раньше нашей
        end = until
        if levels:
            marks = list(self.mark.candles(inst, start, until)) if self.mark is not None else []
            for t, _o, h, lo, *_ in marks or self.px.candles(inst, start, until):
                hit = next(((x, why) for x, why in levels if side * ((lo if side > 0 else h) - x) <= 0), None)
                if hit is not None:
                    cur["liq"], end = (int(t), hit[0], hit[1]), int(t)
                    cur["mae"] = max(cur["mae"], cur["coins"] * side * (cur["avg"] - hit[0]))
                    break
        for _t, _o, h, lo, cl, *_ in self.px.candles(inst, start, end):
            cur["mae"] = max(cur["mae"], cur["coins"] * side * (cur["avg"] - (lo if side > 0 else h)))
            last = cl
        for ft, rate in self.funding.between(inst, start, end) if self.funding is not None else ():
            c = self.px.candle(inst, ft)
            cur["funding"] += side * rate * cur["coins"] * (c[1] if c is not None else last)
        cur["last_t"] = until
        return last

    def px_at(self, inst: str, te: int) -> float | None:
        """Цена в момент te (мс) внутри минутной свечи: от открытия к закрытию
        по доле минуты (ожидание цены между ними, когда известны только
        они); свечи нет — None."""
        t = te // BAR_MS * BAR_MS
        c = self.px.candle(inst, t)
        return None if c is None else c[1] + (c[4] - c[1]) * (te - t) / BAR_MS

    def copy_event(self, cur: dict[str, Any], after: int, px: float, acct: int, te: int, was: int | None = None) -> dict[str, Any] | None:
        """Сделка трейдера по его бумаге, бот видит её в te (мс): закрыл или
        развернул — выходим по цене в te (px_at); долил — доливаем в его пропорции (пока маржа позиции меньше 95 % её стойла; сколько хватит
        доступной маржи); закрыл часть — та же доля нашего. До этой сделки он уже был без позиции или в другую сторону
        (was) — его выход в базу не попал: выходим сейчас (живой бот вышел бы
        раньше — он сверяет позицию с Hyperliquid раз в 30 с)."""
        if was is not None and (was == 0 or (was > 0) != (cur["side"] > 0)):
            self.copy_close(cur, te, "трейдер вышел")
            self.skip("missed_exit")
            return None
        cur["his_max"] = max(cur["his_max"], abs(after))
        out = after == 0 or (after > 0) != (cur["side"] > 0) or core.copy_closed(after, cur["his_max"])
        if out:
            self.copy_close(cur, te, "трейдер вышел")
            return None
        t = te // BAR_MS * BAR_MS
        p_now = self.px_at(cur["inst"], te)
        if p_now is None:
            return cur
        self.copy_mark(cur, t)
        if cur.get("liq"):
            self.copy_close(cur, t, "ликвидация")
            return None
        cur["his_liq"] = his_liq(after, px, acct, cur["side"]) / cur["scale"]
        ins, side = cur["ins"], cur["side"]
        lot = lv.dec(ins.get("lotSz")) or Decimal(1)
        his, prev = abs(after), cur["his_prev"]
        target = (cur["sz"] * Decimal(his) / Decimal(prev) / lot).to_integral_value(rounding=ROUND_DOWN) * lot
        if his > prev:   # долив — пока маржа позиции меньше core.COPY_ADD_MAX её стойла
            room = max(0.0, min(core.COPY_ADD_MAX * cur["slot_cap"] - cur["margin"], self.avail(t)))
            target = min(target, cur["sz"] + lv.contract_size(ins, room * cur["lev"], p_now))
        diff = target - cur["sz"]
        min_sz = lv.dec(ins.get("minSz")) or lot
        if abs(diff) < max(lot, min_sz) or abs(diff) < cur["sz"] * Decimal(repr(lv.COPY_MIN_STEP)):
            return cur
        cur["his_prev"] = his
        add = diff > 0
        # Лимит мейкера по своей стороне стакана (как живой бот): по цене в te,
        # без проскальзывания, комиссия мейкера (оценка: исполнился сразу).
        px = p_now
        q = float(abs(diff)) * coin_per_contract(ins, px)
        cur["fees"] += q * px * self.a.fee_maker / 100
        if add:
            cur["avg"] = (cur["coins"] * cur["avg"] + q * px) / (cur["coins"] + q)
            cur["coins"] += q
            cur["margin"] += q * px / cur["lev"]
        else:
            q = min(q, cur["coins"])
            cur["realized"] += q * side * (px - cur["avg"])
            cur["margin"] *= (cur["coins"] - q) / cur["coins"]
            cur["coins"] -= q
        cur["sz"] = target
        cur["notional"] = max(cur["notional"], cur["coins"] * cur["avg"])
        return cur

    def copy_close(self, cur: dict[str, Any], t: int, why: str) -> None:
        """Выход в момент t (мс) по рынку — по цене в t (px_at) или, если
        позиция осталась открытой к концу данных, — по последнему закрытию."""
        side = cur["side"]
        last = self.copy_mark(cur, self.px.now_ms if why == "открыта" else t // BAR_MS * BAR_MS)
        if cur.get("liq"):
            t, level, why = cur["liq"]
            px = level   # наша ликвидация — по её цене, без комиссии
            if why != "ликвидация":   # он ликвидирован — выходим по рынку
                px = level * (1 - side * self.slip(cur["inst"], t, cur["coins"] * level))
                cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100
        elif why == "открыта":
            px, t = last, self.px.now_ms
        else:
            got = self.px_at(cur["inst"], t)
            mid = got if got is not None else cur["avg"]
            px = mid * (1 - side * self.slip(cur["inst"], t // BAR_MS * BAR_MS, cur["coins"] * mid))
            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100
        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"] - cur["funding"]
        self.trades.append(Trade(cur["coin"], side, cur["entry_t"], t, cur["entry_px"], px, cur["notional"], pnl,
                                 why, cur["mae"], cur["wallet"], cur["fees"], cur["funding"], cur["seen_t"],
                                 cur["margin_pct"], cur["td"]))
        if cur in self.opens:
            self.opens.remove(cur)
        if why != "открыта":
            self.equity += pnl
            self.free_at = t   # ждущие сигналы — с выхода

    def requests(self) -> int:
        return self.px.requests + (self.mark.requests if self.mark is not None else 0) \
            + (self.funding.requests if self.funding is not None else 0)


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


def live_trades(live_dir: str, since: int) -> list[dict[str, Any]]:
    """Закрытые сделки живого бота (live/trades.jsonl) со входом не раньше
    since — для сверки: только копии трейдера (в записи — его кошелёк);
    сделки прежних стратегий (сигналы китов, тейк, стоп — без кошелька) с
    копированием не сравнить. Испорченные строки — без них."""
    out: list[dict[str, Any]] = []
    try:
        with open(os.path.join(live_dir, "trades.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or not isinstance(r.get("inst"), str) or r.get("side") not in (1, -1) \
                        or not isinstance(r.get("wallet"), str) or not r["wallet"]:
                    continue
                nums = [r.get(k) for k in ("opened", "closed", "px_in", "px_out", "pnl", "notional")]
                if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in nums):
                    continue
                if r["opened"] >= since and r["px_in"] > 0 and r["px_out"] > 0 and r["notional"] > 0:
                    out.append(r)
    except OSError:
        pass
    return sorted(out, key=lambda r: r["opened"])


def reconcile(live: Sequence[dict[str, Any]], model: Sequence[Trade], now: int,
              live_dec: dict[LKey, str] | None = None, model_dec: dict[LKey, str] | None = None) -> dict[str, Any]:
    """Сверка бэктеста с настоящими сделками бота за тот же период: пара —
    тот же сигнал (трейдер, бумага, сторона и когда бот увидел его позицию —
    sig_ts, у бэктеста — seen_t), если он записан; у прежних записей — та же
    бумага, сторона и трейдер, вход бэктеста не дальше lv.COPY_WAIT_MS от
    входа бота — ближайший. Разницы — в %: вход и выход
    (плюс — бэктест получил цену лучше бота), итог сделки (п. п. от номинала:
    бэктест минус бот). Сделки только у бэктеста — с первого входа бота.
    Точность (accuracy): решения — по сигналам из журнала бота, где решили
    оба (вошли или нет — одинаково); сделки — сколько сделок бота есть и в
    бэктесте; итог — насколько сумма итогов пар (п. п.) у бэктеста близка к
    боту (100 — равна)."""
    closed = [t for t in model if not t.open]
    used: set[int] = set()
    pairs: list[tuple[dict[str, Any], Trade | None]] = []
    for L in live:
        base = str(L["inst"]).split("-", 1)[0]
        sig = L.get("sig_ts") if isinstance(L.get("sig_ts"), int) else None
        best: tuple[int, int] | None = None
        for i, R in enumerate(closed):
            if i in used or R.side != L["side"] or R.wallet != L["wallet"] or core.okx_candidate(R.coin)[0] != base:
                continue
            if sig is not None and R.seen_t:
                if R.seen_t == sig:
                    best = (0, i)
                    break
                continue
            d = abs(R.entry_t - int(L["opened"]))
            if d <= lv.COPY_WAIT_MS and (best is None or d < best[0]):
                best = (d, i)
        if best is not None:
            used.add(best[1])
        pairs.append((L, closed[best[1]] if best is not None else None))
    start = int(live[0]["opened"]) if live else now
    only = [R for i, R in enumerate(closed) if i not in used and R.entry_t >= start]
    both = [(L, R) for L, R in pairs if R is not None]

    def avg(xs: list[float]) -> float:
        return round(sum(xs) / len(xs), 3) if xs else 0.0

    def pct(L: dict[str, Any]) -> float:
        return float(L["pnl"]) / float(L["notional"]) * 100

    def r_pct(R: Trade) -> float:
        return R.pnl / R.notional * 100 if R.notional else 0.0

    rows = [{"coin": str(L["inst"]).split("-", 1)[0], "side": int(L["side"]), "live_in": int(L["opened"]),
             "live_px_in": float(L["px_in"]), "live_px_out": float(L["px_out"]), "live_pct": round(pct(L), 3),
             "live_why": str(L.get("why", "")),
             **({"model_in": R.entry_t, "model_px_in": R.entry_px, "model_px_out": R.exit_px, "model_pct": round(r_pct(R), 3),
                 "model_why": R.why} if R is not None else {})} for L, R in pairs[-30:]]
    ld, md = live_dec or {}, model_dec or {}
    common = [t for t in ld if t in md]
    same = sum((ld[t] == "entered") == (md[t] == "entered") for t in common)
    sum_l, sum_m = sum(pct(L) for L, _R in both), sum(r_pct(R) for _L, R in both)
    scale = sum(abs(pct(L)) for L, _R in both)
    accuracy = {
        "decisions": len(common), "decisions_same": same,
        "decisions_pct": round(100 * same / len(common), 1) if common else None,
        "trades_pct": round(100 * len(both) / len(live), 1) if live else None,
        "pnl_live_pct": round(sum_l, 3), "pnl_model_pct": round(sum_m, 3),
        "pnl_pct": round(max(0.0, 100 - abs(sum_m - sum_l) / scale * 100), 1) if scale > 0 else None,
        "entry_abs_pct": avg([abs(L["px_in"] - R.entry_px) / L["px_in"] * 100 for L, R in both]),
        "exit_abs_pct": avg([abs(R.exit_px - L["px_out"]) / L["px_out"] * 100 for L, R in both]),
    }
    return {
        "accuracy": accuracy,
        "from": start, "live": len(live), "matched": len(both), "live_only": len(live) - len(both), "model_only": len(only),
        "entry_delay_min": avg([(R.entry_t - int(L["opened"])) / 60_000 for L, R in both]),
        "entry_diff_pct": avg([L["side"] * (L["px_in"] - R.entry_px) / L["px_in"] * 100 for L, R in both]),
        "exit_diff_pct": avg([L["side"] * (R.exit_px - L["px_out"]) / L["px_out"] * 100 for L, R in both]),
        "pct_diff": avg([r_pct(R) - pct(L) for L, R in both]),
        "same_exit": sum(1 for L, R in both if (R.why == "ликвидация") == ("ликвидац" in str(L.get("why", "")))),
        "rows": rows,
    }


def summary(a: argparse.Namespace, rp: Replay, since: int, now: int, cal: dict[str, Any] | None = None) -> dict[str, Any]:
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
        # Изолированная маржа: его доля капитала от стойла (slot_pct % капитала), плечо — его, не выше leverage;
        # доливы — до max_margin_pct % стойла.
        "sizing": {"deposit": a.deposit, "deposit_end": round(rp.equity, 2), "leverage": lv.LEVERAGE,
                   "max_margin_pct": core.COPY_ADD_MAX * 100, "max_open": lv.MAX_OPEN, "margin_mode": a.margin,
                   "slot_pct": round(100 / lv.MAX_OPEN, 2),
                   "fee_taker_pct": a.fee_taker, "fee_maker_pct": a.fee_maker, "slippage_pct": a.slippage,
                   "impact_pct": a.impact},
        # Фандинг за все сделки, $: плюс — заплатили (уже в итогах).
        "funding": round(sum(t.funding for t in trades), 2),
        # Бумаги: как у счёта живого бота (eea — только XPERP, global — все USDT-SWAP) или все (all).
        "venue": {"name": rp.venue_name, "coins": len(rp.venue) if rp.venue is not None else len(rp.instr),
                  "blocked": len(rp.blocked)},
        "data": {"signals": sum(rp.skips.values()), "requests": rp.requests(),
                 "errors": rp.px.errors + (rp.mark.errors if rp.mark is not None else 0)
                 + (rp.funding.errors if rp.funding is not None else 0)},
        "full": st_all, "first": stats(first), "last": st_last,
        # Итог первой и второй половины периода: плюс в обеих — не случайность
        # одного удачного отрезка (комиссии — full.fees, итог до них — net + fees).
        "halves": halves(trades, since, now),
        "equity": curve,
        "by_coin": group(lambda t: t.coin),
        "by_exit": group(lambda t: t.why),
        # Наш итог по каждому трейдеру — кто нам нужен.
        "by_wallet": group(lambda t: t.wallet)[:50],
        "leaders": {"days": sorted(d for d in rp.leader_days if d[0] >= since // core.DAY_MS * core.DAY_MS), "last": [
            {"wallet": w, "trades": int(r[0]), "wins": int(r[1]), "pnl": round(r[2], 2), "hold_h": round(r[3] / core.HOUR_MS, 1)}
            for w, r in sorted(rp.leaders.items(), key=lambda kv: (-kv[1][1] / kv[1][0], -kv[1][0]))[:30]]},
        "skips": dict(sorted(rp.skips.items(), key=lambda kv: -kv[1])),
        "per_day": round(len(trades) / max(1.0, (now - since) / core.DAY_MS), 2),
        "trades": [row(t) for t in sorted(trades, key=lambda x: x.entry_t)[-100:]],
        # Открытая позиция модели (не дошла до выхода к концу данных — это «сейчас»).
        "active": [row(t) for t in trades if t.open],
        # Затраты и задержка: заданы, как у живого бота (calibrate) или оценка.
        **({"calibration": {**cal, "live_sizes": rp.live_sizes}} if cal is not None else {}),
        **({"check": reconcile(rp.live.trades if rp.live is not None else [], trades, now,
                               rp.live.decided if rp.live is not None else None, rp.decided)} if a.live_dir else {}),
    }


VENUES = {"eea": "как у счёта: европейский OKX, бессрочные XPERP", "global": "как у счёта: глобальный OKX, USDT-SWAP",
          "all": "все USDT-SWAP OKX"}


def pct_or(x: float | None) -> str:
    return "—" if x is None else f"{x:g} %"


def check_line(c: dict[str, Any]) -> str:
    """Сверка с живым ботом строкой отчёта."""
    acc = c.get("accuracy") or {}
    head = (f"Точность бэктеста: решения {pct_or(acc.get('decisions_pct'))} (сигналов {acc.get('decisions', 0)}), "
            f"сделки {pct_or(acc.get('trades_pct'))}, итог {pct_or(acc.get('pnl_pct'))}\n")
    if not c["live"]:
        return head + "Сверка с живым ботом: его сделок за период нет"
    return head + (f"Сверка с живым ботом (с {datetime.fromtimestamp(c['from'] / 1000, tz=timezone.utc):%Y-%m-%d}): его сделок "
            f"{c['live']}, совпали {c['matched']}, только у бота {c['live_only']}, только у бэктеста {c['model_only']}; "
            f"вход бэктеста позже на {c['entry_delay_min']:+.1f} мин, цена входа {c['entry_diff_pct']:+.3f} %, выхода "
            f"{c['exit_diff_pct']:+.3f} % (плюс — бэктест лучше), итог сделки {c['pct_diff']:+.3f} п. п.")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Бэктест-повтор копирования трейдеров по правилам живого бота (только чтение базы)")
    ap.add_argument("--db", default=os.environ.get("WHALE_HL_DB_FILE", "hyperliquid.db"), help="база бота (только чтение)")
    ap.add_argument("--out", default="", help="каталог отчёта")
    ap.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "whale-autotrade-cache"), help="кеш свечей")
    ap.add_argument("--offline", action="store_true", help="без сети: только кеш")
    ap.add_argument("--pause", type=float, default=0.15, help="пауза между запросами к OKX, с")
    ap.add_argument("--max-mem-mb", type=int, default=1200, help="предел памяти, МБ (0 — без предела)")
    ap.add_argument("--since-days", type=int, default=30, help="сколько последних дней повторить")
    ap.add_argument("--deposit", type=float, default=1000, help="капитал на начало, $")
    ap.add_argument("--delay", type=float, default=None,
                    help="задержка ведения копии после сделки трейдера, с (нет — как у живого бота, иначе 17,5)")
    ap.add_argument("--slippage", type=float, default=None,
                    help="проскальзывание рыночного ордера, %% (нет — как у живого бота, иначе 0,05)")
    ap.add_argument("--impact", type=float, default=None,
                    help="влияние размера: + столько %% × √(объём / оборот минуты) (нет — 0 при проскальзывании "
                         "живого бота, иначе 0,5)")
    ap.add_argument("--live-dir", default="", help="каталог живого бота: бумаги счёта и сверка с его сделками")
    ap.add_argument("--margin", choices=("cross", "isolated"), default="cross",
                    help="режим маржи трейдеров (в базе его нет): cross — по умолчанию у Hyperliquid, его капитал — "
                         "наше стойло; isolated — его доля капитала и плечо; входы живого бота — как у него")
    ap.add_argument("--now", type=int, default=None, help="повтор на этот момент, мс UTC (нет — сейчас): воспроизводимый прогон")
    ap.add_argument("--fee-taker", type=float, default=None,
                    help="комиссия тейкера OKX (вход и выход по рынку), %% (нет — как у счёта живого бота, иначе 0,05)")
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
    mark = Prices(a.cache, f, a.pause, a.offline, now, pool=pool, limiter=limiter, mark=True)
    since = now - a.since_days * core.DAY_MS
    instr = instruments(f, a.offline, a.cache)
    venue, blocked, venue_name = account(a.live_dir)
    lg = read_live(a.live_dir, since)
    cal = calibrate(a, lg, prices)
    rp = Replay(a, prices, instr, progress, mark=mark, funding=Funding(a.cache, f, limiter, a.offline, since),
                venue=venue, blocked=blocked, live=lg)
    rp.venue_name = venue_name
    try:
        rp.run(since, now)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    s = summary(a, rp, since, now, cal)

    def fmt(ms: float) -> str:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def line(st: dict[str, Any]) -> str:
        return (f"сделок {st['trades']}, в плюс {st['win_pct']} %, итог {st['net']:+.2f} $, PF {st['pf']}, "
                f"просадка {st['max_dd']:.2f} $, открыто {st['open']}")

    text = "\n".join([
        "Бэктест-повтор по правилам живого бота",
        f"Период: {fmt(since)} — {fmt(now)}; капитал {a.deposit:.2f} $ → {rp.equity:.2f} $ (закрытые сделки); "
        f"копирование трейдеров (за 30 дней до суток: {core.TRADER_MIN_TRADES}–{core.TRADER_MAX_TRADES} закрытий, "
        f"винрейт {core.TRADER_WINRATE} %, позиции не дольше {core.TRADER_MAX_HOLD_MS // core.DAY_MS} дней, торгуют от "
        f"{core.TRADER_MIN_AGE_DAYS} дней в {core.TRADER_MIN_DAYS} разных днях, без ликвидаций, плюсы ≥ "
        f"{core.TRADER_MIN_PF:g} × минусы): {lv.MAX_OPEN} стойла по трети капитала "
        f"(в каждом одна позиция), вход по рынку, когда цена не хуже {lv.COPY_CHASE * 100:g} % от его входа (ждём до {lv.COPY_WAIT_MS // core.HOUR_MS} ч за "
        f"всеми), маржа — как у него: кросс — его капитал — наше стойло (не больше {lv.LEVERAGE} стойл), "
        f"изолированная — его доля капитала от стойла, плечо — его, не выше {lv.LEVERAGE}× (режим трейдеров без данных — "
        f"{'кросс' if a.margin == 'cross' else 'изолированная'}), "
        f"повтор его доливок и частичных закрытий лимитом мейкера, "
        f"закрыл {core.COPY_CLOSE_PCT} % — закрываем всё; он ликвидирован — выходим; держим, сколько держит он"
        + (f"; трейдеров в сутки — от {min(d[1] for d in rp.leader_days)} до {max(d[1] for d in rp.leader_days)}"
           if rp.leader_days else ""),
        f"Минутные свечи OKX; бумаги — {VENUES[venue_name]} ({s['venue']['coins']}, исключено OKX — "
        f"{s['venue']['blocked']}); ликвидация — по маркировочной цене; фандинг — {s['funding']:+.2f} $; "
        f"проскальзывание {a.slippage} % + до {a.impact} % по размеру к обороту минуты; комиссии {a.fee_taker} / "
        f"{a.fee_maker} %, задержка ведения копии {a.delay} с ("
        + ", ".join(f"{k} — {v}" for k, v in cal["source"].items()) + ")"
        + (f"; входов с маржой живого бота — {rp.live_sizes}" if rp.live_sizes else ""),
        "Весь период: " + line(s["full"]) + f"; комиссии {s['full']['fees']:.2f} $ "
        f"(до них {s['full']['net'] + s['full']['fees']:+.2f} $); половины периода: "
        f"{s['halves'][0]:+.2f} / {s['halves'][1]:+.2f} $",
        "Первые 3/4: " + line(s["first"]),
        "Последняя 1/4: " + line(s["last"]),
        "Сигналы: " + ", ".join(f"{k} — {v}" for k, v in s["skips"].items()),
        f"Запросов к OKX: {rp.requests()}" + (f", сбоев: {s['data']['errors']}" if s["data"]["errors"] else ""),
        *([check_line(s["check"])] if "check" in s else []),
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
