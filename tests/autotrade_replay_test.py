#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест-повтор (tools/autotrade_replay.py) — на синтетической базе китов
и поддельных свечах OKX: без сети. Проверяется, что повтор торгует по тем же
правилам, что живой бот: вход от 2 китов не хуже их цены, тейк +1,5 %,
выход вслед за китом в убытке, стоп 1,5 %, «входим с крупными», MA30, до 3
позиций, пауза на бумагу, нет на OKX — пропуск; уровней 4ч и вариантов нет;
ход — в progress.json; итог — summary.json для вкладки (с комиссиями и
половинами периода); второй прогон — из кеша, без сети.
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from typing import ClassVar
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import autotrade_live as lv  # noqa: E402
import autotrade_replay as rp  # noqa: E402

DAY = 86_400_000
NOW = 1_800_000_000_000 // rp.BAR_MS * rp.BAR_MS
T = NOW - 10 * DAY            # сигнал — 10 дней назад
MIN = 60_000
INSTR = [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.1", "state": "live"},
         {"instId": "ETH-USDT-SWAP", "ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.01", "state": "live"},
         {"instId": "SOL-USDT-SWAP", "ctVal": "1", "ctMult": "1", "ctValCcy": "SOL", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.001", "state": "live"},
         {"instId": "DOGE-USDT-SWAP", "ctVal": "1", "ctMult": "1", "ctValCcy": "DOGE", "lotSz": "1", "minSz": "1",
          "tickSz": "0.00001", "state": "live"}]


class FakeMarket:
    """OKX: каталог и 5-минутные свечи по функции цены."""

    def __init__(self, price) -> None:
        self.price = price
        self.calls: list[dict] = []

    def __call__(self, body: dict):
        self.calls.append(body)
        if body["okx"] == "/api/v5/public/instruments":
            return INSTR
        p = body["params"]
        coin = p["instId"].split("-")[0]
        end = int(p["after"])
        step = rp.BAR_MS
        rows = []
        for t in range(end - 100 * step, end, step):
            if t >= NOW:
                continue
            o, c = self.price(coin, t), self.price(coin, t + step - 1)
            rows.append([str(t), str(o), str(max(o, c)), str(min(o, c)), str(c), "1", "1", "1", "1"])
        return list(reversed(rows))


def make_db(path: str, rows: list[tuple]) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE hl_fills (tid INTEGER PRIMARY KEY, wallet TEXT, coin TEXT, dir_code INTEGER, ts INTEGER, "
                "notional_nanos INTEGER, sz TEXT, closed_pnl_nanos INTEGER NOT NULL DEFAULT 0, dir TEXT NOT NULL DEFAULT '', "
                # как в базе бота: позиция до сделки, сторона, цена, плечо, капитал — для копирования
                "side TEXT NOT NULL DEFAULT '', px TEXT NOT NULL DEFAULT '', flat INTEGER NOT NULL DEFAULT 0, "
                "start_pos_nanos INTEGER, leverage INTEGER NOT NULL DEFAULT 0, account_value_nanos INTEGER NOT NULL DEFAULT 0, "
                "oid INTEGER NOT NULL DEFAULT 0)")
    full = [r for r in rows if len(r) > 9]
    con.executemany("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, closed_pnl_nanos, dir) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", [r for r in rows if len(r) <= 9])
    con.executemany("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, closed_pnl_nanos, dir, side, px, "
                    "flat, start_pos_nanos, leverage, account_value_nanos) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", full)
    # Как в базе бота (hyperliquid_core.cpp): без этих индексов запросы китов — полным перебором.
    con.execute("CREATE INDEX idx_hl_fills_code_ts ON hl_fills(dir_code, ts)")
    con.execute("CREATE INDEX idx_hl_fills_wallet_coin_ts ON hl_fills(wallet, coin, ts)")
    con.commit()
    con.close()


def opn(tid: int, wallet: str, coin: str, side: int, ts: int, usd: float, px: float) -> tuple:
    return (tid, wallet, coin, 1 if side > 0 else 2, ts, int(usd * 1e9), str(usd / px), 0, "")


def cls(tid: int, wallet: str, coin: str, side: int, ts: int, pnl: float) -> tuple:
    return (tid, wallet, coin, 3 if side > 0 else 4, ts, int(5000 * 1e9), "0.05", int(pnl * 1e9), "")


def step_price(base: float, moves: list[tuple[int, float]]):
    """Цена: base, с момента t — base × (1 + pct)."""
    def f(_coin: str, t: int) -> float:
        k = 1.0
        for at, pct in moves:
            if t >= at:
                k = 1 + pct
        return base * k
    return f


class ReplayTest(unittest.TestCase):

    def setUp(self) -> None:
        # Сценарии — по правилам «1 кит, сильная сторона» (FILTERS); копирование
        # лучших китов — LeadersReplayTest.
        for name, value in (("CHASE", 0.0), ("MAX_OPEN", 3), ("TP", 0.015), ("MA_REQUIRED", False),
                            ("FILTERS", True), ("LEADERS_ONLY", False), ("WHALE_EXIT", False), ("COPY", False)):
            patcher = mock.patch.object(rp.lv, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(rp.core, "STOP_PCT", 0.015)   # сценарии — стоп 1,5 %; в коде 3,5 %
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "hl.db")
        self.out = os.path.join(self.tmp.name, "out")
        self.cache = os.path.join(self.tmp.name, "cache")

    def args(self, **kw) -> argparse.Namespace:
        a = rp.parser().parse_args(["--db", self.db, "--out", self.out, "--cache", self.cache, "--pause", "0",
                                    "--deposit", "20000", "--max-mem-mb", "0",
                                    "--slippage", "0"])   # цена ровно на цене китов; проскальзывание — где проверяется
        for k, v in kw.items():
            setattr(a, k, v)
        return a

    def go(self, rows: list[tuple], price, **kw) -> dict:
        make_db(self.db, rows)
        self.market = FakeMarket(price)
        return rp.run(self.args(**kw), fetch=self.market, now_ms=NOW)

    def whales(self, side: int = 1, coin: str = "BTC", px: float = 100_000, t: int = T, base: int = 1) -> list[tuple]:
        return [opn(base, "0xa", coin, side, t - 2 * MIN, 50_000, px), opn(base + 1, "0xb", coin, side, t, 50_000, px)]

    def test_take_profit(self) -> None:
        r = self.go(self.whales(), step_price(100_000, [(T + 60 * MIN, 0.016)]))
        [t] = r["trades"]
        self.assertEqual((t.why, t.coin, t.side), ("тейк", "BTC", 1))
        self.assertGreater(t.pnl, 0)
        # 5 % × 20 000 × 10 = 10 000 $ = 0,1 BTC по рынку: с проскальзыванием было бы
        # 100 050, но граница — средняя цена китов 100 000 (IOC); тейк +1,5 % —
        # 101 500: +150 $ минус тейкер 0,05 % на входе и мейкер 0,02 % на выходе.
        self.assertAlmostEqual(t.pnl, 150 - 0.1 * 100_000 * 0.0005 - 0.1 * 101_500 * 0.0002, delta=0.02)
        self.assertAlmostEqual(t.fees, 0.1 * 100_000 * 0.0005 + 0.1 * 101_500 * 0.0002, delta=0.01)
        self.assertAlmostEqual(r["summary"]["full"]["fees"], 7.03, delta=0.01)
        self.assertEqual(r["summary"]["halves"], [0.0, r["summary"]["full"]["net"]], "вход — во второй половине 30 дней")
        self.assertNotIn("variants", r["summary"])
        self.assertNotIn("edge", r["summary"])
        self.assertRegex(r["text"], r"Весь период: сделок 1, .*; комиссии 7\.03 \$ \(до них \+150\.00 \$\); "
                                    r"половины периода: \+0\.00 / \+142\.97 \$")
        s = r["summary"]
        self.assertEqual((s["full"]["trades"], s["sizing"]["margin_pct"], s["trades"][0]["why"]), (1, 5.0, "тейк"))
        self.assertGreater(s["sizing"]["deposit_end"], s["sizing"]["deposit"])
        self.assertEqual(s["by_exit"][0]["key"], "тейк")
        with open(os.path.join(self.out, "progress.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["stage"], "готово")
        self.assertTrue(os.path.isfile(os.path.join(self.out, "summary.json")))

    def test_whale_loss_is_no_exit(self) -> None:
        """Выхода вслед за китом нет: кит закрыл в убыток — сидим до тейка."""
        rows = [*self.whales(), cls(10, "0xa", "BTC", 1, T + 30 * MIN, -100.0)]
        r = self.go(rows, step_price(100_000, [(T + 20 * MIN, -0.003), (T + 90 * MIN, 0.016)]))
        [t] = r["trades"]
        self.assertEqual(t.why, "тейк")

    def test_whale_profit_close_keeps_position(self) -> None:
        rows = [*self.whales(), cls(10, "0xa", "BTC", 1, T + 30 * MIN, +100.0)]
        r = self.go(rows, step_price(100_000, [(T + 90 * MIN, 0.016)]))
        self.assertEqual(r["trades"][0].why, "тейк")

    def test_stop_1_5_percent(self) -> None:
        """Стоп — 1,5 % от цены входа (как у живого бота): вход 100 000 → стоп
        98 500. Свеча открылась за стопом — по её открытию; задела стоп — по
        цене стопа; 98 600 — держим, потом тейк; ровная история — тот же стоп."""
        H = 60 * MIN

        def hist(after):
            def f(c: str, t: int) -> float:
                if t < T:
                    return 99_000.0 if T - 16 * H <= t < T - 12 * H else 103_000.0 if T - 24 * H <= t < T - 20 * H else 100_000.0
                return after(t)
            return f

        r = self.go(self.whales(), hist(lambda t: 96_000.0 if t >= T + 21 * MIN else 100_000.0))
        [t] = r["trades"]
        self.assertEqual(t.why, "стоп")
        self.assertAlmostEqual(t.exit_px, 96_000, delta=1, msg="свеча открылась за стопом — по её открытию")
        os.remove(self.db)
        self.cache += "2"
        r = self.go(self.whales(), hist(lambda t: 101_600.0 if t >= T + 90 * MIN else 98_600.0 if t >= T + 21 * MIN else 100_000.0))
        self.assertEqual([t.why for t in r["trades"]], ["тейк"], "98 600 — выше стопа")
        os.remove(self.db)
        self.cache += "3"
        r = self.go(self.whales(), hist(lambda t: 96_000.0 if T + 22 * MIN <= t < T + 24 * MIN else 100_000.0))
        [t] = r["trades"]
        self.assertEqual(t.why, "стоп")
        self.assertAlmostEqual(t.exit_px, 98_500, delta=1, msg="по цене стопа")
        os.remove(self.db)
        self.cache += "4"
        r = self.go(self.whales(), step_price(100_000, [(T + 21 * MIN, -0.014)]))   # история ровно 100 000
        self.assertEqual([t.why for t in r["trades"]], ["открыта"], "−1,4 % — держим")
        os.remove(self.db)
        self.cache += "5"
        r = self.go(self.whales(), step_price(100_000, [(T + 21 * MIN, -0.016)]))
        [t] = r["trades"]
        self.assertEqual(t.why, "стоп", "стоп 1,5 % от входа")
        self.assertAlmostEqual(t.exit_px, 98_400, delta=1, msg="свеча открылась за стопом")

    def test_candles_retry(self) -> None:
        """Сбой запроса свечей — ещё попытка (до 3): блок со свечами, сбоев нет.
        Три сбоя подряд — блок без свечей и сбой в итоге."""
        self.market = FakeMarket(lambda c, ts: 100_000.0)
        calls = {"n": 0}

        def flaky(body):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise OSError("обрыв")
            return self.market(body)

        with mock.patch.object(rp.time, "sleep"):
            px = rp.Prices(self.cache, flaky, 0, False, NOW)
            self.assertTrue(px.block("BTC-USDT-SWAP", (T // px.block_ms)))
            self.assertEqual((px.errors, calls["n"]), (0, 3))
            dead = rp.Prices(self.cache + "x", lambda b: None, 0, False, NOW)
            self.assertEqual(dead.block("BTC-USDT-SWAP", T // dead.block_ms), [])
            self.assertEqual(dead.errors, 1)
        make_db(self.db, self.whales())
        a = self.args()
        prices = rp.Prices(a.cache, self.market, 0, False, NOW)
        r = rp.Replay(a, prices, rp.instruments(self.market, False, a.cache), lambda _p: None)
        r.run(NOW - a.since_days * DAY, NOW)
        self.assertEqual([x.why for x in r.trades], ["открыта"])

    def test_halves_split_by_entry_time(self) -> None:
        """Итог по половинам периода — по времени входа; ровно середина — во
        второй; сделок нет — нули."""
        def tr(entry: int, pnl: float) -> rp.Trade:
            return rp.Trade("BTC", 1, entry, entry + 1, 1.0, 1.0, 1.0, 1.0, pnl, "тейк", 0.0, (), 0.0)

        self.assertEqual(rp.halves([tr(0, 1.0), tr(49, 2.0), tr(50, 4.0), tr(99, -8.0)], 0, 100), [3.0, -4.0])
        self.assertEqual(rp.halves([], 0, 100), [0.0, 0.0])

    def test_entry_not_worse_than_whales(self) -> None:
        """Вход не хуже цены китов: цена выше их средней на 0,2 % — пропуск
        «chase» (при допуске 0,3 % — вход); цена ниже их средней — вход."""
        r = self.go(self.whales(), step_price(100_200, [(T + 60 * MIN, 0.016)]))
        self.assertEqual((len(r["trades"]), r["skips"].get("chase")), (0, 1))
        os.remove(self.db)
        self.cache += "1"
        with mock.patch.object(rp.lv, "CHASE", 0.003):
            r = self.go(self.whales(), step_price(100_200, [(T + 60 * MIN, 0.016)]))
        self.assertEqual(len(r["trades"]), 1, "допуск — lv.CHASE, как у живого бота")
        os.remove(self.db)
        self.cache += "2"
        r = self.go(self.whales(), step_price(99_900, [(T + 60 * MIN, 0.016)]))
        self.assertEqual((r["trades"], r["skips"].get("whale_loss")), ([], 1), "хуже входа кита (он в минусе) — нет")
        os.remove(self.db)
        self.cache += "3"
        r = self.go(self.whales(), step_price(100_001, [(T + 60 * MIN, 0.016)]))
        self.assertEqual(r["skips"].get("chase"), 1, "и на 0,001 % хуже китов — пропуск")

    def test_stop_and_no_4h_candles(self) -> None:
        """Уровней 4ч нет (правило владельца 27.11.2026): поддержка далеко
        (90 000) и сопротивление рядом — не важно; стоп — 1,5 % от цены входа
        (100 000 → 98 500); свечи 4ч не запрашиваются."""
        H = 60 * MIN

        def f(c: str, t: int) -> float:
            if t < T:
                return 90_000.0 if T - 16 * H <= t < T - 12 * H else 130_000.0 if T - 24 * H <= t < T - 20 * H else 100_000.0
            return 96_950.0 if T + 21 * MIN <= t < T + 24 * MIN else 100_000.0

        [t] = self.go(self.whales(), f)["trades"]
        self.assertEqual(t.why, "стоп")
        self.assertAlmostEqual(t.exit_px, 96_950, delta=1, msg="свеча открылась за стопом 98 500")
        bars = {c["params"].get("bar") for c in self.market.calls if c.get("okx") == "/api/v5/market/history-candles"}
        self.assertEqual(bars, {"3m"}, "только 3-минутные свечи (как MA30) — 4ч не запрашиваются")

    def test_ma30_3m(self) -> None:
        """MA30 3-минутного графика (29 закрытых свечей + идущая по цене, как
        живой бот): последние полтора часа — 101 000, сейчас 100 000 — MA выше
        цены — лонг не входит; история 99 000 — входит."""
        for hist, want in ((101_000.0, []), (99_000.0, ["тейк"])):
            def price(c: str, ts: int, hist: float = hist) -> float:
                if ts < T:
                    return hist
                return 102_000.0 if ts >= T + 60 * MIN else 100_000.0

            r = self.go(self.whales(), price)
            self.assertEqual([x.why for x in r["trades"]], want, hist)
            if not want:
                self.assertEqual(r["skips"].get("ma30"), 1)
            os.remove(self.db)
            self.cache += str(int(hist))

    def test_one_big_against_blocks_small_side(self) -> None:
        """Сильная сторона — шорты: кошелёк набрал 9000 $ за 2 часа сделками
        по 900 $ раз в 11 минут (за любые 10 минут — меньше 1000 $, сигнала
        у него нет); лонги-киты по 1500 $ (слабая сторона) — «bigger_against»."""
        shorts = [opn(100 + i, "0xs", "BTC", -1, T - (110 - 11 * i) * MIN, 900, 100_000) for i in range(10)]
        longs = [opn(1, "0xa", "BTC", 1, T - 2 * MIN, 1500, 100_000), opn(2, "0xb", "BTC", 1, T, 1500, 100_000)]
        r = self.go(shorts + longs, step_price(100_000, [(T + 60 * MIN, 0.016)]))
        self.assertEqual(r["trades"], [])
        self.assertGreater(r["skips"]["bigger_against"], 0)

    def test_strong_side_whale_enters_alone(self) -> None:
        """Один крупный кит в шорт — сигнал (одного кита достаточно): вход в
        шорт с ним; лонги-киты потом — пауза бумаги (уже вошли)."""
        big = [opn(100, "0xbig1", "BTC", -1, T - 40 * MIN, 7_000_000, 100_000)]
        r = self.go(big + self.whales(), step_price(100_000, [(T + 60 * MIN, -0.016)]))
        self.assertEqual([(x.side, x.wallets) for x in r["trades"]], [(-1, ("0xbig1",))])

    def test_bigger_against_goes_with_big(self) -> None:
        big = [opn(100, "0xbig1", "BTC", -1, T - 40 * MIN, 7_000_000, 100_000),
               opn(101, "0xbig2", "BTC", -1, T - 39 * MIN, 7_000_000, 100_000)]
        r = self.go(big + self.whales(), step_price(100_000, [(T + 60 * MIN, -0.016)]))
        [t] = r["trades"]
        self.assertEqual((t.side, t.why), (-1, "тейк"))

    PX: ClassVar[dict[str, float]] = {"BTC": 100_000.0, "ETH": 3000.0, "SOL": 150.0, "DOGE": 0.2, "NOPE": 1.0}

    def test_three_positions_and_no_inst(self) -> None:
        """Своих позиций — до 3 (как у живого бота): BTC, ETH, SOL открыты,
        DOGE — «own_open»; бумаги нет на OKX — «no_inst»."""
        rows = [*self.whales(), *self.whales(coin="ETH", px=3000, t=T + 30 * MIN, base=10),
                *self.whales(coin="SOL", px=150, t=T + 31 * MIN, base=20),  # NOPE — раньше: пока место есть
                *self.whales(coin="DOGE", px=0.2, t=T + 32 * MIN, base=30),
                *self.whales(coin="NOPE", px=1, t=T + 15 * MIN, base=40)]
        r = self.go(rows, lambda c, t: self.PX[c])
        self.assertEqual(sorted(t.coin for t in r["trades"]), ["BTC", "ETH", "SOL"], "позиций до трёх")
        self.assertGreater(r["skips"]["own_open"], 0)
        self.assertGreater(r["skips"]["no_inst"], 0)

    def test_same_coin_while_open_and_equity_from_closed_only(self) -> None:
        """BTC открыт дольше паузы — новый сигнал BTC: «own_same». Размер
        ETH (вход, пока BTC открыт) — от капитала без итога BTC; SOL (после
        тейка BTC) — с ним."""
        rows = [*self.whales(), *self.whales(coin="ETH", px=3000, t=T + 30 * MIN, base=10),
                *self.whales(coin="SOL", px=150, t=T + 90 * MIN, base=20)]

        def price(c: str, t: int) -> float:
            return 101_600.0 if c == "BTC" and t >= T + 60 * MIN else self.PX[c]

        r = self.go(rows, price)
        btc, eth, sol = r["trades"]
        self.assertEqual((btc.why, eth.why, sol.why), ("тейк", "открыта", "открыта"))
        self.assertAlmostEqual(eth.notional, 33.33 * 0.1 * 3000, delta=0.5, msg="10 000 $ без итога BTC")
        self.assertAlmostEqual(sol.notional, (20_000 + btc.pnl) * 0.5, delta=2, msg="с итогом BTC")
        self.assertGreater(sol.notional, eth.notional + 30)
        os.remove(self.db)
        self.cache += "2"
        rows = [*self.whales(), *self.whales(t=T + 4 * 60 * MIN, base=10)]
        r = self.go(rows, lambda c, t: self.PX[c])
        self.assertEqual(len(r["trades"]), 1)
        self.assertEqual(r["skips"].get("own_same"), 1)

    def test_stop_from_whale_entry(self) -> None:
        """Стоп — от входа КИТА (100 000 → 98 500 при 1,5 % в сценариях), а не
        от нашего входа (100 400 → 98 894): провал до 98 700 — не стоп, потом
        тейк (+1,5 % от нашего входа — 101 906)."""
        with mock.patch.object(rp.lv, "CHASE", 0.005):
            def price(c: str, ts: int) -> float:
                if ts < T:
                    return 99_000.0
                if T + 30 * MIN <= ts < T + 33 * MIN:
                    return 98_700.0   # вся 3-минутная свеча (свечи теста — открытие и закрытие)
                return 102_000.0 if ts >= T + 60 * MIN else 100_400.0

            r = self.go(self.whales(), price)
        [t] = r["trades"]
        self.assertEqual((t.entry_px, t.why), (100_400.0, "тейк"))
        self.assertAlmostEqual(t.tp, 101_906.0)

    def test_two_stops_pause_two_hours(self) -> None:
        """Два стопа подряд — входов нет 2 часа (как живой бот): BTC и ETH по
        стопу, сигнал SOL через 30 минут — «loss_pause»; DOGE через 3 часа — вход."""
        rows = [*self.whales(), *self.whales(coin="ETH", px=3000, t=T + 10 * MIN, base=10),
                *self.whales(coin="SOL", px=150, t=T + 90 * MIN, base=20),
                *self.whales(coin="DOGE", px=0.2, t=T + 240 * MIN, base=30)]

        def price(c: str, ts: int) -> float:
            base = self.PX[c]
            if c in ("BTC", "ETH") and T + 30 * MIN <= ts < T + 60 * MIN:
                return base * 0.98                       # обе — по стопу
            return base

        r = self.go(rows, price)
        self.assertEqual([(x.coin, x.why) for x in r["trades"][:2]], [("BTC", "стоп"), ("ETH", "стоп")])
        self.assertEqual(r["skips"].get("loss_pause"), 1, "SOL — пауза")
        self.assertEqual([x.coin for x in r["trades"]], ["BTC", "ETH", "DOGE"])

    def test_whales_average_with_float_noise_enters(self) -> None:
        """Средняя цена китов 99 999,99999999999 (12 345 $ и 50 000 $ по
        100 000) при цене 100 000 — не «хуже китов»: вход (как у живого бота)."""
        rows = [opn(1, "0xa", "BTC", 1, T - 2 * MIN, 12_345, 100_000), opn(2, "0xb", "BTC", 1, T, 50_000, 100_000)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.016)]))
        self.assertEqual([t.why for t in r["trades"]], ["тейк"])
        self.assertNotIn("chase", r["skips"])

    def test_market_entry_never_worse_than_chase_bound(self) -> None:
        """Полоса «вход кита … +0,5 %», проскальзывание 0,05 %: открытие
        100 200 — вход 100 250,1; 100 480 — исполнение было бы 100 530,2, вход
        по границе IOC 100 500; открытие 99 900 (кит в минусе), а внутри свечи
        100 100 — вход по входу кита (+ проскальзывание) 100 050; 99 900 весь
        период — «whale_loss»."""
        with mock.patch.object(rp.lv, "CHASE", 0.005):
            for n, (first, then, want) in enumerate(((100_200.0, 100_200.0, 100_250.1), (100_480.0, 100_480.0, 100_500.0),
                                                     (99_900.0, 100_100.0, 100_050.0), (99_900.0, 99_900.0, None))):
                def price(c: str, ts: int, first: float = first, then: float = then) -> float:
                    if ts < T:
                        return 99_000.0
                    if ts >= T + 60 * MIN:
                        return 102_000.0
                    return first if ts < T + 5 * MIN else then

                r = self.go(self.whales(), price, slippage=0.05)
                if want is None:
                    self.assertEqual((r["trades"], r["skips"].get("whale_loss")), ([], 1))
                else:
                    [t] = r["trades"]
                    self.assertAlmostEqual(t.entry_px, want, places=6, msg=str(first))
                    self.assertEqual(t.entry_t, T + 3 * MIN)
                os.remove(self.db)
                self.cache += str(n)

    def test_no_look_back_decision_after_signal(self) -> None:
        """Честно: цена решения — открытие свечи ПОСЛЕ сделки кита (T+2 мин →
        свеча T+3). Свеча T, в которую попала сделка, открылась по 100 200 (в
        полосе, но ДО сигнала) — по ней не входим; дальше 100 700 (дальше
        +0,5 %) — ждём; с T+12 — 100 300: вход по нему."""
        with mock.patch.object(rp.lv, "CHASE", 0.005):
            def price(c: str, ts: int) -> float:
                if ts < T:
                    return 99_000.0
                if ts < T + MIN:
                    return 100_200.0
                if ts < T + 12 * MIN:
                    return 100_700.0
                return 102_000.0 if ts >= T + 60 * MIN else 100_300.0

            r = self.go([opn(2, "0xb", "BTC", 1, T + 2 * MIN, 50_000, 100_000)], price)
        [t] = r["trades"]
        self.assertEqual((t.entry_t, t.entry_px), (T + 12 * MIN, 100_300.0))

    def test_ma30_15m_trend(self) -> None:
        """MA30 15м — в ту же сторону (как живой бот): последние 1,5 часа —
        99 000 (MA30 3м ниже цены 100 000), а раньше 101 000 — MA30 15м (7,5
        часа) выше цены — лонг не входит; всё время 99 000 — входит. MA30 15м
        — закрытия последних 3-минуток 15-минутных свечей."""
        for old, want in ((101_000.0, 0), (99_000.0, 1)):
            def price(c: str, ts: int, old: float = old) -> float:
                if ts < T - 90 * MIN:
                    return old
                if ts < T:
                    return 99_000.0
                return 102_000.0 if ts >= T + 60 * MIN else 100_000.0

            r = self.go(self.whales(), price)
            self.assertEqual(len(r["trades"]), want, old)
            if not want:
                self.assertGreater(r["skips"].get("ma30", 0), 0)
            os.remove(self.db)
            self.cache += str(int(old))

    def test_ma30_15m_closes(self) -> None:
        """MA30 15м: 29 закрытых 15-минутных свечей (закрытие — у последней
        3-минутки) и идущая по цене."""
        rep = rp.Replay.__new__(rp.Replay)
        seen: list[int] = []

        class Px:
            def candle(self, inst: str, t: int) -> list[float]:
                seen.append(t)
                return [t, 1.0, 1.0, 1.0, 2.0]

        rep.px = Px()  # type: ignore[assignment]
        now = 100 * 15 * MIN + 7 * MIN
        self.assertAlmostEqual(rep.ma30("BTC-USDT-SWAP", now, 5.0, 15 * MIN), (29 * 2.0 + 5.0) / 30)
        self.assertEqual(seen, [100 * 15 * MIN - k * 15 * MIN + 12 * MIN for k in range(1, 30)])

    def test_ma30_required(self) -> None:
        """MA30 — главное условие (как живой бот): цена ровно на MA30 (история
        ровно 100 000) — не входим; пробита (история 99 000) — входим."""
        with mock.patch.object(rp.lv, "MA_REQUIRED", True):
            for hist, want in ((100_000.0, 0), (99_000.0, 1)):
                def price(c: str, ts: int, hist: float = hist) -> float:
                    if ts < T:
                        return hist
                    return 102_000.0 if ts >= T + 60 * MIN else 100_000.0

                r = self.go(self.whales(), price)
                self.assertEqual(len(r["trades"]), want, hist)
                os.remove(self.db)
                self.cache += str(int(hist))

    def test_ma30_uses_decision_price_for_current_bar(self) -> None:
        """MA30 = 29 закрытых 3-минутных + идущая по цене решения (как живой
        бот), а не по последнему закрытию: закрытия 100 000 и последнее
        101 000 (свеча T; средняя 29 — 100 034,5), цена решения 100 040 —
        выше MA30 → лонг; с последним закрытием вместо цены MA было бы
        100 066,7 — пропуск."""
        def price(c: str, ts: int) -> float:
            if ts < T:
                return 100_000.0
            if ts < T + 3 * MIN:
                return 101_000.0
            if T + 4 * MIN <= ts < T + 6 * MIN:
                return 120_000.0                         # закрытие свечи решения — будущее, в MA не входит
            return 101_600.0 if ts >= T + 60 * MIN else 100_040.0

        rows = [opn(1, "0xa", "BTC", 1, T - 2 * MIN, 50_000, 100_040), opn(2, "0xb", "BTC", 1, T, 50_000, 100_040)]
        r = self.go(rows, price)
        self.assertEqual([(t.entry_t, t.why) for t in r["trades"]], [(T + 3 * MIN, "тейк")])
        self.assertNotIn("ma30", r["skips"])

    def test_signal_waits_10_minutes(self) -> None:
        """Сигнал ждёт цену 10 минут (как живой бот): цена дошла до полосы
        через 9 минут — вход; через 12 — сигнал устарел, входа нет."""
        for after, want in ((9, 1), (12, 0)):
            def price(c: str, ts: int, after: int = after) -> float:
                if ts < T:
                    return 99_000.0                      # MA30 под ценой — лонг разрешён
                return 100_000.0 if ts >= T + after * MIN else 100_400.0

            r = self.go(self.whales(), price)
            self.assertEqual(len(r["trades"]), want, after)
            if not want:
                self.assertEqual(r["skips"].get("chase"), 1, "последняя причина ждавшего сигнала")
            os.remove(self.db)
            self.cache += str(after)

    def test_whale_vwap_rounding_still_in_band(self) -> None:
        """Вход кита 500 $ + 800 $ по 100 000 — в дробях 99 999,99999999999:
        открытие 100 000 — в полосе (допуск PX_EPS), а не «дальше полосы»."""
        rows = [opn(1, "0xa", "BTC", 1, T - MIN, 500, 100_000), opn(2, "0xa", "BTC", 1, T, 800, 100_000)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.016)]))
        [t] = r["trades"]
        self.assertEqual(t.why, "тейк")

    def test_touch_candle_only_stop(self) -> None:
        """Вход внутри свечи (касание полосы): порядок цен в ней неизвестен —
        тейк в этой свече не засчитывается (её максимум 101 600 мог быть до
        входа), а стоп — да (хуже для нас)."""
        for low, want in ((99_900.0, "открыта"), (97_000.0, "стоп")):
            def price(c: str, ts: int, low: float = low) -> float:   # свеча T+3: открытие 101 600, закрытие low
                if ts < T:
                    return 99_000.0
                if ts < T + 5 * MIN:
                    return 101_600.0
                return low if ts < T + 20 * MIN else 100_200.0

            r = self.go(self.whales(), price)
            [t] = r["trades"]
            self.assertEqual((t.entry_px, t.entry_t, t.why), (100_000.0, T + 3 * MIN, want), low)
            if want == "стоп":
                self.assertEqual(t.exit_t, T + 3 * MIN, "стоп — в самой свече входа")
            os.remove(self.db)
            self.cache += str(int(low))

    def test_coin_pause_three_hours(self) -> None:
        rows = [*self.whales(), *self.whales(t=T + 120 * MIN, base=10), *self.whales(t=T + 200 * MIN, base=20)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.016), (T + 61 * MIN, 0.0),
                                               (T + 130 * MIN, 0.016), (T + 131 * MIN, 0.0)]))
        self.assertEqual(len(r["trades"]), 2, "вход в +0 мин, в +120 — пауза 3 ч, в +200 — снова")
        self.assertGreater(r["skips"]["coin_pause"], 0)

    def test_no_okx_coin_skipped(self) -> None:
        r = self.go(self.whales(coin="NOPE", px=1), lambda c, t: 1.0)
        self.assertEqual(r["trades"], [])
        self.assertGreater(r["skips"]["no_inst"], 0)

    def test_second_run_from_cache_without_network(self) -> None:
        price = step_price(100_000, [(T + 60 * MIN, 0.016)])
        self.go(self.whales(), price)
        n = len(self.market.calls)
        self.assertGreater(n, 0)
        os.remove(self.db)
        r = self.go(self.whales(), price, offline=True)
        self.assertEqual(len(self.market.calls), 0, "офлайн — ни одного запроса")
        self.assertEqual(r["trades"][0].why, "тейк")

    def test_chase_whale_lost_and_stale_skipped(self) -> None:
        """Полоса входа (CHASE = 0 в сценариях — ровно вход кита): цена выше —
        «chase», ниже (кит в минусе) — «whale_loss»; закрытие кита в убыток
        входу не мешает (выхода вслед за китом нет)."""
        r = self.go(self.whales(), lambda c, t: 100_400.0)
        self.assertEqual((r["trades"], r["skips"].get("chase")), ([], 1))
        os.remove(self.db)
        self.cache += "2"
        r = self.go(self.whales(), lambda c, t: 99_900.0)
        self.assertEqual((r["trades"], r["skips"].get("whale_loss")), ([], 1))
        os.remove(self.db)
        self.cache += "3"
        rows = [*self.whales(), cls(10, "0xa", "BTC", 1, T - MIN, -50.0)]
        r = self.go(rows, lambda c, t: 100_000.0)
        self.assertEqual(len(r["trades"]), 1)

    def test_network_failure_is_not_cached_forever(self) -> None:
        """Ревизия: сбой сети на блоке свечей раньше ложился в кеш пустым
        навсегда — следующие прогоны «не видели» цен этого блока."""
        make_db(self.db, self.whales())
        good = FakeMarket(step_price(100_000, [(T + 60 * MIN, 0.016)]))

        def flaky(body: dict):
            if body["okx"] == "/api/v5/market/history-candles":
                raise OSError("сеть")
            return good(body)

        r = rp.run(self.args(), fetch=flaky, now_ms=NOW)
        self.assertEqual(r["trades"], [])
        self.assertGreater(r["summary"]["data"]["errors"], 0)
        r = rp.run(self.args(), fetch=good, now_ms=NOW)
        self.assertEqual([t.why for t in r["trades"]], ["тейк"], "сеть вернулась — цены есть")

    def test_corrupted_cache_is_cleaned(self) -> None:
        price = step_price(100_000, [(T + 60 * MIN, 0.016)])
        self.go(self.whales(), price)
        path = os.path.join(self.cache, "replay_BTC-USDT-SWAP_3m.json")
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        for k in raw:
            raw[k] = [["мусор"], [1, 2, 3], [1, 2, 3, 4, float("nan")], *raw[k]]  # мусор — первым в блоке
        raw["не число"] = [[1, 2, 3, 4, 5]]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        os.remove(self.db)
        r = self.go(self.whales(), price, offline=True)
        self.assertEqual([t.why for t in r["trades"]], ["тейк"])

    def test_same_signal_as_live_bot(self) -> None:
        """Повтор и живой бот на одних и тех же сделках китов видят один и тот
        же сигнал (общий код Signals)."""
        rows = self.whales()
        make_db(self.db, rows)
        live = lv.Signals(self.db).poll(T + 1000)
        rep = rp.lv.Signals(self.db).feed([(r[0], r[1], r[2], r[3], r[4], r[5], float(r[6])) for r in rows])
        self.assertEqual([(s["coin"], s["side"], s["whales"]) for s in live][-1:],
                         [(s["coin"], s["side"], s["whales"]) for s in rep][-1:])


class LeadersReplayTest(unittest.TestCase):
    """Копирование лучших китов в бэктесте (как живой бот): лучшие — на
    сутки по их закрытым сделкам за 30 дней ДО начала суток; вход по рынку на
    открытии свечи после сигнала, без фильтров; выход — на открытии свечи
    после закрытия кита; своего тейка и стопа нет."""

    args, go, whales = ReplayTest.args, ReplayTest.go, ReplayTest.whales

    def setUp(self) -> None:
        ReplayTest.setUp(self)  # type: ignore[arg-type]
        for obj, name, value in ((rp.lv, "LEADERS_ONLY", True), (rp.lv, "FILTERS", False), (rp.lv, "WHALE_EXIT", True),
                                 (rp.lv, "TP", 0.0), (rp.core, "STOP_PCT", 0.0)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.day = T // DAY * DAY

    def history(self, wallet: str = "0xb", start: int | None = None, wins: int = 10, n: int = 10) -> list[tuple]:
        start = self.day if start is None else start
        return [cls(500 + i, wallet, "ETH", 1, start - (i + 1) * 60 * MIN, 50.0 if i < wins else -10.0) for i in range(n)]

    def test_enter_and_exit_with_leader(self) -> None:
        """0xb — лучший (9 из 10), 0xa — нет. Цена при входе на 3 % выше входа
        кита и MA30 против — всё равно входим; кит закрыл через 30 минут —
        выходим на открытии следующей свечи (101 000)."""
        rows = [opn(90, "0xs", "BTC", -1, T - 30 * MIN, 900_000, 100_000),      # сильная сторона — шорты
                *self.whales(), *self.history(), cls(900, "0xb", "BTC", 1, T + 30 * MIN, 500.0)]

        def price(c: str, ts: int) -> float:
            if ts < T:
                return 110_000.0                                # MA30 выше цены — фильтр бы не пустил
            return 101_000.0 if ts >= T + 20 * MIN else 103_000.0

        r = self.go(rows, price, slippage=0.05)
        [tr] = r["trades"]
        exit_at = -(-(T + 30 * MIN + 5_000) // rp.BAR_MS) * rp.BAR_MS
        self.assertEqual((tr.wallets, tr.why, tr.exit_t, tr.tp), (("0xb",), "кит вышел", exit_at, 0.0))
        self.assertAlmostEqual(tr.entry_px, 103_000 * 1.0005, msg="по рынку — с проскальзыванием")
        self.assertAlmostEqual(tr.exit_px, 101_000 * 0.9995)
        s = r["summary"]
        self.assertEqual(s["leaders"]["days"], [[self.day, 1]])
        self.assertEqual(s["leaders"]["last"], [{"wallet": "0xb", "trades": 10, "wins": 10, "pnl": 500.0, "hold_h": 0.0}])
        self.assertEqual([(w["key"], w["trades"]) for w in s["by_wallet"]], [("0xb", 1)])
        self.assertIn("копирование лучших китов", r["text"])

    def test_no_look_ahead_in_selection(self) -> None:
        """Сделки кита — в сутки сигнала и позже (будущее) или старше 30 дней —
        в отбор не идут: входа нет."""
        today = self.history(start=T)
        self.assertTrue(any(r[4] >= self.day for r in today) and any(r[4] < self.day for r in today))
        for hist in (self.history(start=self.day + DAY), self.history(start=self.day - 30 * DAY), today):
            r = self.go([*self.whales(), *hist], step_price(100_000, []))
            self.assertEqual(r["trades"], [])
            self.assertEqual(r["summary"]["leaders"]["days"][0][1], 0)
            os.remove(self.db)
            self.cache += "x"

    def test_not_leader_no_entry(self) -> None:
        r = self.go([*self.whales(), *self.history(wallet="0xz")], step_price(100_000, []))
        self.assertEqual(r["trades"], [])
        self.assertGreater(r["skips"]["not_leader"], 0)

    def test_whale_already_out_no_entry(self) -> None:
        rows = [*self.whales(), *self.history(), cls(900, "0xb", "BTC", 1, T + 1_000, 5.0)]
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual(r["trades"], [])
        self.assertGreater(r["skips"]["whale_out"], 0)

    def test_open_until_whale_closes(self) -> None:
        """Кит не закрылся — позиция открыта до конца данных (тейка и стопа
        нет): провал на 20 % её не закрывает."""
        r = self.go([*self.whales(), *self.history()], step_price(100_000, [(T + 60 * MIN, -0.2)]))
        [tr] = r["trades"]
        self.assertEqual(tr.why, "открыта")
        self.assertIsNone(r["summary"]["active"][0]["to_tp_pct"], "тейка нет — и «до тейка» нет")


class CopyReplayTest(unittest.TestCase):
    """Копирование трейдеров в бэктесте (как живой бот, lv.COPY): одна позиция
    за раз; вход на открытии свечи после его новой позиции; его доливки и
    закрытия — на открытии свечи после каждой; плечо 10×, размер — по его
    фактическому плечу (ликвидация как у него), не больше 90 % капитала в
    марже; цена дошла до нашей ликвидации — позиция потеряна."""

    args, go = ReplayTest.args, ReplayTest.go

    def setUp(self) -> None:
        ReplayTest.setUp(self)  # type: ignore[arg-type]
        for obj, name, value in ((rp.lv, "COPY", True), (rp.lv, "LEADERS_ONLY", True), (rp.lv, "FILTERS", False),
                                 (rp.lv, "MAX_OPEN", 1), (rp.lv, "TP", 0.0), (rp.core, "STOP_PCT", 0.0)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.day = T // DAY * DAY
        self.tid = 3000

    def his(self, wallet: str, coin: str, ts: int, start: float, sz: float, side: str, px: float,
            lev: int = 20, acct: float = 20_000.0) -> tuple:
        self.tid += 1
        after = start + (sz if side == "B" else -sz)
        code = (1 if after > 0 else 2) if start == 0 or abs(after) > abs(start) else (3 if start > 0 else 4)
        return (self.tid, wallet, coin, code, ts, int(sz * px * 1e9), repr(sz), 0, "", side, repr(px), 0,
                round(start * 1e9), lev, int(acct * 1e9))

    def picked(self, wallet: str = "0xt") -> list[tuple]:
        return [cls(700 + i + (100 if wallet != "0xt" else 0), wallet, "ETH", 1, self.day - (i + 1) * 60 * MIN,
                    5.0) for i in range(10)]

    def test_copy_follow_and_pnl(self) -> None:
        """Депозит 20 000: его фактическое плечо 2,5 (0,5 BTC по 100 000 при
        капитале 20 000) → у нас тоже: 0,5 BTC; долил (по 101 000) до плеча
        3,7 при его капитале 20 475 — у нас капитал тоже 20 475 (+500 − 25
        комиссии): доливаем до 0,75; закрыл половину (по 102 000), закрыл (по
        103 000) — итог с комиссиями тейкера."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.25, "B", 101_000.0, acct=20_475.0),
                self.his("0xt", "ETH", T + 45 * MIN, 0, 1.0, "B", 3000.0),        # другая бумага — не наша
                self.his("0xt", "BTC", T + 60 * MIN, 0.75, 0.375, "A", 102_000.0),
                self.his("0xt", "BTC", T + 90 * MIN, 0.375, 0.375, "A", 103_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 30 * MIN, 0.01), (T + 60 * MIN, 0.02), (T + 90 * MIN, 0.03)]))
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.wallets, tr.entry_px, tr.exit_px, tr.tp), ("кит вышел", ("0xt",), 100_000.0, 103_000.0, 0.0))
        self.assertEqual(tr.exit_t, -(-(T + 90 * MIN + 5_000) // rp.BAR_MS) * rp.BAR_MS)
        avg = (0.5 * 100_000 + 0.25 * 101_000) / 0.75
        fees = (0.5 * 100_000 + 0.25 * 101_000 + 0.375 * 102_000 + 0.375 * 103_000) * 0.0005
        want = 0.375 * (102_000 - avg) + 0.375 * (103_000 - avg) - fees
        self.assertAlmostEqual(tr.pnl, want, places=4)
        self.assertAlmostEqual(tr.fees, fees, places=4)
        self.assertIn("копирование трейдеров", r["text"])
        self.assertEqual(r["summary"]["leaders"]["days"], [[self.day, 1]])

    def test_only_picked_one_at_a_time_and_cap(self) -> None:
        """Не отобран — нет; пока открыта копия — других нет; его плечо 10 — у
        нас по пределу: маржа 90 % капитала при 10×."""
        rows = [*self.picked(), *self.picked("0xu"),
                self.his("0xz", "ETH", T - 3 * MIN, 0, 1.0, "B", 3000.0),
                self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, lev=10, acct=10_000.0),
                self.his("0xu", "ETH", T + 3 * MIN, 0, 1.0, "B", 3000.0)]
        r = self.go(rows, step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.coin, tr.why), ("BTC", "открыта"))
        self.assertAlmostEqual(tr.notional, 180_000.0, msg="20 000 × 90 % × 10")
        self.assertGreater(r["skips"]["not_leader"], 0)

    def test_no_look_ahead_in_selection(self) -> None:
        """Его сделки в сутки сигнала (будущее для отбора) — не в счёт."""
        hist = [cls(700 + i, "0xt", "ETH", 1, T - (i + 1) * MIN, 5.0) for i in range(10)]
        self.assertTrue(all(x[4] >= self.day for x in hist))
        r = self.go([*hist, self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)], step_price(100_000, []))
        self.assertEqual(r["trades"], [])

    def test_short_partial_and_add_to_old_position(self) -> None:
        """Шорт: закрыл половину по 99 000, остальное по 98 000 — итог в нашу
        пользу. Долив в чужую старую позицию — не сигнал."""
        rows = [*self.picked(), self.his("0xt", "BTC", T - 9 * MIN, 0.5, 0.25, "B", 100_000.0),
                self.his("0xt", "ETH", T, 0, 10.0, "A", 3000.0, lev=10, acct=100_000.0),
                self.his("0xt", "ETH", T + 30 * MIN, -10.0, 5.0, "B", 2970.0),
                self.his("0xt", "ETH", T + 60 * MIN, -5.0, 5.0, "B", 2940.0)]
        r = self.go(rows, lambda c, ts: 100_000.0 if c.startswith("BTC") else   # BTC — по своей цене: долив отсеян правилом, а не ценой
                    3000.0 if ts < T + 30 * MIN else 2970.0 if ts < T + 60 * MIN else 2940.0)
        [tr] = r["trades"]
        self.assertEqual((tr.coin, tr.side, tr.why), ("ETH", -1, "кит вышел"))
        coins = tr.notional / 3000.0
        fees = coins * (3000 + 0.5 * 2970 + 0.5 * 2940) * 0.0005
        self.assertAlmostEqual(tr.pnl, coins / 2 * 30 + coins / 2 * 60 - fees, places=4)

    def test_our_liquidation(self) -> None:
        """Плечо по пределу (1,8 BTC на 20 000): цена −11 % — ниже нашей
        ликвидации (~89 386): позиция потеряна по цене ликвидации, от капитала
        — поддерживающая маржа; его закрытие потом — уже не наше."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, acct=10_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 1.0, 1.0, "A", 89_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 30 * MIN, -0.11)]))
        [tr] = r["trades"]
        liq = rp.core.liq_price(20_000.0 - 90.0, 100_000.0, 1.8, 1)
        self.assertAlmostEqual(liq, 89_385.8, delta=1)
        self.assertEqual((tr.why, tr.exit_t), ("ликвидация", T + 30 * MIN))
        self.assertAlmostEqual(tr.exit_px, liq)
        self.assertAlmostEqual(tr.pnl, 1.8 * (liq - 100_000.0) - 90.0, places=4)
        self.assertAlmostEqual(20_000.0 + tr.pnl, rp.core.COPY_MMR * 1.8 * liq, places=4)

    def test_add_capped_and_short_liquidation_side(self) -> None:
        """Шорт: долил до плеча 20 — у нас до предела (9×); цена растёт —
        ликвидация шорта выше входа (~+10,6 %): +12 % — потеряна; без долива
        (2,5×) ликвидация дальше."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, -0.5, 3.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 90 * MIN, -4.0, 4.0, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.12)]))
        [tr] = r["trades"]
        self.assertEqual((tr.side, tr.why, tr.exit_t), (-1, "ликвидация", T + 60 * MIN))
        self.assertAlmostEqual(tr.notional, (20_000.0 - 25.0) * 9, delta=1000)
        self.assertGreater(tr.exit_px, 100_000.0)

    def test_short_without_add_survives(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 90 * MIN, -0.5, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.12)]))
        [tr] = r["trades"]
        self.assertEqual(tr.why, "кит вышел", "2,5× — +12 % не ликвидация")

    def test_ninety_percent_closed_exits_all(self) -> None:
        """Долил до 1,0, закрыл до 0,15 — та же доля; до 0,1 (90 % от самой
        большой) — закрываем всё; его остаток потом — уже не наш."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.5, "B", 100_000.0, acct=19_975.0),   # плечо 5 — у нас тоже: 1,0 BTC
                self.his("0xt", "BTC", T + 60 * MIN, 1.0, 0.85, "A", 100_000.0),
                self.his("0xt", "BTC", T + 90 * MIN, 0.15, 0.05, "A", 100_000.0),
                self.his("0xt", "BTC", T + 120 * MIN, 0.1, 0.1, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_t), ("кит вышел", -(-(T + 90 * MIN + 5_000) // rp.BAR_MS) * rp.BAR_MS))
        self.assertAlmostEqual(tr.fees, (0.5 + 0.5 + 0.85 + 0.15) * 100_000 * 0.0005, places=4)

    def test_entry_not_worse_than_his_by_0_3_pct(self) -> None:
        """Цена +0,4 % от его входа — ждём; через 6 минут +0,2 % — входим на
        открытии этой свечи; за 10 минут не вернулась — нет входа («chase»);
        он вышел, пока ждали, — входа нет («whale_out»)."""
        t0 = -(-(T + 5_000) // rp.BAR_MS) * rp.BAR_MS
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, 0.004), (t0 + 2 * rp.BAR_MS, 0.002)]))
        [tr] = r["trades"]
        self.assertEqual((tr.entry_t, tr.entry_px), (t0 + 2 * rp.BAR_MS, 100_200.0))

    def test_price_never_back(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, 0.004), (T + 125 * MIN, 0.0)]))   # вернулась — но позже 2 часов
        self.assertEqual((r["trades"], r["skips"]["chase"], r["skips"].get("entered", 0)), ([], 1, 0))

    def test_waits_up_to_two_hours_and_first_acceptable_wins(self) -> None:
        """Ждём за всеми сразу до 2 часов: BTC (его вход 100 000) — цена +0,4 %
        весь час; ETH другого трейдера через 20 минут — цена годная через 40
        минут после его сделки — входим в ETH (раньше), BTC снят; цена BTC
        вернулась потом — уже не наша."""
        rows = [*self.picked(), *self.picked("0xu"), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xu", "ETH", T + 20 * MIN, 0, 10.0, "B", 3000.0)]

        def price(c: str, ts: int) -> float:
            if c == "BTC":
                return 100_400.0 if ts < T + 90 * MIN else 100_000.0
            return 3015.0 if ts < T + 60 * MIN else 3000.0
        r = self.go(rows, price)
        [tr] = r["trades"]
        self.assertEqual((tr.coin, tr.why, tr.entry_t, tr.entry_px), ("ETH", "открыта", T + 60 * MIN, 3000.0))
        self.assertEqual((r["skips"]["entered"], r["skips"].get("chase", 0)), (1, 0))

    def test_trader_out_while_waiting(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 2 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, 0.004), (T + 8 * MIN, 0.0)]))
        self.assertEqual((r["trades"], r["skips"]["whale_out"], r["skips"].get("entered", 0)), ([], 1, 0))

    def test_short_entry_capped_at_his_minus_0_3_pct(self) -> None:
        """Шорт: цена ниже его входа на 0,3 % — можно, с проскальзыванием —
        не ниже границы 99 700."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, -0.003)]), slippage=0.05)
        [tr] = r["trades"]
        self.assertAlmostEqual(tr.entry_px, 99_700.0)

    def test_flip_exits_and_small_change_ignored(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.01, "B", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 0.51, 1.0, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        tr, flip = r["trades"]
        self.assertEqual(tr.why, "кит вышел")
        self.assertAlmostEqual(tr.fees, 2 * 0.5 * 100_000 * 0.0005, msg="2 % долива — без сделки")
        self.assertEqual((flip.side, flip.why, flip.entry_t), (-1, "открыта", tr.exit_t),
                         "его разворот — новая позиция: после выхода — в шорт вместе с ним")


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_replay: {r.testsRun} проверок повтора по правилам живого бота — без сети")
    sys.exit(0 if r.wasSuccessful() else 1)
