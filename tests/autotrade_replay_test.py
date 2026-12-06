#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Бэктест «сделки отобранных трейдеров из базы на нашей модели»
(tools/autotrade_replay.py) — на синтетической базе и поддельном OKX (каталог
и ставки фандинга), без сети: трейдеры — на каждые сутки, как у бота в те сутки; каждая его новая
позиция — наша, всегда, по его цене в момент его сделки; доливы, частичные
закрытия и выход — по его ценам, каждая сделка — тейкер; у каждого трейдера —
своё стойло (треть капитала), все его позиции — в нём; кросс — его капитал —
стойло, изолированная — его доля и плечо; своей ликвидации нет — выходим
только с ним; провал внутри сделки и цена на конец — по ценам Hyperliquid из
базы; комиссия OKX и фандинг; ход — в progress.json, итог — summary.json для
вкладки; второй прогон — из кеша, без сети.
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import autotrade_replay as rp  # noqa: E402

DAY = 86_400_000
MIN = 60_000
NOW = 1_800_000_000_000 // MIN * MIN
T = NOW - 3 * DAY             # его сделки — 3 дня назад (позиции к отбору моложе 14 дней)
TAKER = 0.0005                # комиссия OKX по умолчанию (доля)
INSTR = [{"instId": f"{c}-USDT-SWAP", "state": "live"} for c in ("BTC", "ETH", "SOL", "DOGE")]


class FakeMarket:
    """OKX: каталог USDT-SWAP и ставки фандинга [(время, ставка)]."""

    def __init__(self, funding=(), volume=None) -> None:
        self.funding = list(funding)
        self.volume = volume or {}   # бумага → {начало суток: оборот $}; нет — 1 млрд $ каждые сутки
        self.calls: list[dict] = []

    def __call__(self, body: dict):
        self.calls.append(body)
        if body["okx"] == "/api/v5/public/instruments":
            return INSTR
        if body["okx"] == "/api/v5/market/history-candles":
            p = body["params"]
            first = (int(p.get("after") or NOW) - 1) // DAY * DAY
            days = [first - i * DAY for i in range(int(p["limit"]))]
            vol = self.volume.get(p["instId"])
            return [[str(d), "1", "1", "1", "1", "1", "1", str(vol.get(d, 0.0) if vol is not None else 1e9), "1"]
                    for d in days if d > NOW - 400 * DAY]
        if body["okx"] != "/api/v5/public/funding-rate-history":
            raise AssertionError(body)   # минутные свечи и прочее бэктесту не нужны
        p = body["params"]
        after = int(p.get("after") or NOW)
        rows = sorted(((t, x) for t, x in self.funding if t < after), reverse=True)[:int(p["limit"])]
        return [{"instId": p["instId"], "fundingTime": str(t), "fundingRate": str(x), "realizedRate": str(x)}
                for t, x in rows]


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


def cls(tid: int, wallet: str, coin: str, side: int, ts: int, pnl: float, acct: float = 200.0) -> list[tuple]:
    """Его заход для отбора: позиция 0,05 открыта минутой раньше (номер 50 000 + tid)
    и закрыта целиком с итогом pnl; капитал acct $ — база ROI (10 плюсов по
    5 $ при 200 $ — 25 %)."""
    long = side > 0
    return [(50_000 + tid, wallet, coin, 1 if long else 2, ts - MIN, int(5000 * 1e9), "0.05", 0, "", "B" if long else "A", "",
             0, 0, 0, int(acct * 1e9)),
            (tid, wallet, coin, 3 if long else 4, ts, int(5000 * 1e9), "0.05", int(pnl * 1e9), "", "A" if long else "B", "", 0,
             50_000_000 if long else -50_000_000, 0, int(acct * 1e9))]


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

    def go(self, rows: list[tuple], funding=(), volume=None, **kw) -> dict:
        if os.path.exists(self.db):
            os.remove(self.db)
        make_db(self.db, rows)
        self.market = FakeMarket(funding, volume)
        return rp.run(self.args(**kw), fetch=self.market, now_ms=NOW)

    def his(self, wallet: str, coin: str, ts: int, start: float, sz: float, side: str, px: float,
            lev: int = 10, acct: float = 10_000.0, code: int | None = None) -> tuple:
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

    def tick(self, coin: str, ts: int, px: float) -> tuple:
        """Сделка чужого (не отобранного) кошелька — цена Hyperliquid в момент ts."""
        return self.his("0xm", coin, ts, 0, 0.01, "B", px)

    def picked(self, wallet: str = "0xt") -> list[tuple]:
        """10 закрытий в плюс — по одному в 2 дня до суток сигнала (давно, в разные дни — не «залётный»)."""
        return [f for i in range(10)
                for f in cls(700 + i + 100 * (ord(wallet[-1]) - ord("t")), wallet, "ETH", 1, self.day - (i + 1) * 2 * DAY, 5.0)]

    def copy(self, coin: str = "BTC", px: float = 100_000.0, out: float | None = None) -> list[tuple]:
        """Отобранный трейдер открыл 0,5 в T по px и закрыл через час по out."""
        return [*self.picked(), self.his("0xt", coin, T, 0, 0.5, "B", px),
                self.his("0xt", coin, T + 60 * MIN, 0.5, 0.5, "A", px if out is None else out)]


class InfraTest(ReplayBase):
    """Кеш, сеть и итог — общее для повтора."""

    def test_halves_split_by_entry_time(self) -> None:
        """Итог по половинам периода — по времени входа; ровно середина — во
        второй; сделок нет — нули."""
        def tr(entry: int, pnl: float) -> rp.Trade:
            return rp.Trade("BTC", 1, entry, entry + 1, 1.0, 1.0, 1.0, pnl, "трейдер вышел", 0.0, "", 0.0)

        self.assertEqual(rp.halves([tr(0, 1.0), tr(49, 2.0), tr(50, 4.0), tr(99, -8.0)], 0, 100), [3.0, -4.0])
        self.assertEqual(rp.halves([], 0, 100), [0.0, 0.0])

    def test_second_run_from_cache_without_network(self) -> None:
        """Каталог и ставки фандинга — в кеше: второй прогон без сети — тот же итог."""
        rates = [(T + 30 * MIN, 0.001)]
        first = self.go(self.copy(), rates)["trades"]
        self.assertGreater(len(self.market.calls), 0)
        r = self.go(self.copy(), rates, offline=True)
        self.assertEqual(len(self.market.calls), 0, "офлайн — ни одного запроса")
        self.assertEqual([(t.why, round(t.funding, 6)) for t in r["trades"]], [("трейдер вышел", 50.0)])
        self.assertEqual(r["trades"][0].pnl, first[0].pnl)

    def test_coin_not_on_okx_still_copied(self) -> None:
        """Всегда зашли: бумаги HIP-3 нет на OKX — копия всё равно наша (без
        фандинга: ставок OKX нет, и их не спрашиваем; оборот — только у
        крипты). Крипты нет на OKX — у неё нет оборота: не входим
        («illiquid»), и оборот не спрашиваем."""
        r = self.go([*self.picked(), self.his("0xt", "xyz:NOPE", T, 0, 50_000.0, "B", 1.0),
                     self.his("0xt", "xyz:NOPE", T + 60 * MIN, 50_000.0, 50_000.0, "A", 1.1),
                     self.his("0xt", "NOPE", T + 2 * MIN, 0, 50_000.0, "B", 1.0)])
        [tr] = r["trades"]
        self.assertEqual((tr.coin, tr.why, tr.funding), ("xyz:NOPE", "трейдер вышел", 0.0))
        self.assertAlmostEqual(tr.pnl, 5_000 - 50_000 * TAKER - 55_000 * TAKER)
        self.assertEqual(r["skips"], {"entered": 1, "illiquid": 1})
        self.assertEqual([c for c in self.market.calls if c["okx"] != "/api/v5/public/instruments"], [])

    def test_illiquid_crypto_not_copied(self) -> None:
        """Неликвидная крипта — не входим (правило владельца 04.12.2026; порог
        06.12.2026 — 3 млн $): оборот BTC на OKX за прошлые сутки UTC
        2 999 999 $ — пропуск; в следующие сутки (прошлые — 3 млн $) —
        входим, но не больше 0,1 % оборота (3 000 $), как бот. Свеча — одна на
        100 суток запросом; кеш — на диске, второй проход без сети берёт его."""
        day = T // DAY * DAY
        vol = {"BTC-USDT-SWAP": {day - DAY: 2_999_999.0, day: 3_000_000.0}}
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", day + DAY + MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", day + DAY + 2 * MIN, 0.5, 0.5, "A", 100_000.0)]
        r = self.go(rows, volume=vol)
        self.assertEqual([t.entry_t for t in r["trades"]], [day + DAY + MIN])
        self.assertEqual(r["skips"]["illiquid"], 1)
        self.assertAlmostEqual(r["trades"][0].notional, 3_000.0, msg="урезано до 0,1 % оборота")
        self.assertIn("входов урезано до 0.1 % суточного оборота монеты — 1", r["text"])
        asked = [c for c in self.market.calls if c["okx"] == "/api/v5/market/history-candles"]
        self.assertEqual([c["params"]["bar"] for c in asked], ["1Dutc"])
        r = self.go(rows, volume={}, offline=True)
        self.assertEqual([t.entry_t for t in r["trades"]], [day + DAY + MIN], "без сети — из кеша")

    def test_summary_for_tab_and_report(self) -> None:
        """Итог для вкладки; отчёт — правила текстом; ход — «готово»."""
        r = self.go(self.copy(out=101_000.0))
        s = r["summary"]
        self.assertEqual(set(s), {"generated_at", "verdict", "criteria", "period", "sizing", "data", "full", "first", "last",
                                  "halves", "equity", "by_coin", "by_exit", "by_wallet", "leaders", "skips", "per_day",
                                  "trades", "active", "funding"})
        self.assertEqual(s["sizing"], {"deposit": 60_000.0, "deposit_end": round(60_000 + 500 - 25 - 25.25, 2), "leverage": 10,
                                       "max_margin_pct": 50.0, "margin_mode": "cross", "slot_pct": 33.33,
                                       "fee_taker_pct": 0.05})
        self.assertEqual(set(s["trades"][0]), {"coin", "side", "entry", "exit", "px_in", "px_out", "usd", "pct", "why", "mae", "held_h",
                                               "wallet"})
        self.assertEqual([w["key"] for w in s["by_wallet"]], ["0xt"])
        self.assertEqual(s["skips"], {"entered": 1})
        self.assertEqual(s["data"], {"signals": 1, "requests": 2, "errors": 0}, "два запроса — ставки фандинга и обороты BTC")
        self.assertEqual((s["full"]["fees"], s["full"]["net"]), (50.25, 449.75), "комиссии входа и выхода тейкера")
        for text in ("Бэктест: сделки отобранных трейдеров, наложенные на бота", "трейдеры — на каждые сутки, как у бота: по их сделкам за 30 дней до этих суток, без будущего (в последние сутки — 1; ",
                     "каждая его новая позиция — наша (кроме неликвидной крипты), по его цене в момент его сделки, у каждого трейдера — своё "
                     "стойло (треть капитала), все его позиции — в нём; маржа — кросс: его капитал — половина стойла (вторая — запас) "
                     "(плечо не выше 10×); доливы (пока маржа меньше 50 % стойла)",
                     "закрыл 90 % — закрываем всё по его цене; выходим с ним; стоп-кран — убыток его кросс-копий больше половины стойла + "
                     "10 % (его полная ликвидация): зеркало сломано — выходим",
                     "Бумаги — все бессрочные Hyperliquid из опроса бота (основная площадка и xyz; крипта — только с "
                     "оборотом OKX за прошлые сутки от 3 млн $); каждая сделка — тейкер, комиссия OKX 0.05 % (оценка)",
                     "Запросов к OKX (ставки фандинга и обороты): 2"):
            self.assertIn(text, r["text"])
        with open(os.path.join(self.out, "progress.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["stage"], "готово")
        with open(os.path.join(self.out, "summary.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["full"]["trades"], 1)


class CopyAllTest(ReplayBase):
    """Его сделки на нашей модели (правило владельца 30.11.2026): вход,
    доливы, частичные закрытия и выход — всегда, по его ценам в моменты его
    сделок, тейкером; у каждого трейдера — своё стойло, все его позиции — в
    нём; выходим только с ним."""

    def test_enter_and_exit_at_his_prices(self) -> None:
        """Открыл 0,5 BTC по 100 000 при капитале 10 000 (кросс: его капитал —
        половина стойла 20 000) — у нас 0,5 BTC по 100 000 в тот же момент; закрыл
        через час по 102 000 — мы по 102 000: +1 000 − комиссии тейкера
        (25 + 25,5) = +949,5 $."""
        r = self.go(self.copy(out=102_000.0))
        [tr] = r["trades"]
        self.assertEqual((tr.entry_t, tr.exit_t, tr.entry_px, tr.exit_px, tr.why, tr.td),
                         (T, T + 60 * MIN, 100_000.0, 102_000.0, "трейдер вышел", "cross"))
        self.assertAlmostEqual(tr.notional, 50_000.0)
        self.assertAlmostEqual(tr.fees, 0.5 * 100_000 * TAKER + 0.5 * 102_000 * TAKER)
        self.assertAlmostEqual(tr.pnl, 949.5)
        self.assertEqual(r["summary"]["sizing"]["deposit_end"], 60_949.5)

    def test_dropped_trader_with_open_copy_keeps_his_slot(self) -> None:
        """Как у бота: трейдер выпал из отбора (через двое суток его закрытия
        ушли из 30 дней), а наша копия его открыта — ведём её и его новые
        позиции берём в его стойло; копий не осталось — новых не берём."""
        d = 86_400_000
        early = [f for i, x in enumerate((29.9, 29.5, 29.0, 28.6, 28.1)) for f in cls(900 + i, "0xt", "ETH", 1, self.day - int(x * d), 5.0)]
        rows = [*early, self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "SOL", T + 2 * d + 60 * MIN, 0, 100.0, "B", 150.0),          # выпал, копия BTC открыта — берём
                self.his("0xt", "BTC", T + 2 * d + 70 * MIN, 0.5, 0.5, "A", 101_000.0),     # вышел из BTC
                self.his("0xt", "SOL", T + 2 * d + 80 * MIN, 100.0, 100.0, "A", 151.0),      # и из SOL — копий нет
                self.his("0xt", "DOGE", T + 2 * d + 90 * MIN, 0, 1000.0, "B", 0.2)]          # не отобран и копий нет — нет
        r = self.go(rows)
        got = sorted((t.coin, t.why) for t in r["trades"])
        self.assertEqual(got, [("BTC", "трейдер вышел"), ("SOL", "трейдер вышел")])
        days = dict(map(tuple, r["summary"]["leaders"]["days"]))
        self.assertEqual((days[self.day], days[self.day + 2 * d]), (1, 0), "в сутки входа — отобран, через двое — нет")

    def test_all_positions_at_once_one_slot_per_trader(self) -> None:
        """Позиций — сколько угодно: три бумаги одного трейдера — в его стойле
        (трети 60 000; кросс — его капитал — половина стойла): BTC — его 5
        капиталов — 50 000 $; ETH и SOL — его 1,5 — 15 000 $; та же BTC у
        другого — в его стойле: 50 000 $."""
        rows = [*self.picked(), *self.picked("0xu"),
                self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0), self.his("0xt", "ETH", T + MIN, 0, 5.0, "B", 3000.0),
                self.his("0xt", "SOL", T + 2 * MIN, 0, 100.0, "B", 150.0),
                self.his("0xu", "BTC", T + 3 * MIN, 0, 0.5, "B", 100_000.0)]
        r = self.go(rows)
        got = sorted((t.wallet, t.coin, round(t.notional, 6), t.why) for t in r["trades"])
        self.assertEqual(got, [("0xt", "BTC", 50_000, "открыта"), ("0xt", "ETH", 15_000, "открыта"),
                               ("0xt", "SOL", 15_000, "открыта"), ("0xu", "BTC", 50_000, "открыта")])
        self.assertEqual(r["skips"], {"entered": 4})

    def test_his_positions_together_not_more_than_his_slot(self) -> None:
        """Все его позиции вместе — не больше его стойла (как у бота, правило
        03.12.2026): кросс, его капитал 10 000 — BTC на 10 капиталов — у нас
        половина стойла 20 000 (10 000 $ маржи); ETH так же — вторая половина;
        стойло занято целиком — SOL не берём («slot_full»)."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0),
                self.his("0xt", "ETH", T + MIN, 0, 1.0, "B", 100_000.0),
                self.his("0xt", "SOL", T + 2 * MIN, 0, 1.0, "B", 100_000.0)]
        r = self.go(rows)
        self.assertEqual(sorted((t.coin, round(t.notional, 6)) for t in r["trades"]), [("BTC", 100_000), ("ETH", 100_000)])
        self.assertEqual(r["skips"], {"entered": 2, "slot_full": 1})

    def test_add_capped_by_his_whole_slot(self) -> None:
        """Долив — и всё его стойло не больше стойла (как slot_room у бота):
        кросс, его капитал 10 000, стойло 20 000. BTC на 10 капиталов — маржа
        10 000, ETH на 6 — 6 000, SOL на 2 — 2 000: занято 18 000. Он удвоил
        ETH — своя половина пустила бы ещё 4 000, но в стойле осталось 2 000:
        ETH — 80 000 $, а не 100 000."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0),
                self.his("0xt", "ETH", T + MIN, 0, 0.6, "B", 100_000.0),
                self.his("0xt", "SOL", T + 2 * MIN, 0, 0.2, "B", 100_000.0),
                self.his("0xt", "ETH", T + 3 * MIN, 0.6, 0.6, "B", 100_000.0)]
        r = self.go(rows)
        self.assertEqual(sorted((t.coin, round(t.notional, 6)) for t in r["trades"]),
                         [("BTC", 100_000), ("ETH", 80_000), ("SOL", 20_000)])

    def test_slot_fixed_while_he_holds_then_fresh(self) -> None:
        """Стойло — треть капитала по закрытым сделкам, когда он открыл первую
        позицию: пока у него есть наши копии — то же (прибыль 0xu +9 895 до
        его SOL размер не меняет: 50 000, а не 69 895 / 3 × 0,5 × 5); все его
        копии закрыты — стойло свободно, новое — от капитала 69 795: BTC —
        69 795 / 3 × 0,5 × 5 = 58 162,5 $."""
        rows = [*self.picked(), *self.picked("0xu"), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xu", "ETH", T + MIN, 0, 1.0, "B", 100_000.0),
                self.his("0xu", "ETH", T + 2 * MIN, 1.0, 1.0, "A", 110_000.0),
                self.his("0xt", "SOL", T + 3 * MIN, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 4 * MIN, 0.5, 0.5, "A", 100_000.0),
                self.his("0xt", "SOL", T + 5 * MIN, 0.5, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 6 * MIN, 0, 0.5, "B", 100_000.0)]
        trades = self.go(rows)["trades"]
        self.assertEqual([round(t.notional, 6) for t in trades if t.wallet == "0xt"], [50_000, 50_000, 58_162.5])

    def test_adds_and_partial_closes_at_his_prices(self) -> None:
        """Долил 0,25 по 101 000 — и мы 0,25 по 101 000; закрыл половину по
        102 000 — и мы; закрыл остаток по 103 000 — мы по 103 000; каждая —
        тейкер. Средняя 100 333,33: +625 + 1 000 − комиссии."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.5, 0.25, "B", 101_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 0.75, 0.375, "A", 102_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.375, 0.375, "A", 103_000.0)]
        [tr] = self.go(rows)["trades"]
        fees = (0.5 * 100_000 + 0.25 * 101_000 + 0.375 * 102_000 + 0.375 * 103_000) * TAKER
        self.assertAlmostEqual(tr.fees, fees)
        self.assertAlmostEqual(tr.pnl, 625 + 1000 - fees, places=4)
        self.assertAlmostEqual(tr.notional, 75_250.0, places=2)
        self.assertEqual((tr.exit_t, tr.exit_px), (T + 30 * MIN, 103_000.0))

    def test_add_capped_at_half_slot_cross_and_isolated(self) -> None:
        """Долил в 10 раз (его 25 капиталов). Кросс: доливы — только до
        половины стойла: маржа 5 000 + 5 000 = 10 000 при плече 10 — позиция
        1 BTC; закрыл половину — и мы половину (маржа — 5 000); долил обратно
        вдвое — и мы вдвое (снова 10 000). Изолированная (правило 03.12: до
        половины стойла и плечо до 5×; его капитал 20 000, его маржа —
        четверть, у нас 5 000 при плече 5 — 0,25 BTC): до половины стойла —
        10 000, позиция 0,5 BTC; дальше — так же."""
        def rows(acct: float) -> list[tuple]:
            return [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0, acct=acct),
                    self.his("0xt", "BTC", T + 10 * MIN, 0.5, 4.5, "B", 100_000.0, acct=acct),
                    self.his("0xt", "BTC", T + 20 * MIN, 5.0, 2.5, "A", 100_000.0, acct=acct),
                    self.his("0xt", "BTC", T + 30 * MIN, 2.5, 2.5, "B", 100_000.0, acct=acct),
                    self.his("0xt", "BTC", T + 40 * MIN, 5.0, 5.0, "A", 100_000.0, acct=acct)]
        [tr] = self.go(rows(10_000.0))["trades"]
        self.assertEqual(tr.td, "cross")
        self.assertAlmostEqual(tr.notional, 100_000.0)
        self.assertAlmostEqual(tr.fees, (0.5 + 0.5 + 0.5 + 0.5 + 1.0) * 100_000 * TAKER)
        [tr] = self.go(rows(20_000.0), margin="isolated")["trades"]
        self.assertAlmostEqual(tr.notional, 50_000.0)
        self.assertAlmostEqual(tr.fees, (0.25 + 0.25 + 0.25 + 0.25 + 0.5) * 100_000 * TAKER)

    def test_every_adjustment_followed_and_ninety_percent_exits_all(self) -> None:
        """Каждую его подстройку повторяем, даже мелкую (2 %); закрыл 90 % —
        закрываем всё по его цене; развернул — закрываем по его цене и в тот
        же момент по ней же — в его новую сторону."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 5 * MIN, 0.5, 0.01, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.51, 0.46, "A", 101_000.0)]
        [tr] = self.go(rows)["trades"]
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("трейдер вышел", T + 10 * MIN, 101_000.0))
        self.assertAlmostEqual(tr.fees, (0.51 * 100_000 + 0.51 * 101_000) * TAKER, msg="2 % долива — тоже сделка")
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 0.5, 1.0, "A", 99_000.0)]
        long, short = self.go(rows)["trades"]
        self.assertEqual((long.side, long.exit_t, long.exit_px), (1, T + 20 * MIN, 99_000.0))
        self.assertEqual((short.side, short.entry_t, short.entry_px, short.why), (-1, T + 20 * MIN, 99_000.0, "открыта"))

    def test_ninety_percent_of_his_peak_and_short_partial(self) -> None:
        """90 % — от самой большой его позиции за копию: долил до 1,0 и
        закрыл до 0,1 — закрываем всё. Шорт: закрыл половину — закрываем
        половину (по модулю), а не всё."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, 0.5, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, 1.0, 0.9, "A", 101_000.0)]
        [tr] = self.go(rows)["trades"]
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("трейдер вышел", T + 20 * MIN, 101_000.0))
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 10 * MIN, -0.5, 0.25, "B", 99_000.0),
                self.his("0xt", "BTC", T + 20 * MIN, -0.25, 0.25, "B", 98_000.0)]
        [tr] = self.go(rows)["trades"]
        self.assertEqual((tr.side, tr.exit_t, tr.exit_px), (-1, T + 20 * MIN, 98_000.0))
        self.assertAlmostEqual(tr.pnl, 0.25 * 1000 + 0.25 * 2000 - (0.5 * 100_000 + 0.25 * 99_000 + 0.25 * 98_000) * TAKER)

    def test_his_liquidation_and_missed_exit(self) -> None:
        """Его ликвидация (сделка с кодом 6) — выходим по её цене: «трейдер
        ликвидирован». Его выход в базу не попал — следующая его сделка уже с
        нуля: выходим по её цене, новая позиция — новая копия."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 30 * MIN, 0.5, 0.5, "A", 90_000.0, code=6)]
        r = self.go(rows)
        self.assertEqual([(t.why, t.exit_px) for t in r["trades"]], [("трейдер ликвидирован", 90_000.0)])
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", T + 180 * MIN, 0, 0.5, "B", 101_000.0)]
        r = self.go(rows)
        first, second = r["trades"]
        self.assertEqual((first.why, first.exit_t, first.exit_px), ("трейдер вышел", T + 180 * MIN, 101_000.0))
        self.assertAlmostEqual(first.pnl, 500 - 0.5 * 100_000 * TAKER - 0.5 * 101_000 * TAKER, msg="выход — тейкер")
        self.assertEqual((second.entry_t, second.entry_px, second.why), (T + 180 * MIN, 101_000.0, "открыта"))
        self.assertEqual(r["skips"]["missed_exit"], 1)
        for first, nxt in ((("B", 0.0), (-0.2, "B", 0.7)), (("A", 0.0), (0.0, "A", 0.5))):
            rows = [*self.picked(), self.his("0xt", "BTC", T, first[1], 0.5, first[0], 100_000.0),
                    self.his("0xt", "BTC", T + 180 * MIN, nxt[0], nxt[2], nxt[1], 100_000.0)]
            r = self.go(rows)
            self.assertEqual((r["trades"][0].why, r["trades"][0].exit_t), ("трейдер вышел", T + 180 * MIN), (first, nxt))
            self.assertEqual(r["skips"]["missed_exit"], 1, "лонг — он был в шорте; шорт — он был без позиции")

    def test_add_to_an_old_position_is_no_signal(self) -> None:
        """Долил в позицию, которой у нас нет (открыта до отбора или пропущена),
        — не новая позиция: не копируем."""
        r = self.go([*self.picked(), self.his("0xt", "BTC", T, 0.5, 0.25, "B", 100_000.0)])
        self.assertEqual((r["trades"], r["skips"]), ([], {}))

    def test_open_at_end_and_worst_move_inside(self) -> None:
        """Не вышел к концу данных — «открыта» по последней цене Hyperliquid
        (в капитал не идёт); худший ход против нас — по ценам Hyperliquid
        (сделки других кошельков): 95 000 — 2 500 $; сделки других бумаг не
        в счёт."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0), self.tick("BTC", T + 30 * MIN, 95_000.0),
                self.tick("ETH", T + 40 * MIN, 1.0), self.tick("BTC", T + 60 * MIN, 101_000.0)]
        r = self.go(rows)
        [tr] = r["trades"]
        self.assertEqual((tr.why, tr.exit_t, tr.exit_px), ("открыта", NOW, 101_000.0))
        self.assertAlmostEqual(tr.mae, 2_500.0)
        self.assertAlmostEqual(tr.pnl, 500 - 0.5 * 100_000 * TAKER)
        self.assertEqual((r["summary"]["sizing"]["deposit_end"], len(r["summary"]["active"])), (60_000.0, 1))

    def test_no_liquidation_we_exit_only_with_him(self) -> None:
        """Своей ликвидации нет: цена ушла на −80 % (изолированная — половина
        стойла × 5: позиция 50 000 $, провал 40 000 $ — вдвое больше стойла),
        он не вышел — и мы держим; вышел по 100 000 — и мы. Кросс — стоп-кран:
        его полная ликвидация дала бы нам −10 000 $, а здесь −40 000 $ —
        зеркало сломано, выходим по 20 000."""
        rows = [*self.copy(), self.tick("BTC", T + 10 * MIN, 20_000.0), self.tick("BTC", T + 20 * MIN, 100_000.0)]
        [tr] = self.go(rows, margin="isolated")["trades"]
        self.assertEqual((tr.why, tr.exit_px), ("трейдер вышел", 100_000.0))
        self.assertAlmostEqual(tr.mae, 40_000.0)
        [tr] = self.go(rows)["trades"]
        self.assertEqual((tr.why, tr.exit_px, tr.exit_t), ("стоп-кран", 20_000.0, T + 10 * MIN))

    def test_brake_all_his_cross_copies_together(self) -> None:
        """Стоп-кран в бэктесте, как у бота: кросс, стойло 20 000 — предел
        10 000 + 10 % = 11 000 $ на все его копии вместе. BTC −22 % (−5 500)
        и ETH −22 % (−5 500) — ровно предел, держим; ETH ещё ниже — убыток
        11 025 $: закрываем обе по последним ценам Hyperliquid."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.25, "B", 100_000.0),
                self.his("0xt", "ETH", T + MIN, 0, 2.5, "B", 10_000.0),
                self.tick("BTC", T + 2 * MIN, 78_000.0), self.tick("ETH", T + 3 * MIN, 7_800.0),
                self.tick("ETH", T + 4 * MIN, 7_790.0)]
        r = self.go(rows)
        self.assertEqual(sorted((t.coin, t.why, t.exit_px, t.exit_t) for t in r["trades"]),
                         [("BTC", "стоп-кран", 78_000.0, T + 4 * MIN), ("ETH", "стоп-кран", 7_790.0, T + 4 * MIN)])
        self.assertAlmostEqual(rp.core.brake_limit(20_000.0), 11_000.0)

    def test_traders_picked_per_day_without_the_future(self) -> None:
        """Трейдеры — на каждые сутки, как у бота в те сутки: по сделкам за
        30 дней до начала этих суток. Не отобранный — не копируем (и не
        считаем); его закрытия старше 30 дней до суток сигнала или ПОСЛЕ
        сигнала (тот же отрезок, что повторяем, — взгляд в будущее: в отбор он
        попал бы именно этими сделками) — не в счёт отбора."""
        r = self.go([*self.picked(), self.his("0xz", "BTC", T, 0, 0.5, "B", 100_000.0)])
        self.assertEqual((r["trades"], r["skips"]), ([], {}))
        days = r["summary"]["leaders"]["days"]
        self.assertEqual(days[0][0], (NOW - 30 * DAY) // DAY * DAY, "отбор — с первых суток периода")
        self.assertIn([self.day, 1], days, "в сутки сигнала — 0xt (по его закрытиям до этих суток)")
        self.assertEqual([x["wallet"] for x in r["summary"]["leaders"]["last"]], ["0xt"])
        old = [f for i in range(10) for f in cls(700 + i, "0xt", "ETH", 1, self.day - (31 + i) * DAY, 5.0)]
        after = [f for i in range(10) for f in cls(800 + i, "0xt", "ETH", 1, NOW - (i + 1) * MIN, 5.0)]
        self.assertTrue(all(x[4] > T for x in after))
        for rows in (old, after):
            r = self.go([*rows, self.his("0xt", "BTC", T, 0, 0.5, "B", 100_000.0)])
            self.assertEqual(r["trades"], [], "в отбор — только прошлое суток сигнала")
            self.assertIn([self.day, 0], r["summary"]["leaders"]["days"])

    def test_margin_modes_and_no_data(self) -> None:
        """Кросс (по умолчанию): его капитал — половина стойла (10 000), плечо
        40 не важно — 1 BTC при капитале 20 000 (5×) — у нас 50 000 $.
        Изолированная (--margin isolated): его маржа 2 500 (плечо 40) —
        12,5 % стойла × 5 (плечо — не выше 5×) = 12 500 $. Капитала нет — 5 %
        стойла × 5× = 5 000 $, изолированная."""
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, lev=40, acct=20_000.0)]
        for kw, want, td in (({}, 50_000.0, "cross"), ({"margin": "isolated"}, 12_500.0, "isolated")):
            [tr] = self.go(rows, **kw)["trades"]
            self.assertEqual(tr.td, td, kw)
            self.assertAlmostEqual(tr.notional, want, msg=str(kw))
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 1.0, "B", 100_000.0, acct=0.0)]
        [tr] = self.go(rows)["trades"]
        self.assertEqual((round(tr.notional, 6), tr.td), (5_000, "isolated"))

    def test_no_capital_left_no_entry(self) -> None:
        """Капитала не осталось (0) — входить не на что: «no_equity»."""
        r = self.go(self.copy(), deposit=0.0)
        self.assertEqual((r["trades"], r["skips"]), ([], {"no_equity": 1}))

    def test_only_coins_the_bot_can_see(self) -> None:
        """Бессрочные основной площадки и xyz (их видит опрос бота): спот и
        другие HIP-3 — не в счёт (и в сигналах их нет)."""
        self.assertEqual([rp.lv.scanned(c) for c in ("BTC", "xyz:TSLA", "flx:TSLA", "@107", "PURR/USDC", "")],
                         [True, True, False, False, False, False])
        rows = [*self.picked(), self.his("0xt", "flx:TSLA", T, 0, 0.5, "B", 100_000.0),
                self.his("0xt", "@107", T, 0, 0.5, "B", 100_000.0), self.his("0xt", "xyz:TSLA", T, 0, 0.5, "B", 300.0)]
        r = self.go(rows)
        self.assertEqual(([t.coin for t in r["trades"]], r["summary"]["data"]["signals"]), (["xyz:TSLA"], 1))


class CostsTest(ReplayBase):
    """Затраты: фандинг по ставкам OKX, комиссия тейкера счёта живого бота."""

    def test_funding_by_okx_rates(self) -> None:
        """Ставки фандинга OKX в часы позиции: лонг платит rate × номинал (по
        цене Hyperliquid на ближайшей сделке после ставки), шорт получает;
        ставки до входа и после выхода — не наши; второй прогон — из кеша
        ставок без сети."""
        rates = [(T - 60 * MIN, 0.01), (T + 30 * MIN, 0.001), (T + 59 * MIN, 0.0005), (T + 120 * MIN, 0.01)]
        rows = [*self.copy(out=101_000.0), self.tick("BTC", T + 31 * MIN, 100_000.0), self.tick("SOL", T + 59 * MIN, 1.0)]
        r = self.go(rows, rates)
        [tr] = r["trades"]
        want = 0.5 * 100_000 * 0.001 + 0.5 * 101_000 * 0.0005
        self.assertAlmostEqual(tr.funding, want, places=6)
        self.assertAlmostEqual(tr.pnl, 500 - (0.5 * 100_000 + 0.5 * 101_000) * TAKER - want, places=6)
        self.assertEqual(r["summary"]["funding"], round(want, 2))
        rows = [*self.picked(), self.his("0xt", "BTC", T, 0, 0.5, "A", 100_000.0),
                self.his("0xt", "BTC", T + 60 * MIN, -0.5, 0.5, "B", 101_000.0), self.tick("BTC", T + 31 * MIN, 100_000.0)]
        r = self.go(rows, rates, offline=True)
        self.assertEqual(len(self.market.calls), 0)
        self.assertAlmostEqual(r["trades"][0].funding, -want, places=6, msg="шорт получает; ставки — из кеша")

    def test_funding_cache_kept_only_after_whole_pass(self) -> None:
        """Сбой на второй странице ставок — кеш не пишется (иначе старые ставки
        пропали бы навсегда); 250 ставок — три страницы по 100."""
        lim = rp.Limiter(0)
        rates = [(T - i * 60 * MIN, 0.0001) for i in range(250)]
        good = FakeMarket(rates)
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

    def test_volumes_daily_candles_and_cache(self) -> None:
        """Обороты OKX по суткам UTC: дневные свечи (1Dutc), только закрытые
        сутки; сбой посреди прохода — не в кеш (и сбой в счёт); без сети —
        из кеша; мусор в свече — мимо."""
        lim = rp.Limiter(0)
        day = T // DAY * DAY
        good = FakeMarket(volume={"BTC-USDT-SWAP": {day - DAY: 5e6, day: 2e7}})
        calls = {"n": 0}

        def flaky(body):
            calls["n"] += 1
            return None if calls["n"] == 2 else good(body)
        v = rp.Volumes(self.cache, flaky, lim, False, T - 300 * DAY)
        v.of("BTC-USDT-SWAP")
        self.assertEqual((v.errors, os.path.exists(v._file("BTC-USDT-SWAP"))), (1, False))
        v = rp.Volumes(self.cache, good, lim, False, T - 30 * DAY)
        self.assertEqual((v.day_before("BTC-USDT-SWAP", T), v.day_before("BTC-USDT-SWAP", day + DAY + MIN)), (5e6, 2e7))
        self.assertEqual(v.day_before("BTC-USDT-SWAP", day - DAY), 0.0, "оборот прошлых суток 0")
        self.assertEqual(v.requests, 1)
        cached = rp.Volumes(self.cache, good, lim, True, 0)
        self.assertEqual(cached.day_before("BTC-USDT-SWAP", T), 5e6, "из кеша")
        self.assertEqual(rp.Volumes(self.cache, good, lim, True, 0).day_before("ETH-USDT-SWAP", T), 0.0, "кеша нет — нет оборота")
        for bad in (["1", "1", "1", "1", "1", "1", "1", "5", "0"], ["x", "1", "1", "1", "1", "1", "1", "5", "1"],
                    ["1", "1", "1", "1", "1", "1", "1", "-5", "1"], ["1", "1", "1", "1", "1", "1", "1", "nan", "1"],
                    ["1", "1", "1", "1", "1", "1", "1", "5"], {"ts": "1"}, ["0", "1", "1", "1", "1", "1", "1", "5", "1"]):
            self.assertIsNone(rp.volume_row(bad), bad)
        self.assertEqual(rp.volume_row(["86400000", "1", "1", "1", "1", "1", "1", "0", "1"]), (86_400_000, 0.0))

    def test_catalog_from_cache_without_network(self) -> None:
        """Каталог OKX — из кеша, если сети нет; кеша нет — пустой (без фандинга)."""
        self.assertEqual(set(rp.instruments(FakeMarket(), False, self.cache)), {f"{c}-USDT-SWAP" for c in ("BTC", "ETH", "SOL", "DOGE")})

        def down(_body):
            raise OSError("сеть")
        self.assertEqual(len(rp.instruments(down, False, self.cache)), 4)
        self.assertEqual(rp.instruments(down, False, self.cache + "x"), {})

    def test_fee_as_on_the_live_account(self) -> None:
        """Комиссия тейкера — как у счёта живого бота (state.fee_rate), если
        известна; заданная явно — как задана; мусор — оценка 0,05 %."""
        live = os.path.join(self.tmp.name, "live")
        os.makedirs(live)
        with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"fee_rate": {"taker": 0.04, "maker": -0.005}}, f)
        r = self.go(self.copy(), live_dir=live)
        self.assertEqual(r["summary"]["sizing"]["fee_taker_pct"], 0.04)
        self.assertIn("комиссия OKX 0.04 % (как у счёта OKX)", r["text"])
        self.assertAlmostEqual(r["trades"][0].fees, 2 * 0.5 * 100_000 * 0.0004)
        r = self.go(self.copy(), live_dir=live, fee_taker=0.1)
        self.assertIn("комиссия OKX 0.1 % (задано)", r["text"])
        for bad in ({"fee_rate": {"taker": "x", "maker": 0.01}}, {"fee_rate": {"taker": 5, "maker": 0}}, [1], {}):
            with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
                json.dump(bad, f)
            self.assertIsNone(rp.account_fee(live), bad)
        self.assertIsNone(rp.account_fee(os.path.join(self.tmp.name, "нет")))


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_replay: {r.testsRun} проверок бэктеста «сделки из базы на нашей модели» — без сети")
    sys.exit(0 if r.wasSuccessful() else 1)
