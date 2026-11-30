#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест «сделки отобранных трейдеров, наложенные на бота»
(tools/autotrade_replay.py) — на синтетической базе и поддельных свечах OKX,
без сети: трейдеры — как у бота сегодня; каждая его новая позиция — наша, по его цене в момент его сделки;
доливы, частичные закрытия и выход — по его ценам; позиций сколько угодно,
у каждого трейдера — своё стойло (треть капитала), все его позиции — в нём;
кросс — его капитал — стойло,
изолированная — его доля и плечо; наша ликвидация — стойло как отдельный счёт по
ценам Hyperliquid (кросс — стойло, изолированная — маржа позиции); комиссии OKX и фандинг; бумаги счёта живого
бота; ход — в progress.json, итог — summary.json для вкладки; второй прогон —
из кеша, без сети; сбой сети и порча кеша не остаются навсегда.
"""
import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import autotrade_replay as rp  # noqa: E402

DAY = 86_400_000
NOW = 1_800_000_000_000 // rp.BAR_MS * rp.BAR_MS
T = NOW - 3 * DAY             # его сделки — 3 дня назад (позиции к отбору моложе 7 дней)
MIN = 60_000
TAKER, MAKER = 0.0005, 0.0002   # комиссии OKX по умолчанию (доля)
INSTR = [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.1", "state": "live"},
         {"instId": "ETH-USDT-SWAP", "ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.01", "state": "live"},
         {"instId": "SOL-USDT-SWAP", "ctVal": "1", "ctMult": "1", "ctValCcy": "SOL", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.001", "state": "live"},
         {"instId": "DOGE-USDT-SWAP", "ctVal": "1", "ctMult": "1", "ctValCcy": "DOGE", "lotSz": "1", "minSz": "1",
          "tickSz": "0.00001", "state": "live"}]


class FakeMarket:
    """OKX: каталог, минутные свечи по функции цены (low — свой минимум
    свечи) и ставки фандинга [(время, ставка)]."""

    def __init__(self, price, low=None, funding=()) -> None:
        self.price, self.low, self.funding = price, low, list(funding)
        self.calls: list[dict] = []

    def __call__(self, body: dict):
        self.calls.append(body)
        if body["okx"] == "/api/v5/public/instruments":
            return INSTR
        p = body["params"]
        if body["okx"] == "/api/v5/market/history-candles" and p.get("bar") != "1m":
            return []   # бэктест просит только минутные свечи
        if body["okx"] == "/api/v5/public/funding-rate-history":
            after = int(p.get("after") or NOW)
            rows = sorted(((t, x) for t, x in self.funding if t < after), reverse=True)[:int(p["limit"])]
            return [{"instId": p["instId"], "fundingTime": str(t), "fundingRate": str(x), "realizedRate": str(x)}
                    for t, x in rows]
        price = self.price
        coin = p["instId"].split("-")[0]
        end = int(p["after"])
        step = rp.BAR_MS
        rows = []
        for t in range(end - 100 * step, end, step):
            if t >= NOW:
                continue
            o, c = price(coin, t), price(coin, t + step - 1)
            lo = min(o, c) if self.low is None else min(o, c, self.low(coin, t))
            rows.append([str(t), str(o), str(max(o, c)), str(lo), str(c), "1", "1", "1", "1"])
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
    # Как в базе бота (hyperliquid_core.cpp): без этих индексов запросы — полным перебором.
    con.execute("CREATE INDEX idx_hl_fills_code_ts ON hl_fills(dir_code, ts)")
    con.execute("CREATE INDEX idx_hl_fills_wallet_coin_ts ON hl_fills(wallet, coin, ts)")
    con.commit()
    con.close()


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


class ReplayBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "hl.db")
        self.out = os.path.join(self.tmp.name, "out")
        self.cache = os.path.join(self.tmp.name, "cache")
        self.day = T // DAY * DAY
        self.tid = 3000

    def args(self, **kw) -> argparse.Namespace:
        a = rp.parser().parse_args(["--db", self.db, "--out", self.out, "--cache", self.cache, "--pause", "0",
                                    "--deposit", "60000", "--max-mem-mb", "0"])
        for k, v in kw.items():
            setattr(a, k, v)
        return a

    def go(self, rows: list[tuple], price, market: dict | None = None, **kw) -> dict:
        if os.path.exists(self.db):
            os.remove(self.db)
        make_db(self.db, rows)
        self.market = FakeMarket(price, **(market or {}))
        return rp.run(self.args(**kw), fetch=self.market, now_ms=NOW)

    def his(self, wallet: str, coin: str, ts: int, start: float, sz: float, side: str, px: float,
            lev: int = 10, acct: float = 20_000.0, code: int | None = None) -> tuple:
        """Его сделка: позиция до неё start (монет, лонг > 0), размер, сторона
        (B/A), цена, плечо и капитал; код — открытие/закрытие по позиции;
        закрытие — в плюс (он отобран за 100 % закрытий в плюс)."""
        self.tid += 1
        after = start + (sz if side == "B" else -sz)
        closing = start != 0 and (abs(after) < abs(start) or (after > 0) != (start > 0))
        if code is None:
            code = (1 if after > 0 else 2) if not closing else (3 if start > 0 else 4)
        return (self.tid, wallet, coin, code, ts, int(sz * px * 1e9), repr(sz), int(1e9) if closing else 0, "", side,
                repr(px), 0, round(start * 1e9), lev, int(acct * 1e9))

    def picked(self, wallet: str = "0xt") -> list[tuple]:
        """10 закрытий в плюс — по одному в 2 дня до суток сигнала (давно, в разные дни — не «залётный»)."""
        return [cls(700 + i + 100 * (ord(wallet[-1]) - ord("t")), wallet, "ETH", 1, self.day - (i + 1) * 2 * DAY, 5.0)
                for i in range(10)]

    def copy(self, coin: str = "BTC", px: float = 100_000.0, out: float | None = None) -> list[tuple]:
        """Отобранный трейдер открыл 0,5 в T по px и закрыл через час по out."""
        return [*self.picked(), self.his("0xt", coin, T, 0, 0.5, "B", px),
                self.his("0xt", coin, T + 60 * MIN, 0.5, 0.5, "A", px if out is None else out)]


class InfraTest(ReplayBase):
    """Свечи, кеш, сеть и итог — общее для повтора."""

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

    def test_halves_split_by_entry_time(self) -> None:
        """Итог по половинам периода — по времени входа; ровно середина — во
        второй; сделок нет — нули."""
        def tr(entry: int, pnl: float) -> rp.Trade:
            return rp.Trade("BTC", 1, entry, entry + 1, 1.0, 1.0, 1.0, pnl, "трейдер вышел", 0.0, "", 0.0)

        self.assertEqual(rp.halves([tr(0, 1.0), tr(49, 2.0), tr(50, 4.0), tr(99, -8.0)], 0, 100), [3.0, -4.0])
        self.assertEqual(rp.halves([], 0, 100), [0.0, 0.0])

    def test_second_run_from_cache_without_network(self) -> None:
        price = step_price(100_000, [(T + 30 * MIN, 0.016)])
        self.go(self.copy(), price)
        self.assertGreater(len(self.market.calls), 0)
        r = self.go(self.copy(), price, offline=True)
        self.assertEqual(len(self.market.calls), 0, "офлайн — ни одного запроса")
        self.assertEqual([t.why for t in r["trades"]], ["трейдер вышел"])

    def test_network_failure_is_not_cached_forever(self) -> None:
        """Сбой сети на блоке свечей не ложится в кеш пустым навсегда —
        следующий прогон видит цены этого блока."""
        make_db(self.db, self.copy())
        good = FakeMarket(step_price(100_000, []))

        def flaky(body: dict):
            if body["okx"] == "/api/v5/market/history-candles":
                raise OSError("сеть")
            return good(body)

        with mock.patch.object(rp.time, "sleep"):
            r = rp.run(self.args(), fetch=flaky, now_ms=NOW)
        self.assertEqual((r["trades"], r["skips"]["no_price"]), ([], 1))
        self.assertGreater(r["summary"]["data"]["errors"], 0)
        r = rp.run(self.args(), fetch=good, now_ms=NOW)
        self.assertEqual([t.why for t in r["trades"]], ["трейдер вышел"], "сеть вернулась — цены есть")

    def test_corrupted_cache_is_cleaned(self) -> None:
        price = step_price(100_000, [])
        self.go(self.copy(), price)
        path = os.path.join(self.cache, f"replay_BTC-USDT-SWAP_{rp.BAR}.json")
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        for k in raw:
            raw[k] = [["мусор"], [1, 2, 3], [1, 2, 3, 4, float("nan")], *raw[k]]  # мусор — первым в блоке
        raw["не число"] = [[1, 2, 3, 4, 5]]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        r = self.go(self.copy(), price, offline=True)
        self.assertEqual([t.why for t in r["trades"]], ["трейдер вышел"])
        self.assertEqual([rp.candle_ok(c) for c in ([1, 2, 3, 4, 5], [1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6, 7], [1, 0, 3, 4, 5])],
                         [True, True, False, False], "свеча — 5 чисел (в старом кеше — 6), цены больше нуля")

    def test_no_okx_coin_or_other_asset_skipped(self) -> None:
        r = self.go(self.copy(coin="NOPE", px=1.0), lambda c, t: 1.0)
        self.assertEqual((r["trades"], r["skips"]["no_inst"]), ([], 1))
        r = self.go(self.copy(), lambda c, t: 50_000.0)   # цена OKX вдвое ниже — другой актив
        self.assertEqual((r["trades"], r["skips"]["other_asset"]), ([], 1))

    def test_summary_for_tab_and_report(self) -> None:
        """Итог для вкладки — без сверки с живым ботом и калибровки; отчёт —
        правила текстом; ход — «готово»."""
        r = self.go(self.copy(out=101_000.0), step_price(100_000, []))
        s = r["summary"]
        self.assertEqual(set(s), {"generated_at", "verdict", "criteria", "period", "sizing", "data", "full", "first", "last",
                                  "halves", "equity", "by_coin", "by_exit", "by_wallet", "leaders", "skips", "per_day",
                                  "trades", "active", "funding", "venue"})
        self.assertEqual(s["sizing"], {"deposit": 60_000.0, "deposit_end": round(60_000 + 500 - 25 - 25.25, 2), "leverage": 10,
                                       "max_margin_pct": 95.0, "margin_mode": "cross", "slot_pct": 33.33,
                                       "fee_taker_pct": 0.05, "fee_maker_pct": 0.02})
        self.assertEqual(s["venue"], {"name": "all", "coins": 4, "blocked": 0}, "без каталога бота — все USDT-SWAP")
        self.assertEqual(set(s["trades"][0]), {"coin", "side", "entry", "exit", "px_in", "px_out", "usd", "pct", "why", "mae", "held_h",
                                               "wallet"})
        self.assertEqual([w["key"] for w in s["by_wallet"]], ["0xt"])
        self.assertEqual(s["skips"], {"entered": 1})
        self.assertEqual((s["full"]["fees"], s["full"]["net"]), (50.25, 449.75), "комиссии входа и выхода тейкера")
        for text in ("Бэктест: сделки отобранных трейдеров, наложенные на бота", "трейдеры — как у бота сегодня, 1 (",
                     "каждая его новая позиция — наша, по его цене в момент его сделки, у каждого трейдера — своё "
                     "стойло (треть капитала), все его позиции — в нём; маржа — кросс: его капитал — наше стойло (плечо не выше 10×)",
                     "закрыл 90 % — закрываем всё по его цене; наша ликвидация — стойло как отдельный счёт, по ценам "
                     "Hyperliquid (поддерживающая маржа 0.5 %)",
                     "Бумаги — все USDT-SWAP OKX (4, исключено OKX — 0); комиссии OKX 0.05 / 0.02 % (оценка)"):
            self.assertIn(text, r["text"])
        with open(os.path.join(self.out, "progress.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["stage"], "готово")
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["full"]["trades"], 1)


class CopyAllTest(ReplayBase):
    """Копия всех сделок отобранных трейдеров по их ценам (правило владельца
    29.11.2026): вход, доливы, частичные закрытия и выход — по его ценам в
    моменты его сделок; у каждого трейдера — своё стойло, все его позиции — в нём."""

    def test_enter_and_exit_at_his_prices(self) -> None:
        """Открыл 0,5 BTC по 100 000 при капитале 20 000 (кросс: его капитал —
        наше стойло 20 000) — у нас 0,5 BTC по 100 000 в тот же момент; закрыл
        через час по 102 000 — мы по 102 000: +1 000 − комиссии тейкера
        (25 + 25,5) = +949,5 $."""
        r = self.go(self.copy(out=102_000.0), step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.entry_t, tr.exit_t, tr.entry_px, tr.exit_px, tr.why, tr.td),
                         (T, T + 60 * MIN, 100_000.0, 102_000.0, "трейдер вышел", "cross"))
        self.assertAlmostEqual(tr.notional, 50_000.0)
        self.assertAlmostEqual(tr.fees, 0.5 * 100_000 * TAKER + 0.5 * 102_000 * TAKER)
        self.assertAlmostEqual(tr.pnl, 949.5)
        self.assertEqual(r["summary"]["sizing"]["deposit_end"], 60_949.5)

    def test_all_positions_at_once_each_in_its_slot(self) -> None:
        """Позиций — сколько угодно: три бумаги одного трейдера и та же BTC у
        другого — четыре копии сразу, каждая — от своего стойла (трети 60 000):
        BTC — его 2,5 капитала — 50 000 $; ETH и SOL — его 0,75 — 15 000 $."""
        rows = [*self.picked(), *self.picked("0xu"),
                self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0), self.his("0xt", "ETH", T + MIN, 0, 5.0, "B", 3000.0),
                self.his("0xt", "SOL", T + 2 * MIN, 0, 100.0, "B", 150.0),
                self.his("0xu", "BTC", T + 3 * MIN, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, lambda c, t: {"BTC": 100_000.0, "ETH": 3000.0, "SOL": 150.0}[c])
        got = sorted((t.wallet, t.coin, round(t.notional), t.why) for t in r["trades"])
        self.assertEqual(got, [("0xt", "BTC", 50_000, "открыта"), ("0xt", "ETH", 15_000, "открыта"),
                               ("0xt", "SOL", 15_000, "открыта"), ("0xu", "BTC", 50_000, "открыта")])
        self.assertEqual(r["skips"], {"entered": 4})

    def test_slot_from_closed_equity(self) -> None:
        """Стойло — треть капитала по закрытым сделкам: после +949,5 $ — треть
        60 949,5 = 20 316,5: его 0,75 капитала — 15 237 $."""
        rows = [*self.copy(out=102_000.0), self.his("0xt", "ETH", T + 120 * MIN, 0, 5.0, "B", 3000.0)]
        r = self.go(rows, lambda c, t: 100_000.0 if c == "BTC" else 3000.0)
        eth = next(t for t in r["trades"] if t.coin == "ETH")
        self.assertAlmostEqual(eth.notional, 60_949.5 / 3 * 0.75, delta=3)

    def test_adds_and_partial_closes_at_his_prices(self) -> None:
        """Долил 0,25 по 101 000 — и мы 0,25 по 101 000 (мейкер); закрыл
        половину по 102 000 — и мы (мейкер); закрыл остаток по 103 000 — мы по
        103 000 (тейкер). Средняя 100 333,33: +625 + 1 000 − комиссии 57,0125."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.5, 0.25, "B", 101_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 0.75, 0.375, "A", 102_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.375, 0.375, "A", 103_000.0)]
        r = self.go(rows, step_price(100_000, []))
        [tr] = r["trades"]
        fees = 0.5 * 100_000 * TAKER + 0.25 * 101_000 * MAKER + 0.375 * 102_000 * MAKER + 0.375 * 103_000 * TAKER
        self.assertAlmostEqual(tr.fees, fees)
        self.assertAlmostEqual(tr.pnl, 625 + 1000 - fees, places=4)
        self.assertAlmostEqual(tr.notional, 75_250.0, places=2)
        self.assertEqual((tr.exit_t, tr.exit_px), (T + 30 * MIN, 103_000.0))

    def test_add_capped_at_95_pct_of_slot(self) -> None:
        """Долил в 10 раз (его 25 капиталов) — наш долив только до 95 % стойла:
        маржа 5 000 + 14 000 = 19 000 при плече 10 — позиция 1,9 BTC."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.5, 4.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 5.0, 5.0, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        self.assertAlmostEqual(r["trades"][0].notional, 190_000.0)

    def test_ninety_percent_closed_or_flip_exits_all(self) -> None:
        """Закрыл 90 % — закрываем всё по его цене; развернул — закрываем по
        его цене и в тот же момент по ней же — в его новую сторону; мелкая
        подстройка (2 %) — без сделки."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 5 * MIN, 0.5, 0.01, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.51, 0.46, "A", 101_000.0)]
        r = self.go(rows, step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("трейдер вышел", T + 10 * MIN, 101_000.0))
        self.assertAlmostEqual(tr.fees, 0.5 * 100_000 * TAKER + 0.5 * 101_000 * TAKER, msg="2 % долива — без сделки")
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 0.5, 1.0, "A", 99_000.0)]
        r = self.go(rows, step_price(100_000, []))
        long, short = r["trades"]
        self.assertEqual((long.side, long.exit_t, long.exit_px), (1, T + 20 * MIN, 99_000.0))
        self.assertEqual((short.side, short.entry_t, short.entry_px, short.why), (-1, T + 20 * MIN, 99_000.0, "открыта"))

    def test_ninety_percent_of_his_peak_and_short_partial(self) -> None:
        """90 % — от самой большой его позиции за копию: долил до 1,0 и
        закрыл до 0,1 — закрываем всё. Шорт: закрыл половину — закрываем
        половину (по модулю), а не всё."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.5, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 1.0, 0.9, "A", 101_000.0)]
        [tr] = self.go(rows, step_price(100_000, []))["trades"]
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("трейдер вышел", T + 20 * MIN, 101_000.0))
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, -0.5, 0.25, "B", 99_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, -0.25, 0.25, "B", 98_000.0)]
        [tr] = self.go(rows, step_price(100_000, []))["trades"]
        self.assertEqual((tr.side, tr.exit_t, tr.exit_px), (-1, T + 20 * MIN, 98_000.0))

    def test_his_liquidation_and_missed_exit(self) -> None:
        """Его ликвидация (сделка с кодом 6) — выходим по её цене: «трейдер
        ликвидирован». Его выход в базу не попал — следующая его сделка уже с
        нуля: выходим по цене OKX в её момент, новая позиция — новая копия."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.5, "A", 90_000.0, code=6)]
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual([(t.why, t.exit_px) for t in r["trades"]], [("трейдер ликвидирован", 90_000.0)])
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 180 * MIN, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 120 * MIN, 0.01)]))
        first, second = r["trades"]
        self.assertEqual((first.why, first.exit_t, first.exit_px), ("трейдер вышел", T + 180 * MIN, 101_000.0))
        self.assertEqual((second.entry_t, second.entry_px, second.why), (T + 180 * MIN, 100_000.0, "открыта"))
        self.assertEqual(r["skips"]["missed_exit"], 1)
        for first, nxt in ((("B", 0.0), (-0.2, "B", 0.7)), (("A", 0.0), (0.0, "A", 0.5))):
            rows = [*self.picked(), self.his("0xt", "BTC", T, first[1], 0.5, first[0], 100_000.0),
                    self.his("0xt", "BTC", T + 180 * MIN, nxt[0], nxt[2], nxt[1], 100_000.0)]
            r = self.go(rows, step_price(100_000, []))
            self.assertEqual((r["trades"][0].why, r["trades"][0].exit_t), ("трейдер вышел", T + 180 * MIN), (first, nxt))
            self.assertEqual(r["skips"]["missed_exit"], 1, "лонг — он был в шорте; шорт — он был без позиции")

    def test_add_to_an_old_position_is_no_signal(self) -> None:
        """Долил в позицию, которой у нас нет (открыта до отбора или пропущена),
        — не новая позиция: не копируем."""
        r = self.go([*self.picked(), self.his("0xt", "BTC", T, 0.5, 0.25, "B", 100_000.0)], step_price(100_000, []))
        self.assertEqual((r["trades"], r["skips"]), ([], {}))

    def test_open_at_end_and_worst_move_inside(self) -> None:
        """Не вышел к концу данных — «открыта» по последней цене (в капитал не
        идёт); худший ход против нас — по минимуму свечей (95 000: 2 500 $)."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.01)]),
                    market={"low": lambda c, t: 95_000.0 if t == T + 30 * MIN else 200_000.0})
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_px), ("открыта", 101_000.0))
        self.assertAlmostEqual(tr.mae, 2_500.0)
        self.assertAlmostEqual(tr.pnl, 500 - 0.5 * 100_000 * TAKER)
        self.assertEqual((r["summary"]["sizing"]["deposit_end"], len(r["summary"]["active"])), (60_000.0, 1))

    def test_traders_as_the_bot_has_today(self) -> None:
        """Трейдеры — те же, что у бота сегодня: по сделкам за 30 дней до
        начала текущих суток; не отобранный — не копируем (и не считаем);
        его закрытия старше 30 дней или уже сегодняшние — не в счёт отбора."""
        r = self.go([*self.picked(), self.his("0xz", "BTC", T, 0, 0.5, "B", 100_000.0)], step_price(100_000, []))
        self.assertEqual((r["trades"], r["skips"]), ([], {}))
        start = NOW // DAY * DAY
        self.assertEqual(r["summary"]["leaders"]["days"], [[start, 1]])
        self.assertEqual([x["wallet"] for x in r["summary"]["leaders"]["last"]], ["0xt"])
        old = [cls(700 + i, "0xt", "ETH", 1, start - (31 + i) * DAY, 5.0) for i in range(10)]
        today = [cls(800 + i, "0xt", "ETH", 1, NOW - (i + 1) * MIN, 5.0) for i in range(10)]
        self.assertTrue(all(x[4] >= start for x in today))
        for rows in (old, today):
            r = self.go([*rows, self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)], step_price(100_000, []))
            self.assertEqual((r["trades"], r["summary"]["leaders"]["days"]), ([], [[start, 0]]))

    def test_margin_modes_and_no_data(self) -> None:
        """Кросс (по умолчанию): его капитал — наше стойло, плечо 20 не важно —
        1 BTC при капитале 20 000 — у нас 100 000 $. Изолированная
        (--margin isolated): его маржа 5 000 (плечо 20) — 25 % стойла × 10 =
        50 000 $. Капитала нет — 5 % стойла × 10× = 10 000 $, изолированная."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, lev=20)]
        for kw, want, td in (({}, 100_000.0, "cross"), ({"margin": "isolated"}, 50_000.0, "isolated")):
            [tr] = self.go(rows, step_price(100_000, []), **kw)["trades"]
            self.assertEqual(tr.td, td, kw)
            self.assertAlmostEqual(tr.notional, want, msg=str(kw))
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, acct=0.0)]
        [tr] = self.go(rows, step_price(100_000, []))["trades"]
        self.assertEqual((round(tr.notional), tr.td), (10_000, "isolated"))

    def test_only_coins_the_bot_can_see(self) -> None:
        """Бессрочные основной площадки и xyz (их видит опрос бота): спот и
        другие HIP-3 — не в счёт (и в сигналах их нет)."""
        self.assertEqual([rp.lv.scanned(c) for c in ("BTC", "xyz:TSLA", "flx:TSLA", "@107", "PURR/USDC", "")],
                         [True, True, False, False, False, False])
        rows = [*self.picked(), self.his("0xt", "flx:TSLA", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "@107", T, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual((r["trades"], r["summary"]["data"]["signals"]), ([], 0))


class SlotTest(ReplayBase):
    """Одно стойло на трейдера (правило владельца 30.11.2026): все его
    позиции — в нём, как отдельный счёт; наша ликвидация — по ценам
    Hyperliquid (сделки всех кошельков базы): кросс — стойло, изолированная —
    маржа позиции; другие стойла не трогает."""

    def tick(self, coin: str, ts: int, px: float) -> tuple:
        """Сделка чужого (не отобранного) кошелька — цена Hyperliquid в момент ts."""
        return self.his("0xm", coin, ts, 0, 0.01, "B", px)

    def run_his(self, low: float | None, more: list[tuple] = (), market: dict | None = None, **kw) -> dict:
        """Кросс 1 BTC по 100 000 при его капитале 20 000 (наше стойло 20 000 —
        номинал 100 000), через 10 минут на Hyperliquid — цена low (None —
        без сделок), через час он вышел по 100 000."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0), *more,
                self.his("0xt", "BTC", T + 60 * MIN, 1.0, 1.0, "A", 100_000.0)]
        if low is not None:
            rows.append(self.tick("BTC", T + 10 * MIN, low))
        shutil.rmtree(self.cache, ignore_errors=True)   # цены у каждого прогона свои
        return self.go(rows, step_price(100_000, []), market, **kw)

    def test_slot_holds_his_whole_account(self) -> None:
        """Кросс: стойло 20 000 − 50 комиссии; ликвидация — когда стойло плюс
        ход ≤ MMR × номинал: цена ≤ 80 050 / (1 − MMR) ≈ 80 452 (как у него:
        его 20 000 при 1 BTC; без комиссии было бы ≈ 80 402). 80 500 —
        пережили, выход с ним; 80 420 —
        ликвидация по этой цене в момент сделки на Hyperliquid, его выход уже
        не наш; капитал счёта (60 000) не помогает. Провал свечей OKX без цены
        Hyperliquid — не ликвидация."""
        self.assertAlmostEqual(80_050 / (1 - rp.MMR), 80_452.261, places=2)
        [tr] = self.run_his(80_500.0)["trades"]
        self.assertEqual(tr.why, "трейдер вышел")
        r = self.run_his(80_420.0)
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("ликвидация", T + 10 * MIN, 80_420.0))
        self.assertAlmostEqual(tr.pnl, -19_580 - 100_000 * TAKER - 80_420 * TAKER)
        self.assertAlmostEqual(r["summary"]["sizing"]["deposit_end"], 60_000 + tr.pnl, places=2)
        dip = {"low": lambda c, t: 50_000.0 if t == T + 10 * MIN else 100_000.0}
        [tr] = self.run_his(None, market=dip)["trades"]
        self.assertEqual(tr.why, "трейдер вышел")

    def test_loss_never_above_the_slot(self) -> None:
        """Цена проскочила ликвидацию (20 000): закрыта по ней, но убыток — не
        больше стойла (20 000; сверх — страховой фонд OKX)."""
        r = self.run_his(20_000.0)
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_px, tr.pnl), ("ликвидация", 20_000.0, -20_000.0))
        self.assertEqual(r["summary"]["sizing"]["deposit_end"], 40_000.0)

    def test_his_positions_share_his_slot_only(self) -> None:
        """Его BTC и SOL (по 0,5 при капитале 20 000 — у нас по 50 000) — в
        одном стойле 20 000: обе −30 % (−30 000) — ликвидированы обе; одна
        BTC −30 % (−15 000) — пережили; но если до этого он закрыл сделку в
        минус 5 000 — стойло меньше, и та же BTC — ликвидация. Позиция другого трейдера (0xu, ETH) —
        в своём стойле: ликвидация 0xt её не трогает. Стойло — треть капитала
        на момент его первой позиции: прибыль 0xu до второй позиции 0xt её
        размер не меняет."""
        both = [*self.picked("0xu"), self.his("0xt", "SOL", T + MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xu", "ETH", T + 2 * MIN, 0, 1.0, "B", 100_000.0)]
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0), *both,
                self.tick("BTC", T + 10 * MIN, 70_000.0), self.tick("SOL", T + 11 * MIN, 70_000.0)]
        got = {t.coin: (t.why, t.exit_t) for t in self.go(rows, step_price(100_000, []))["trades"]}
        self.assertEqual(got, {"BTC": ("ликвидация", T + 11 * MIN), "SOL": ("ликвидация", T + 11 * MIN),
                               "ETH": ("открыта", NOW)})
        got = {t.coin: t.why for t in self.go(rows[:-1], step_price(100_000, []))["trades"]}
        self.assertEqual(got, {"BTC": "открыта", "SOL": "открыта", "ETH": "открыта"})
        # его закрытая в минус (ETH −10 %: −5 000) — из стойла: тот же провал BTC −30 % — уже ликвидация
        loss = [self.his("0xt", "ETH", T + MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "ETH", T + 2 * MIN, 0.5, 0.5, "A", 90_000.0)]
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0), *loss,
                self.tick("BTC", T + 10 * MIN, 70_000.0)]
        got = {t.coin: t.why for t in self.go(rows, step_price(100_000, []))["trades"]}
        self.assertEqual(got, {"ETH": "трейдер вышел", "BTC": "ликвидация"})
        rows = [*self.picked(), *self.picked("0xu"), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xu", "ETH", T + MIN, 0, 1.0, "B", 100_000.0),
                self.his("0xu", "ETH", T + 2 * MIN, 1.0, 1.0, "A", 110_000.0),
                self.his("0xt", "SOL", T + 3 * MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 4 * MIN, 0.5, 0.5, "A", 100_000.0),
                self.his("0xt", "SOL", T + 5 * MIN, 0.5, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 6 * MIN, 0, 0.5, "B", 100_000.0)]
        trades = self.go(rows, step_price(100_000, []))["trades"]
        self.assertEqual([round(t.notional) for t in trades if t.wallet == "0xt"], [50_000, 50_000, 58_160],
                         "SOL — в стойле 20 000 (не 69 895 / 3); стойло освободилось — новое: 69 795 / 3 × 2,5")

    def test_isolated_holds_its_margin(self) -> None:
        """Изолированная (--margin isolated): его маржа 10 000 из 20 000 —
        наша 10 000 × 10× = 1 BTC; ликвидация — цена ≤ 90 000 / (1 − MMR) ≈
        90 452, закрыта по ней. Фандинг 0,2 % (200 $) до проверки — из
        маржи: граница ≈ 90 653."""
        [tr] = self.run_his(90_500.0, margin="isolated")["trades"]
        self.assertEqual((tr.why, tr.td), ("трейдер вышел", "isolated"))
        [tr] = self.run_his(90_400.0, margin="isolated")["trades"]
        self.assertEqual((tr.why, tr.exit_t), ("ликвидация", T + 10 * MIN))
        self.assertAlmostEqual(tr.exit_px, 90_000 / (1 - rp.MMR))
        [tr] = self.run_his(90_500.0, market={"funding": [(T + 5 * MIN, 0.002)]}, margin="isolated")["trades"]
        self.assertEqual((tr.why, round(tr.funding, 6)), ("ликвидация", 200.0))
        self.assertAlmostEqual(tr.exit_px, (90_000 + 200) / (1 - rp.MMR))

    def test_short(self) -> None:
        """Шорт: изолированная 1 BTC по 100 000 — граница 110 000 / (1 + MMR)
        ≈ 109 453."""
        for high, why in ((109_600.0, "ликвидация"), (109_300.0, "трейдер вышел")):
            rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "A", 100_000.0),
                    self.tick("BTC", T + 10 * MIN, high), self.his("0xt", "BTC", T + 60 * MIN, -1.0, 1.0, "B", 100_000.0)]
            [tr] = self.go(rows, step_price(100_000, []), margin="isolated")["trades"]
            self.assertEqual(tr.why, why, high)
        self.assertAlmostEqual(tr.exit_px, 100_000.0)


class CostsTest(ReplayBase):
    """Затраты и бумаги счёта: фандинг по ставкам OKX, комиссии счёта живого
    бота, его бумаги (европейский OKX — XPERP) и исключённые OKX."""

    def test_funding_by_okx_rates(self) -> None:
        """Ставки фандинга OKX в часы позиции: лонг платит rate × номинал
        (по цене OKX в этот час), шорт получает; ставки до входа и после
        выхода — не наши; второй прогон — из кеша ставок без сети."""
        rates = [(T - 60 * MIN, 0.01), (T + 30 * MIN, 0.001), (T + 59 * MIN, 0.0005), (T + 120 * MIN, 0.01)]
        price = step_price(100_000, [(T + 45 * MIN, 0.01)])
        r = self.go(self.copy(), price, market={"funding": rates})
        [tr] = r["trades"]
        want = 0.5 * 100_000 * 0.001 + 0.5 * 101_000 * 0.0005
        self.assertAlmostEqual(tr.funding, want, places=6)
        self.assertAlmostEqual(tr.pnl, -0.5 * 100_000 * TAKER * 2 - want, places=6)
        self.assertEqual(r["summary"]["funding"], round(want, 2))
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, -0.5, 0.5, "B", 100_000.0)]
        r = self.go(rows, price, market={"funding": rates}, offline=True)
        self.assertEqual(len(self.market.calls), 0)
        self.assertAlmostEqual(r["trades"][0].funding, -want, places=6, msg="шорт получает; ставки — из кеша")

    def test_funding_cache_kept_only_after_whole_pass(self) -> None:
        """Сбой на второй странице ставок — кеш не пишется (иначе старые ставки
        пропали бы навсегда); 250 ставок — три страницы по 100."""
        lim = rp.Limiter(0)
        rates = [(T - i * 60 * MIN, 0.0001) for i in range(250)]
        good = FakeMarket(lambda c, t: 1.0, funding=rates)
        calls = {"n": 0}

        def flaky(body):
            calls["n"] += 1
            return None if calls["n"] == 2 else good(body)
        f = rp.Funding(self.cache, flaky, lim, False, T - 300 * 60 * MIN)
        self.assertEqual(len(f.of("BTC-USDT-SWAP")), 100)
        self.assertEqual((f.errors, os.path.exists(f._file("BTC-USDT-SWAP"))), (1, False))
        f = rp.Funding(self.cache, good, lim, False, T - 300 * 60 * MIN)
        self.assertEqual((len(f.of("BTC-USDT-SWAP")), f.requests), (250, 3))
        self.assertEqual(len(rp.Funding(self.cache, good, lim, True, 0).of("BTC-USDT-SWAP")), 250, "из кеша")
        self.assertEqual(f.between("BTC-USDT-SWAP", T - 2 * 60 * MIN, T), [(T - 2 * 60 * MIN, 0.0001), (T - 60 * MIN, 0.0001)])
        for bad in ({"fundingTime": "x", "fundingRate": "1"}, {"fundingTime": "1", "fundingRate": "0.5"}, [1, 2],
                    {"fundingTime": "1"}, {"fundingTime": "1", "fundingRate": "nan"}):
            self.assertIsNone(rp.funding_row(bad), bad)
        self.assertEqual(rp.funding_row({"fundingTime": "5", "fundingRate": "0.001", "realizedRate": ""}), (5, 0.001))

    def test_fees_as_on_the_live_account(self) -> None:
        """Комиссии — как у счёта живого бота (state.fee_rate), если известны;
        заданные явно — как заданы; мусор — оценка 0,05 / 0,02 %."""
        live = os.path.join(self.tmp.name, "live")
        os.makedirs(live)
        with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"fee_rate": {"taker": 0.04, "maker": -0.005}}, f)
        r = self.go(self.copy(), step_price(100_000, []), live_dir=live)
        self.assertEqual((r["summary"]["sizing"]["fee_taker_pct"], r["summary"]["sizing"]["fee_maker_pct"]), (0.04, -0.005))
        self.assertIn("комиссии OKX 0.04 / -0.005 % (как у счёта OKX)", r["text"])
        self.assertAlmostEqual(r["trades"][0].fees, 2 * 0.5 * 100_000 * 0.0004)
        r = self.go(self.copy(), step_price(100_000, []), live_dir=live, fee_taker=0.1, fee_maker=0.0)
        self.assertIn("комиссии OKX 0.1 / 0.0 % (задано)", r["text"])
        for bad in ({"fee_rate": {"taker": "x", "maker": 0.01}}, {"fee_rate": {"taker": 5, "maker": 0}}, [1], {}):
            with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
                json.dump(bad, f)
            self.assertIsNone(rp.account_fee(live), bad)
        self.assertIsNone(rp.account_fee(os.path.join(self.tmp.name, "нет")))

    def test_account_instruments_and_blocked(self) -> None:
        """Каталог живого бота (европейский OKX): торгуются только его XPERP —
        размер по его контракту ($100); бумаги без XPERP — нет; исключённая
        OKX бумага — нет. Глобальный счёт (xperp пуст) — все USDT-SWAP."""
        live = os.path.join(self.tmp.name, "live")
        os.makedirs(live)
        x = {"instId": "BTC-USD_UM_XPERP-310815", "ctVal": "100", "ctMult": "1", "ctValCcy": "USD", "lotSz": "1", "minSz": "1"}
        with open(os.path.join(live, "catalog.json"), "w", encoding="utf-8") as f:
            json.dump({"at": 1, "base": "https://eea.okx.com", "xperp": {"BTC": x, "bad": 5}}, f)
        r = self.go(self.copy(), step_price(100_000, []), live_dir=live)
        [tr] = r["trades"]
        self.assertAlmostEqual(tr.notional, 50_000.0)
        self.assertEqual(r["summary"]["venue"], {"name": "eea", "coins": 1, "blocked": 0})
        self.assertIn("Бумаги — как у счёта: европейский OKX, бессрочные XPERP (1", r["text"])
        r = self.go(self.copy("ETH", 3000.0), lambda c, t: 3000.0, live_dir=live)
        self.assertEqual((r["trades"], r["skips"]["no_inst"]), ([], 1), "у счёта нет ETH XPERP")
        with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"blocked": {"BTC-USD_UM_XPERP-310815": {"permanent": True}, "ETH-USDT-SWAP": {"permanent": False}}}, f)
        r = self.go(self.copy(), step_price(100_000, []), live_dir=live)
        self.assertEqual((r["trades"], r["skips"]["blocked"], r["summary"]["venue"]["blocked"]), ([], 1, 1))
        with open(os.path.join(live, "catalog.json"), "w", encoding="utf-8") as f:
            json.dump({"at": 1, "xperp": {}}, f)
        self.assertEqual(rp.account(live)[0::2], (None, "global"))
        with open(os.path.join(live, "catalog.json"), "w", encoding="utf-8") as f:
            f.write("{мусор")
        self.assertEqual(rp.account(live), (None, {"BTC-USD_UM_XPERP-310815"}, "all"))
        self.assertEqual(rp.account(""), (None, set(), "all"))


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_replay: {r.testsRun} проверок бэктеста «их сделки на бота» — без сети")
    sys.exit(0 if r.wasSuccessful() else 1)
