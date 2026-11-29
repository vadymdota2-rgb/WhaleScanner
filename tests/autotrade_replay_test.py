#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест-повтор копирования трейдеров (tools/autotrade_replay.py) — на
синтетической базе и поддельных свечах OKX: без сети. Проверяется, что
повтор торгует по тем же правилам, что живой бот: отбор на сутки без
будущего, ожидание цены 2 часа за всеми трейдерами, вход не хуже 0,2 % от
его входа, размер по его плечу (ликвидация как у него), доливки и частичные
закрытия, выход целиком (закрыл, развернул, 90 %), наша ликвидация; и
точность: касание границы внутри минутной свечи, ликвидация по
маркировочной цене, фандинг по ставкам OKX, проскальзывание по размеру,
бумаги счёта живого бота и сверка с его сделками; ход — в progress.json;
итог — summary.json для вкладки; второй прогон — из кеша, без сети; сбой
сети и порча кеша не остаются навсегда.
"""
import argparse
import json
import os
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
T = NOW - 10 * DAY            # сигнал — 10 дней назад
MIN = 60_000
LAG = 17_500                  # бот видит сделку трейдера (оценка): половина опроса позиции (30 с) и шага службы (5 с)
INSTR = [{"instId": "BTC-USDT-SWAP", "ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.1", "state": "live"},
         {"instId": "ETH-USDT-SWAP", "ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.01", "state": "live"},
         {"instId": "SOL-USDT-SWAP", "ctVal": "1", "ctMult": "1", "ctValCcy": "SOL", "lotSz": "0.01", "minSz": "0.01",
          "tickSz": "0.001", "state": "live"},
         {"instId": "DOGE-USDT-SWAP", "ctVal": "1", "ctMult": "1", "ctValCcy": "DOGE", "lotSz": "1", "minSz": "1",
          "tickSz": "0.00001", "state": "live"}]


class FakeMarket:
    """OKX: каталог, минутные свечи по функции цены (low — свой минимум свечи,
    vol — оборот свечи в $), маркировочная цена (mark; None — как цена;
    «нет» — пустой ответ) и ставки фандинга [(время, ставка)]."""

    def __init__(self, price, low=None, vol: float = 1e12, mark=None, funding=()) -> None:
        self.price, self.low, self.vol, self.mark, self.funding = price, low, vol, mark, list(funding)
        self.calls: list[dict] = []

    def __call__(self, body: dict):
        self.calls.append(body)
        if body["okx"] == "/api/v5/public/instruments":
            return INSTR
        p = body["params"]
        if body["okx"] == "/api/v5/public/funding-rate-history":
            after = int(p.get("after") or NOW)
            rows = sorted(((t, x) for t, x in self.funding if t < after), reverse=True)[:int(p["limit"])]
            return [{"instId": p["instId"], "fundingTime": str(t), "fundingRate": str(x), "realizedRate": str(x)}
                    for t, x in rows]
        mark = body["okx"] == "/api/v5/market/history-mark-price-candles"
        if mark and self.mark == "нет":
            return []
        price = self.mark if mark and self.mark is not None else self.price
        coin = p["instId"].split("-")[0]
        end = int(p["after"])
        step = rp.BAR_MS
        rows = []
        for t in range(end - 100 * step, end, step):
            if t >= NOW:
                continue
            o, c = price(coin, t), price(coin, t + step - 1)
            lo = min(o, c) if self.low is None or mark else min(o, c, self.low(coin, t))
            rows.append([str(t), str(o), str(max(o, c)), str(lo), str(c), "1", "1", str(self.vol), "1"][:6 if mark else 9])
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


def opn(tid: int, wallet: str, coin: str, side: int, ts: int, usd: float, px: float) -> tuple:
    """Открытие без позиции до сделки и стороны (как сделки прежних записей) — не сигнал копирования."""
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
                                    "--deposit", "60000", "--max-mem-mb", "0",
                                    # цена ровно на его цене; проскальзывание — где проверяется
                                    "--slippage", "0", "--impact", "0"])
        for k, v in kw.items():
            setattr(a, k, v)
        return a

    def go(self, rows: list[tuple], price, market: dict | None = None, **kw) -> dict:
        make_db(self.db, rows)
        self.market = FakeMarket(price, **(market or {}))
        return rp.run(self.args(**kw), fetch=self.market, now_ms=NOW)

    def go_iso(self, rows: list[tuple], price, market: dict | None = None, **kw) -> dict:
        """Повтор с изолированной маржой трейдеров (--margin isolated)."""
        return self.go(rows, price, market, margin="isolated", **kw)

    def his(self, wallet: str, coin: str, ts: int, start: float, sz: float, side: str, px: float,
            lev: int = 10, acct: float = 20_000.0) -> tuple:
        self.tid += 1
        after = start + (sz if side == "B" else -sz)
        code = (1 if after > 0 else 2) if start == 0 or abs(after) > abs(start) else (3 if start > 0 else 4)
        return (self.tid, wallet, coin, code, ts, int(sz * px * 1e9), repr(sz), 0, "", side, repr(px), 0,
                round(start * 1e9), lev, int(acct * 1e9))

    def picked(self, wallet: str = "0xt") -> list[tuple]:
        """10 закрытий в плюс — по одному в 2 дня до суток сигнала (давно, в разные дни — не «залётный»)."""
        return [cls(700 + i + (100 if wallet != "0xt" else 0), wallet, "ETH", 1, self.day - (i + 1) * 2 * DAY,
                    5.0) for i in range(10)]

    def copy(self, coin: str = "BTC", px: float = 100_000.0) -> list[tuple]:
        """Отобранный трейдер открыл 0,5 в T и закрыл через час."""
        return [*self.picked(), self.his("0xt", coin, T, 0, 0.5, "B", px), self.his("0xt", coin, T + 60 * MIN, 0.5, 0.5, "A", px)]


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
        os.remove(self.db)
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
        self.assertEqual(r["trades"], [])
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
        os.remove(self.db)
        r = self.go(self.copy(), price, offline=True)
        self.assertEqual([t.why for t in r["trades"]], ["трейдер вышел"])

    def test_no_okx_coin_or_other_asset_skipped(self) -> None:
        r = self.go(self.copy(coin="NOPE", px=1.0), lambda c, t: 1.0)
        self.assertEqual((r["trades"], r["skips"]["no_inst"]), ([], 1))
        os.remove(self.db)
        r = self.go(self.copy(), lambda c, t: 50_000.0)   # цена OKX вдвое ниже — другой актив
        self.assertEqual((r["trades"], r["skips"]["other_asset"]), ([], 1))

    def test_summary_for_tab_and_report(self) -> None:
        """Итог для вкладки — только поля копирования; отчёт — правила
        текстом; ход — «готово»."""
        r = self.go(self.copy(), step_price(100_000, [(T + 30 * MIN, 0.01)]))
        s = r["summary"]
        self.assertEqual(set(s), {"generated_at", "verdict", "criteria", "period", "sizing", "data", "full", "first", "last",
                                  "halves", "equity", "by_coin", "by_exit", "by_wallet", "leaders", "skips", "per_day",
                                  "trades", "active", "funding", "venue", "calibration"})
        self.assertEqual((s["calibration"]["source"], s["calibration"]["live_sizes"]),
                         ({"fee_taker": "оценка", "fee_maker": "оценка", "delay": "оценка", "slippage": "задано",
                           "impact": "задано"}, 0), "журналов живого бота нет — прежние оценки")
        self.assertEqual(set(s["sizing"]), {"deposit", "deposit_end", "leverage", "max_margin_pct", "fee_taker_pct", "fee_maker_pct", "slippage_pct",
                                            "impact_pct", "max_open", "margin_mode", "slot_pct"})
        self.assertEqual(s["venue"], {"name": "all", "coins": 4, "blocked": 0}, "без каталога бота — все USDT-SWAP")
        self.assertIn("Минутные свечи OKX; бумаги — все USDT-SWAP OKX (4, исключено OKX — 0)", r["text"])
        self.assertEqual(set(s["trades"][0]), {"coin", "side", "entry", "exit", "px_in", "px_out", "usd", "pct", "why", "mae", "held_h",
                                               "wallet"})
        self.assertEqual([w["key"] for w in s["by_wallet"]], ["0xt"])
        self.assertIn("копирование трейдеров", r["text"])
        self.assertIn("вход по рынку, когда цена не хуже 0.2 % от его входа (ждём до 2 ч за всеми)", r["text"])
        self.assertIn("повтор его доливок и частичных закрытий лимитом мейкера", r["text"])
        self.assertEqual((s["sizing"]["fee_taker_pct"], s["sizing"]["fee_maker_pct"]), (0.05, 0.02))
        with open(os.path.join(self.out, "progress.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["stage"], "готово")
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["full"]["trades"], 1)


class CopyReplayTest(ReplayBase):
    """Копирование трейдеров в бэктесте (как живой бот): одна позиция за раз;
    вход на открытии свечи, где цена не хуже 0,2 % от его входа; его доливки и
    закрытия — на открытии свечи после каждой; плечо 10×, размер — по его
    фактическому плечу (ликвидация как у него), не больше 90 % капитала в
    марже; цена дошла до нашей ликвидации — позиция потеряна."""

    def setUp(self) -> None:
        ReplayBase.setUp(self)
        self.day = T // DAY * DAY
        self.tid = 3000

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
        self.assertEqual((tr.why, tr.wallet, tr.entry_px, tr.exit_px), ("трейдер вышел", "0xt", 100_000.0, 103_000.0))
        self.assertEqual(tr.exit_t, T + 90 * MIN + LAG)
        avg = (0.5 * 100_000 + 0.25 * 101_000) / 0.75
        # Вход и выход — по рынку (тейкер 0,05 %), долив и частичное закрытие — лимитом мейкера (0,02 %).
        fees = (0.5 * 100_000 + 0.375 * 103_000) * 0.0005 + (0.25 * 101_000 + 0.375 * 102_000) * 0.0002
        want = 0.375 * (102_000 - avg) + 0.375 * (103_000 - avg) - fees
        self.assertAlmostEqual(tr.pnl, want, places=4)
        self.assertAlmostEqual(tr.fees, fees, places=4)
        self.assertEqual(r["summary"]["full"]["fees"], round(fees, 2), "комиссии — в итогах")
        self.assertIn("копирование трейдеров", r["text"])
        self.assertEqual(r["summary"]["leaders"]["days"], [[self.day, 1]])

    def test_only_picked_several_at_once_by_share(self) -> None:
        """Не отобран — нет; позиций — несколько сразу, каждая в своём стойле:
        BTC — его 25 % капитала (маржа 10 000 из 40 000 при плече 10) — у нас
        25 % стойла (трети 60 000 = 20 000) = 5 000 $ × 10; ETH другого
        трейдера — его 1,5 % — тоже от стойла, а не от остатка: трети капитала
        после комиссии входа в BTC (59 975 / 3) — ~300 $ × 10."""
        rows = [*self.picked(), *self.picked("0xu"),
                self.his("0xz", "ETH", T - 3 * MIN, 0, 1.0, "B", 3000.0),
                self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, lev=10, acct=40_000.0),
                self.his("0xu", "ETH", T + 3 * MIN, 0, 1.0, "B", 3000.0),
                self.his("0xw", "SOL", T + 4 * MIN, 0, 10.0, "B", 2850.0)]   # не отобран, цена так и не дошла
        r = self.go(rows, lambda c, ts: 100_000.0 if c.startswith("BTC") else 3000.0)
        self.assertEqual(r["skips"].get("chase", 0), 0, "не отобранный — пропуск сразу, а не ожидание цены")
        got = {t.coin: t for t in r["trades"]}
        self.assertEqual(sorted(got), ["BTC", "ETH"])
        self.assertTrue(all(t.why == "открыта" for t in got.values()), "не вышли — держим до конца периода")
        self.assertAlmostEqual(got["BTC"].notional, 50_000.0)
        self.assertAlmostEqual(got["ETH"].notional, 2_997.0, delta=1)
        self.assertGreater(r["skips"]["not_leader"], 0)

    def test_no_look_ahead_in_selection(self) -> None:
        """Его сделки в сутки сигнала (будущее для отбора) — не в счёт."""
        hist = [cls(700 + i, "0xt", "ETH", 1, T - (i + 1) * MIN, 5.0) for i in range(10)]
        self.assertTrue(all(x[4] >= self.day for x in hist))
        r = self.go([*hist, self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)], step_price(100_000, []))
        self.assertEqual(r["trades"], [])

    def test_selection_only_last_30_days(self) -> None:
        """Его закрытия старше 30 дней до суток — не в счёт: не отобран."""
        old = [cls(700 + i, "0xt", "ETH", 1, self.day - (31 + i) * DAY, 5.0) for i in range(10)]   # в разные дни — иначе отсеял бы и стаж
        r = self.go([*old, self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)], step_price(100_000, []))
        self.assertEqual((r["trades"], r["skips"]["not_leader"]), ([], 1))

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
        self.assertEqual((tr.coin, tr.side, tr.why), ("ETH", -1, "трейдер вышел"))
        coins = tr.notional / 3000.0
        fees = coins * (3000 + 0.5 * 2940) * 0.0005 + coins * 0.5 * 2970 * 0.0002   # частичное — мейкер
        self.assertAlmostEqual(tr.pnl, coins / 2 * 30 + coins / 2 * 60 - fees, places=4)

    def test_our_liquidation(self) -> None:
        """Его маржа — половина капитала (1 BTC при капитале 20 000, плечо 10):
        у нас половина доступной 20 000 = 10 000 $ × 10 = 1 BTC, изолированная
        — ликвидация по марже позиции ≈ −9,5 % (≈ 90 452), а не по всему
        капиталу; цена −11 % — позиция потеряна; его закрытие потом — не наше."""
        his = mock.patch.object(rp, "his_liq", lambda *_a: 0.0)   # его ликвидация неизвестна — проверяем нашу
        his.start()
        self.addCleanup(his.stop)
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 1.0, 1.0, "A", 89_000.0)]
        r = self.go_iso(rows, step_price(100_000, [(T + 30 * MIN, -0.11)]))
        [tr] = r["trades"]
        liq = rp.core.liq_price(10_000.0, 100_000.0, 1.0, 1)
        self.assertAlmostEqual(liq, 90_452.3, delta=1)
        self.assertEqual((tr.why, tr.exit_t, tr.notional), ("ликвидация", T + 30 * MIN, 100_000.0))
        self.assertAlmostEqual(tr.exit_px, liq)
        self.assertAlmostEqual(tr.pnl, 1.0 * (liq - 100_000.0) - 50.0, places=4)

    def test_add_capped_by_free_margin_and_short_liquidation_side(self) -> None:
        """Шорт 0,5 BTC (его 25 % капитала): долил ×8 — у нас доливаем, пока
        маржа позиции меньше 95 % её стойла (трети 60 000 = 20 000):
        ещё 14 000 × 10 = 1,4 BTC — 1,9 BTC, маржа 19 000; цена растёт —
        ликвидация шорта выше входа (~+9,5 %): +12 % — потеряна."""
        his = mock.patch.object(rp, "his_liq", lambda *_a: 0.0)   # его ликвидация неизвестна — проверяем нашу
        his.start()
        self.addCleanup(his.stop)
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, -0.5, 3.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 90 * MIN, -4.0, 4.0, "B", 100_000.0)]
        r = self.go_iso(rows, step_price(100_000, [(T + 60 * MIN, 0.12)]))
        [tr] = r["trades"]
        self.assertEqual((tr.side, tr.why, tr.exit_t), (-1, "ликвидация", T + 60 * MIN))
        self.assertAlmostEqual(tr.notional, 190_000.0)
        self.assertAlmostEqual(tr.exit_px, rp.core.liq_price(19_000.0, 100_000.0, 1.9, -1))

    def test_one_position_per_coin_and_events_by_coin(self) -> None:
        """Два трейдера в один BTC — у нас одна позиция (по одной на бумагу);
        его сделка по ETH — только его копии ETH, BTC не трогает."""
        rows = [*self.picked(), *self.picked("0xu"), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xu", "BTC", T + MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "ETH", T + 2 * MIN, 0, 1.0, "B", 3000.0),
                self.his("0xt", "ETH", T + 30 * MIN, 1.0, 1.0, "A", 3000.0)]
        r = self.go(rows, lambda c, ts: 100_000.0 if c.startswith("BTC") else 3000.0)
        self.assertEqual(sorted((t.coin, t.wallet, t.why) for t in r["trades"]),
                         [("BTC", "0xt", "открыта"), ("ETH", "0xt", "трейдер вышел")])
        self.assertEqual(r["skips"]["own_same"], 1, "второй BTC — ждал, пока бумага занята, и окно вышло")

    def test_short_lower_leverage_survives(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0, lev=5),
                self.his("0xt", "BTC", T + 90 * MIN, -0.5, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, 0.12)]))
        [tr] = r["trades"]
        self.assertEqual(tr.why, "трейдер вышел", "плечо 5 (как у него) — +12 % не ликвидация")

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
        self.assertEqual((tr.why, tr.exit_t), ("трейдер вышел", T + 90 * MIN + LAG))
        self.assertAlmostEqual(tr.fees, (0.5 + 0.15) * 100_000 * 0.0005 + (0.5 + 0.85) * 100_000 * 0.0002, places=4)

    def test_entry_not_worse_than_his_by_0_2_pct(self) -> None:
        """Цена +0,25 % от его входа — ждём; через 2 минуты ровно +0,2 % —
        входим по рынку на открытии этой свечи."""
        t0 = -(-(T + 5_000) // rp.BAR_MS) * rp.BAR_MS
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, 0.0025), (t0 + 2 * rp.BAR_MS, 0.002)]))
        [tr] = r["trades"]
        self.assertEqual(tr.entry_t, t0 + 2 * rp.BAR_MS)
        self.assertAlmostEqual(tr.entry_px, 100_200.0, places=6)

    def test_price_never_back(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, 0.008), (T + 125 * MIN, 0.0)]))   # вернулась — но позже 2 часов
        self.assertEqual((r["trades"], r["skips"]["chase"], r["skips"].get("entered", 0)), ([], 1, 0))

    def test_waits_up_to_two_hours_and_first_acceptable_wins(self) -> None:
        """Ждём за всеми сразу до 2 часов: BTC (его вход 100 000) — цена +0,8 %
        полтора часа; ETH другого трейдера через 20 минут — цена годная через 40
        минут после его сделки — входим в ETH (раньше); цена BTC вернулась
        через 90 минут (в пределах 2 часов) — входим и в BTC: позиций до 3."""
        rows = [*self.picked(), *self.picked("0xu"), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xu", "ETH", T + 20 * MIN, 0, 10.0, "B", 3000.0)]

        def price(c: str, ts: int) -> float:
            if c == "BTC":
                return 100_800.0 if ts < T + 90 * MIN else 100_000.0
            return 3030.0 if ts < T + 60 * MIN else 3000.0
        r = self.go(rows, price)
        self.assertEqual([(t.coin, t.why, t.entry_t, t.entry_px) for t in r["trades"]],
                         [("ETH", "открыта", T + 60 * MIN, 3000.0), ("BTC", "открыта", T + 90 * MIN, 100_000.0)])
        self.assertEqual((r["skips"]["entered"], r["skips"].get("chase", 0)), (2, 0))
        self.assertAlmostEqual(r["trades"][1].notional, 49_980.0,
                               msg="BTC — 25 % стойла (трети 59 985 — после комиссии входа в ETH) × 10, вниз по шагу 0,01")

    def test_trader_out_while_waiting(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 2 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, 0.008), (T + 8 * MIN, 0.0)]))
        self.assertEqual((r["trades"], r["skips"]["whale_out"], r["skips"].get("entered", 0)), ([], 1, 0))

    def test_short_market_entry_slips_past_the_bound(self) -> None:
        """Шорт: цена ниже его входа на 0,2 % — можно; вход по рынку — с
        проскальзыванием 0,05 % и за границей 99 800 (рыночный ордер без
        потолка): 99 800 × 0,9995."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, [(T, -0.002)]), slippage=0.05)
        [tr] = r["trades"]
        self.assertAlmostEqual(tr.entry_px, 99_800.0 * 0.9995)

    def test_flip_exits_and_small_change_ignored(self) -> None:
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.01, "B", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 0.51, 1.0, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        tr, flip = r["trades"]
        self.assertEqual(tr.why, "трейдер вышел")
        self.assertAlmostEqual(tr.fees, 2 * 0.5 * 100_000 * 0.0005, msg="2 % долива — без сделки")
        self.assertEqual((tr.exit_t, flip.side, flip.why, flip.entry_t), (T + 60 * MIN + LAG, -1, "открыта", T + 61 * MIN),
                         "его разворот: выходим, как увидели (опрос позиции), шорт — новая позиция на визите опроса")


class AccuracyTest(ReplayBase):
    """Точность повтора: минутные свечи и касание границы внутри свечи,
    ликвидация по маркировочной цене, фандинг, проскальзывание по размеру,
    бумаги счёта живого бота и сверка с его сделками."""

    def open_close(self, side: str = "B", out: int = 60) -> list[tuple]:
        return [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, side, 100_000.0),
                self.his("0xt", "BTC", T + out * MIN, 0.5 if side == "B" else -0.5, 0.5, "A" if side == "B" else "B",
                         100_000.0)]

    def test_minute_bars_step_follows_within_a_minute(self) -> None:
        """Свечи — минутные: вход — на визите опроса (одна минута при одном
        отобранном), выход — когда бот видит его сделку (+17,5 с) по цене
        внутри минуты."""
        self.assertEqual((rp.BAR_MS, rp.BAR), (60_000, "1m"))
        r = self.go(self.open_close(), step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.entry_t, tr.exit_t), (T + MIN, T + 60 * MIN + LAG))

    def test_limit_touched_inside_a_candle_enters_at_the_limit(self) -> None:
        """Открытие свечи хуже границы, но внутри свечи цена дошла до неё —
        бот (цена — каждые 5 с) вошёл бы по рынку: вход по границе (100 200),
        не по открытию и не позже; не дошла (минимум выше границы) — ждём."""
        at = T + 7 * MIN
        rows = self.open_close()
        r = self.go(rows, lambda c, t: 100_800.0, market={"low": lambda c, t: 100_150.0 if t == at else 100_800.0})
        [tr] = r["trades"]
        self.assertEqual(tr.entry_t, at)
        self.assertAlmostEqual(tr.entry_px, 100_200.0, places=6)
        os.remove(self.db)
        self.cache += "-2"   # другие свечи — свой кеш
        r = self.go(rows, lambda c, t: 100_800.0, market={"low": lambda c, t: 100_201.0})
        self.assertEqual((r["trades"], r["skips"]["whale_out"]), ([], 1), "граница не достигнута — входа нет")
        self.assertEqual(rp.touch([0, 100.0, 100.5, 99.0, 100.0], -1, 100.6), None, "шорт: максимум ниже границы — нет")
        self.assertEqual(rp.touch([0, 100.0, 100.7, 99.0, 100.0], -1, 100.6), 100.6)
        self.assertEqual(rp.touch([0, 100.7, 100.8, 100.7, 100.7], -1, 100.6), 100.7, "открытие не хуже — по открытию")

    def test_liquidation_by_mark_price_not_last_price(self) -> None:
        """Цена сделок −11 % (ниже нашей ликвидации), маркировочная — нет:
        позиция жива; маркировочная −11 % — ликвидация; маркировочных свечей
        нет — по цене сделок."""
        his = mock.patch.object(rp, "his_liq", lambda *_a: 0.0)   # его ликвидация неизвестна — проверяем нашу
        his.start()
        self.addCleanup(his.stop)
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, acct=10_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, 1.0, 1.0, "A", 100_000.0)]
        dip = step_price(100_000, [(T + 30 * MIN, -0.11), (T + 40 * MIN, 0.0)])
        r = self.go_iso(rows, dip, market={"mark": lambda c, t: 100_000.0})
        self.assertEqual([t.why for t in r["trades"]], ["трейдер вышел"], "маркировочная цена не дошла")
        for mark in (dip, "нет"):
            os.remove(self.db)
            r = self.go_iso(rows, step_price(100_000, []) if mark is dip else dip, market={"mark": mark})
            [tr] = r["trades"]
            self.assertEqual((tr.why, tr.exit_t), ("ликвидация", T + 30 * MIN), mark)

    def test_funding_by_okx_rates(self) -> None:
        """Ставки фандинга OKX в часы позиции: лонг платит rate × номинал,
        шорт получает; ставки до входа и после выхода — не наши; второй
        прогон — из кеша ставок без сети."""
        rates = [(T - 60 * MIN, 0.01), (T + 30 * MIN, 0.001), (T + 59 * MIN, 0.0005), (T + 120 * MIN, 0.01)]
        price = step_price(100_000, [(T + 45 * MIN, 0.01)])
        r = self.go(self.open_close(), price, market={"funding": rates})
        [tr] = r["trades"]
        want = 0.5 * 100_000 * 0.001 + 0.5 * 101_000 * 0.0005
        self.assertAlmostEqual(tr.funding, want, places=6)
        fees = 0.5 * (100_000 + 101_000) * 0.0005
        self.assertAlmostEqual(tr.pnl, 0.5 * 1000 - fees - want, places=6)
        self.assertEqual(r["summary"]["funding"], round(want, 2))
        os.remove(self.db)
        r = self.go(self.open_close("A"), price, market={"funding": rates}, offline=True)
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

    def test_slippage_grows_with_size_against_candle_turnover(self) -> None:
        """Проскальзывание по размеру: оборот минуты равен нашему выходу —
        выход хуже на --impact (0,5 %); оборот в 10 000 раз больше — на 0,5 % ×
        √0,0001 = 0,005 %. Вход — по рынку: проскальзывание и на входе, без потолка."""
        for vol, k in ((49_000.0, 1.0), (500_000_000.0, 0.01)):
            if os.path.exists(self.db):
                os.remove(self.db)
            self.cache += "-v"   # другой оборот — свой кеш свечей
            r = self.go(self.open_close(), step_price(100_000, []), market={"vol": vol}, impact=0.5)
            [tr] = r["trades"]
            coins = tr.notional / tr.entry_px
            self.assertAlmostEqual(tr.exit_px, 100_000.0 * (1 - 0.005 * min(1.0, (coins * 100_000 / vol) ** 0.5)), places=4)
            self.assertAlmostEqual(100_000.0 - tr.exit_px, 500.0 * k, delta=2.0 * k)
            self.assertAlmostEqual(tr.entry_px - 100_000.0, 500.0 * k, delta=2.0 * k)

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
        self.assertIn("бумаги — как у счёта: европейский OKX, бессрочные XPERP (1", r["text"])
        os.remove(self.db)
        r = self.go(self.copy("ETH", 3000.0), lambda c, t: 3000.0, live_dir=live)
        self.assertEqual((r["trades"], r["skips"]["no_inst"]), ([], 1), "у счёта нет ETH XPERP")
        with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"blocked": {"BTC-USD_UM_XPERP-310815": {"permanent": True}, "ETH-USDT-SWAP": {"permanent": False}}}, f)
        os.remove(self.db)
        r = self.go(self.copy(), step_price(100_000, []), live_dir=live)
        self.assertEqual((r["trades"], r["skips"]["blocked"], r["summary"]["venue"]["blocked"]), ([], 1, 1))
        with open(os.path.join(live, "catalog.json"), "w", encoding="utf-8") as f:
            json.dump({"at": 1, "xperp": {}}, f)
        self.assertEqual(rp.account(live)[0::2], (None, "global"))
        with open(os.path.join(live, "catalog.json"), "w", encoding="utf-8") as f:
            f.write("{мусор")
        self.assertEqual(rp.account(live), (None, {"BTC-USD_UM_XPERP-310815"}, "all"))
        self.assertEqual(rp.account(""), (None, set(), "all"))

    def test_reconcile_with_live_bot_trades(self) -> None:
        """Сверка с настоящими сделками бота (только копии — с кошельком
        трейдера; сделки прежних стратегий — нет): пара — та же бумага, сторона и
        трейдер, вход рядом; разницы цен — в % (плюс — бэктест лучше); сделка
        только у бота и только у бэктеста (после первого входа бота) —
        счётчиками; испорченные строки и сделки до периода — не в счёт."""
        live = os.path.join(self.tmp.name, "live")
        os.makedirs(live)
        tr = {"coin": "BTC", "inst": "BTC-USD_UM_XPERP-310815", "side": 1, "opened": T + 30_000, "closed": T + 61 * MIN,
              "px_in": 100_100.0, "px_out": 99_900.0, "pnl": -20.0, "notional": 10_000.0, "why": "трейдер вышел", "wallet": "0xt"}
        late = T + 5 * 60 * MIN   # второй вход трейдера — рядом с ним только чужие сделки бота
        lines = [json.dumps(tr), json.dumps({**tr, "coin": "SOL", "inst": "SOL-USDT-SWAP", "opened": late + MIN}),
                 json.dumps({**tr, "opened": T + 3 * 60 * MIN}),               # дальше 2 часов от его входов
                 json.dumps({**tr, "opened": T - 40 * DAY}), json.dumps({**tr, "wallet": "0xother", "opened": late + 30_000}),
                 json.dumps({**tr, "side": -1, "opened": late}),
                 "{мусор", json.dumps({**tr, "pnl": "1"}), json.dumps({**tr, "side": 2}),
                 json.dumps({k: v for k, v in tr.items() if k != "wallet"}),   # прежняя стратегия — без трейдера
                 json.dumps({**tr, "wallet": ""})]
        with open(os.path.join(live, "trades.jsonl"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        rows = [*self.open_close(), self.his("0xt", "BTC", late, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", late + 60 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []), live_dir=live)
        c = r["summary"]["check"]
        self.assertEqual((c["live"], c["matched"], c["live_only"], c["model_only"], c["from"]), (5, 1, 4, 1, T + 30_000),
                         "другая бумага, сторона, трейдер, дальше 2 часов — не пара")
        self.assertAlmostEqual(c["entry_delay_min"], 0.5, places=3)
        self.assertAlmostEqual(c["entry_diff_pct"], 0.1 / 100.1 * 100, places=3)
        self.assertAlmostEqual(c["exit_diff_pct"], 0.1 / 99.9 * 100, places=3)
        model_pct = r["trades"][0].pnl / r["trades"][0].notional * 100
        self.assertAlmostEqual(c["pct_diff"], round(model_pct + 0.2, 3), places=3)
        self.assertEqual(c["same_exit"], 1)
        first = c["rows"][0]
        self.assertEqual((first["coin"], first["live_px_in"], first["model_px_in"], first["model_why"]),
                         ("BTC", 100_100.0, 100_000.0, "трейдер вышел"))
        self.assertNotIn("model_in", c["rows"][1], "только у бота — без бэктеста")
        self.assertIn("Сверка с живым ботом", r["text"])
        os.remove(os.path.join(live, "trades.jsonl"))
        os.remove(self.db)
        r = self.go(rows, step_price(100_000, []), live_dir=live)
        self.assertEqual((r["summary"]["check"]["live"], r["summary"]["check"]["model_only"]), (0, 0))
        self.assertIn("Сверка с живым ботом: его сделок за период нет", r["text"])


class LiveAccuracyTest(ReplayBase):
    """Точность по журналам живого бота: затраты и задержка — как у него,
    чего бэктест знать не может, — как было у бота, сверка — по сигналу."""

    def live(self, state: dict, decisions: list[dict], trades: list[dict]) -> str:
        d = os.path.join(self.tmp.name, "live")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "state.json"), "w", encoding="utf-8") as f:
            json.dump(state, f)
        with open(os.path.join(d, "decisions.jsonl"), "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(x) + "\n" for x in decisions) + "{мусор\n")
        with open(os.path.join(d, "trades.jsonl"), "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(x) + "\n" for x in trades))
        return d

    @staticmethod
    def trade(coin: str, opened: int, px_in: float, **kw) -> dict:
        return {"coin": coin, "inst": f"{coin}-USDT-SWAP", "side": 1, "opened": opened, "closed": opened + 60 * MIN,
                "px_in": px_in, "px_out": 100_000.0, "pnl": -1.0, "notional": 10_000.0, "why": "трейдер вышел",
                "wallet": "0xt", **kw}

    def test_costs_and_delay_calibrated_from_live_bot(self) -> None:
        """Не заданы явно — комиссии счёта OKX (state.fee_rate), проскальзывание
        входа — медиана его входа против открытия минуты (+0,1 %, от 3 сделок;
        влияние размера тогда 0; против его цены на решении — px_dec, у прежних
        записей — против открытия минуты); задержка ведения копии — медиана его
        выходов за трейдером: закрытие сделки бота минус сделка трейдера, после
        которой позиции не стало, он развернул или закрыл 90 % (из базы; от 3
        выходов; не «трейдер вышел» или не в 0…10 мин — без неё)."""
        dec = [{"at": T + i * MIN + 12_000, "ts": T + i * MIN, "wallet": "0xt", "coin": "BTC", "side": 1,
                "code": "chase"} for i in range(5)]
        lags = (20_000, 26_000, 31_000)
        trades = [self.trade("BTC", T - (i + 1) * DAY, 100_100.0, wallet="0xw", px_dec=100_050.0) for i in range(3)]
        fills = [f for i, L in enumerate(trades) for f in (
            self.his("0xw", "BTC", L["opened"] - MIN, 0, 1.0, "B", 100_000.0),
            self.his("0xw", "BTC", L["closed"] - 30 * MIN, 1.0, 0.5, "A", 100_000.0),            # закрыл половину — не выход
            self.his("0xw", "BTC", L["closed"] - lags[i], 0.5, 0.45 if i else 0.5, "A", 100_000.0))]   # 0 или 90 % — выход
        odd = [self.trade("BTC", T - 5 * DAY, 100_100.0, wallet="0xw", why="закрыта"),
               self.trade("BTC", T - 6 * DAY, 100_100.0, wallet="0xw")]   # руками; сделки трейдера в базе нет
        live = self.live({"fee_rate": {"taker": 0.04, "maker": -0.005, "at": 1}}, dec, [*trades, *odd])
        r = self.go([*self.copy(), *fills], step_price(100_000, []), live_dir=live, slippage=None, impact=None)
        cal = r["summary"]["calibration"]
        self.assertEqual((cal["fee_taker_pct"], cal["fee_maker_pct"], cal["delay_s"], cal["slippage_pct"], cal["impact_pct"]),
                         (0.04, -0.005, 26.0, 0.05, 0.0))
        self.assertEqual(cal["source"], {"fee_taker": "живой бот", "fee_maker": "живой бот", "delay": "живой бот",
                                         "slippage": "живой бот", "impact": "живой бот"})
        self.assertEqual(cal["samples"], {"delay": 3, "slippage": 5})
        [tr] = r["trades"]
        self.assertAlmostEqual(tr.entry_px, 100_050.0, msg="проскальзывание — против его цены на решении (px_dec), "
                               "у прежних записей — против открытия минуты: медиана 0,05, 0,05, 0,05, 0,1, 0,1")
        self.assertEqual(tr.exit_t, T + 60 * MIN + 26_000, "выход — с задержкой живого бота")
        self.assertIn("комиссии 0.04 / -0.005 %, задержка ведения копии 26.0 с (fee_taker — живой бот", r["text"])
        cal = rp.calibrate(rp.parser().parse_args(["--fee-taker", "0.07"]), None, self.market_prices())
        self.assertEqual({k: cal[k] for k in ("fee_taker_pct", "fee_maker_pct", "delay_s", "slippage_pct", "impact_pct")},
                         {"fee_taker_pct": 0.07, "fee_maker_pct": 0.02, "delay_s": 17.5, "slippage_pct": 0.05, "impact_pct": 0.5},
                         "журналов нет — прежние оценки; заданное — как задано")
        self.assertEqual((cal["source"]["fee_taker"], cal["source"]["delay"]), ("задано", "оценка"))

    def market_prices(self) -> "rp.Prices":
        return rp.Prices(self.cache, self.market, 0, True, NOW)

    def test_follows_what_backtest_cannot_know_and_reconciles_by_signal(self) -> None:
        """Сигнал, который бот пропустил по внешней причине (ручная позиция
        владельца), — пропуск и в бэктесте; бот был выключен («Стоп») всё окно
        ожидания — «off»; позиция, открытая и закрытая, пока бот был выключен,
        — бот её не видел («unseen»); вход бота — с его маржой (10 % капитала) и плечом
        (3×). Сверка — по сигналу (трейдер, бумага, сторона и когда бот увидел
        позицию), даже если время входа далеко: решения, сделки и итог
        совпали — 100 %."""
        btc = self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)
        eth = self.his("0xt", "ETH", T + 10 * MIN, 0, 0.5, "B", 100_000.0)
        eth_out = self.his("0xt", "ETH", T + 70 * MIN, 0.5, 0.5, "A", 100_000.0)
        sol = self.his("0xt", "SOL", T + 95 * MIN, 0, 0.5, "B", 100_000.0)            # визит T+96, цена хуже, с T+100 — «Стоп»
        doge = self.his("0xt", "DOGE", T + 110 * MIN, 0, 0.5, "B", 100_000.0)         # открыл и закрыл при «Стопе»
        doge_out = self.his("0xt", "DOGE", T + 200 * MIN, 0.5, 0.5, "A", 100_000.0)
        dec = [{"at": T + MIN, "ts": T + MIN, "wallet": "0xt", "coin": "BTC", "side": 1, "code": "manual_same"},
               {"at": T + 11 * MIN, "ts": T + 11 * MIN, "wallet": "0xt", "coin": "ETH", "side": 1, "code": "entered"}]
        live = self.live({"on_log": [[T - DAY, True], [T + 100 * MIN, False], [T + 300 * MIN, True]]}, dec,
                         [self.trade("ETH", T + 300 * MIN, 100_000.0, px_out=100_000.0, pnl=-6.0, notional=6000.0,
                                     sig_ts=T + 11 * MIN, margin_pct=10.0, lev=3)])
        r = self.go([*self.picked(), btc, eth, eth_out, sol, doge, doge_out],
                    lambda c, t: 101_000.0 if c.startswith("SOL") and t >= T + 90 * MIN else 100_000.0, live_dir=live)
        [tr] = r["trades"]
        self.assertEqual((tr.coin, tr.seen_t, tr.margin_pct, tr.td), ("ETH", T + 11 * MIN, 10.0, "isolated"),
                         "вход бота: маржа, плечо и режим — как у него (режима в записи нет — изолированная)")
        self.assertAlmostEqual(tr.notional, 18_000.0, msg="маржа 10 % капитала 60 000 и плечо 3× — как у входа бота")
        self.assertEqual((r["skips"]["manual_same"], r["skips"]["off"], r["skips"]["unseen"], r["skips"]["entered"]), (1, 1, 1, 1))
        s = r["summary"]
        self.assertEqual(s["calibration"]["live_sizes"], 1)
        acc = s["check"]["accuracy"]
        self.assertEqual((s["check"]["matched"], acc["decisions"], acc["decisions_pct"], acc["trades_pct"]), (1, 2, 100.0, 100.0))
        self.assertEqual((acc["pnl_live_pct"], acc["pnl_model_pct"], acc["pnl_pct"]), (-0.1, -0.1, 100.0))
        self.assertIn("Точность бэктеста: решения 100 % (сигналов 2), сделки 100 %, итог 100 %", r["text"])

    def test_accuracy_counts_disagreements(self) -> None:
        """Бот вошёл, бэктест — нет (цена у бэктеста ушла): решения 50 %,
        сделки 0 %, итога для сравнения нет; журналов нет — точность «—»."""
        a = self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)
        b = self.his("0xt", "ETH", T + 5 * MIN, 0, 0.5, "B", 100_000.0)
        dec = [{"at": T + MIN, "ts": T + MIN, "wallet": "0xt", "coin": "BTC", "side": 1, "code": "entered"},
               {"at": T + 6 * MIN, "ts": T + 6 * MIN, "wallet": "0xt", "coin": "ETH", "side": 1, "code": "chase"}]
        live = self.live({}, dec, [self.trade("BTC", T + MIN, 100_000.0, sig_ts=T + MIN)])
        r = self.go([*self.picked(), a, b], step_price(100_000, [(T, 0.01)]), live_dir=live)
        acc = r["summary"]["check"]["accuracy"]
        self.assertEqual((acc["decisions"], acc["decisions_same"], acc["decisions_pct"], acc["trades_pct"], acc["pnl_pct"]),
                         (2, 1, 50.0, 0.0, None))
        self.assertIn("итог —", r["text"])


class ScanReplayTest(ReplayBase):
    """Входы — только с опроса по кругу (как живой бот): новую позицию
    трейдера бот видит на своём ближайшем визите к нему."""

    def test_entry_on_bots_round_robin_visit(self) -> None:
        """Трое отобранных — круг 3 минуты: позицию 0xu бот видит на его
        визите (не на следующей минуте); открыл и закрыл до визита — бот её не
        видел («unseen»): сделки нет."""
        rows = [*self.picked(), *self.picked("0xu"),
                *(cls(900 + i, "0xv", "ETH", 1, self.day - (i + 1) * 2 * DAY, 5.0) for i in range(10))]
        opened = self.his("0xu", "BTC", T, 0, 0.5, "B", 100_000.0)
        closed = self.his("0xu", "BTC", T + 4 * MIN, 0.5, 0.5, "A", 100_000.0)
        m = T // MIN + 1
        visit = (m + (1 - m) % 3) * MIN   # 0xu — второй в круге (0xt, 0xu, 0xv)
        self.assertGreater(visit, T)
        self.assertLess(visit, T + 4 * MIN)
        r = self.go([*rows, opened, closed], step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.entry_t, tr.exit_t), (visit, T + 4 * MIN + LAG))
        os.remove(self.db)
        quick = self.his("0xv", "BTC", T, 0, 1.0, "B", 100_000.0)
        gone = self.his("0xv", "BTC", T + 10_000, 1.0, 1.0, "A", 100_000.0)   # закрыл через 10 с — до визита к нему
        r = self.go([*rows, quick, gone], step_price(100_000, []))
        self.assertEqual((r["trades"], r["skips"].get("unseen"), r["skips"].get("whale_out")), ([], 1, None))


    def test_waits_two_hours_from_visit_not_from_his_trade(self) -> None:
        """Цену ждём 2 часа с тех пор, как бот увидел позицию (визит по кругу),
        как живой бот: трейдер, к которому бот приходит через 3 минуты, —
        цена дошла через 2 ч 2 мин после его сделки: вход."""
        rows = [*self.picked(), *self.picked("0xu"),
                *(cls(900 + i, "0xv", "ETH", 1, self.day - (i + 1) * 2 * DAY, 5.0) for i in range(10))]
        m = T // MIN + 1
        far = max(("0xt", "0xu", "0xv"), key=lambda w: (["0xt", "0xu", "0xv"].index(w) - m) % 3)
        visit = (m + (["0xt", "0xu", "0xv"].index(far) - m) % 3) * MIN
        self.assertEqual(visit, T + 3 * MIN)
        ok = T + 2 * 60 * MIN + 2 * MIN   # позже 2 часов от его сделки, раньше 2 часов от визита
        r = self.go([*rows, self.his(far, "BTC", T, 0, 0.5, "B", 100_000.0)],
                    step_price(100_000, [(T, 0.01), (ok, 0.0)]))
        [tr] = r["trades"]
        self.assertEqual((tr.wallet, tr.entry_t), (far, ok))


    def fresh(self, wallet: str, day: int) -> list[tuple]:
        """Трейдер, отобранный только с суток day: 10 закрытий в плюс и минус
        за 30 дней и 12 часов до них (в отбор суток до них ещё входит)."""
        rows = [cls(1700 + i + 20 * len(wallet) + ord(wallet[-1]), wallet, "ETH", 1, day - DAY - (i + 1) * 2 * DAY, 5.0)
                for i in range(10)]
        return [*rows, cls(1690 + ord(wallet[-1]), wallet, "ETH", 1, day - 30 * DAY - 12 * 3600_000, -5.0)]

    def replay(self, rows: list[tuple], on_log: list[tuple[int, bool]] = ()) -> "rp.Replay":
        if os.path.exists(self.db):
            os.remove(self.db)
        make_db(self.db, rows)
        lg = rp.LiveLog([], {}, list(on_log), None, {}, {}) if on_log else None
        return rp.Replay(self.args(), rp.Prices(self.cache, FakeMarket(step_price(1, [])), 0, True, NOW), {},
                         lambda _p: None, live=lg)

    def test_visits_like_live_bot(self) -> None:
        """Визиты опроса — как у живого бота (Trader.scan): в минуту m —
        номер m mod N из списка суток этой минуты; круг перешёл полночь — по
        новому списку; бот выключен (on_log: «Стоп» или простой службы) —
        визитов нет; не отобран в сутки визита — «not_leader»; выключен
        дольше недели — «off». Был ли визит до его сделки, пока он отобран
        (первый визит — только запомнить), — seen_before."""
        d = self.day + DAY
        rows = [*self.picked(), *self.picked("0xv"), *self.fresh("0xa", d)]
        r = self.replay(rows)
        self.assertEqual((sorted(r.day_pick(d // DAY - 1)[0]), sorted(r.day_pick(d // DAY)[0])), (["0xt", "0xv"], ["0xa", "0xt", "0xv"]))
        dm = d // MIN
        self.assertNotEqual(dm % 3, 1, "сценарий: по списку прежних суток визит был бы в полночь")
        self.assertEqual(r.visit_at("0xt", d - 90_000), (dm + (1 - dm) % 3) * MIN, "после полуночи — номер 1 из трёх")
        self.assertEqual(r.visit_at("0xv", d - 150_000), d - MIN, "до полуночи — номер 1 из двух")
        self.assertEqual(r.visit_at("0xz", d), "not_leader")
        self.assertTrue(r.seen_before("0xt", d + 30 * MIN))
        self.assertFalse(r.seen_before("0xa", d - 30_000), "до первых его суток визитов к нему не было")
        first = (dm + (0 - dm) % 3) * MIN
        self.assertEqual((r.seen_before("0xa", first), r.seen_before("0xa", first + 1)), (False, True),
                         "его первый визит в сутках — только запомнить позиции")
        r = self.replay(rows, [(d - 3 * DAY, True), (d + 5 * MIN, False), (d + 20 * MIN, True)])
        self.assertEqual(r.visit_at("0xt", d + 5 * MIN + 10_000), (d // MIN + 20 + (1 - dm - 20) % 3) * MIN,
                         "выключен — следующий визит после «Старта»")
        r = self.replay(rows, [(d - 10 * DAY, False), (d + 5 * MIN, True)])
        self.assertFalse(r.seen_before("0xt", d + 5 * MIN), "выключен больше недели — визитов до сделки не было")
        self.assertTrue(r.seen_before("0xt", d + 9 * MIN), "после «Старта» — визит был")
        r = self.replay(rows, [(d - 3 * DAY, True), (d, False)])
        self.assertEqual(r.visit_at("0xt", d + MIN), "off", "выключен дольше недели")

    def test_first_visit_is_baseline_and_exit_price_inside_minute(self) -> None:
        """Позиция, открытая до первого визита к новому отобранному (вчера он не
        был отобран), — не сигнал: бот только запомнил её («baseline»).
        Выход — когда бот видит его сделку (+17,5 с): по цене внутри минуты,
        от открытия к закрытию по доле минуты (100 000 → 101 000: 100 291,67)."""
        d = self.day + DAY
        rows = [*self.fresh("0xa", d), self.his("0xa", "BTC", d - 30_000, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual((r["trades"], r["skips"].get("baseline")), ([], 1))
        os.remove(self.db)
        r = self.go(self.copy(), step_price(100_000, [(T + 60 * MIN + 1, 0.01)]))
        [tr] = r["trades"]
        self.assertEqual(tr.exit_t, T + 60 * MIN + LAG)
        self.assertAlmostEqual(tr.exit_px, 100_000 + 1000 * LAG / MIN)


class RiskReplayTest(ReplayBase):
    """Размер и выходы (правило владельца 29.11.2026): изолированная маржа —
    его доля капитала от нашей доступной, плечо — его, не выше 10×; он
    ликвидирован — выходим; выхода по времени нет; его выход не попал в
    базу — выходим, как только это видно."""

    def test_size_isolated_share_and_lev(self) -> None:
        """Его плечо 10, маржа 25 % капитала — у нас 25 % × 10 = 50 000 $; его
        плечо 20 (маржа 12,5 %) — у нас 12,5 % × 10 = 25 000 $."""
        r = self.go_iso(self.copy(), step_price(100_000, []))
        self.assertAlmostEqual(r["trades"][0].notional, 50_000.0)
        self.assertIn("маржа — как у него: кросс — его капитал — наше стойло (не больше 10 стойл), изолированная — его доля "
                      "капитала от стойла, плечо — его, не выше 10× (режим трейдеров без данных — изолированная)", r["text"])
        self.assertIn("3 стойла по трети капитала (в каждом одна позиция)", r["text"])
        self.assertEqual((r["summary"]["sizing"]["max_open"], r["summary"]["sizing"]["margin_mode"],
                          r["summary"]["sizing"]["max_margin_pct"]), (3, "isolated", 95.0))
        os.remove(self.db)
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0, lev=20),
                self.his("0xt", "BTC", T + 60 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go_iso(rows, step_price(100_000, []))
        self.assertAlmostEqual(r["trades"][0].notional, 25_000.0)

    def test_liquidation_frees_slot_in_its_minute(self) -> None:
        """Все 3 стойла заняты, сигнал ждёт: нашу позицию ликвидировала биржа
        (BTC −15 % при 10×) — стойло свободно с её минуты, а не со следующей
        сделки трейдера по BTC (её нет): ждущий DOGE входит в минуту
        ликвидации, как живой бот после сверки счёта."""
        rows = [*self.picked(), *(self.his("0xt", c, T, 0, 0.5, "B", 100_000.0) for c in ("BTC", "ETH", "SOL")),
                self.his("0xt", "DOGE", T + 20 * MIN, 0, 50_000.0, "B", 1.0),
                self.his("0xz", "BTC", T + 45 * MIN, 0, 1.0, "B", 100_000.0)]   # чужая сделка — шаг повтора
        r = self.go_iso(rows, lambda c, t: 1.0 if c == "DOGE" else 85_000.0 if c == "BTC" and t >= T + 30 * MIN else 100_000.0)
        liq = next(t for t in r["trades"] if t.coin == "BTC")
        doge = next(t for t in r["trades"] if t.coin == "DOGE")
        self.assertEqual((liq.why, liq.exit_t), ("ликвидация", T + 30 * MIN))
        self.assertEqual(doge.entry_t, T + 30 * MIN)

    def test_available_margin_minus_open_positions(self) -> None:
        """Доступная маржа — как у OKX: капитал (с нереализованным итогом)
        минус маржа открытых. Две позиции — по 100 % стойла (его маржа — весь
        его капитал): 2 × 20 000 $; цена −3 % — капитал 60 000 − 12 000 =
        48 000, стойло 16 000, доступно 8 000: третья — 8 000 $ × 10, а не
        16 000."""
        rows = [*self.picked(), *(self.his("0xt", c, T, 0, 2.0, "B", 100_000.0) for c in ("BTC", "ETH")),
                self.his("0xt", "SOL", T + 20 * MIN, 0, 2.0, "B", 100_000.0)]
        r = self.go(rows, lambda c, t: 97_000.0 if c in ("BTC", "ETH") and t >= T + 10 * MIN else 100_000.0,
                    fee_taker=0.0, fee_maker=0.0)
        sol = next(t for t in r["trades"] if t.coin == "SOL")
        self.assertAlmostEqual(sol.notional, 80_000.0)

    def test_only_coins_the_scan_sees(self) -> None:
        """Опрос по кругу видит бессрочные основной площадки и xyz: сделки
        по споту и другим HIP-3 — не сигналы (бэктест их и не считает)."""
        self.assertEqual([rp.lv.scanned(c) for c in ("BTC", "xyz:TSLA", "flx:TSLA", "@107", "PURR/USDC", "")],
                         [True, True, False, False, False, False])
        rows = [*self.picked(), self.his("0xt", "flx:TSLA", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "@107", T, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual((r["trades"], r["summary"]["data"]["signals"]), ([], 0))


    def test_cross_by_default_his_capital_is_our_slot(self) -> None:
        """Режима его маржи в базе нет — кросс (по умолчанию у Hyperliquid):
        его капитал — наше стойло. Плечо 20, 1 BTC при капитале 20 000 —
        позиция 5 его капиталов, у нас 5 стойл (100 000 $; изолированно было
        бы 50 000: его доля маржи 25 % × плечо 10). Цена −12 %: изолированную
        при 10× ликвидировало бы, кросс держит весь счёт — выходим с ним."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, lev=20),
                self.his("0xt", "BTC", T + 60 * MIN, 1.0, 1.0, "A", 88_000.0)]
        price = lambda c, t: 88_000.0 if t >= T + 30 * MIN else 100_000.0  # noqa: E731
        r = self.go(rows, price)
        [tr] = r["trades"]
        self.assertEqual((tr.td, tr.why), ("cross", "трейдер вышел"))
        self.assertAlmostEqual(tr.notional, 100_000.0)
        self.assertEqual(tr.margin_pct, 16.667, "начальная маржа 10 000 $ из 60 000")
        os.remove(self.db)
        r = self.go_iso(rows, price)
        [tr] = r["trades"]
        self.assertEqual((tr.td, tr.why), ("isolated", "ликвидация"))
        self.assertAlmostEqual(tr.notional, 50_000.0)

    def test_trader_liquidated_we_exit(self) -> None:
        """Его плечо 20 при кросс-марже (1 BTC, капитал 6 000): его ликвидация
        ≈ 94 472 — раньше нашей (у нас 10×, ≈ 90 452): цена −7 % — он
        ликвидирован, мы выходим по его цене ликвидации."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, lev=20, acct=6_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 30 * MIN, -0.07)]))
        [tr] = r["trades"]
        his = rp.his_liq(10**9, 100_000.0, 6_000 * 10**9, 1)
        self.assertAlmostEqual(his, rp.core.liq_price(6_000.0, 100_000.0, 1.0, 1))
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("трейдер ликвидирован", T + 30 * MIN, his))
        self.assertEqual(rp.his_liq(10**9, 100_000.0, 0, 1), 0.0, "капитала нет — его ликвидация неизвестна")

    def test_his_liquidation_moves_with_his_adds(self) -> None:
        """Его ликвидация — по его позиции после каждой сделки: 0,5 BTC при
        капитале 20 000 — ≈ 60 300 (цена −7 % — далеко); долил до 3,5 BTC —
        ≈ 94 760: цена −7 % — он ликвидирован, мы выходим."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 3.0, "B", 100_000.0),
                self.his("0xt", "BTC", T + 90 * MIN, 3.5, 3.5, "A", 93_000.0)]
        r = self.go(rows, step_price(100_000, [(T + 60 * MIN, -0.07)]))
        [tr] = r["trades"]
        want = rp.core.liq_price(20_000.0, 100_000.0, 3.5, 1)
        self.assertAlmostEqual(want, 94_760.0, delta=5)
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("трейдер ликвидирован", T + 60 * MIN, want))
        os.remove(self.db)
        r = self.go(rows[:-2] + rows[-1:], step_price(100_000, [(T + 60 * MIN, -0.07)]))
        self.assertEqual(r["trades"][0].why, "трейдер вышел", "без долива его ликвидация далеко — держим до его выхода")

    def test_held_longer_than_a_day_follows_him(self) -> None:
        """Правило владельца 29.11.2026: выхода по времени нет — он держит
        30 часов, мы тоже, выходим вслед за ним."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * 60 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_t), ("трейдер вышел", T + 30 * 60 * MIN + LAG))
        self.assertGreater(tr.exit_t - tr.entry_t, 24 * 60 * MIN)

    def test_missed_exit_in_db_closes_when_seen(self) -> None:
        """Его выход в базу не попал: следующая его сделка по бумаге — уже с
        позиции 0 (новая позиция) — выходим на ней; новая — новый сигнал."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 3 * 60 * MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 4 * 60 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        first, second = r["trades"]
        self.assertEqual((first.why, first.exit_t), ("трейдер вышел", T + 3 * 60 * MIN + LAG))
        self.assertEqual((second.why, second.entry_t), ("трейдер вышел", T + 3 * 60 * MIN + MIN))
        self.assertEqual(r["skips"]["missed_exit"], 1)
        os.remove(self.db)
        rows[-2] = self.his("0xt", "BTC", T + 3 * 60 * MIN, -0.2, 0.7, "B", 100_000.0)   # был в шорте — тоже вышел
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual(r["trades"][0].exit_t, T + 3 * 60 * MIN + LAG)
        os.remove(self.db)
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),   # шорт; снова шорт с позиции 0
                self.his("0xt", "BTC", T + 3 * 60 * MIN, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 4 * 60 * MIN, -0.5, 0.5, "B", 100_000.0)]
        r = self.go(rows, step_price(100_000, []))
        self.assertEqual([(x.side, x.exit_t) for x in r["trades"]],
                         [(-1, T + 3 * 60 * MIN + LAG), (-1, T + 4 * 60 * MIN + LAG)], "шорт: он был без позиции — тоже вышел")


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_replay: {r.testsRun} проверок повтора по правилам живого бота — без сети")
    sys.exit(0 if r.wasSuccessful() else 1)
