#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Реальная торговля автокопирования (tools/autotrade_live.py) — на поддельной
OKX и синтетической базе: без сети, без ключей, без денег.

Проверяется: подпись запросов OKX; сигнал — 2 кита от 1000 $ за 2 часа;
размер — 5 % капитала × 10×; тейк +1 % лимитным ордером reduce-only; одна
позиция на счёте (и ручная владельца тоже блокирует); пауза 3 часа на
бумагу; не догоняем дальше 0,3 %; другой актив с тем же именем — пропуск;
«Стоп» — новых входов нет, позиция не закрывается; закрытие — запись сделки
и снятие оставшегося тейка; пропавший тейк ставится заново; режим
long/short; kPEPE → PEPE ×1000; без ключей — понятная ошибка; секреты не
попадают в файлы состояния.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import urllib.parse
from decimal import Decimal
from typing import ClassVar
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import autotrade_live as lv  # noqa: E402

T0 = 1_800_000_000_000
MIN = 60_000


class FakeOkx:
    """Биржа в памяти: каталог, цены, счёт, позиции, ордера."""

    def __init__(self, pos_mode: str = "net_mode") -> None:
        self.instr = {"BTC-USDT-SWAP": {"instId": "BTC-USDT-SWAP", "state": "live", "ctVal": "0.01", "ctMult": "1",
                                        "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.1"},
                      "PEPE-USDT-SWAP": {"instId": "PEPE-USDT-SWAP", "state": "live", "ctVal": "10000000",
                                         "ctMult": "1", "lotSz": "1", "minSz": "1", "tickSz": "0.00000001"},
                      "STX-USDT-SWAP": {"instId": "STX-USDT-SWAP", "state": "live", "ctVal": "10", "ctMult": "1",
                                        "lotSz": "1", "minSz": "1", "tickSz": "0.0001"}}
        self.last = {"BTC-USDT-SWAP": 100_000.0, "PEPE-USDT-SWAP": 0.00001, "STX-USDT-SWAP": 0.5}
        self.eq = 20_000.0   # маржа 5 % × 10× = позиция 10 000 $
        self.pos: list[dict] = []
        self.orders: list[dict] = []
        self.history: list[dict] = []
        self.calls: list[tuple[str, str, dict]] = []
        self.pos_mode = pos_mode
        self.n = 0
        self.reject: dict[str, str] = {}   # бумага → код отказа OKX на ордер
        self.hold = False                  # лимиты входа висят (не исполняются сразу)
        self.book: dict[str, tuple[float, float]] = {}   # бумага → (лучшая покупка, лучшая продажа)
        self.ma: dict[str, object] = {}    # бумага → закрытие свечей 3м и 15м (MA30 ≈ оно) или свои строки
        self.ma15: dict[str, object] = {}  # бумага → свои свечи 15м (иначе — как self.ma)
        self.algos: list[dict] = []        # условные ордера (тейк и стоп как у трейдера)

    def fire(self, algo_id: str) -> None:
        """Условный ордер сработал: рыночное закрытие его объёма."""
        a = next(x for x in self.algos if x["algoId"] == algo_id)
        body = {"instId": a["instId"], "tdMode": "cross", "side": a["side"], "ordType": "market", "sz": a["sz"],
                "reduceOnly": True, **({"posSide": a["posSide"]} if a.get("posSide") else {})}
        self("POST", "https://www.okx.com/api/v5/trade/order", {}, json.dumps(body).encode())
        a.update(state="effective", ordId=self.orders[-1]["ordId"])

    def __call__(self, method: str, url: str, headers: dict, body: bytes | None):
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        b = json.loads(body) if body else {}
        self.calls.append((method, u.path, {**q, **(b if isinstance(b, dict) else {"list": b})}))
        ok = lambda data: {"code": "0", "msg": "", "data": data}  # noqa: E731
        p = u.path
        if p == "/api/v5/public/instruments":
            kind = q.get("instType", "SWAP")
            return ok([r for r in self.instr.values() if r.get("instType", "SWAP") == kind])
        if p == "/api/v5/market/candles" and q.get("bar") in ("3m", "15m"):
            got = (self.ma15 if q["bar"] == "15m" and q["instId"] in self.ma15 else self.ma).get(q["instId"])
            if isinstance(got, (int, float)):
                return ok([[str(self.n + i), "1", "1", "1", str(got), "1"] for i in range(int(q.get("limit", "30")))])
            return ok(got if isinstance(got, list) else [])
        if p == "/api/v5/market/ticker":
            bid, ask = self.book.get(q["instId"], ("", ""))
            return ok([{"instId": q["instId"], "last": str(self.last[q["instId"]]), "bidPx": str(bid), "askPx": str(ask)}])
        if p == "/api/v5/account/config":
            return ok([{"posMode": self.pos_mode, "acctLv": "2"}])
        if p == "/api/v5/account/balance":
            return ok([{"totalEq": str(self.eq)}])
        if p == "/api/v5/account/positions":
            return ok(self.pos)
        if p == "/api/v5/account/set-leverage":
            return ok([{"lever": b["lever"]}])
        if p == "/api/v5/trade/order" and method == "POST" and b["instId"] in self.reject:
            code = self.reject[b["instId"]]
            return {"code": "1", "msg": "", "data": [{"sCode": code, "sMsg": "This API Key does not have trading "
                                                      "permission for the market"}]}
        if p == "/api/v5/trade/order" and method == "POST":
            self.n += 1
            o = {**b, "ordId": str(self.n), "state": "live", "cTime": str(T0)}
            closing = b.get("reduceOnly") or (b.get("posSide") == "long" and b["side"] == "sell") \
                or (b.get("posSide") == "short" and b["side"] == "buy")
            # Вход — IOC с границей цены: исполняется сразу по цене сделки, если
            # она не хуже границы, иначе снят без исполнения; hold — висит, пока
            # тест не исполнит или не снимет.
            kind, fill = b["ordType"], self.last[b["instId"]]
            if kind == "ioc":
                if self.hold:
                    self.orders.append(o)
                    return ok([{"ordId": o["ordId"], "clOrdId": b.get("clOrdId", ""), "sCode": "0"}])
                if (fill > float(b["px"])) if b["side"] == "buy" else (fill < float(b["px"])):
                    o.update(state="canceled", accFillSz="0")
                    self.orders.append(o)
                    return ok([{"ordId": o["ordId"], "clOrdId": b.get("clOrdId", ""), "sCode": "0"}])
                kind = "market"
            if kind == "market" and closing:
                # Закрытие: уменьшить свою позицию (не открыть встречную).
                px = self.last[b["instId"]]
                o.update(state="filled", avgPx=str(px), accFillSz=b["sz"], fillTime=str(T0))
                for p in self.pos:
                    if p["instId"] == b["instId"] and p.get("posSide", "net") == b.get("posSide", "net"):
                        left = abs(float(p["pos"])) - float(b["sz"])
                        sign = 1 if float(p["pos"]) > 0 else -1
                        o["pnl"] = str(round(float(b["sz"]) * (px - float(p["avgPx"])) * (1 if b["side"] == "sell" else -1)
                                             * float(self.instr[b["instId"]]["ctVal"]), 6))
                        p["pos"] = str(sign * left)
                self.pos = [p for p in self.pos if abs(float(p["pos"])) > 1e-12]
            elif kind == "market" and any(
                    p["instId"] == b["instId"] and p.get("posSide", "net") == b.get("posSide", "net")
                    and (b.get("posSide") or (float(p["pos"]) > 0) == (b["side"] == "buy")) for p in self.pos):
                # Докупка в ту же позицию: объём растёт, средняя — взвешенная.
                px = fill
                o.update(state="filled", avgPx=str(px), accFillSz=b["sz"], fillTime=str(T0))
                p = next(p for p in self.pos if p["instId"] == b["instId"] and p.get("posSide", "net") == b.get("posSide", "net"))
                old, add = abs(float(p["pos"])), float(b["sz"])
                p["avgPx"] = str((float(p["avgPx"]) * old + px * add) / (old + add))
                p["pos"] = str((1 if float(p["pos"]) > 0 else -1) * (old + add))
            elif kind == "market":
                o.update(state="filled", avgPx=str(fill), accFillSz=b["sz"], fillTime=str(T0))
                sign = 1 if b["side"] == "buy" else -1
                self.pos.append({"instId": b["instId"], "pos": str(sign * float(b["sz"]) if self.pos_mode == "net_mode"
                                                                      else float(b["sz"])),
                                 "posSide": b.get("posSide", "net"), "avgPx": o["avgPx"], "markPx": o["avgPx"],
                                 "upl": "0", "lever": "10", "mgnMode": "cross", "cTime": "1"})
            self.orders.append(o)
            return ok([{"ordId": o["ordId"], "clOrdId": b.get("clOrdId", ""), "sCode": "0"}])
        if p == "/api/v5/trade/order":
            o = next((o for o in self.orders if (o["ordId"] == q["ordId"] if q.get("ordId") else o.get("clOrdId") == q.get("clOrdId"))), None)
            return ok([o] if o else [])
        if p in ("/api/v5/trade/orders-pending", "/api/v5/account/positions-history"):
            # Как OKX: вид контракта должен совпадать с бумагой (XPERP — FUTURES).
            kind = self.instr.get(q["instId"], {}).get("instType", "SWAP")
            if q.get("instType", kind) != kind:
                return ok([])
        if p == "/api/v5/trade/orders-history":
            return ok([o for o in reversed(self.orders) if o["instId"] == q["instId"] and o["state"] != "live"])
        if p == "/api/v5/trade/orders-pending":
            return ok([o for o in self.orders if o["state"] in ("live", "partially_filled") and o["instId"] == q["instId"]])
        if p == "/api/v5/trade/cancel-order":
            for o in self.orders:
                if o["ordId"] == b["ordId"]:
                    o["state"] = "canceled"
            return ok([{"ordId": b["ordId"], "sCode": "0"}])
        if p == "/api/v5/account/positions-history":
            return ok([h for h in self.history if h["instId"] == q["instId"]])
        if p == "/api/v5/trade/order-algo" and method == "POST":
            self.n += 1
            self.algos.append({**b, "algoId": f"a{self.n}", "state": "live"})
            return ok([{"algoId": f"a{self.n}", "sCode": "0"}])
        if p == "/api/v5/trade/order-algo":
            return ok([a for a in self.algos if a["algoId"] == q["algoId"]])
        if p == "/api/v5/trade/orders-algo-pending":
            return ok([a for a in self.algos if a["state"] == "live" and a["instId"] == q["instId"]])
        if p == "/api/v5/trade/cancel-algos":
            for x in b:
                for a in self.algos:
                    if a["algoId"] == x["algoId"] and a["state"] == "live":
                        a["state"] = "canceled"
            return ok([{"algoId": x["algoId"], "sCode": "0"} for x in b])
        return {"code": "50000", "msg": f"нет такого адреса: {p}", "data": []}


def make_db(path: str, fills: list[tuple]) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE hl_fills (tid INTEGER PRIMARY KEY, wallet TEXT, coin TEXT, dir_code INTEGER, "
                "ts INTEGER, notional_nanos INTEGER, sz TEXT, closed_pnl_nanos INTEGER NOT NULL DEFAULT 0, "
                # как в базе бота: позиция до сделки, сторона, цена, плечо, капитал — для копирования
                "side TEXT NOT NULL DEFAULT '', px TEXT NOT NULL DEFAULT '', flat INTEGER NOT NULL DEFAULT 0, "
                "start_pos_nanos INTEGER, leverage INTEGER NOT NULL DEFAULT 0, account_value_nanos INTEGER NOT NULL DEFAULT 0, "
                "oid INTEGER NOT NULL DEFAULT 0, dir TEXT NOT NULL DEFAULT '')")
    con.executemany(INS, fills)
    con.commit()
    con.close()


INS = "INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz) VALUES (?,?,?,?,?,?,?)"


def close_fill(path: str, tid: int, wallet: str, coin: str, code: int, ts: int, pnl_usd: float, d: str = "") -> None:
    """Кит закрыл (3/4 — закрытие лонга/шорта, 5 — разворот, 6/7 — ликвидация) с итогом pnl_usd."""
    con = sqlite3.connect(path)
    con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, closed_pnl_nanos, dir) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (tid, wallet, coin, code, ts, 5000 * 10**9, "0.05", int(pnl_usd * 1e9), d))
    con.commit()
    con.close()


def fill(tid: int, wallet: str, coin: str, side: int, ts: int, usd: float, px: float) -> tuple:
    return (tid, wallet, coin, 1 if side > 0 else 2, ts, int(usd * 1e9), str(usd / px))


class Base(unittest.TestCase):
    CHASE = 0.0       # полоса — ровно вход кита (StrategyTest — как в коде)
    MA_REQUIRED = False
    MAX_OPEN = 3      # до 3 позиций, как в коде (OnePositionTest — лимит 1)

    def setUp(self) -> None:
        # MA30 обязательна в коде (MA_REQUIRED); сценарии без свечей — как без MA
        # (обязательность — MaRequiredTest).
        # Сценарии — по правилам «1 кит, сильная сторона» (FILTERS, без отбора
        # лучших и выхода с китом); копирование лучших — LeadersTest.
        for name, value in (("CHASE", self.CHASE), ("MAX_OPEN", self.MAX_OPEN), ("TP", 0.015), ("MA_REQUIRED", self.MA_REQUIRED),
                            ("FILTERS", True), ("LEADERS_ONLY", False), ("WHALE_EXIT", False), ("COPY", False)):
            patcher = mock.patch.object(lv, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Сценарии считают стоп и тейк по 1,5 % (98 500 и 101 500 от 100 000);
        # в коде — 1 % от входа кита и 2 % (правило владельца 28.11.2026,
        # вечер) — DefaultsTest.
        patcher = mock.patch.object(lv.core, "STOP_PCT", 0.015)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "hl.db")
        self.dir = os.path.join(self.tmp.name, "data")
        os.makedirs(self.dir)
        self.now = T0
        self.ex = FakeOkx()
        self.logs: list[str] = []
        sleep = mock.patch.object(lv.time, "sleep", lambda _s: None)
        sleep.start()
        self.addCleanup(sleep.stop)

    def on(self, value: bool = True) -> None:
        with open(os.path.join(self.dir, "switch.json"), "w") as f:
            json.dump({"on": value}, f)

    def trader(self, fills: list[tuple], ex: FakeOkx | None = None) -> lv.Trader:
        make_db(self.db, fills)
        okx = lv.Okx("KEY-x", "SECRET-very-private", "PASS-x", False, ex or self.ex)
        return lv.Trader(okx, lv.Signals(self.db), self.dir, clock=lambda: self.now, log=self.logs.append)

    def state(self) -> dict:
        with open(os.path.join(self.dir, "live", "state.json"), encoding="utf-8") as f:
            return json.load(f)

    def market_orders(self) -> list[dict]:
        """Вход (по рынку, IOC с границей цены) и выходы по рынку."""
        return [o for o in self.ex.orders if o["ordType"] in ("market", "ioc")]

    def whales(self, coin: str = "BTC", side: int = 1, px: float = 100_000, usd: float = 50_000, ago: int = 5) -> list:
        return [fill(1, "0xa", coin, side, self.now - ago * MIN - MIN, usd, px),
                fill(2, "0xb", coin, side, self.now - ago * MIN, usd, px)]


class MultiTest(Base):
    """Правило владельца (27.11.2026): своих позиций — до 3 одновременно, на
    разных бумагах; каждая — 5 % маржи × 10×, со своим тейком и стопом."""

    PX: ClassVar[dict[str, float]] = {"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0, "DOGE": 0.2}

    def setUp(self) -> None:
        super().setUp()
        for c, px in self.PX.items():
            self.ex.instr.setdefault(f"{c}-USDT-SWAP", {"instId": f"{c}-USDT-SWAP", "state": "live", "ctVal": "1",
                                                        "ctMult": "1", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.0001"})
            self.ex.last[f"{c}-USDT-SWAP"] = px

    def sig(self, coins: tuple[str, ...], base: int = 10, side: int = 1) -> list:
        out = []
        for i, c in enumerate(coins):
            out += [fill(base + 2 * i, f"0x{c.lower()}a", c, side, self.now - 3 * MIN + i, 50_000, self.PX[c]),
                    fill(base + 2 * i + 1, f"0x{c.lower()}b", c, side, self.now - 2 * MIN + i, 50_000, self.PX[c])]
        return out

    def add(self, rows: list) -> None:
        con = sqlite3.connect(self.db)
        con.executemany(INS, rows)
        con.commit()
        con.close()

    def opens(self) -> list[str]:
        return sorted(o["inst"] for o in self.state()["opens"])

    def test_three_positions_then_skip(self) -> None:
        """Четыре сигнала в одном опросе — входим в три (на каждую — 5 %,
        свой тейк); четвёртый — «у бота уже 3 позиции»."""
        tr = self.trader(self.sig(("BTC", "ETH", "SOL", "DOGE")))
        self.on()
        tr.step()
        self.assertEqual(len({m["instId"] for m in self.market_orders()}), 3)
        self.assertEqual(len(self.opens()), 3)
        tps = [o for o in self.ex.orders if o["ordType"] == "limit"]
        self.assertEqual(sorted(o["instId"] for o in tps), self.opens(), "у каждой — свой тейк")
        sk = self.state()["last_skip"]
        self.assertEqual(sk["code"], "own_open")
        self.assertIn("у бота уже 3 позиции", sk["why"])
        self.assertEqual(self.state()["open"]["inst"], self.state()["opens"][0]["inst"], "open — первая (для прежней вкладки)")
        for o in self.state()["opens"]:
            self.assertEqual(o["margin_pct"], 5.0)

    def test_closed_one_frees_slot(self) -> None:
        """Одна из трёх закрылась тейком — запись сделки только её; следующий
        сигнал занимает освободившееся место."""
        tr = self.trader(self.sig(("BTC", "ETH", "SOL")))
        self.on()
        tr.step()
        self.assertEqual(len(self.opens()), 3)
        eth = next(o for o in self.ex.orders if o["ordType"] == "limit" and o["instId"] == "ETH-USDT-SWAP")
        eth["state"] = "filled"
        self.ex.pos = [p for p in self.ex.pos if p["instId"] != "ETH-USDT-SWAP"]
        self.now += 5 * MIN
        self.ex.history = [{"instId": "ETH-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "9", "closeAvgPx": eth["px"]}]
        tr.last_sync = 0
        tr.step()
        self.assertEqual(self.opens(), ["BTC-USDT-SWAP", "SOL-USDT-SWAP"])
        with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
            [t] = [json.loads(x) for x in f]
        self.assertEqual((t["inst"], t["why"]), ("ETH-USDT-SWAP", "тейк"))
        self.add(self.sig(("DOGE",), base=50))
        self.now += 5_000
        tr.step()
        self.assertEqual(self.opens(), ["BTC-USDT-SWAP", "DOGE-USDT-SWAP", "SOL-USDT-SWAP"])

    def test_same_inst_never_twice(self) -> None:
        """Своя позиция на бумаге держится дольше паузы (3 ч) — новый сигнал
        по ней (и в другую сторону) — «у бота уже позиция», а не ручная."""
        tr = self.trader(self.sig(("BTC",)))
        self.on()
        tr.step()
        self.now += 4 * 60 * MIN
        self.add([fill(60, "0xc", "BTC", -1, self.now - 2 * MIN, 50_000, 100_000),
                  fill(61, "0xd", "BTC", -1, self.now - MIN, 50_000, 100_000)])
        tr.last_sync = 0
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual(self.state()["last_skip"]["code"], "own_same")

    def test_owner_position_does_not_count(self) -> None:
        """Ручная позиция владельца — не своя: бот держит свои три рядом с ней."""
        self.ex.pos = [{"instId": "STX-USDT-SWAP", "pos": "5", "posSide": "net", "avgPx": "0.5"}]
        self.ex.history = []
        tr = self.trader(self.sig(("BTC", "ETH", "SOL")))
        self.on()
        tr.step()
        self.assertEqual(len(self.opens()), 3)

    def test_stop_closes_only_its_position(self) -> None:
        tr = self.trader(self.sig(("BTC", "ETH")))
        self.on()
        tr.step()
        self.ex.last["ETH-USDT-SWAP"] = 2_900.0
        for p in self.ex.pos:
            if p["instId"] == "ETH-USDT-SWAP":
                p["markPx"] = "2900"
        self.now += MIN
        tr.last_sync = 0
        tr.step()
        self.assertEqual(self.opens(), ["BTC-USDT-SWAP"])
        [ex] = [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtex")]
        self.assertEqual(ex["instId"], "ETH-USDT-SWAP")

    def test_restart_keeps_all_and_reads_old_single(self) -> None:
        tr = self.trader(self.sig(("BTC", "ETH", "SOL")))
        self.on()
        tr.step()
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(sorted(o["inst"] for o in tr2.st["opens"]), self.opens())
        st = self.state()
        old = {k: v for k, v in st.items() if k != "opens"}   # состояние прежней версии — одна open
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(old, f)
        tr3 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertEqual([o["inst"] for o in tr3.st["opens"]], [st["open"]["inst"]])
        dup = {**st, "opens": [st["opens"][0], st["opens"][0], "x"]}   # порча: повтор бумаги и мусор
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(dup, f)
        tr4 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(len(tr4.st["opens"]), 1)
        four = {**st, "opens": [*st["opens"], {**st["opens"][0], "inst": "DOGE-USDT-SWAP"}]}   # больше трёх — не бывает
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(four, f)
        tr5 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(len(tr5.st["opens"]), 3)
        # Позиций меньше в правилах (1), чем открыто прежними (3), — записи не выпадают.
        with mock.patch.object(lv, "MAX_OPEN", 1):
            tr6 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                            clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(len(tr6.st["opens"]), 3)

    def test_recorded_own_never_readopted(self) -> None:
        """Сверка после перезапуска: на счёте две свои записанные и ручная
        (проверена первой) — свои не принимаются заново (запись со стопом
        и китами не теряется), ручная остаётся ручной."""
        self.ex.pos = [{"instId": "STX-USDT-SWAP", "pos": "5", "posSide": "net", "avgPx": "0.5", "markPx": "0.5"}]
        tr = self.trader(self.sig(("BTC", "ETH")))
        self.on()
        tr.step()
        def key(o: dict) -> tuple:
            return o["stop"], sorted(o["wallets"]), o["in_id"], o.get("adopted", False)

        before = {o["inst"]: key(o) for o in self.state()["opens"]}
        self.assertEqual(len(before), 2)
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.now += MIN
        tr2.sync()
        self.assertEqual({o["inst"]: key(o) for o in tr2.st["opens"]}, before)

    def test_adopts_unrecorded_own_beside_recorded(self) -> None:
        """Две свои записаны, третья открыта нашим ордером, но запись потеряна
        (сбой) — сверка узнаёт её по метке и принимает третьей."""
        tr = self.trader(self.sig(("BTC", "ETH", "SOL")))
        self.on()
        tr.step()
        tr.st["opens"] = [o for o in tr.st["opens"] if o["inst"] != "SOL-USDT-SWAP"]
        tr.save()
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.now += MIN
        tr2.sync()
        self.assertEqual(sorted(o["inst"] for o in tr2.st["opens"]), ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"])
        self.assertTrue(tr2.st["opens"][-1]["adopted"])
        sol = tr2.st["opens"][-1]
        self.assertAlmostEqual(sol["stop"], sol["px"] * (1 - sol["side"] * 0.015),
                               msg="подхват без записи «входим» — со стопом 1,5 % от входа")


class SignTest(Base):
    def test_signature_and_headers(self) -> None:
        seen = {}

        def t(method, url, headers, body):
            seen.update(headers=headers, url=url, body=body)
            return {"code": "0", "data": [{"totalEq": "1"}]}

        okx = lv.Okx("K", "S", "P", True, t)
        okx.equity()
        h = seen["headers"]
        msg = h["OK-ACCESS-TIMESTAMP"] + "GET" + "/api/v5/account/balance"
        want = base64.b64encode(hmac.new(b"S", msg.encode(), hashlib.sha256).digest()).decode()
        self.assertEqual(h["OK-ACCESS-SIGN"], want)
        self.assertEqual((h["OK-ACCESS-KEY"], h["OK-ACCESS-PASSPHRASE"], h["x-simulated-trading"]), ("K", "P", "1"))
        self.assertRegex(h["OK-ACCESS-TIMESTAMP"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        # Тело POST подписывается тем же текстом, что уходит.
        okx.set_leverage("BTC-USDT-SWAP", 10)
        msg = seen["headers"]["OK-ACCESS-TIMESTAMP"] + "POST/api/v5/account/set-leverage" + seen["body"].decode()
        self.assertEqual(seen["headers"]["OK-ACCESS-SIGN"],
                         base64.b64encode(hmac.new(b"S", msg.encode(), hashlib.sha256).digest()).decode())

    def test_detect_finds_eea_address_for_european_key(self) -> None:
        """Ключ европейского аккаунта (OKX EEA): www отвечает 50119 «ключа нет»
        — бот пробует eea.okx.com и остаётся там; подпись — без адреса."""
        hosts = []

        def t(method, url, headers, body):
            hosts.append(urllib.parse.urlparse(url).netloc)
            if "eea." in url:
                return {"code": "0", "data": [{"posMode": "net_mode"}]}
            return {"code": "50119", "msg": "API key doesn't exist", "data": []}

        okx = lv.Okx("K", "S", "P", False, t)
        self.assertEqual(okx.detect(), "https://eea.okx.com")
        self.assertEqual(hosts, ["www.okx.com", "eea.okx.com"])
        hosts.clear()
        okx.detect("https://eea.okx.com")  # запомненный — первым, без лишних запросов
        self.assertEqual(hosts, ["eea.okx.com"])
        # Нигде нет — понятная причина; другая ошибка (IP) — сразу, без перебора.
        none = lv.Okx("K", "S", "P", False, lambda *_: {"code": "50119", "msg": "x", "data": []})
        with self.assertRaisesRegex(lv.OkxError, "не найден ни на одном адресе"):
            none.detect()
        calls = []
        ip = lv.Okx("K", "S", "P", False, lambda *a: calls.append(a) or {"code": "50110", "msg": "ip", "data": []})
        with self.assertRaisesRegex(lv.OkxError, "IP сервера"):
            ip.detect()
        self.assertEqual(len(calls), 1)

    def test_error_is_raised_with_reason(self) -> None:
        okx = lv.Okx("K", "S", "P", False, lambda *_: {"code": "1", "msg": "", "data": [{"sCode": "51008", "sMsg": "мало маржи"}]})
        with self.assertRaisesRegex(lv.OkxError, "51008: мало маржи"):
            okx.order({})


class TradeTest(Base):
    def test_two_whales_enter_with_owner_size_and_tp(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        [m] = self.market_orders()
        # 5 % от 20 000 $ × 10 = 10 000 $; контракт 0,01 BTC × 100 000 = 1 000 $ → 10 контрактов.
        self.assertEqual((m["instId"], m["side"], m["tdMode"], m["sz"]), ("BTC-USDT-SWAP", "buy", "cross", "10"))
        self.assertIn(("POST", "/api/v5/account/set-leverage", {"instId": "BTC-USDT-SWAP", "lever": "10", "mgnMode": "cross"}),
                      self.ex.calls)
        [tp] = [o for o in self.ex.orders if o["ordType"] == "limit"]
        self.assertEqual((tp["side"], tp["px"], tp["sz"], tp["reduceOnly"]), ("sell", "101500", "10", True))
        st = self.state()
        self.assertEqual((st["open"]["inst"], st["open"]["tp"]), ("BTC-USDT-SWAP", 101500.0))
        tr.sync()
        tr.save()
        self.assertEqual(set(self.state()["positions"][0]), {"instId", "upl"},
                         "во вкладку — только то, что она читает")

    def test_one_whale_or_small_whale_no_trade(self) -> None:
        """Сигнал — один кит (от 1000 $ за 10 минут): меньше 1000 $, сделка
        старше 10 минут или сильной стороны нет (поровну) — не входим."""
        for fills in ([fill(1, "0xa", "BTC", 1, self.now - MIN, 999, 100_000)],
                      [fill(1, "0xa", "BTC", 1, self.now - 15 * MIN, 900, 100_000),       # 1800 $, но не за 10 минут
                       fill(2, "0xa", "BTC", 1, self.now - MIN, 900, 100_000)],
                      [fill(1, "0xa", "BTC", 1, self.now - 11 * MIN, 50_000, 100_000)],
                      [fill(1, "0xa", "BTC", 1, self.now - 2 * MIN, 50_000, 100_000),     # поровну — сильной нет
                       fill(2, "0xb", "BTC", -1, self.now - MIN, 50_000, 100_000)]):
            self.ex = FakeOkx()
            tr = self.trader(fills)
            self.on()
            tr.step()
            self.assertEqual(self.market_orders(), [], fills)
            os.remove(self.db)

    def test_one_whale_enters_with_his_entry(self) -> None:
        """Один кит — сигнал (правило владельца 28.11.2026, вечер): две его
        сделки за 10 минут по 600 $ (вместе — кит, от 1000 $) — вход кита — их средняя;
        стоп — от неё."""
        rows = [fill(1, "0xa", "BTC", 1, self.now - 3 * MIN, 600, 100_000), fill(2, "0xa", "BTC", 1, self.now - MIN, 600, 100_000)]
        tr = self.trader(rows)
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["side"], "buy")
        op = self.state()["open"]
        self.assertEqual(op["wallets"], {"0xa": self.now - 3 * MIN})
        self.assertAlmostEqual(op["ref_px"], 100_000.0, places=6)
        self.assertAlmostEqual(op["stop"], 98_500.0, places=6)

    def test_switch_off_no_entry(self) -> None:
        tr = self.trader(self.whales())
        tr.step()
        self.assertEqual(self.market_orders(), [])

    def test_manual_position_same_5_percent(self) -> None:
        """Правило владельца: маржа всегда 5 %; ручная сделка на счёте (любого
        вида — здесь срочный фьючерс) входу не мешает и размер не меняет:
        20 000 $ × 5 % × 10 = 10 000 $ → 10 контрактов по 1 000 $."""
        self.ex.pos = [{"instId": "ETH-USDT-250328", "instType": "FUTURES", "pos": "-3", "posSide": "net", "avgPx": "3000"}]
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["instId"], m["sz"]), ("BTC-USDT-SWAP", "10"))
        [tp] = [o for o in self.ex.orders if o["ordType"] == "limit"]
        self.assertEqual(tp["sz"], "10")
        self.assertEqual(self.state()["open"]["margin_pct"], 5.0)
        self.assertTrue(any("маржа 5 %" in e for e in self.state()["events"]))
        # Запрос позиций — без фильтра по виду (все позиции счёта).
        q = [c[2] for c in self.ex.calls if c[1] == "/api/v5/account/positions"]
        self.assertTrue(q and all("instType" not in x for x in q))

    def test_no_manual_position_also_5_percent(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders()[0]["sz"], "10")
        self.assertEqual(self.state()["open"]["margin_pct"], 5.0)

    def test_same_instrument_as_manual_is_skipped(self) -> None:
        """Ручная позиция на той же бумаге: сделка бота смешалась бы с ней
        (в режиме net — вычлась бы), а тейк бота закрыл бы часть ручной."""
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "2", "posSide": "net", "avgPx": "90000", "markPx": "100000"}]
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertIn("уже ваша позиция", self.state()["last_skip"]["why"])

    def test_retaken_tp_is_only_bots_share(self) -> None:
        """Тейк сняли, а позиция на бумаге выросла (докупили руками): новый тейк
        — только на объём бота, не на всю позицию."""
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        for o in self.ex.orders:
            if o["ordType"] == "limit":
                o["state"] = "canceled"
        self.ex.pos[0]["pos"] = "25"
        self.now += 2 * MIN
        tr.last_sync = 0
        tr.step()
        live = [o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"]
        self.assertEqual([o["sz"] for o in live], ["10"])
    def test_chase_and_other_asset_and_stale(self) -> None:
        cases = [(100_400, "за ценой не гонимся"), (100_001, "за ценой не гонимся"), (110_000, "другой актив"),
                 (99_000, "кит в минусе"), (95_000, "кит в минусе"), (100_000, "")]
        for okx_px, why in cases:
            self.ex = FakeOkx()
            self.ex.last["BTC-USDT-SWAP"] = okx_px
            tr = self.trader(self.whales())
            self.on()
            tr.step()
            got = self.state().get("last_skip", {}).get("why", "")
            if why:
                self.assertEqual(self.market_orders(), [], okx_px)
                self.assertIn(why, got)
            else:
                self.assertEqual(len(self.market_orders()), 1, "ровно на входе кита — входим")
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))
        self.ex = FakeOkx()
        tr = self.trader(self.whales(ago=20))  # сигнал 20 минут назад — момент ушёл
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])

    def test_short_in_long_short_mode_and_pepe_scale(self) -> None:
        self.ex = FakeOkx("long_short_mode")
        tr = self.trader(self.whales("kPEPE", -1, px=0.01))  # kPEPE на Hyperliquid = 1000 PEPE
        self.on()
        tr.step()
        [m] = self.market_orders()
        # 10 000 $ / (10 000 000 PEPE × 0,00001 $) = 100 контрактов.
        self.assertEqual((m["instId"], m["side"], m["posSide"], m["sz"]), ("PEPE-USDT-SWAP", "sell", "short", "100"))
        [tp] = [o for o in self.ex.orders if o["ordType"] == "limit"]
        self.assertEqual((tp["side"], tp["posSide"], tp["px"]), ("buy", "short", "0.00000985"))
        self.assertNotIn("reduceOnly", tp)

    def test_close_records_trade_cancels_tp_then_pause_3h(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        tp_id = tr.st["open"]["tp_id"]
        # Тейк исполнился: позиции нет, в истории — закрытие по 101 000.
        self.now += 30 * MIN
        self.ex.pos = []
        self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "88.5",
                            "closeAvgPx": "101500", "fee": "-9", "fundingFee": "-2.5"}]
        tr.last_sync = 0
        tr.step()
        with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
            [t] = [json.loads(x) for x in f]
        self.assertEqual((t["why"], t["pnl"], t["side"], t["px_in"]), ("тейк", 88.5, 1, 100_000.0))
        self.assertIsNone(self.state()["open"])
        self.assertEqual(next(o for o in self.ex.orders if o["ordId"] == tp_id)["state"], "canceled")
        # Новые киты по той же бумаге через час — пауза 3 часа; по другой — можно было бы.
        self.now += 30 * MIN
        make_db(self.db + "2", [*self.whales()])
        tr.sig = lv.Signals(self.db + "2")
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertIn("3 часов", self.state()["last_skip"]["why"])

    def test_missing_tp_is_placed_again_and_stop_keeps_position(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        for o in self.ex.orders:
            if o["ordType"] == "limit":
                o["state"] = "canceled"   # кто-то снял тейк
        self.now += 2 * MIN
        self.on(False)                    # «Стоп»
        tr.last_sync = 0
        tr.step()
        live_tp = [o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"]
        self.assertEqual(len(live_tp), 1, "тейк поставлен заново")
        self.assertEqual(len(self.ex.pos), 1, "«Стоп» позицию не закрывает")
        self.assertFalse(any(c[1] == "/api/v5/trade/close-position" for c in self.ex.calls))

    def test_secrets_never_in_files(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        for name in os.listdir(os.path.join(self.dir, "live")):
            with open(os.path.join(self.dir, "live", name), encoding="utf-8") as f:
                text = f.read()
            self.assertNotIn("SECRET-very-private", text, name)
            self.assertNotIn("PASS-x", text, name)

    def test_no_keys_is_a_clear_error(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("OKX_")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdout"):
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 1)
        self.assertIn("нет ключа OKX", self.state()["error"])


class SignalsTest(Base):
    def test_future_fills_ignored_until_their_time(self) -> None:
        make_db(self.db, [fill(1, "0xa", "BTC", 1, self.now + 10 * MIN, 50_000, 100_000),
                          fill(2, "0xb", "BTC", 1, self.now + 11 * MIN, 50_000, 100_000)])
        sig = lv.Signals(self.db)
        self.assertEqual(sig.poll(self.now), [])
        self.assertEqual([s["wallet"] for s in sig.poll(self.now + 12 * MIN)], ["0xa", "0xb"], "каждый кит — сигнал")

    def test_window_drops_whales_older_than_two_hours(self) -> None:
        """Сильная сторона — за 2 часа: шорт-кит 3 часа назад в объём уже не
        входит; вход кита — средняя его сделок за 10 минут (600 $ по 100 000 и
        600 $ по 101 000 — 100 497,5); 900 $ — не кит."""
        make_db(self.db, [fill(1, "0xs", "BTC", -1, self.now - 3 * 60 * MIN, 9_000_000, 100_000),
                          fill(2, "0xa", "BTC", 1, self.now - 2 * MIN, 600, 100_000),
                          fill(3, "0xa", "BTC", 1, self.now - MIN, 600, 101_000),
                          fill(4, "0xc", "BTC", 1, self.now - MIN, 900, 100_000)])
        sig = lv.Signals(self.db)
        [s] = sig.poll(self.now)
        self.assertEqual((s["wallet"], s["usd_against"], s["usd"]), ("0xa", 0.0, 1200.0))
        self.assertAlmostEqual(s["ref_px"], 1200 / (600 / 100_000 + 600 / 101_000), places=6)

    def test_signal_volume_only_last_two_hours(self) -> None:
        """Объём китов в сигнале — за 2 часа до его сделки: кит той же стороны
        3 часа назад уже не в нём."""
        sig = lv.Signals(self.db)
        self.assertEqual(len(sig.feed([fill(1, "0xs", "BTC", 1, self.now - 3 * 60 * MIN, 9_000_000, 100_000)])), 1)
        [s] = sig.feed([fill(2, "0xa", "BTC", 1, self.now, 3600, 100_000)])
        self.assertEqual((s["usd"], s["whales"]), (3600.0, 1))

class OrderTypeTest(Base):
    def test_entry_market_ioc_exit_limit_at_tp(self) -> None:
        """Правило владельца (27.11.2026): вход — по рынку ордером IOC с границей
        «средняя цена китов» (не гонимся за ценой); выход — лимитом по цене
        тейка; по рынку бот закрывает только стоп и вслед за китом в убытке."""
        for mode, side in (("net_mode", 1), ("long_short_mode", -1)):
            self.ex = FakeOkx(mode)
            tr = self.trader(self.whales(side=side))
            self.on()
            tr.step()
            opening = "buy" if side > 0 else "sell"
            entries = [o for o in self.ex.orders if o["side"] == opening]
            exits = [o for o in self.ex.orders if o["side"] != opening]
            self.assertEqual([o["ordType"] for o in entries], ["ioc"], mode)
            self.assertEqual(entries[0]["px"], "100000", "граница — средняя цена китов")
            self.assertEqual([o["ordType"] for o in exits], ["limit"], mode)
            self.assertEqual(float(exits[0]["px"]), tr.st["open"]["tp"])
            self.assertAlmostEqual(tr.st["open"]["tp"] / tr.st["open"]["px"], 1 + side * lv.TP)
            self.assertFalse(any(c[1] in ("/api/v5/trade/close-position", "/api/v5/trade/order-algo") for c in self.ex.calls))
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))


class WhaleExitTest(Base):
    """Выхода вслед за китом нет (правило владельца 28.11.2026): убыток кита
    сигнала — не повод ни закрывать позицию, ни не входить. Механика выхода
    по рынку (только свой объём, повтор при сбое, потерянный ответ) — общая,
    проверяется на стопе: цена 98 500 — стоп лонга от 100 000."""

    def enter(self, mode: str = "net_mode", side: int = 1) -> lv.Trader:
        self.ex = FakeOkx(mode)
        tr = self.trader(self.whales(side=side))
        self.on()
        tr.step()
        self.assertEqual(sorted(tr.st["open"]["wallets"]), ["0xb"], "кит сигнала — последний")
        return tr

    def trades(self) -> list[dict]:
        path = os.path.join(self.dir, "live", "trades.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def stop_price(self) -> None:
        self.ex.last["BTC-USDT-SWAP"] = 98_500.0
        for pos in self.ex.pos:
            pos["markPx"] = "98500"

    def test_whale_loss_liquidation_flip_is_no_exit(self) -> None:
        for code, d in ((3, ""), (6, "Liquidated Isolated Long"), (5, "Long > Short")):
            tr = self.enter()
            self.now += 20 * MIN
            close_fill(self.db, 50, "0xb", "BTC", code, self.now - MIN, -500.0, d)   # кит сигнала; WHALE_EXIT выкл.
            for _ in range(3):
                tr.last_sync = 0
                self.now += MIN
                tr.step()
            self.assertIsNotNone(self.state()["open"], code)
            self.assertEqual(len(self.market_orders()), 1, "только вход")
            self.assertEqual(len([o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"]), 1, "тейк стоит")
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_whale_already_lost_before_entry_still_enters(self) -> None:
        """Фильтра «кит уже вышел в убыток» нет: убыток толпы — наш плюс."""
        make_db(self.db, self.whales())
        close_fill(self.db, 50, "0xa", "BTC", 3, self.now - MIN, -80.0)
        okx = lv.Okx("K", "S", "P", False, self.ex)
        tr = lv.Trader(okx, lv.Signals(self.db), self.dir, clock=lambda: self.now, log=self.logs.append)
        self.on()
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertFalse(hasattr(lv.Signals, "whale_loss"))
        self.assertFalse(hasattr(lv.Signals, "wallets_at"))

    def test_failed_close_keeps_trying_and_never_replaces_tp(self) -> None:
        tr = self.enter()
        self.now += 20 * MIN
        self.stop_price()
        real = tr.okx.order
        tries = []

        def order(body):
            if body["ordType"] == "market":
                tries.append(body)
                raise lv.OkxError("50001", "сервис занят")
            return real(body)

        tr.okx.order = order  # type: ignore[method-assign]
        tr.last_sync = 0
        tr.step()
        self.assertIn("exit", self.state()["open"])
        self.assertTrue(any("не вышло" in e for e in self.state()["events"]))
        for _ in range(3):      # 15-секундные сверки: тейк не ставится заново, ордер — не чаще раза в минуту
            self.now += 15_000
            tr.last_sync = 0
            tr.step()
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"], [])
        self.assertEqual(len(tries), 1, "повтор — не чаще раза в минуту")
        tr.okx.order = real  # type: ignore[method-assign]
        self.now += 60_000
        tr.last_sync = 0
        tr.step()
        self.assertIsNone(self.state()["open"])
        self.assertEqual(self.trades()[-1]["why"], "стоп")

    def test_close_only_bots_share_when_owner_added(self) -> None:
        """Владелец докупил руками на той же бумаге (позиция 25, у бота 10):
        по стопу закрываются только 10 бота."""
        tr = self.enter()
        self.ex.pos[0]["pos"] = "25"
        self.now += 20 * MIN
        self.stop_price()
        tr.last_sync = 0
        tr.step()
        [ex] = [o for o in self.ex.orders if o["ordType"] == "market" and o["side"] == "sell"]
        self.assertEqual(ex["sz"], "10")
        self.assertEqual(self.ex.pos[0]["pos"], "15.0", "ручная часть осталась")
        for _ in range(2):  # ручную часть бот своей не принимает (вход этой сделки уже закрыт)
            self.now += 2 * MIN
            tr.last_sync = 0
            tr._checked.clear()
            tr.step()
        self.assertIsNone(self.state()["open"])
        self.assertEqual(len(self.trades()), 1)

    def test_lost_reply_on_exit_does_not_close_owner_part(self) -> None:
        """Ордер выхода исполнился, а ответ не дошёл (ошибка шлюза); владелец
        докупил руками (25, у бота 10). Повтор через минуту находит ордер по
        метке и не закрывает ещё 10 — из ручной части."""
        tr = self.enter()
        self.ex.pos[0]["pos"] = "25"
        self.now += 20 * MIN
        self.stop_price()
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["clOrdId"].startswith("wtex"):
                raise lv.OkxError("502", "HTTP")
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        tr.last_sync = 0
        tr.step()
        self.assertEqual(self.ex.pos[0]["pos"], "15.0")
        for _ in range(3):
            self.now += 61_000
            tr.last_sync = 0
            tr.step()
        exits = [o for o in self.ex.orders if o["ordType"] == "market" and o["side"] == "sell"]
        self.assertEqual(len(exits), 1, "второго ордера выхода нет")
        self.assertEqual(self.ex.pos[0]["pos"], "15.0", "ручная часть цела")
        self.assertIsNone(self.state()["open"])
        self.assertEqual(self.trades()[-1]["why"], "стоп")

    def test_adopted_after_crash_keeps_whales(self) -> None:
        """Служба упала между входом и записью: принятая позиция помнит китов
        сигнала (из записи «входим») — для рейтинга."""
        tr = self.trader(self.whales())
        self.on()
        tr.okx.get_order = mock.Mock(side_effect=OSError("обрыв"))  # type: ignore[method-assign]
        with self.assertRaises(OSError):
            tr.step()
        tr = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                       clock=lambda: self.now, log=self.logs.append)
        tr.sync()  # первая сверка шага после перезапуска
        tr.save()
        self.assertEqual(sorted(self.state()["open"]["wallets"]), ["0xb"])


class SignalMomentTest(Base):
    """Ревизия: момент сигнала — сделка кита, и на момент входа китов от 2."""

    def test_small_trade_does_not_refresh_old_whales(self) -> None:
        """Киты вошли час назад (сигнал давний), сейчас кто-то купил на 400 $ —
        это не свежий сигнал. Раньше бот входил по такой сделке."""
        fills = [*self.whales(ago=60), fill(9, "0xdust", "BTC", 1, self.now - MIN, 400, 100_000)]
        tr = self.trader(fills)
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])

    def test_whale_count_rechecked_at_decision(self) -> None:
        """Сильная сторона — на момент решения: кит в лонг, против — шорты
        крупнее, но они вышли из окна 2 часов к следующему опросу — входим."""
        rows = [fill(1, "0xs", "BTC", -1, self.now - 119 * MIN, 900_000, 100_000),
                fill(2, "0xa", "BTC", 1, self.now - MIN, 50_000, 100_000)]
        tr = self.trader(rows)
        self.on()
        tr.step()
        self.assertEqual(self.state()["last_skip"]["code"], "bigger_against")
        self.now += 2 * MIN
        tr.last_sync = 0
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)

class BiggerSideTest(Base):
    """Правило владельца «входим с крупными»: лонг BTC запустили мелкие киты
    (~42 тыс. $), а за те же 2 часа против них открыли шорты на 1,41 млн $ —
    бот вошёл в лонг. Теперь: против сигнала киты крупнее — в слабую сторону
    не входим; крупных от 2 — входим с ними."""

    def shorts(self, n: int = 2, usd: float = 7_000_000, ago: int = 40) -> list[tuple]:
        return [fill(100 + i, f"0xbig{i}", "BTC", -1, self.now - (ago + i) * MIN, usd, 100_000) for i in range(n)]

    def test_small_longs_against_big_shorts_bot_goes_short(self) -> None:
        """Мелкие лонги против крупных шортов — с китом слабой стороны не
        входим; свежий кит в шорт (сильная сторона) — входим с ним, от его
        входа."""
        tr = self.trader(self.shorts() + self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        con = sqlite3.connect(self.db)
        con.execute(INS, fill(200, "0xbig9", "BTC", -1, self.now - MIN, 5_000, 100_000))
        con.commit()
        con.close()
        self.now += 5_000
        tr.last_sync = 0
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["side"], "sell", "вошли с сильной стороной — в шорт")
        op = self.state()["open"]
        self.assertEqual((op["side"], sorted(op["wallets"])), (-1, ["0xbig9"]))
        self.assertEqual((op["usd"], op["usd_against"]), (14_005_000.0, 100_000.0))

    def test_one_big_short_blocks_long_but_is_no_signal(self) -> None:
        tr = self.trader(self.shorts(n=1) + self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        sk = self.state()["last_skip"]
        self.assertEqual(sk["code"], "bigger_against")
        self.assertIn("шорты: 7 000 000 $ против 100 000 $", sk["why"])

    def test_smaller_against_does_not_block(self) -> None:
        tr = self.trader(self.shorts(n=2, usd=20_000) + self.whales())
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["side"], "buy")
        self.assertEqual(self.state()["open"]["usd_against"], 40_000.0)

    def test_equal_sides_no_entry(self) -> None:
        """Поровну — непонятно, кто сильнее: не входим ни в одну сторону."""
        tr = self.trader(self.shorts(n=2, usd=50_000) + self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])

    def test_against_older_than_two_hours_ignored(self) -> None:
        """Против — за 2 часа до «сейчас»: шорты, прочитанные прошлым опросом,
        через 25 минут (им уже 125 минут) не в счёт, хотя от строки сигнала
        (10 минут назад) они ещё в пределах 2 часов."""
        tr = self.trader(self.shorts(ago=100))
        self.on()
        tr.step()                      # шорты в окне; их сигнал давний — не входим
        self.assertEqual(self.market_orders(), [])
        self.now += 25 * MIN
        con = sqlite3.connect(self.db)
        con.executemany(INS, self.whales(ago=10))
        con.commit()
        con.close()
        tr.last_sync = 0
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["side"], "buy")
        os.remove(self.db)
        os.remove(os.path.join(self.dir, "live", "state.json"))
        self.ex = FakeOkx()
        tr = self.trader(self.shorts(ago=130) + self.whales())
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["side"], "buy")

    def test_whale_from_1000_exactly(self) -> None:
        """Кит — кошелёк от 1000 $ (правило владельца 28.11.2026, вечер;
        пробовали 3000 $ и 500 $): двое по 1000 $ — сигнал; по 999 $ — не киты."""
        for usd, enters in ((1000, True), (999, False)):
            self.ex = FakeOkx()
            tr = self.trader(self.whales(usd=usd))
            self.on()
            tr.step()
            self.assertEqual(len(self.market_orders()), int(enters), usd)
            os.remove(self.db)
            if os.path.exists(os.path.join(self.dir, "live", "state.json")):
                os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_small_against_wallets_under_1000_do_not_count(self) -> None:
        """Против — только киты (кошелёк от 1000 $): мелочь против не мешает."""
        crumbs = [fill(200 + i, f"0xc{i}", "BTC", -1, self.now - 30 * MIN + i, 900, 100_000) for i in range(50)]
        tr = self.trader(crumbs + self.whales())
        self.on()
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual(self.state()["open"]["usd_against"], 0.0)


class EntryOrderTest(Base):
    """Вход — по рынку ордером IOC с границей «средняя китов ±0,3 %»: исполнен
    — позиция; висит дольше минуты — снять остаток, исполненная часть —
    позиция, ничего — входа нет; цена ушла за границу — входа нет."""

    def pending(self, side: int = 1) -> lv.Trader:
        self.ex.hold = True
        tr = self.trader(self.whales(side=side))
        self.on()
        tr.step()
        self.assertEqual(self.state()["opens"], [])
        self.assertIn("entering", self.state())
        return tr

    def entry(self) -> dict:
        return next(o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtin"))

    def sync(self, tr: lv.Trader, minutes: int) -> None:
        self.now += minutes * MIN
        tr.last_sync = 0
        tr.step()

    def test_ioc_bound_is_whales_price_plus_chase_on_tick(self) -> None:
        """Вход — по рынку, но не хуже средней цены китов ± CHASE (здесь 0,3 %;
        граница на шаге цены 0,7 — внутрь): лонг — 100 300 вниз (100 299,5),
        шорт — 99 700 вверх (99 700,3). Исполнение — по цене сделки (лучше границы)."""
        for side, want in ((1, "100299.5"), (-1, "99700.3")):
            self.ex = FakeOkx()
            self.ex.instr["BTC-USDT-SWAP"]["tickSz"] = "0.7"
            tr = self.trader(self.whales(side=side))
            self.on()
            with mock.patch.object(lv, "CHASE", 0.003):
                tr.step()
            e = self.entry()
            self.assertEqual((e["ordType"], e["px"], e["side"]), ("ioc", want, "buy" if side > 0 else "sell"))
            self.assertAlmostEqual(self.state()["opens"][0]["px"], 100_000.0)
            self.assertTrue(any("по рынку" in x and f"не хуже {want}" in x for x in self.state()["events"]))
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_waits_then_fills(self) -> None:
        """Пока ордер входа висит — позиции нет, второй вход не идёт («по
        одному»); исполнился — позиция, тейк от цены исполнения."""
        tr = self.pending()
        con = sqlite3.connect(self.db)
        con.executemany(INS, [fill(10, "0xc", "STX", 1, self.now - 2 * MIN, 50_000, 0.5),
                              fill(11, "0xd", "STX", 1, self.now - MIN, 50_000, 0.5)])
        con.commit()
        con.close()
        self.sync(tr, 0)
        self.assertEqual(self.state()["last_skip"]["code"], "entering")
        self.assertEqual(len([o for o in self.ex.orders if o["ordType"] == "ioc"]), 1)
        self.entry().update(state="filled", accFillSz="10", avgPx="100000", fillTime=str(T0))
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "10", "posSide": "net", "avgPx": "100000", "markPx": "100000"}]
        self.sync(tr, 0)
        # Вход BTC подтверждён; сигнал STX ждал (свеж 15 минут) — теперь
        # входит и он (раньше терялся на «entering»).
        [op] = [o for o in self.state()["opens"] if o["inst"] == "BTC-USDT-SWAP"]
        self.assertEqual((op["size"], op["px"], op["tp"]), (10.0, 100_000.0, 101_500.0))
        self.assertEqual(sorted(o["instId"] for o in self.ex.orders if o["ordType"] == "ioc"), ["BTC-USDT-SWAP", "STX-USDT-SWAP"])
        self.assertIn("101500", [o["px"] for o in self.ex.orders if o["ordType"] == "limit"])

    def test_timeout_keeps_filled_part(self) -> None:
        """Исполнилось 6 из 10, минута прошла — остаток снят, позиция — 6,
        тейк — на 6."""
        tr = self.pending()
        self.entry().update(state="partially_filled", accFillSz="6", avgPx="100000")
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "6", "posSide": "net", "avgPx": "100000", "markPx": "100000"}]
        self.sync(tr, 0)
        self.assertEqual(self.state()["opens"], [], "время не вышло — ждём")
        self.sync(tr, 2)
        self.assertEqual(self.entry()["state"], "canceled", "остаток снят")
        [op] = self.state()["opens"]
        self.assertEqual(op["size"], 6.0)
        self.assertEqual([o["sz"] for o in self.ex.orders if o["ordType"] == "limit"], ["6"])

    def test_timeout_without_fill_is_no_entry(self) -> None:
        tr = self.pending()
        self.sync(tr, 6)
        self.assertEqual(self.entry()["state"], "canceled")
        st = self.state()
        self.assertEqual(st["opens"], [])
        self.assertNotIn("entering", st)
        self.assertTrue(any("ордер входа не исполнился" in x for x in st["events"]))
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [], "тейка без позиции нет")
        self.assertEqual(st.get("blocked", {}), {}, "бумага не исключена")

    def test_whales_average_with_float_noise_enters(self) -> None:
        """Средняя цена китов — дробь: 12 345 $ и 50 000 $ по 100 000 дают
        99 999,99999999999. Цена рынка ровно 100 000 — не «хуже китов»
        (допуск PX_EPS): вход, граница ордера — 100 000."""
        fills = [fill(1, "0xa", "BTC", 1, self.now - 6 * MIN, 12_345, 100_000),
                 fill(2, "0xb", "BTC", 1, self.now - 5 * MIN, 50_000, 100_000)]
        tr = self.trader(fills)
        self.on()
        tr.step()
        self.assertEqual(self.entry()["px"], "100000")
        self.assertEqual(len(self.state()["opens"]), 1)

    def test_zero_chase_bound_rounds_inward(self) -> None:
        """CHASE = 0 (правило 27.11.2026): граница — ровно средняя цена китов, на
        шаге цены внутрь: лонг — 99 999,9, шорт — 100 000,6 при шаге 0,7. Цена
        рынка ровно на цене китов — хуже границы: IOC не исполнился, входа нет."""
        for side, want in ((1, "99999.9"), (-1, "100000.6")):
            self.ex = FakeOkx()
            self.ex.instr["BTC-USDT-SWAP"]["tickSz"] = "0.7"
            tr = self.trader(self.whales(side=side))
            self.on()
            tr.step()
            e = self.entry()
            self.assertEqual((e["ordType"], e["px"]), ("ioc", want))
            st = self.state()
            self.assertEqual((st["opens"], st["last_skip"]["code"]), ([], "limit_miss"))
            self.assertTrue(any(f"не хуже {want} (вход в полосе «вход кита … +0 %»; маржа" in x for x in st["events"]))
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_price_ran_past_bound_is_a_miss(self) -> None:
        """Пока шёл ордер, цена ушла дальше 0,3 % от китов — IOC не исполнился
        (биржа сняла сразу): пропуск «limit_miss» в том же шаге, за ценой не
        гонимся."""
        tr = self.trader(self.whales())
        self.on()
        real = tr.okx.order

        def order(body):
            if body["ordType"] == "ioc":
                self.ex.last["BTC-USDT-SWAP"] = 100_400.0
            return real(body)

        tr.okx.order = order  # type: ignore[method-assign]
        tr.step()
        st = self.state()
        self.assertEqual((st["opens"], st["last_skip"]["code"]), ([], "limit_miss"))
        self.assertIn("цена ушла — вход только в полосе «вход кита … +0 %», не исполнился", st["last_skip"]["why"])
        self.assertNotIn("entering", st)
        self.assertEqual(self.ex.pos, [], "позиции нет")

    def test_never_more_than_ordered_and_garbage_price(self) -> None:
        tr = self.pending()
        self.entry().update(state="filled", accFillSz="1000", avgPx=str(10**20))   # порча ответа
        self.sync(tr, 1)
        [op] = self.state()["opens"]
        self.assertEqual((op["size"], op["px"]), (10.0, 100_000.0), "не больше заказанного; цена — сделки на решении")

    def test_whale_loss_while_waiting_does_not_cancel(self) -> None:
        """Пока ордер входа висел, кит сигнала закрылся в убытке — не повод
        снимать ордер (выхода и фильтра по киту нет): снимается только по
        времени."""
        tr = self.pending()
        close_fill(self.db, 50, "0xa", "BTC", 3, self.now - MIN // 2, -120.0)
        self.sync(tr, 0)
        self.assertEqual(self.entry()["state"], "live")
        self.assertIn("entering", self.state())

    def test_check_error_waits(self) -> None:
        """Проверка ордера входа — отказ OKX: запись остаётся, повтор на сверке."""
        tr = self.pending()
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("50011", "часто")):
            self.sync(tr, 1)
        self.assertIn("entering", self.state())
        self.assertTrue(any("ордер входа не проверен" in x for x in self.state()["events"]))
        self.entry().update(state="filled", accFillSz="10", avgPx="100000")
        self.sync(tr, 1)
        self.assertEqual(len(self.state()["opens"]), 1)

    def test_order_never_found_dropped_after_10_minutes(self) -> None:
        """Ордера входа нет (не дошёл до биржи; OKX 51603 «ордера нет» — то же):
        ждём 10 минут, потом запись снята."""
        for gone in ("clear", "51603"):
            tr = self.pending()
            if gone == "clear":
                self.ex.orders.clear()
                self.sync(tr, 9)
            else:
                with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "Order does not exist")):
                    self.sync(tr, 9)
            self.assertIn("entering", self.state(), gone)
            with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "Order does not exist")):
                self.sync(tr, 2)
            self.assertNotIn("entering", self.state(), gone)
            self.assertFalse(any("ордер входа не проверен" in x for x in self.state()["events"]), gone)
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))
            self.ex = FakeOkx()

class StopTest(Base):
    """Стоп — 3 % от цены входа (правило владельца 27.11.2026): лонг — ниже,
    шорт — выше; уровни на него не влияют. Стоп — на входе и не меняется.
    Цена дошла — снять тейк и закрыть по рынку только на закрытие; усреднения
    нет. Цена входа 100 000: лонг — стоп 98 500, шорт — 101 500 (1,5 %)."""

    trades = WhaleExitTest.trades
    STOPS: ClassVar[dict[int, float]] = {1: 98_500.0, -1: 101_500.0}

    def enter(self, mode: str = "net_mode", side: int = 1) -> lv.Trader:
        self.ex = FakeOkx(mode)
        tr = self.trader(self.whales(side=side))
        self.on()
        tr.step()
        self.assertIsNotNone(tr.st["open"])
        return tr

    def price(self, px: float) -> None:
        self.ex.last["BTC-USDT-SWAP"] = px
        for p in self.ex.pos:
            p["markPx"] = str(px)

    def sync(self, tr: lv.Trader) -> None:
        self.now += MIN
        tr.last_sync = 0
        tr.step()

    def exits(self) -> list[dict]:
        return [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtex")]

    def test_stop_beyond_level_closes_by_market(self) -> None:
        for mode, side in (("net_mode", 1), ("long_short_mode", -1)):
            tr = self.enter(mode, side)
            self.assertAlmostEqual(self.state()["open"]["stop"], self.STOPS[side])
            self.price(self.STOPS[side] + side * 10)             # не дошла — сидим
            self.sync(tr)
            self.assertEqual(self.exits(), [], mode)
            self.price(self.STOPS[side])                          # дошла ровно до стопа — выходим
            self.sync(tr)
            [ex] = self.exits()
            self.assertEqual((ex["ordType"], ex["side"], ex["sz"]), ("market", "sell" if side > 0 else "buy", "10"), mode)
            if mode == "net_mode":
                self.assertTrue(ex["reduceOnly"], "только закрытие")
            else:
                self.assertEqual(ex["posSide"], "short")
            self.assertEqual(self.ex.pos, [], "позиции нет")
            self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"], [], "тейк снят")
            [t] = self.trades()
            self.assertEqual(t["why"], "стоп")
            want = f"дошла до стопа {self.STOPS[side]:.6g} ({'ниже' if side > 0 else 'выше'} входа 100000)"
            self.assertTrue(any("стоп: цена" in e and want in e for e in self.state()["events"]))
            self.assertEqual(len(self.market_orders()), 2, "вход и выход — второго входа и доливки нет")
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))
            os.remove(os.path.join(self.dir, "live", "trades.jsonl"))

    def test_stop_from_decision_price(self) -> None:
        """Стоп — от цены решения (100 000 → 98 500; правило владельца
        28.11.2026, вариант 1), тейк — от цены исполнения (99 800 → 101 297)."""
        self.ex = FakeOkx()
        tr = self.trader(self.whales())
        real = tr.okx.order

        def order(body):
            if body["ordType"] == "ioc":
                self.ex.last["BTC-USDT-SWAP"] = 99_800.0   # исполнилось лучше цены решения
            return real(body)

        tr.okx.order = order  # type: ignore[method-assign]
        self.on()
        tr.step()
        op = self.state()["open"]
        self.assertEqual(op["px"], 99_800.0)
        self.assertAlmostEqual(op["stop"], 98_500.0)
        self.assertAlmostEqual(op["tp"], 101_297.0)

    def test_stop_fixed_at_entry(self) -> None:
        """Стоп ставится на входе и не меняется: 96 900 — за ним."""
        tr = self.enter()
        self.price(96_900.0)
        self.sync(tr)
        self.assertEqual(self.trades()[0]["why"], "стоп")

    def test_no_levels_stop_at_cap_and_no_averaging(self) -> None:
        """Стоп — 1,5 % от входа; до него — сидим, без доливки."""
        tr = self.enter()
        self.assertAlmostEqual(self.state()["open"]["stop"], 98_500.0)
        for px in (98_600.0, 100_300.0, 98_501.0):
            self.price(px)
            self.sync(tr)
        self.assertEqual(self.exits(), [])
        self.assertEqual(len(self.market_orders()), 1, "усреднения нет — только вход")
        self.price(98_500.0)
        self.sync(tr)
        self.assertEqual(self.trades()[0]["why"], "стоп")

    def test_fixed_stop_rule(self) -> None:
        fs = lv.core.fixed_stop
        self.assertAlmostEqual(fs(100.0, 1), 98.5)
        self.assertAlmostEqual(fs(100.0, -1), 101.5)
        self.assertAlmostEqual(fs(100.0, 1, 0.05), 95.0)
        for px in (0.0, -1.0, float("nan"), float("inf")):
            self.assertEqual(fs(px, 1), 0.0, px)

    def test_stop_works_when_stopped_and_without_whales(self) -> None:
        """«Стоп» во вкладке — новых входов нет, но стоп открытой позиции
        работает; и у позиции без записи китов."""
        tr = self.enter()
        tr.st["open"]["wallets"] = {}
        self.on(False)
        self.price(97_000.0)
        self.sync(tr)
        [t] = self.trades()
        self.assertEqual(t["why"], "стоп")

    def test_record_without_stop_gets_rule_stop(self) -> None:
        """Позиция прежней версии — стопа в записи нет (0): позиции без
        стопа не бывает — стоп по правилу, 1,5 % от цены входа (раньше такая
        позиция не закрывалась ни при каком убытке). Цена не дошла — не стоп."""
        for mode, side in (("net_mode", 1), ("long_short_mode", -1)):
            tr = self.enter(mode, side)
            tr.st["open"]["stop"] = 0.0
            self.price(100_000.0 - side * 1_000)
            self.sync(tr)
            self.assertEqual(self.exits(), [], mode)
            self.price(100_000.0 - side * 1_500)
            self.sync(tr)
            self.assertEqual([o["ordType"] for o in self.exits()], ["market"], mode)
            self.assertEqual(self.trades()[-1]["why"], "стоп", mode)
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))
            os.remove(os.path.join(self.dir, "live", "trades.jsonl"))

    def test_corrupt_record_zero_stop_and_price_is_not_stop(self) -> None:
        """Запись испорчена в памяти (стоп и цена входа 0): у шорта «цена выше
        нуля» — не стоп, позицию не закрываем."""
        tr = self.enter("long_short_mode", -1)
        tr.st["open"].update(stop=0.0, px=0.0)
        self.price(100_000.0)
        self.sync(tr)
        self.assertEqual(self.exits(), [])

    def test_old_record_without_stop_loaded_with_stop(self) -> None:
        """Состояние прежней версии без стопа — при загрузке стоп по правилу
        (виден и во вкладке)."""
        tr = self.enter()
        tr.st["open"]["stop"] = 0.0
        tr.save()
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertAlmostEqual(tr2.st["opens"][0]["stop"], 98_500.0)

    def test_mark_beyond_stop_needs_ticker(self) -> None:
        """Цена позиции за стопом (порча ответа: 1 $), а тикер — нет: не
        закрываем; тикер тоже за стопом — стоп."""
        tr = self.enter()
        for p in self.ex.pos:
            p["markPx"] = "1"
        self.sync(tr)
        self.assertEqual(self.exits(), [])
        self.assertIsNotNone(self.state()["open"])
        self.ex.last["BTC-USDT-SWAP"] = 96_900.0
        self.sync(tr)
        self.assertEqual(self.trades()[0]["why"], "стоп")
        self.assertTrue(any("стоп: цена 1 дошла" in e for e in self.state()["events"]))

    def test_mark_missing_uses_ticker(self) -> None:
        tr = self.enter()
        self.ex.last["BTC-USDT-SWAP"] = 96_900.0
        for p in self.ex.pos:
            p["markPx"] = ""
        self.sync(tr)
        self.assertEqual(self.trades()[0]["why"], "стоп")
        self.assertTrue(any("стоп: цена 96900 дошла до стопа" in e for e in self.state()["events"]))

    def test_exit_near_tp_is_not_tp(self) -> None:
        """Пометка «тейк» — только по цене тейка (лимит исполняется ровно по
        ней): выход по рынку вслед за китом на 0,15 % ниже тейка — не тейк."""
        tr = self.enter()
        op = tr.st["open"]
        self.assertEqual(op["tp"], 101_500.0)
        op["exit"] = {"kind": "whale", "why": "кит"}
        tr._record_close(dict(op), {"closeAvgPx": "101350", "realizedPnl": "8", "uTime": str(self.now)})
        tr._record_close(dict(op), {"closeAvgPx": "101500", "realizedPnl": "9", "uTime": str(self.now)})
        self.assertEqual([t["why"] for t in self.trades()], ["кит вышел", "тейк"])

    def test_stop_survives_crash_between_order_and_record(self) -> None:
        """Стоп — и в записи «входим»: служба упала после ордера — принятая
        сверкой позиция со стопом."""
        tr = self.trader(self.whales())
        self.on()
        real = tr.okx.order

        def order_then_crash(body):
            real(body)
            if body["ordType"] == "ioc":
                raise SystemExit("упала")
            return ""

        tr.okx.order = order_then_crash  # type: ignore[method-assign]
        with self.assertRaises(SystemExit):
            tr.step()
        self.assertAlmostEqual(self.state()["entering"]["stop"], self.STOPS[1])
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        tr2.sync()
        tr2.save()
        self.assertAlmostEqual(self.state()["open"]["stop"], self.STOPS[1])

class DefaultsTest(Base):
    """Так в коде службы (стратегия владельца 28.11.2026, вечер — «1 кит,
    сильная сторона»); сценарии тестов ставят свои значения сами."""

    def test_default_rules_in_code(self) -> None:
        import ast
        with open(lv.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = ("CHASE", "TP", "SIGNAL_MS", "WINDOW_MS", "MIN_WHALE_USD", "MAX_OPEN", "COIN_PAUSE_MS",
                 "LEADERS_ONLY", "FILTERS", "WHALE_EXIT", "MAX_SLIP", "COPY", "COPY_MAX_MARGIN", "COPY_MIN_STEP", "LEVERAGE",
                 "COPY_POLL_SEC")
        got = {x.id: ast.literal_eval(n.value) if isinstance(n.value, ast.Constant) else ast.unparse(n.value)
               for n in tree.body if isinstance(n, ast.Assign) for x in n.targets if isinstance(x, ast.Name) and x.id in names}
        self.assertEqual(got, {"CHASE": 0.008, "TP": 0.0, "SIGNAL_MS": "10 * 60000", "WINDOW_MS": "2 * 3600000",
                               "MIN_WHALE_USD": 1000, "MAX_OPEN": 1, "COIN_PAUSE_MS": "3 * 3600000",
                               "LEADERS_ONLY": True, "FILTERS": False, "WHALE_EXIT": True, "MAX_SLIP": 0.005,
                               "COPY": True, "COPY_MAX_MARGIN": 0.9, "COPY_MIN_STEP": 0.05, "LEVERAGE": 10, "COPY_POLL_SEC": 30},
                         "копирование трейдеров (28.11.2026, ночь): одна позиция, плечо 10×, без фильтров, тейка и стопа")
        with open(lv.core.__file__, encoding="utf-8") as f:
            core_tree = ast.parse(f.read())
        leaders = {x.id: ast.unparse(n.value) for n in core_tree.body if isinstance(n, ast.Assign) for x in n.targets
                   if isinstance(x, ast.Name) and (x.id.startswith("LEADER_") or x.id.startswith("TRADER_"))}
        self.assertEqual(leaders, {"LEADER_DAYS": "30", "TRADER_MIN_TRADES": "5", "TRADER_MAX_TRADES": "200",
                                   "TRADER_WINRATE": "100", "TRADER_MAX_HOLD_MS": "24 * 3600000"})
        got_ma = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                  for x in n.targets if isinstance(x, ast.Name) and x.id == "MA_REQUIRED"]
        self.assertEqual(got_ma, [True], "MA30 — главное условие")
        with open(lv.core.__file__, encoding="utf-8") as f:
            ctree = ast.parse(f.read())
        prio = [ast.literal_eval(n.value) for n in ctree.body if isinstance(n, ast.Assign)
                for x in n.targets if isinstance(x, ast.Name) and x.id == "PRIORITY_WINRATE"]
        self.assertEqual(prio, [0.75])
        for gone in ("AGAINST", "LOCK_PCT", "STALL_MS", "MIN_WHALES"):
            self.assertFalse(hasattr(lv, gone), f"{gone} — правила больше нет")

    def test_default_stop_and_ma_in_code(self) -> None:
        import ast
        with open(lv.core.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        got = {x.id: ast.unparse(n.value) for n in tree.body if isinstance(n, ast.Assign)
               for x in n.targets if isinstance(x, ast.Name) and x.id in ("STOP_PCT", "MA_BAR", "MA_BARS", "MA_BAR_MS")}
        self.assertEqual(got, {"STOP_PCT": "0.0", "MA_BAR": "'3m'", "MA_BARS": "30", "MA_BAR_MS": "3 * 60000"})
        self.assertAlmostEqual(lv.core.fixed_stop(100_000.0, 1, 0.005), 99_500.0)
        self.assertEqual(lv.core.fixed_stop(100_000.0, 1, 0.0), 0.0, "0 — стопа нет")

class OnePositionTest(Base):
    """Лимит позиций: в коде — 3 (правило владельца); при лимите 1 второй
    сигнал ждёт («own_open»)."""

    MAX_OPEN = 1

    def test_default_is_three_in_code(self) -> None:
        import ast
        with open(lv.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        got = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
               for x in n.targets if isinstance(x, ast.Name) and x.id == "MAX_OPEN"]
        self.assertEqual(got, [1], "одна позиция за раз (копирование, 28.11.2026, ночь)")

    def test_second_signal_waits(self) -> None:
        eth = [fill(10, "0xc", "ETH", 1, self.now - 3 * MIN, 50_000, 3000), fill(11, "0xd", "ETH", 1, self.now - 2 * MIN, 50_000, 3000)]
        self.ex.instr["ETH-USDT-SWAP"] = {"instId": "ETH-USDT-SWAP", "state": "live", "ctVal": "0.1", "ctMult": "1",
                                          "ctValCcy": "ETH", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01"}
        self.ex.last["ETH-USDT-SWAP"] = 3000.0
        tr = self.trader(self.whales() + eth)
        self.on()
        tr.step()
        self.assertEqual(len(self.state()["opens"]), 1)
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual(self.state()["last_skip"]["code"], "own_open")


class LossPauseTest(Base):
    """Два стопа подряд — новых входов нет 2 часа (правило владельца
    28.11.2026); тейк или замедление между стопами сбрасывает счёт."""

    def closed(self, tr: lv.Trader, why: str) -> None:
        op = {"coin": "X", "inst": f"X{len(why)}-USDT-SWAP", "side": 1, "opened": self.now, "px": 100.0, "size": 1.0,
              "tp": 101.5, "notional": 100.0, "wallets": {}}
        if why != "тейк":
            op["exit"] = {"kind": {"стоп": "stop", "замедление": "stall"}[why]}
        tr._record_close(op, {"closeAvgPx": "101.5" if why == "тейк" else "98", "realizedPnl": "1", "uTime": str(self.now)})

    def test_two_stops_pause_two_hours(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        self.closed(tr, "стоп")
        self.assertEqual(num_pause(tr), 0, "один стоп — не пауза")
        self.closed(tr, "стоп")
        self.assertEqual(num_pause(tr), self.now + 2 * 3_600_000)
        tr.step()
        self.assertEqual(self.market_orders(), [])
        sk = self.state()["last_skip"]
        self.assertEqual(sk["code"], "loss_pause")
        self.assertIn("2 стопа подряд — пауза входов, ещё 120 мин", sk["why"])
        self.assertTrue(any("2 стопа подряд — новых входов нет 2 ч" in e for e in self.state()["events"]))
        self.now += 2 * 3_600_000
        con = sqlite3.connect(self.db)   # свежий сигнал через 2 часа
        con.execute(INS, fill(30, "0xc", "BTC", 1, self.now - 2 * MIN, 50_000, 100_000))
        con.execute(INS, fill(31, "0xd", "BTC", 1, self.now - MIN, 50_000, 100_000))
        con.commit()
        con.close()
        tr.step()
        self.assertEqual(len(self.market_orders()), 1, "пауза кончилась — входим")

    def test_take_or_stall_between_resets(self) -> None:
        tr = self.trader(self.whales())
        for between in ("тейк", "замедление"):
            tr.st.pop("pause_until", None)
            tr.st.pop("stops_row", None)
            self.closed(tr, "стоп")
            self.closed(tr, between)
            self.closed(tr, "стоп")
            self.assertEqual(num_pause(tr), 0, between)
            self.closed(tr, "стоп")
            self.assertGreater(num_pause(tr), 0, "снова два подряд — пауза")


def num_pause(tr: lv.Trader) -> float:
    return lv.num(tr.st.get("pause_until"))





class CandlesErrorTest(Base):
    """Свечи 15м для MA30 не получены (отказ OKX, обрыв сети) — пропуск
    «candles», шаг не падает; сигнал свеж 15 минут — следующий опрос повторит.
    Уровней 4ч нет (правило владельца 27.11.2026): свечи 4ч не спрашиваем."""

    def test_no_4h_candles_requested(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual([c for c in self.ex.calls if c[2].get("bar") == "4H"], [])
        self.assertFalse(hasattr(lv.Okx, "range_levels"))
        self.assertFalse(hasattr(lv.core, "level_ok"))

    def test_candles_error_skips_then_enters(self) -> None:
        for err in (lv.OkxError("50011", "часто"), TimeoutError("timed out")):
            tr = self.trader(self.whales())
            self.on()
            with mock.patch.object(tr.okx, "ma30", side_effect=err):
                tr.step()
            self.assertEqual(self.market_orders(), [], err)
            self.assertEqual(self.state()["last_skip"]["code"], "candles")
            self.now += 5_000
            tr.step()
            self.assertEqual(len(self.market_orders()), 1, err)
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))
            self.ex = FakeOkx()

    def test_candles_error_retry_newer_signal_wins(self) -> None:
        """Пока сигнал ждёт после сбоя свечей, пришёл кит — новый сигнал той
        же бумаги и стороны (китов 3) заменяет прежний (2)."""
        tr = self.trader(self.whales())
        self.on()
        with mock.patch.object(tr.okx, "ma30", side_effect=TimeoutError("timed out")):
            tr.step()
        self.assertEqual([s["whales"] for s in tr.watch.values()], [2])
        con = sqlite3.connect(self.db)
        con.execute(INS, fill(7, "0xc", "BTC", 1, self.now, 50_000, 100_000))
        con.commit()
        con.close()
        self.now += 5_000
        tr.step()
        self.assertEqual(self.state()["open"]["whales"], 3)

    def test_candles_error_retry_only_while_fresh(self) -> None:
        """Сбой свечей держится дольше 15 минут — сигнал устарел: не входим и
        не повторяем его бесконечно."""
        tr = self.trader(self.whales())
        self.on()
        with mock.patch.object(tr.okx, "ma30", side_effect=TimeoutError("timed out")):
            tr.step()
            self.assertEqual(len(tr.watch), 1)
            self.now += 16 * MIN
            tr.step()
        self.assertEqual(tr.watch, {})
        tr.step()
        self.assertEqual(self.market_orders(), [])



class StrategyTest(Base):
    """Стратегия владельца 28.11.2026, вечер — со значениями из кода: один
    кит, вход от его входа до +0,8 %, стоп 1 % от входа КИТА, тейк +2 % от
    НАШЕГО входа, сигнал ждёт цену 10 минут."""

    CHASE = 0.008

    def setUp(self) -> None:
        super().setUp()
        for obj, name, value in ((lv, "TP", 0.02), (lv.core, "STOP_PCT", 0.01)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def one(self, side: int = 1, ago: int = 1, usd: float = 50_000) -> list[tuple]:
        return [fill(1, "0xa", "BTC", side, self.now - ago * MIN, usd, 100_000)]

    def test_long_in_band_stop_from_whale_tp_from_us(self) -> None:
        self.ex.last["BTC-USDT-SWAP"] = 100_400.0       # +0,4 % от входа кита — в полосе (до +0,8 %)
        tr = self.trader(self.one())
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["ordType"], m["px"]), ("buy", "ioc", "100800"), "граница IOC — вход кита +0,8 %")
        op = self.state()["open"]
        self.assertEqual(op["px"], 100_400.0)
        self.assertAlmostEqual(op["stop"], 99_000.0, msg="стоп — 1 % от входа кита, не от нашего")
        self.assertAlmostEqual(op["tp"], 102_408.0, msg="тейк — +2 % от нашего входа")

    def test_short_mirror(self) -> None:
        self.ex.last["BTC-USDT-SWAP"] = 99_700.0
        tr = self.trader(self.one(side=-1))
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["px"]), ("sell", "99200"))
        op = self.state()["open"]
        self.assertAlmostEqual(op["stop"], 101_000.0)
        self.assertAlmostEqual(op["tp"], 97_706.0)

    def test_outside_band_waits_then_enters(self) -> None:
        """Цена хуже входа кита (он в минусе) — ждём; дальше +0,8 % — ждём; в
        полосе через 4 минуты, без новых сделок китов — входим."""
        self.ex.last["BTC-USDT-SWAP"] = 99_900.0
        tr = self.trader(self.one())
        self.on()
        tr.step()
        self.assertEqual(self.state()["last_skip"]["code"], "whale_loss")
        self.now += 2 * MIN
        self.ex.last["BTC-USDT-SWAP"] = 100_900.0
        tr.step()
        self.assertEqual(self.state()["last_skip"]["code"], "chase")
        self.assertEqual(self.market_orders(), [])
        self.now += 2 * MIN
        self.ex.last["BTC-USDT-SWAP"] = 100_200.0
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual(tr.watch, {}, "вошли — сигнал снят")

    def test_signal_waits_only_10_minutes(self) -> None:
        self.ex.last["BTC-USDT-SWAP"] = 99_900.0
        tr = self.trader(self.one())
        self.on()
        tr.step()
        self.now += 8 * MIN                                 # сделка кита 9 минут назад — ещё ждём
        tr.step()
        self.assertEqual(len(tr.watch), 1)
        self.now += 2 * MIN
        self.ex.last["BTC-USDT-SWAP"] = 100_200.0
        tr.step()
        self.assertEqual(self.market_orders(), [], "старше 10 минут — не входим")
        self.assertEqual(tr.watch, {})

    def test_ma30_3m_requested(self) -> None:
        tr = self.trader(self.one())
        self.on()
        tr.step()
        self.assertEqual([c[2].get("bar") for c in self.ex.calls if c[1] == "/api/v5/market/candles"], ["3m", "15m"])

    def test_old_stall_exit_dropped_on_load(self) -> None:
        """Выход по замедлению прежней версии (убран) — снят при загрузке:
        позиция ведётся тейком и стопом."""
        tr = self.trader(self.one())
        self.on()
        tr.step()
        tr.st["open"]["exit"] = {"at": self.now, "tried": self.now, "why": "замедление", "kind": "stall"}
        tr.save()
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertNotIn("exit", tr2.st["opens"][0])


class MaRequiredTest(Base):
    """MA30 — главное условие (правило владельца 28.11.2026): MA нет (меньше
    30 свечей) или цена ровно на ней — не входим; пробита — входим."""

    MA_REQUIRED = True

    def test_no_ma_no_entry(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        sk = self.state()["last_skip"]
        self.assertEqual(sk["code"], "ma30")
        self.assertIn("не посчитана (свечей меньше 30) — MA30 должна быть пробита", sk["why"])

    def test_price_on_ma_no_entry_broken_enters(self) -> None:
        self.ex.ma["BTC-USDT-SWAP"] = 100_000.0       # MA = цена — не пробита
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertIn("ровно на ней", self.state()["last_skip"]["why"])
        self.ex.ma["BTC-USDT-SWAP"] = 99_000.0        # ниже цены — пробита для лонга
        self.now += 5_000
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)


class Ma15Test(Base):
    """И MA30 15-минутного графика — в ту же сторону (правило владельца
    28.11.2026, вечер): MA30 3м пробита, а 15м — нет — не входим."""

    def go(self, side: int, ma3: float, ma15: object) -> None:
        self.ex = FakeOkx()
        self.ex.ma["BTC-USDT-SWAP"] = ma3
        self.ex.ma15["BTC-USDT-SWAP"] = ma15
        tr = self.trader(self.whales(side=side))
        self.on()
        tr.step()

    def reset(self) -> None:
        os.remove(self.db)
        os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_both_timeframes_must_agree(self) -> None:
        for side, ma3, ma15, enters in ((1, 99_000.0, 99_000.0, True), (1, 99_000.0, 101_000.0, False),
                                        (1, 101_000.0, 99_000.0, False),
                                        (-1, 101_000.0, 101_000.0, True), (-1, 101_000.0, 99_000.0, False)):
            self.go(side, ma3, ma15)
            self.assertEqual(len(self.market_orders()), int(enters), (side, ma3, ma15))
            if not enters:
                sk = self.state()["last_skip"]
                self.assertEqual(sk["code"], "ma30")
                bad = "3m" if ma3 == ma15 or (side > 0) == (ma3 > 100_000) else "15m"
                self.assertIn(f"{'ниже' if side > 0 else 'выше'} MA30 {bad} ", sk["why"])
            self.reset()

    def test_15m_required(self) -> None:
        """MA30 главное условие и для 15м: свечей 15м нет — не входим."""
        with mock.patch.object(lv, "MA_REQUIRED", True):
            self.go(1, 99_000.0, [])
            self.assertEqual(self.market_orders(), [])
            self.assertIn("MA30 15m не посчитана", self.state()["last_skip"]["why"])
            self.reset()
            self.go(1, 99_000.0, 99_000.0)
            self.assertEqual(len(self.market_orders()), 1)

    def test_15m_request(self) -> None:
        self.go(1, 99_000.0, 99_000.0)
        [c] = [c for c in self.ex.calls if c[2].get("bar") == "15m"]
        self.assertEqual((c[1], c[2]["instId"], c[2]["limit"]), ("/api/v5/market/candles", "BTC-USDT-SWAP", "30"))


class PriorityTest(Base):
    """Приоритетный кит (наш винрейт с ним от 75 %, от 5 сделок): его сигнал
    первым и с ним входим, даже если его сторона не сильная."""

    def history(self, wallet: str, wins: int, n: int) -> None:
        path = os.path.join(self.dir, "live", "trades.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for i in range(n):
                f.write(json.dumps({"coin": "X", "pnl": 5.0 if i < wins else -3.0, "wallets": [wallet]}) + "\n")

    def rows(self) -> list[tuple]:
        return [fill(9, "0xs", "BTC", -1, self.now - 30 * MIN, 900_000, 100_000),     # шорты сильнее
                fill(1, "0xa", "BTC", 1, self.now - MIN, 50_000, 100_000)]

    def test_priority_whale_enters_from_weak_side(self) -> None:
        self.history("0xa", 4, 5)                     # 80 %
        tr = self.trader(self.rows())
        self.on()
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["side"], "buy")
        op = self.state()["open"]
        self.assertEqual(op["priority"], "0xa")
        self.assertTrue(any("приоритетный кит 0xa… (наш винрейт с ним 80 %)" in e for e in self.state()["events"]))

    def test_below_75_is_not_priority(self) -> None:
        self.history("0xa", 3, 5)                     # 60 %
        tr = self.trader(self.rows())
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertEqual(self.state()["last_skip"]["code"], "bigger_against")

    def test_priority_signal_first(self) -> None:
        """Обычный кит BTC свежее, приоритетный по STX — раньше: STX первым."""
        self.history("0xp", 4, 5)
        tr = self.trader([fill(10, "0xp", "STX", 1, self.now - 4 * MIN, 50_000, 0.5),
                          fill(1, "0xb", "BTC", 1, self.now - MIN, 50_000, 100_000)])
        self.on()
        tr.step()
        self.assertEqual([m["instId"] for m in self.market_orders()], ["STX-USDT-SWAP", "BTC-USDT-SWAP"])


class MaTest(Base):
    """Правило владельца (27.11.2026): MA30 15-минутного графика — лонг только
    при цене выше MA30, шорт — ниже; свечей нет — как без MA. Закрытия 99 000 → MA ≈ 99 033 (ниже цены 100 000),
    101 000 → ≈ 100 967 (выше)."""

    def go(self, side: int, ma: object) -> lv.Trader:
        self.ex.ma["BTC-USDT-SWAP"] = ma
        tr = self.trader(self.whales(side=side))
        self.on()
        tr.step()
        return tr

    def reset(self) -> None:
        os.remove(self.db)
        os.remove(os.path.join(self.dir, "live", "state.json"))
        self.ex = FakeOkx()

    def test_long_above_ma_short_below(self) -> None:
        for side, ma, enters in ((1, 99_000.0, True), (1, 101_000.0, False), (-1, 101_000.0, True), (-1, 99_000.0, False)):
            self.go(side, ma)
            self.assertEqual(len(self.market_orders()), 1 if enters else 0, (side, ma))
            if not enters:
                sk = self.state()["last_skip"]
                self.assertEqual(sk["code"], "ma30")
                self.assertIn(f"{'ниже' if side > 0 else 'выше'} MA30 3m", sk["why"])
                self.assertIn("лонг не входит" if side > 0 else "шорт не входит", sk["why"])
            self.reset()

    def test_request_and_current_candle_by_price(self) -> None:
        self.go(1, 99_000.0)
        [c] = [c for c in self.ex.calls if c[2].get("bar") == "3m"]
        self.assertEqual((c[2]["instId"], c[2]["limit"]), ("BTC-USDT-SWAP", "30"))
        rows = [["1", "1", "1", "1", "200000", "1"], *[[str(i), "1", "1", "1", "99000", "1"] for i in range(29)]]
        self.ex.ma["BTC-USDT-SWAP"] = rows
        okx = lv.Okx("K", "S", "P", False, self.ex)
        self.assertAlmostEqual(okx.ma30("BTC-USDT-SWAP", 100_000.0), (29 * 99_000 + 100_000) / 30,
                               msg="идущая свеча — по текущей цене, а не по её закрытию")

    def test_no_ma_enters(self) -> None:
        short = [[str(i), "1", "1", "1", "101000", "1"] for i in range(29)]
        bad = [[str(i), "1", "1", "1", "nan" if i == 5 else "101000", "1"] for i in range(30)]
        for ma in ([], short, bad, 100_000.0):     # нет, мало, мусор, цена ровно на MA
            self.go(1, ma)
            self.assertEqual(len(self.market_orders()), 1, str(ma)[:40])
            self.reset()
        # Мусор (закрытие 0 или −1) — MA нет: шорт входит (с мусором MA была бы
        # ниже цены и шорт бы не вошёл).
        for junk in ("0", "-1"):
            rows = [[str(i), "1", "1", "1", junk if i == 5 else "101000", "1"] for i in range(30)]
            self.go(-1, rows)
            self.assertEqual(len(self.market_orders()), 1, junk)
            self.reset()
        okx = lv.Okx("K", "S", "P", False, self.ex)
        self.ex.ma["BTC-USDT-SWAP"] = 99_000.0
        self.assertEqual(okx.ma30("BTC-USDT-SWAP", 0.0), 0.0, "нет цены — нет MA")

    def test_candles_failure_skips_then_enters(self) -> None:
        """Свечи 15м не получены (отказ, обрыв) — пропуск «candles», шаг не
        падает; следующий опрос (свечи есть) — входит."""
        for err in (lv.OkxError("50011", "часто"), TimeoutError("timed out")):
            tr = self.trader(self.whales())
            self.on()
            with mock.patch.object(tr.okx, "ma30", side_effect=err):
                tr.step()
            self.assertEqual(self.market_orders(), [], err)
            self.assertEqual(self.state()["last_skip"]["code"], "candles")
            self.assertIn("свечи OKX не получены", self.state()["last_skip"]["why"])
            self.now += 5_000
            tr.step()
            self.assertEqual(len(self.market_orders()), 1, err)
            self.reset()

    def test_ma_rule(self) -> None:
        ok = lv.core.ma_ok
        self.assertTrue(ok(99.0, 100.0, 1))
        self.assertFalse(ok(101.0, 100.0, 1))
        self.assertTrue(ok(101.0, 100.0, -1))
        self.assertFalse(ok(99.0, 100.0, -1))
        for ma, px in ((0.0, 100.0), (100.0, 0.0), (float("nan"), 100.0), (100.0, float("inf")), (100.0, 100.0),
                       (100.0, 100.0 + 1e-8), (-1.0, 100.0)):
            self.assertIsNone(ok(ma, px, 1), (ma, px))
        self.assertTrue(ok(100.0, 100.001, 1), "на 0,001 % выше — уже выше")


class RatingTest(Base):
    """Правило владельца (27.11.2026): рейтинг китов по нашим сделкам — сделка
    засчитывается всем китам сигнала; винрейт — от 5 сделок; выше — раньше;
    выше 90 % — приоритетный кит: с ним и в одиночку, без «против крупнее»,
    уровней и MA30; «не догоняем» и стоп — как всегда."""

    def history(self, wallets: list[str], wins: int, n: int) -> None:
        path = os.path.join(self.dir, "live", "trades.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for i in range(n):
                f.write(json.dumps({"coin": "X", "pnl": 5.0 if i < wins else -3.0, "wallets": wallets}) + "\n")

    def solo(self, wallet: str = "0xa", side: int = 1) -> list[tuple]:
        return [fill(1, wallet, "BTC", side, self.now - 2 * MIN, 50_000, 100_000)]

    def test_rating_class(self) -> None:
        r = lv.core.Rating()
        r.add(["0xa", "0xb"], True)
        r.add({"0xa": 1}, False)
        r.add("garbage", True)
        r.add([5, None, "0xa"], True)
        self.assertEqual(r.per, {"0xa": [2, 3], "0xb": [1, 1]})
        self.assertIsNone(r.rate("0xa"), "меньше 5 сделок — винрейта нет")
        for _ in range(2):
            r.add(["0xa"], True)
        self.assertAlmostEqual(r.rate("0xa") or 0, 0.8)
        self.assertEqual(r.best(["0xb", "0xa", "0xz"]), 0.8)
        for i in range(5):
            r.add(["0xd"], i < 3)                    # 60 %
        self.assertEqual(r.best(["0xd", "0xa"]), 0.8, "у сигнала — лучший кит")
        self.assertEqual(r.best([]), -1.0)
        self.assertEqual(r.best(None), -1.0)
        self.assertEqual(r.priority(), {"0xa"}, "80 % — приоритетный (порог 75 %)")
        r2 = lv.core.Rating()
        for i in range(8):
            r2.add(["0xc"], i < 5)                   # 62,5 %
        self.assertEqual(r2.priority(), set(), "ниже 75 % — нет")
        r2.add(["0xc"], True)
        r2.add(["0xc"], True)
        r2.add(["0xc"], True)                        # 8 из 11 — 72,7 %
        self.assertEqual(r2.priority(), set())
        r2.add(["0xc"], True)                        # 9 из 12 — ровно 75 %
        self.assertEqual(r2.priority(), {"0xc"}, "ровно 75 % — уже приоритетный")

    def test_loaded_from_trades_and_junk_ignored(self) -> None:
        self.history(["0xa"], 5, 5)
        self.history(["0xb"], 4, 4)
        self.history(["0xz"], 4, 4)
        path = os.path.join(self.dir, "live", "trades.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write("not json\n[1, 2]\n" + json.dumps({"pnl": 9, "coin": "Y"}) + "\n")
            f.write(json.dumps({"pnl": 0, "coin": "Z", "wallets": ["0xz"]}) + "\n")   # ноль — не плюс: 0xz 80 %
        tr = self.trader([])
        self.assertEqual(tr.rating.rate("0xa"), 1.0)
        self.assertIsNone(tr.rating.rate("0xb"))
        self.assertAlmostEqual(tr.rating.rate("0xz") or 0, 0.8, msg="сделка с pnl 0 — не плюсовая")

    def test_higher_rated_signal_first(self) -> None:
        """BTC — свежее, но киты без рейтинга; STX — раньше, но наш винрейт с его
        китом 80 %: входим сначала в STX (позиций до 3 — потом и в BTC)."""
        self.history(["0xs2"], 4, 5)   # винрейт — с китом сигнала (последний кит STX)
        stx = [fill(10, "0xs1", "STX", 1, self.now - 4 * MIN, 50_000, 0.5), fill(11, "0xs2", "STX", 1, self.now - 3 * MIN, 50_000, 0.5)]
        tr = self.trader(stx + self.whales(ago=1))
        self.on()
        tr.step()
        self.assertEqual([m["instId"] for m in self.market_orders()], ["STX-USDT-SWAP", "BTC-USDT-SWAP"])

    def test_close_records_wallets_and_updates_rating(self) -> None:
        self.history(["0xa"], 4, 4)
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertIsNone(tr.rating.rate("0xa"))
        self.ex.pos = []
        self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "50", "closeAvgPx": "100500"}]
        self.now += 10 * MIN
        tr.last_sync = 0
        tr.step()
        with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
            last = json.loads(f.readlines()[-1])
        self.assertEqual(last["wallets"], ["0xb"], "сделка — киту сигнала (последний кит)")
        self.assertEqual(tr.rating.rate("0xb"), None, "у 0xb одна сделка")


class EdgeTest(Base):
    """Места, которые прежние сценарии не задевали (выжившие мутации CI)."""

    def ioc(self) -> list[dict]:
        return [o for o in self.ex.orders if o["ordType"] == "ioc"]

    def test_whale_vwap_rounding_still_in_band(self) -> None:
        """Вход кита — средняя 500 $ и 800 $ по 100 000: в дробях выходит
        99 999,99999999999 — цена 100 000 ровно на его входе, а не «дальше
        полосы»: допуск PX_EPS на погрешность дроби."""
        tr = self.trader([fill(1, "0xa", "BTC", 1, self.now - 2 * MIN, 500, 100_000),
                          fill(2, "0xa", "BTC", 1, self.now - MIN, 800, 100_000)])
        self.assertLess(1300 / (0.005 + 0.008), 100_000)
        self.on()
        tr.step()
        self.assertEqual(len(self.ioc()), 1, self.state().get("last_skip"))

    def test_ioc_miss_waits_one_minute(self) -> None:
        """IOC не исполнился (цена ушла) — тот же сигнал не раньше чем через
        минуту (MISS_WAIT_MS), а не на каждом опросе."""
        tr = self.trader(self.whales())
        self.on()
        real = tr.okx.order
        moved = []

        def order(body):
            if body["ordType"] == "ioc" and not moved:
                moved.append(1)
                self.ex.last["BTC-USDT-SWAP"] = 100_400.0
            return real(body)

        tr.okx.order = order  # type: ignore[method-assign]
        tr.step()
        self.assertEqual((len(self.ioc()), self.state()["last_skip"]["code"]), (1, "limit_miss"))
        self.ex.last["BTC-USDT-SWAP"] = 100_000.0
        for dt in (5_000, 50_000):
            self.now += dt
            tr.step()
            self.assertEqual(len(self.ioc()), 1, f"+{dt} мс — ещё ждём")
        self.now += 6_000                             # 61 с после промаха
        tr.step()
        self.assertEqual(len(self.ioc()), 2, "минута прошла — снова")

    def test_old_rules_block_dropped(self) -> None:
        live = os.path.join(self.dir, "live")
        os.makedirs(live, exist_ok=True)
        with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
            json.dump({"rules": {"AGAINST": True}, "events": []}, f)
        tr = self.trader([])
        tr.step()
        self.assertNotIn("rules", self.state())

    def test_fade_trade_not_rated(self) -> None:
        """Сделка прежнего режима «против китов» (fade) закрылась — в журнале
        с пометкой, в рейтинг кита не идёт; обычная — идёт."""
        for fade in (True, False):
            tr = self.trader(self.whales())
            self.on()
            tr.step()
            if fade:
                tr.st["opens"][0]["fade"] = True
            self.ex.pos = []
            self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "50", "closeAvgPx": "100500"}]
            self.now += 10 * MIN
            tr.last_sync = 0
            tr.step()
            with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
                last = json.loads(f.readlines()[-1])
            self.assertEqual(last.get("fade"), True if fade else None)
            self.assertEqual(tr.rating.per.get("0xb"), None if fade else [1, 1], fade)
            self.reset()

    def reset(self) -> None:
        os.remove(self.db)
        shutil.rmtree(os.path.join(self.dir, "live"))
        self.ex = FakeOkx()
        self.now = T0


class LeadersTest(Base):
    """Копирование лучших китов (правило владельца 28.11.2026, ночь): лучшие —
    по их закрытым сделкам за 30 дней до начала суток (от 10 сделок, винрейт
    от 90 %, итог в плюсе); с лучшим — сразу по рынку, без фильтров; выход —
    когда он закрыл; своего тейка и стопа нет."""

    def setUp(self) -> None:
        super().setUp()
        for obj, name, value in ((lv, "LEADERS_ONLY", True), (lv, "FILTERS", False), (lv, "WHALE_EXIT", True),
                                 (lv, "TP", 0.0), (lv.core, "STOP_PCT", 0.0)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.day = self.now // lv.core.DAY_MS * lv.core.DAY_MS
        self.tid = 1000

    def history(self, wallet: str, wins: int, n: int, start: int | None = None, coin: str = "ETH") -> None:
        """n закрытых сделок кошелька (по часу между ними) до start (по
        умолчанию — начало суток): wins — в плюс 50 $, остальные — −10 $."""
        start = self.day if start is None else start
        for i in range(n):
            self.tid += 1
            close_fill(self.db, self.tid, wallet, coin, 3, start - (i + 1) * 60 * MIN, 50.0 if i < wins else -10.0)

    def leader(self, rows: list[tuple]) -> lv.Trader:
        tr = self.trader(rows)
        self.history("0xb", 10, 10)                   # 100 % из 10 — отобран
        self.on()
        return tr

    def trades(self) -> list[dict]:
        path = os.path.join(self.dir, "live", "trades.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def test_leader_enters_at_market_without_filters(self) -> None:
        """Лучший кит 0xb открылся; цена на 3 % выше его входа, MA30 против,
        сильная сторона — шорты: без фильтров входим по рынку (IOC не дальше
        0,5 % от цены сделки), тейка и стопа нет. Обычный кит по STX — нет."""
        self.ex.last["BTC-USDT-SWAP"] = 103_000.0
        self.ex.ma["BTC-USDT-SWAP"] = 110_000.0
        rows = [fill(9, "0xs", "BTC", -1, self.now - 30 * MIN, 900_000, 100_000), *self.whales(),
                fill(20, "0xc", "STX", 1, self.now - MIN, 50_000, 0.5)]
        tr = self.leader(rows)
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["instId"], m["side"], m["ordType"], m["px"]), ("BTC-USDT-SWAP", "buy", "ioc", "103515"))
        op = self.state()["open"]
        self.assertEqual((op["wallet"], op["tp"], op["tp_s"], op["stop"]), ("0xb", 0.0, "", 0.0))
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [], "своего тейка нет")
        self.assertEqual([c for c in self.ex.calls if c[1] == "/api/v5/market/candles"], [], "MA30 не спрашиваем")
        st = self.state()
        self.assertEqual((st["leaders"]["count"], st["leaders"]["top"][0]["wallet"], st["leaders"]["top"][0]["trades"]),
                         (1, "0xb", 10))
        self.assertTrue(any("выход — вместе с китом 0xb… (его винрейт 100 %, сделок 10)" in e for e in st["events"]))
        self.assertTrue(any("(вход не дальше 0.5 % от цены сделки;" in e for e in st["events"]))
        self.assertFalse(any("не поставлен" in e for e in st["events"]), "тейк и не пытаемся ставить")
        # Перезапуск службы: позиция без тейка (tp 0) — не «испорченная запись».
        tr2 = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                        clock=lambda: self.now, log=self.logs.append)
        self.assertEqual(tr2.st["open"]["wallet"], "0xb")
        # Позиция без тейка — сверка тейк не ставит.
        self.now += MIN
        tr.last_sync = 0
        tr.step()
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [])

    def test_only_past_30_days_count(self) -> None:
        """Сделки до 30 дней до начала суток и сегодняшние — не в отборе."""
        tr = self.trader(self.whales())
        self.history("0xb", 10, 10, start=self.day - 30 * lv.core.DAY_MS)   # старше 30 дней
        self.history("0xb", 10, 10, start=self.now, coin="SOL")              # сегодня — будущее для отбора
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertEqual(self.state()["leaders"]["count"], 0)
        self.history("0xb", 10, 10, start=self.day - 29 * lv.core.DAY_MS, coin="DOGE")  # в окне
        self.now += lv.core.DAY_MS                                                     # новые сутки — новый список
        tr.step()
        self.assertEqual(self.state()["leaders"]["count"], 1)

    def test_list_once_a_day(self) -> None:
        tr = self.leader(self.whales())
        with mock.patch.object(tr.sig, "leader_results", wraps=tr.sig.leader_results) as got:
            tr.step()
            self.now += 60 * MIN
            tr.step()
            self.assertEqual(got.call_count, 1, "в те же сутки — без нового запроса")
            self.now += lv.core.DAY_MS
            tr.step()
            self.assertEqual(got.call_count, 2)
            got.side_effect = sqlite3.OperationalError("база занята")
            self.now += lv.core.DAY_MS
            tr.step()
            self.assertEqual(self.state()["leaders"]["count"], 1, "база не ответила — прежний список")
            got.side_effect = None
            tr.step()
            self.assertEqual(got.call_count, 4, "повтор на следующем шаге")

    def test_exit_with_whale(self) -> None:
        """Лучший кит закрыл лонг — бот закрывает свой по рынку (только на
        закрытие); сделка — «кит вышел». Закрытие другой бумаги — не повод."""
        tr = self.leader(self.whales())
        tr.step()
        self.assertIsNotNone(self.state()["open"])
        close_fill(self.db, 70, "0xb", "ETH", 3, self.now + MIN, 10.0)      # другая бумага
        close_fill(self.db, 71, "0xa", "BTC", 3, self.now + MIN, 10.0)      # другой кит
        close_fill(self.db, 73, "0xb", "BTC", 4, self.now + MIN, 10.0)      # закрыл шорт, а мы с ним в лонге
        self.now += 2 * MIN
        tr.last_sync = 0
        tr.step()
        self.assertNotIn("exit", self.state()["open"])
        close_fill(self.db, 72, "0xb", "BTC", 3, self.now, 120.0)
        self.now += MIN
        tr.last_sync = 0
        tr.step()
        exits = [o for o in self.market_orders() if o["ordType"] == "market"]
        self.assertEqual(len(exits), 1)
        self.assertEqual((exits[0]["side"], exits[0].get("reduceOnly")), ("sell", True))
        self.assertTrue(any("кит 0xb… закрыл BTC лонг — выходим вместе с ним" in e for e in self.state()["events"]))
        self.ex.pos = []
        self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "30", "closeAvgPx": "100300"}]
        self.now += 10 * MIN
        tr.last_sync = 0
        tr.step()
        self.assertEqual([t["why"] for t in self.trades()], ["кит вышел"])
        # Кит открылся снова — входим снова (паузы бумаги 3 часа без фильтров нет).
        con = sqlite3.connect(self.db)
        con.execute(INS, fill(74, "0xb", "BTC", 1, self.now, 50_000, 100_000))
        con.commit()
        con.close()
        self.now += MIN
        tr.step()
        self.assertEqual(self.state()["open"]["wallet"], "0xb")

    def test_adopted_position_keeps_leader(self) -> None:
        """Позиция без записи, принятая сверкой, — помнит кита (выход с ним) и
        без тейка."""
        tr = self.leader([])
        tr.sync()
        ok = tr.adopt({"instId": "BTC-USDT-SWAP", "pos": "1", "avgPx": "100000", "markPx": "100000"}, {"ordId": "1"},
                      {"wallet": "0xb", "coin": "BTC", "signal_ts": self.now})
        self.assertTrue(ok)
        op = tr.st["opens"][0]
        self.assertEqual((op["wallet"], op["tp"], op["tp_s"]), ("0xb", 0.0, ""))
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [])
        self.assertTrue(any("принята, выход — вместе с китом" in e for e in tr.st["events"]))

    def test_whale_already_closed_no_entry(self) -> None:
        make_db(self.db, self.whales())
        close_fill(self.db, 80, "0xb", "BTC", 3, self.now - MIN // 2, 5.0)
        self.history("0xb", 10, 10)
        okx = lv.Okx("K", "S", "P", False, self.ex)
        tr = lv.Trader(okx, lv.Signals(self.db), self.dir, clock=lambda: self.now, log=self.logs.append)
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertEqual(self.state()["last_skip"]["code"], "whale_out")

    def test_db_error_on_exit_check_keeps_position(self) -> None:
        tr = self.leader(self.whales())
        tr.step()
        with mock.patch.object(tr.sig, "whale_closed", side_effect=sqlite3.OperationalError("занята")):
            self.now += MIN
            tr.last_sync = 0
            tr.step()
        self.assertNotIn("exit", self.state()["open"])


class CopyTest(Base):
    """Копирование трейдеров (правило владельца 28.11.2026, ночь): трейдеры —
    как рейтинг во вкладке (5–200 закрытий за 30 дней, винрейт от 80 %),
    позиции не дольше суток; одна позиция за раз; плечо всегда 10×, размер —
    чтобы наша ликвидация совпала с его (его цены ликвидации нет — по его
    фактическому плечу); доливки — так же, частичные закрытия — в той же
    доле; закрыл или развернул — выходим."""

    MAX_OPEN = 1

    def setUp(self) -> None:
        super().setUp()
        for obj, name, value in ((lv, "COPY", True), (lv, "LEADERS_ONLY", True), (lv, "FILTERS", False),
                                 (lv, "WHALE_EXIT", True), (lv, "TP", 0.0), (lv.core, "STOP_PCT", 0.0)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.day = self.now // lv.core.DAY_MS * lv.core.DAY_MS
        self.tid = 5000

    def his(self, wallet: str, coin: str, start: float, sz: float, side: str, px: float, ago: int = 0,
            lev: int = 20, acct: float = 20_000.0) -> None:
        """Сделка трейдера: позиция до неё start (монет, лонг > 0), размер, сторона (B/A)."""
        self.tid += 1
        after = start + (sz if side == "B" else -sz)
        code = (1 if after > 0 else 2) if start == 0 or abs(after) > abs(start) else (3 if start > 0 else 4)
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, side, px, start_pos_nanos, "
                    "leverage, account_value_nanos) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.tid, wallet, coin, code, self.now - ago, int(sz * px * 1e9), repr(sz), side, repr(px),
                     round(start * 1e9), lev, int(acct * 1e9)))
        con.commit()
        con.close()

    def picked(self, wallet: str = "0xt", wins: int = 10, n: int = 10) -> None:
        """Его закрытые сделки до начала суток (позиция до них неизвестна — длительность не считается)."""
        for i in range(n):
            self.tid += 1
            close_fill(self.db, self.tid, wallet, "ETH", 3, self.day - (i + 1) * 60 * MIN, 5.0 if i < wins else -1.0)

    def go(self) -> lv.Trader:
        make_db(self.db, [])
        okx = lv.Okx("KEY-x", "SECRET-very-private", "PASS-x", False, self.ex)
        self.hl_orders: object = []
        self.hl_calls: list[dict] = []

        def hl(payload: dict) -> object:
            self.hl_calls.append(payload)
            if isinstance(self.hl_orders, Exception):
                raise self.hl_orders
            return self.hl_orders

        tr = lv.Trader(okx, lv.Signals(self.db), self.dir, clock=lambda: self.now, log=self.logs.append, hl=hl)
        self.picked()
        self.on()
        return tr

    def live_algos(self) -> list[dict]:
        return [a for a in self.ex.algos if a["state"] == "live"]

    def step(self, tr: lv.Trader) -> None:
        self.now += MIN
        tr.last_sync = 0
        tr.step()

    def trades(self) -> list[dict]:
        path = os.path.join(self.dir, "live", "trades.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def test_trader_results_and_pick(self) -> None:
        h = lv.core.HOUR_MS
        n = 10**9
        rows = [("0xa", "BTC", 0, 1, 0, 0, 0, "1", "B"),                  # открыл лонг 1
                ("0xa", "BTC", h, 1, 0, 0, n, "1", "B"),                  # долил до 2
                ("0xa", "BTC", 2 * h, 3, 0, 5 * n, 2 * n, "0.5", "A"),    # закрыл часть: +5
                ("0xa", "BTC", 3 * h, 3, 1, -n, int(1.5 * n), "1.5", "A"),  # закрыл: −1; держал 3 ч
                ("0xa", "ETH", 0, 2, 0, 0, 0, "2", "A"),                  # шорт 2
                ("0xa", "ETH", 25 * h, 5, 0, 2 * n, -2 * n, "3", "B"),    # разворот: +2, шорт держал 25 ч
                ("0xb", "SOL", 0, 3, 0, n, None, "1", "A"),               # откуда позиция — не видно
                ("0xd", "XRP", 0, 3, 0, 0, None, "1", "A"),               # закрытие без итога — сделка, не плюс
                ("0xe", "XRP", 0, 0, 1, 0, None, "1", "A"),               # flat — сделка
                ("0xf", "ADA", 0, 1, 0, 0, 0, "1", "B"),                  # открыл
                ("0xf", "ADA", 2 * h, 3, 0, n, None, "1", "A"),           # закрыл (start нет — позиция по ходу): 2 ч
                ("0xg", "DOGE", 0, 2, 0, 0, 0, "1", "A"),                 # шорт
                ("0xg", "DOGE", h, 5, 0, n, -n, "2", "B"),                # разворот: лонг с 1 ч, держится до смены бумаги
                ("0xc", "BTC", 0, 1, 0, 0, None, "1", "B")]               # открыта и не закрыта
        self.assertEqual(lv.core.trader_results(rows, 30 * h),
                         {"0xa": [3, 2, 6.0, 25 * h], "0xb": [1, 1, 1.0, 0], "0xc": [0, 0, 0.0, 30 * h],
                          "0xd": [1, 0, 0.0, 0], "0xe": [1, 0, 0.0, 0], "0xf": [1, 1, 1.0, 2 * h], "0xg": [1, 1, 1.0, 29 * h]},
                         "долгая — шорт 25 ч до разворота; лонг после разворота держится 5 ч; 0xc открыт 30 ч")
        day = 24 * h
        pick = lv.core.pick_traders({"ok": [5, 5, 1.0, day], "all": [7, 7, 3.0, 0], "r995": [200, 199, 5.0, 0],
                                     "max": [200, 200, 1.0, 0], "few": [4, 4, 1.0, 0], "bot": [201, 201, 1.0, 0],
                                     "low": [10, 9, 9.0, 0], "long": [10, 10, 9.0, day + 1], "none": [0, 0, 0.0, 0]})
        self.assertEqual(sorted(pick), ["all", "max", "ok"],
                         "5–200 закрытий, винрейт 100 % точно (99,5 % — нет, хоть во вкладке и «100 %»), "
                         "позиции закрыты в течение суток")
        with mock.patch.object(lv.core, "TRADER_WINRATE", 80):
            self.assertEqual(sorted(lv.core.pick_traders({"a": [5, 4, 1.0, 0], "b": [200, 159, 1.0, 0]})), ["a"],
                             "порог — точно: 80 % проходит, 79,5 % — нет")
        self.assertEqual(lv.core.position_after(None, "1", "B"), None)
        self.assertEqual(lv.core.position_after(0, "x", "B"), None)
        self.assertEqual(lv.core.position_after(0, "1", "?"), None)
        self.assertAlmostEqual(lv.core.his_leverage(-n, 100_000.0, 10_000 * n) or 0, 10.0)
        self.assertIsNone(lv.core.his_leverage(n, 100_000.0, 0))
        self.assertIsNone(lv.core.his_leverage(n, 0.0, 10_000 * n))
        self.assertIsNone(lv.core.his_leverage(n, math.nan, 10_000 * n))

    def test_liquidation_math(self) -> None:
        """Размер копии: наша ликвидация (кросс, весь капитал за позицию) — на
        его цене; не с той стороны — по его плечу; больше предела — предел."""
        core = lv.core
        for side, liq in ((1, 80_000.0), (-1, 120_000.0), (1, 99_000.0), (-1, 101_000.0)):
            n = core.copy_notional(20_000.0, 100_000.0, side, liq, None, 1000.0)
            self.assertAlmostEqual(core.liq_price(20_000.0, 100_000.0, n / 100_000.0, side), liq, places=3, msg=(side, liq))
        mmr = core.COPY_MMR
        self.assertAlmostEqual(core.copy_notional(1000.0, 100.0, -1, 110.0, None, 1000.0), 1000.0 * 100 / (110 * (1 + mmr) - 100))
        self.assertAlmostEqual(core.copy_notional(1000.0, 100.0, 1, 90.0, None, 1000.0), 1000.0 * 100 / (100 - 90 * (1 - mmr)))
        self.assertEqual(core.copy_notional(1000.0, 100.0, 1, 90.0, None, 5.0), 5000.0, "не больше капитал × предел")
        for side, liq in ((1, 101.0), (-1, 99.0), (1, 0.0), (1, math.nan), (1, math.inf), (1, -5.0)):
            self.assertEqual(core.copy_notional(1000.0, 100.0, side, liq, 3.0, 9.0), 3000.0, (side, liq))
            self.assertEqual(core.copy_notional(1000.0, 100.0, side, liq, None, 9.0), 0.0)
        for lev in (0.0, -1.0, math.nan, math.inf):
            self.assertEqual(core.copy_notional(1000.0, 100.0, 1, 0.0, lev, 9.0), 0.0, lev)
        self.assertEqual(core.copy_notional(1000.0, math.nan, 1, 90.0, None, 9.0), 0.0)
        self.assertEqual(core.copy_notional(1000.0, 0.0, 1, 90.0, None, 9.0), 0.0)
        self.assertEqual(core.copy_notional(0.0, 100.0, 1, 90.0, 3.0, 9.0), 0.0)
        self.assertEqual(core.copy_notional(-10.0, 100.0, 1, 90.0, 3.0, 9.0), 0.0)
        self.assertEqual(core.liq_price(1000.0, 100.0, 0.0, 1), 0.0)
        self.assertAlmostEqual(core.liq_price(1000.0, 100.0, 20.0, 1), 50 / (1 - mmr))
        self.assertAlmostEqual(core.liq_price(1000.0, 100.0, 20.0, -1), 150 / (1 + mmr))

    def test_selection_from_db(self) -> None:
        """Отбор из базы: позиция 25 ч — не трейдер дня; забаненный бот — нет;
        винрейт 90 % — нет (только 100 %)."""
        tr = self.trader([])
        self.picked("0xt")
        self.picked("0xbot")
        self.picked("0xlong")
        self.picked("0x90", wins=9)   # 90 % — уже не отбирается
        h = lv.core.HOUR_MS
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE hl_banned (wallet TEXT PRIMARY KEY, banned_at INTEGER, trades INTEGER)")
        con.execute("INSERT INTO hl_banned VALUES ('0xbot', 0, 0)")
        con.executemany("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, side, px, start_pos_nanos) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        [(1, "0xlong", "SOL", 1, self.day - 40 * h, 0, "1", "B", "150", 0),
                         (2, "0xlong", "SOL", 3, self.day - 14 * h, 0, "1", "A", "151", 10**9)])
        con.commit()
        con.close()
        self.on()
        tr.step()
        st = self.state()["leaders"]
        self.assertEqual((st["count"], [w["wallet"] for w in st["top"]]), (1, ["0xt"]))
        self.assertEqual((st["top"][0]["trades"], st["top"][0]["wins"], st["top"][0]["hold_h"]), (10, 10, 0.0))

    def test_copy_size_lev_and_follow(self) -> None:
        """Трейдер: лонг 0,5 BTC по 100 000, капитал 20 000 — фактическое
        плечо 2,5 (Hyperliquid его ликвидацию не отдал): наша позиция — 2,5 ×
        20 000 = 50 000 $ = 50 контрактов (маржа 25 % при 10×). Долил на 50 %
        (из базы) — доливаем 25; закрыл половину — закрываем половину; закрыл
        — выходим."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["ordType"], m["sz"], m["px"]), ("buy", "ioc", "50", "100200"), "не хуже +0,2 % от его входа")
        self.assertEqual([c[2]["lever"] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"], ["10"])
        op = self.state()["open"]
        self.assertEqual((op["margin_pct"], op["lev"], op["copy"]["our0"], op["wallet"]), (25.0, 10, 50.0, "0xt"))
        self.assertTrue(any("маржа 25 %, плечо 10×" in e for e in self.state()["events"]))
        self.ex.last["BTC-USDT-SWAP"] = 101_000.0
        self.his("0xt", "BTC", 0.5, 0.25, "B", 101_000.0)
        self.step(tr)
        add = self.market_orders()[-1]
        self.assertEqual((add["side"], add["ordType"], add["sz"], add["clOrdId"][:4]), ("buy", "ioc", "25", "wtad"))
        op = self.state()["open"]
        self.assertEqual(op["size"], 75.0)
        self.assertAlmostEqual(op["px"], (50 * 100_000 + 25 * 101_000) / 75)
        self.ex.last["BTC-USDT-SWAP"] = 102_000.0
        self.his("0xt", "BTC", 0.75, 0.375, "A", 102_000.0)
        self.step(tr)
        cut = self.market_orders()[-1]
        self.assertEqual((cut["side"], cut["ordType"], cut["sz"], cut.get("reduceOnly")), ("sell", "market", "37.5", True))
        self.assertEqual(self.state()["open"]["size"], 37.5)
        part = float(cut["pnl"])
        self.assertAlmostEqual(self.state()["open"]["copy"]["realized"], part)
        self.ex.last["BTC-USDT-SWAP"] = 102_500.0
        self.his("0xt", "BTC", 0.375, 0.1875, "A", 102_500.0)
        self.step(tr)
        cut2 = self.market_orders()[-1]
        self.assertEqual(cut2["sz"], "18.75")
        part += float(cut2["pnl"])
        self.assertAlmostEqual(self.state()["open"]["copy"]["realized"], part, msg="итог частичных — копится")
        self.ex.last["BTC-USDT-SWAP"] = 103_000.0
        self.his("0xt", "BTC", 0.1875, 0.1875, "A", 103_000.0)
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last["sz"], last.get("reduceOnly")), ("sell", "18.75", True))
        self.assertTrue(any("трейдер 0xt… закрыл BTC — выходим вместе с ним" in e for e in self.state()["events"]))
        [t] = self.trades()
        self.assertEqual(t["why"], "кит вышел")
        self.assertAlmostEqual(t["pnl"], round(part + float(last["pnl"]), 4))
        self.assertIsNone(self.state()["open"])
        # Новая его позиция — с другим плечом: у нас плечо то же — 10×.
        self.ex.last["BTC-USDT-SWAP"] = 100_000.0
        self.his("0xt", "BTC", 0, 0.1, "B", 100_000.0, lev=3)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "10")
        self.assertEqual([c[2]["lever"] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"], ["10"])

    def test_cap_and_unknown_share(self) -> None:
        """Его плечо 10 — у нас по пределу маржи 90 % (180 000 $); капитала
        нет — 5 % × 10×; его плечо 3 — у нас 3 (60 000 $), плечо на OKX всегда 10."""
        for acct, sz, want in ((10_000.0, 1.0, "180"), (0.0, 1.0, "10"), (10_000.0, 0.3, "60")):
            self.ex = FakeOkx()
            tr = self.go()
            self.his("0xt", "BTC", 0, sz, "B", 100_000.0, ago=MIN, lev=3, acct=acct)
            tr.step()
            [m] = self.market_orders()
            self.assertEqual(m["sz"], want, acct)
            self.assertEqual([c[2]["lever"] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"], ["10"])
            os.remove(self.db)
            shutil.rmtree(os.path.join(self.dir, "live"))

    def test_size_and_adds_by_his_liquidation(self) -> None:
        """Его ликвидация 80 000 (Hyperliquid, при входе): весь наш капитал
        20 000 $ — за позицию, и она ликвидируется там же — 98,03 контракта
        (а не 50 по плечу). Долил, ликвидация 88 000 — доливаем до 160,77
        (снова на ней); закрыл половину — закрываем половину; долил чуть, а
        ликвидация та же — не доливаем; ликвидация не с той стороны — в его
        пропорции."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.hl_orders = self.state_hl(("BTC", "0.5", "80000.0"))
        tr.step()
        [m] = self.market_orders()
        self.assertEqual(m["sz"], "98.03")
        op = self.state()["open"]
        self.assertAlmostEqual(lv.core.liq_price(20_000.0, 100_000.0, 0.9803, 1), 80_000.0, delta=20)
        self.assertEqual((op["lev"], op["margin_pct"], op["copy"]["his_prev"], op["copy"]["his_liq"]),
                         (10, 49.02, 5 * 10**8, 80_000.0))
        self.hl_orders = self.state_hl(("BTC", "1.0", "88000"))
        self.step(tr)
        add = self.market_orders()[-1]
        self.assertEqual((add["side"], add["sz"], add["clOrdId"][:4]), ("buy", "62.74", "wtad"))
        self.assertEqual(self.state()["open"]["size"], 160.77)
        self.hl_orders = self.state_hl(("BTC", "0.5", "76000"))
        self.step(tr)
        cut = self.market_orders()[-1]
        self.assertEqual((cut["side"], cut["sz"], cut.get("reduceOnly")), ("sell", "80.39", True))
        n = len(self.market_orders())
        self.hl_orders = self.state_hl(("BTC", "0.6", "50000"))   # долил, а ликвидация дальше нашей — нам не доливать
        self.step(tr)
        self.assertEqual((len(self.market_orders()), self.state()["open"]["copy"]["his_prev"]), (n, 6 * 10**8))
        self.hl_orders = self.state_hl(("BTC", "0.9", "120000"))   # не с той стороны — в его пропорции: × 1,5
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "40.19")

    def test_add_from_db_by_proportion_and_ticker_failure(self) -> None:
        """Доливка из базы (его ликвидации не знаем) — в его пропорции; цены
        OKX для расчёта по ликвидации нет — тоже в пропорции."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.hl_orders = self.state_hl(("BTC", "0.5", "80000"))
        tr.step()
        self.hl_orders = []
        self.now += 1_000   # его сделка — после снимка Hyperliquid при входе
        self.his("0xt", "BTC", 0.5, 0.25, "B", 100_000.0)
        self.step(tr)
        self.assertEqual((self.market_orders()[-1]["sz"], self.state()["open"]["copy"]["his_liq"]), ("49.01", 0.0))
        self.hl_orders = self.state_hl(("BTC", "1.5", "60000"))   # по ликвидации доливать нечего (она дальше нашей)
        real = tr.okx.ticker
        calls = [0]

        def ticker(inst: str) -> float:
            calls[0] += 1
            if calls[0] == 1:
                raise lv.OkxError("50001", "занято")
            return real(inst)
        with mock.patch.object(tr.okx, "ticker", side_effect=ticker):
            self.step(tr)
        self.assertEqual((self.market_orders()[-1]["sz"], self.state()["open"]["size"]), ("32.96", 180.0),
                         "цены нет — в его пропорции (× 2), но не больше предела маржи: 90 % капитала × 10")

    def test_one_at_a_time_and_only_picked(self) -> None:
        tr = self.go()
        self.picked("0xu")
        self.his("0xz", "STX", 0, 1000.0, "B", 0.5, ago=2 * MIN)      # не отобран
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        tr.step()
        self.assertEqual([m["instId"] for m in self.market_orders()], ["STX-USDT-SWAP"],
                         "одна позиция за раз: у обоих цена годная — свежий первым; не отобранный — нет")
        self.assertEqual(tr.watch, {}, "вошли — остальные ждущие сигналы сняты")
        self.his("0xt", "ETH", 0, 1.0, "B", 3000.0)
        self.step(tr)
        self.assertEqual((len(self.market_orders()), self.state()["last_skip"]["code"]), (1, "own_open"))
        self.assertIn(("ETH", 1, "0xt"), tr.watch, "пока своя позиция — сигнал ждёт (до 2 часов)")

    def test_flip_and_small_change(self) -> None:
        """Долил 2 % — мелочь, не гоняем ордером; развернул — выходим."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.his("0xt", "BTC", 0.5, 0.01, "B", 100_000.0)
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "2 % — без ордера")
        self.his("0xt", "BTC", 0.51, 1.0, "A", 100_000.0)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["side"], "sell")
        self.assertTrue(any("трейдер 0xt… развернул BTC" in e for e in self.state()["events"]))

    def test_resize_rounds_down_to_lot(self) -> None:
        """Наш объём — вниз по шагу бумаги: 50 × 0,83333 / 0,5 = 83,333 → 83,33."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.his("0xt", "BTC", 0.5, 0.33333, "B", 100_000.0)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "33.33")

    def test_add_to_old_position_is_no_signal(self) -> None:
        """Долил в позицию, открытую раньше, — не новая позиция: не входим."""
        tr = self.go()
        self.his("0xt", "BTC", 0.5, 0.25, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual(self.market_orders(), [])

    def state_hl(self, *pos: tuple[str, ...]) -> dict:
        """Ответ Hyperliquid clearinghouseState: позиции (бумага, szi[, цена ликвидации])."""
        return {"marginSummary": {"accountValue": "10000"},
                "assetPositions": [{"type": "oneWay", "position": {"coin": p[0], "szi": p[1],
                                                                   "liquidationPx": p[2] if len(p) > 2 else None}}
                                   for p in pos]}

    def test_mirror_by_time_from_hl(self) -> None:
        """Раз в 30 с — его позиция с Hyperliquid: сработал его тейк на
        половину — мы закрываем половину сразу, не дожидаясь базы; его сделка
        в базе потом — второй раз не закрывает; позиции нет — выходим."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.hl_orders = self.state_hl(("BTC", "0.5"), ("ETH", "-3"))
        tr.step()
        self.step(tr)
        self.assertEqual(self.hl_calls[-1], {"type": "clearinghouseState", "user": "0xt"})
        self.assertEqual(len(self.market_orders()), 1, "позиция та же — ничего")
        self.hl_orders = self.state_hl(("BTC", "0.25"))
        calls = len(self.hl_calls)
        self.now += 20_000
        tr.last_sync = 0
        tr.step()
        self.assertEqual((len(self.hl_calls), len(self.market_orders())), (calls, 1), "не чаще раза в 30 с")
        self.now += 10_000
        tr.last_sync = 0
        tr.step()
        cut = self.market_orders()[-1]
        self.assertEqual((cut["side"], cut["sz"], cut.get("reduceOnly")), ("sell", "25", True))
        self.his("0xt", "BTC", 0.5, 0.1, "A", 100_000.0, ago=5_000)     # база записала позже его первое закрытие (0,5 → 0,4)
        self.step(tr)
        self.assertEqual((len(self.market_orders()), self.state()["open"]["size"]), (2, 25.0),
                         "сделка из базы — раньше снимка Hyperliquid: уже учтена, назад не доливаем")
        self.hl_orders = self.state_hl(("ETH", "-3"))
        self.step(tr)
        self.assertTrue(any("трейдер 0xt… закрыл BTC (по Hyperliquid) — выходим вместе с ним" in e for e in self.state()["events"]))
        self.assertEqual(self.market_orders()[-1]["sz"], "25")

    def test_hl_failure_or_garbage_never_closes(self) -> None:
        """Hyperliquid не ответил или ответ не похож на счёт — позицию не трогаем."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        for bad in (OSError("нет связи"), {"assetPositions": []}, {"marginSummary": {}, "assetPositions": "x"},
                    self.state_hl(("BTC", "abc")), self.state_hl(("BTC", "NaN")), [], "мусор"):
            self.hl_orders = bad
            self.now += 30_000
            tr.last_sync = 0
            tr.step()
            self.assertEqual((len(self.market_orders()), self.state()["open"]["size"]), (1, 50.0), repr(bad))
        self.assertTrue(any("позиция трейдера не получена" in x for x in self.logs))

    def test_short_flip_on_dex_coin(self) -> None:
        """Шорт по xyz: — запрос с dex; он развернулся в лонг — выходим."""
        tr = self.go()
        self.ex.instr["XYZ100-USDT-SWAP"] = {"instId": "XYZ100-USDT-SWAP", "state": "live", "ctVal": "1", "ctMult": "1",
                                             "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
        self.ex.last["XYZ100-USDT-SWAP"] = 20_000.0
        with mock.patch.dict(lv.core.OKX_ALIASES, {"XYZ100": "XYZ100"}):
            self.his("0xt", "xyz:XYZ100", 0, 2.0, "A", 20_000.0, ago=MIN, lev=10, acct=20_000.0)
            tr.step()
            self.assertEqual(self.market_orders()[0]["side"], "sell")
            self.hl_orders = self.state_hl(("xyz:XYZ100", "-1"))
            self.step(tr)
            self.assertEqual(self.hl_calls[-1], {"type": "clearinghouseState", "user": "0xt", "dex": "xyz"})
            self.assertEqual((self.market_orders()[-1]["side"], self.market_orders()[-1]["sz"]), ("buy", "1"), "половину — откупили")
            self.hl_orders = self.state_hl(("xyz:XYZ100", "3"))
            self.step(tr)
        self.assertTrue(any("трейдер 0xt… развернул xyz:XYZ100 (по Hyperliquid)" in e for e in self.state()["events"]))

    def test_trader_gone_before_entry(self) -> None:
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=2 * MIN)
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertEqual(self.state()["last_skip"]["code"], "whale_out")

    def test_ninety_percent_closed_exits_all(self) -> None:
        """Закрыл 90 % позиции и больше (от самой большой за копию) —
        закрываем всё: долил до 1,0, закрыл до 0,15 (85 %) — та же доля; до
        0,1 (ровно 90 %) — выходим целиком."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        for szi, want in (("1.0", 100.0), ("0.15", 15.0)):
            self.hl_orders = self.state_hl(("BTC", szi))
            self.step(tr)
            self.assertEqual(self.state()["open"]["size"], want, szi)
        self.assertEqual(self.state()["open"]["copy"]["his_max"], 10**9)
        self.hl_orders = self.state_hl(("BTC", "0.1"))
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last["sz"], last.get("reduceOnly")), ("sell", "15", True))
        self.assertTrue(any("трейдер 0xt… закрыл 90 % BTC и больше — закрываем всё вместе с ним" in e
                            for e in self.state()["events"]))
        [t] = self.trades()
        self.assertEqual(t["why"], "кит вышел")
        self.assertIsNone(self.state()["open"])

    def test_ninety_percent_closed_from_db_and_before_entry(self) -> None:
        """Из базы: 0,5 → 0,05 — выходим целиком; по Hyperliquid при входе у
        него осталось 10 % — не входим."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.now += 1_000
        self.his("0xt", "BTC", 0.5, 0.45, "A", 100_000.0)
        self.step(tr)
        self.assertEqual((self.market_orders()[-1]["sz"], self.trades()[0]["why"]), ("50", "кит вышел"))
        self.ex = FakeOkx()
        os.remove(self.db)
        shutil.rmtree(os.path.join(self.dir, "live"))
        tr = self.go()
        self.hl_orders = self.state_hl(("BTC", "0.05"))
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "whale_out"))
        self.assertTrue(lv.core.copy_closed(10**8, 10**9) and not lv.core.copy_closed(10**8 + 1, 10**9))
        self.assertTrue(lv.core.copy_closed(-10**8, -10**9), "шорт — по модулю")

    def test_entry_not_worse_than_his_by_0_2_pct(self) -> None:
        """Цена хуже его входа больше чем на 0,2 % — ждём; вернулась —
        входим IOC с границей «его вход × 1,002»; лучше его входа —
        входим сразу; шорт — зеркально; ждали дольше 10 минут — нет."""
        tr = self.go()
        self.ex.last["BTC-USDT-SWAP"] = 100_400.0
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "chase"))
        self.assertIn("хуже входа трейдера 100000 больше чем на 0.2 %", self.state()["last_skip"]["why"])
        self.ex.last["BTC-USDT-SWAP"] = 100_250.0      # +0,25 % — ещё ждём
        self.step(tr)
        self.assertEqual(self.market_orders(), [])
        self.ex.last["BTC-USDT-SWAP"] = 100_200.0      # ровно +0,2 % — можно
        self.step(tr)
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["px"]), ("buy", "100200"))
        self.assertTrue(any("вход не хуже 0.2 % от входа трейдера" in e for e in self.state()["events"]))
        for last, ago, want in ((99_000.0, MIN, "100200"), (100_400.0, 11 * MIN, None)):
            self.ex = FakeOkx()
            os.remove(self.db)
            shutil.rmtree(os.path.join(self.dir, "live"))
            tr = self.go()
            self.ex.last["BTC-USDT-SWAP"] = last
            self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=ago)
            tr.step()
            self.assertEqual([o["px"] for o in self.market_orders()], [want] if want else [], (last, ago))
        self.ex = FakeOkx()
        os.remove(self.db)
        shutil.rmtree(os.path.join(self.dir, "live"))
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "A", 100_000.0, ago=MIN)
        for last, want in ((99_750.0, []), (99_800.0, ["99800"])):     # шорт: не ниже его входа × 0,998
            self.ex.last["BTC-USDT-SWAP"] = last
            self.step(tr)
            self.assertEqual([(o["side"], o["px"]) for o in self.market_orders()], [("sell", p) for p in want], last)

    def test_waits_two_hours_for_any_trader(self) -> None:
        """Ждём за всеми отобранными сразу до 2 часов: BTC — цена +0,4 % от его
        входа; через час STX другого трейдера с годной ценой — входим в STX,
        сигнал BTC снят. Трейдер вышел, пока ждали, — его сигнал снят. Цена
        вернулась позже 2 часов — нет."""
        tr = self.go()
        self.picked("0xu")
        self.ex.last["BTC-USDT-SWAP"] = 100_400.0
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        for _ in range(6):
            self.now += 10 * MIN
            tr.step()
        self.assertEqual((self.market_orders(), list(tr.watch)), ([], [("BTC", 1, "0xt")]), "ждём час")
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        self.assertEqual([m["instId"] for m in self.market_orders()], ["STX-USDT-SWAP"])
        self.assertEqual(tr.watch, {})
        for case in ("out", "late"):
            self.ex = FakeOkx()
            os.remove(self.db)
            shutil.rmtree(os.path.join(self.dir, "live"))
            tr = self.go()
            self.ex.last["BTC-USDT-SWAP"] = 100_400.0
            self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
            tr.step()
            if case == "out":
                self.now += 30 * MIN
                self.his("0xt", "BTC", 0.5, 0.45, "A", 100_000.0)   # закрыл 90 % — тоже «вышел»
                self.step(tr)
                self.assertEqual((tr.watch, self.state()["last_skip"]["code"]), ({}, "whale_out"), case)
            else:
                self.now += 2 * lv.core.HOUR_MS
                self.ex.last["BTC-USDT-SWAP"] = 100_000.0
                self.step(tr)
                self.assertEqual(tr.watch, {}, case)
            self.assertEqual(self.market_orders(), [], case)

    def test_restart_picks_up_signals_of_last_two_hours(self) -> None:
        """Служба перезапустилась (автодеплой): первый опрос — сделки за 2 часа
        (его позиция 90 минут назад ждёт цену дальше), дальше — за 10 минут."""
        tr = self.go()
        self.ex.last["BTC-USDT-SWAP"] = 100_400.0
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=90 * MIN)
        self.his("0xt", "STX", 0, 1000.0, "B", 0.5, ago=125 * MIN)     # старше 2 часов — нет
        tr.step()
        self.assertEqual(list(tr.watch), [("BTC", 1, "0xt")])
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5, ago=60 * MIN)       # записалась поздно — не сигнал
        self.picked("0xu")
        self.step(tr)
        self.assertEqual(list(tr.watch), [("BTC", 1, "0xt")])
        self.ex.last["BTC-USDT-SWAP"] = 100_000.0
        self.step(tr)
        self.assertEqual([m["instId"] for m in self.market_orders()], ["BTC-USDT-SWAP"])

    def test_trader_gone_by_hl_before_entry(self) -> None:
        """В базе он ещё в лонге, а по Hyperliquid уже закрыл или развернул — не входим."""
        for pos in ((("ETH", "1"),), (("BTC", "-0.5", "120000"),)):
            self.ex = FakeOkx()
            tr = self.go()
            self.hl_orders = self.state_hl(*pos)
            self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
            tr.step()
            self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "whale_out"), pos)
            os.remove(self.db)
            shutil.rmtree(os.path.join(self.dir, "live"))

    def test_db_error_while_following_keeps_position(self) -> None:
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        with mock.patch.object(tr.sig, "wallet_fills", side_effect=sqlite3.OperationalError("занята")):
            self.step(tr)
        self.assertNotIn("exit", self.state()["open"])

    def test_failed_resize_retried_after_a_minute(self) -> None:
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
        real = tr.okx.order
        with mock.patch.object(tr.okx, "order", side_effect=lv.OkxError("50001", "занято")):
            self.step(tr)
        self.assertEqual(self.state()["open"]["size"], 50.0)
        tr.okx.order = real  # type: ignore[method-assign]
        self.now += 30_000
        tr.last_sync = 0
        tr.step()
        self.assertEqual(self.state()["open"]["size"], 50.0, "через 30 с — ещё нет")
        self.step(tr)
        self.assertEqual(self.state()["open"]["size"], 100.0)


class EeaTest(Base):
    def test_european_account_trades_xperp_not_usdt_swap(self) -> None:
        """OKX EEA: бессрочные — FUTURES «BTC-USD_UM_XPERP-310815», а
        BTC-USDT-SWAP в каталоге есть, но торговать им нельзя (50124). Бот
        берёт XPERP; размер контракта может быть в монете или в долларах."""
        self.ex.reject["BTC-USDT-SWAP"] = "50124"
        for ccy, ct_val in (("BTC", "0.0001"), ("USD", "100")):
            self.ex = FakeOkx("long_short_mode")
            self.ex.reject["BTC-USDT-SWAP"] = "50124"
            x = "BTC-USD_UM_XPERP-310815"
            self.ex.instr[x] = {"instId": x, "instType": "FUTURES", "state": "live", "ctVal": ct_val, "ctMult": "1",
                                "ctValCcy": ccy, "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
            self.ex.instr["ETH-USD_UM_XPERP-310815"] = {**self.ex.instr[x], "instId": "ETH-USD_UM_XPERP-310815"}
            self.ex.last[x] = 100_000.0
            tr = self.trader(self.whales())
            self.on()
            tr.step()
            [m] = self.market_orders()
            # 10 000 $ позиции: контракт 0,0001 BTC × 100 000 = 10 $ → 1000; контракт 100 $ → 100.
            ct_usd = float(ct_val) * (1 if ccy == "USD" else 100_000)
            self.assertEqual((m["instId"], m["sz"]), (x, str(int(10_000 / ct_usd))), ccy)
            self.assertAlmostEqual(tr.st["open"]["notional"], 10_000, delta=1)
            [tp] = [o for o in self.ex.orders if o["ordType"] == "limit"]
            self.assertEqual((tp["instId"], tp["px"], tp["posSide"]), (x, "101500", "long"))
            self.assertFalse(any(c[2].get("instId") == "BTC-USDT-SWAP" for c in self.ex.calls if c[1] == "/api/v5/trade/order"))
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_xperp_tp_is_seen_not_duplicated_and_close_recorded(self) -> None:
        """Европейский контракт (FUTURES): бот видит свой тейк и не ставит его
        заново каждые 15 секунд; после закрытия берёт PnL из истории FUTURES."""
        x = "BTC-USD_UM_XPERP-310815"
        self.ex = FakeOkx("long_short_mode")
        self.ex.instr[x] = {"instId": x, "instType": "FUTURES", "state": "live", "ctVal": "0.0001", "ctMult": "1",
                            "ctValCcy": "BTC", "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
        self.ex.last[x] = 100_000.0
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        for _ in range(3):
            self.now += 2 * MIN
            tr.last_sync = 0
            tr.step()
        self.assertEqual(len([o for o in self.ex.orders if o["ordType"] == "limit"]), 1, "тейк один, не дубли")
        self.now += 10 * MIN
        self.ex.pos = []
        self.ex.history = [{"instId": x, "uTime": str(self.now), "realizedPnl": "77.0", "closeAvgPx": "101500"}]
        tr.last_sync = 0
        tr.step()
        with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
            [t] = [json.loads(v) for v in f]
        self.assertEqual((t["inst"], t["pnl"], t["why"]), (x, 77.0, "тейк"))
        self.assertEqual(lv.inst_type(x), "FUTURES")
        self.assertEqual(lv.inst_type("BTC-USDT-SWAP"), "SWAP")

    def test_global_account_without_xperp_keeps_usdt_swap(self) -> None:
        tr = self.trader(self.whales())
        self.assertEqual(tr.inst_for("BTC"), "BTC-USDT-SWAP")


class RejectTest(Base):
    def test_refused_instrument_is_excluded_and_next_signal_trades(self) -> None:
        """OKX не даёт торговать самой бумагой (51155 — ограничение по стране):
        позиции нет, бумага исключена на неделю, бот не долбит её ордерами и
        входит по следующему сигналу в другую бумагу."""
        self.ex.reject["STX-USDT-SWAP"] = "51155"
        fills = [fill(1, "0xa", "STX", 1, self.now - 4 * MIN, 50_000, 0.5),
                 fill(2, "0xb", "STX", 1, self.now - 3 * MIN, 50_000, 0.5),
                 fill(3, "0xa", "BTC", 1, self.now - 2 * MIN, 50_000, 100_000),
                 fill(4, "0xb", "BTC", 1, self.now - 1 * MIN, 50_000, 100_000)]
        # BTC — раньше в списке «свежих первыми» нельзя: сначала пробуем STX.
        fills = [fills[2], fills[3], fills[0], fills[1]]
        fills = [(i + 1, *f[1:]) for i, f in enumerate(fills)]
        fills[2] = (3, "0xa", "STX", 1, self.now - MIN // 2, int(50_000e9), str(50_000 / 0.5))
        fills[3] = (4, "0xb", "STX", 1, self.now - MIN // 3, int(50_000e9), str(50_000 / 0.5))
        tr = self.trader(fills)
        self.on()
        tr.step()
        st = self.state()
        self.assertTrue(st["blocked"]["STX-USDT-SWAP"]["permanent"])
        self.assertNotIn("entering", st)
        self.assertEqual(st["open"]["inst"], "BTC-USDT-SWAP", "после отказа — следующий сигнал")
        tries = [c for c in self.ex.calls if c[1] == "/api/v5/trade/order" and c[2].get("instId") == "STX-USDT-SWAP"]
        self.assertEqual(len(tries), 1)
        self.assertTrue(any("исключена на 7 дней" in e for e in st["events"]))
        # Позицию закрыли — новые киты по STX: не пробуем (неделя), причина — в пропуске.
        self.ex.pos = []
        tr.st["open"] = None
        tr.positions = []
        self.assertIn("OKX не даёт торговать", tr.try_enter({"coin": "STX", "side": 1, "ts": self.now,
                                                             "whales": 2, "ref_px": 0.5}))
        self.assertEqual(len([c for c in self.ex.calls if c[1] == "/api/v5/trade/order"
                              and c[2].get("instId") == "STX-USDT-SWAP"]), 1)

    def test_refused_instrument_stays_excluded_for_a_week(self) -> None:
        self.ex.reject["BTC-USDT-SWAP"] = "51001"
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        del self.ex.reject["BTC-USDT-SWAP"]
        sig = {"coin": "BTC", "side": 1, "ts": self.now, "whales": 2, "ref_px": 100_000}
        tr.sig.balance = lambda *_a: (50_000.0, 0.0, 1)  # type: ignore[method-assign]  # сильная сторона — лонг
        self.now += 86_400_000  # сутки — ещё исключена
        self.assertIn("OKX не даёт торговать", tr.try_enter({**sig, "ts": self.now}))
        self.now += 7 * 86_400_000  # неделя прошла — снова пробуем
        self.assertEqual(tr.try_enter({**sig, "ts": self.now}), "")

    def test_key_closed_market_pauses_market_not_instruments(self) -> None:
        """Как было на сервере владельца: OKX отклоняет каждый ордер 50124
        («ключу не разрешена торговля на рынке»). Это про ключ, не про бумагу:
        ни одна бумага не исключается; рынок — пауза 30 минут (одна проверка
        ордером, а не по ордеру на каждый сигнал); ключ исправили — следующий
        сигнал входит, в том числе по BTC."""
        self.ex.reject["BTC-USDT-SWAP"] = self.ex.reject["STX-USDT-SWAP"] = "50124"
        stx = [fill(10, "0xc", "STX", 1, self.now - 3 * MIN, 50_000, 0.5), fill(11, "0xd", "STX", 1, self.now - 2 * MIN, 50_000, 0.5)]
        tr = self.trader(self.whales() + stx)
        self.on()
        tr.step()
        st = self.state()
        tries = [c for c in self.ex.calls if c[1] == "/api/v5/trade/order"]
        self.assertEqual(len(tries), 1, "второй сигнал — без ордера: рынок на паузе")
        self.assertEqual(st["blocked"], {}, "бумаги не исключены")
        self.assertIn("SWAP", st["market_block"])
        self.assertIn("ключу OKX закрыт рынок", st["last_skip"]["why"])
        self.assertEqual(st["last_skip"]["code"], "market")
        self.assertTrue(any("Бумаги не исключаются" in e for e in st["events"]))
        self.assertIn("50124", st["key_problem"]["why"])
        # Ключ исправили; через 31 минуту — снова пробуем, и BTC входит.
        del self.ex.reject["BTC-USDT-SWAP"]
        self.now += 31 * MIN
        sig = {"coin": "BTC", "side": 1, "ts": self.now, "whales": 2, "ref_px": 100_000}
        self.assertEqual(tr.try_enter(sig), "")
        self.assertEqual(tr.st["open"]["inst"], "BTC-USDT-SWAP")
        self.assertNotIn("key_problem", tr.st, "ордер прошёл — проблемы ключа нет")

    def test_closed_swap_market_does_not_stop_xperp(self) -> None:
        """Закрыт один рынок (USDT-SWAP на европейском счёте) — европейские
        бессрочные (FUTURES) торгуются дальше."""
        x = "BTC-USD_UM_XPERP-310815"
        self.ex.instr[x] = {"instId": x, "instType": "FUTURES", "state": "live", "ctVal": "0.0001", "ctMult": "1",
                            "ctValCcy": "BTC", "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
        self.ex.last[x] = 100_000.0
        self.ex.reject["STX-USDT-SWAP"] = "50124"
        stx = [fill(10, "0xc", "STX", 1, self.now - 3 * MIN, 50_000, 0.5), fill(11, "0xd", "STX", 1, self.now - MIN // 2, 50_000, 0.5)]
        tr = self.trader(self.whales() + stx)
        self.on()
        tr.step()
        self.assertEqual(self.state()["open"]["inst"], x)
        self.assertIn("SWAP", self.state()["market_block"])

    def test_skip_counter_by_reason_per_hour_for_a_day(self) -> None:
        """Счётчик пропусков: по причинам, один сигнал с одной причиной за
        час — один раз; старше суток — не считается."""
        self.ex.last["BTC-USDT-SWAP"] = 100_500  # цена ушла дальше 0,3 %
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        con = sqlite3.connect(self.db)
        con.executemany(INS,
                        [fill(20 + i, f"0x{i}", "BTC", 1, self.now + i * 1000, 50_000, 100_000) for i in range(3)])
        con.commit()
        con.close()
        self.now += 5000
        tr.step()   # новые сделки китов по той же бумаге — тот же сигнал, счёт не растёт
        total = lambda: sum(sum(v.values()) for v in self.state()["skips"].values())  # noqa: E731
        self.assertEqual(total(), 1)
        self.assertEqual(next(iter(self.state()["skips"].values())), {"chase": 1})
        tr.count_skip({"coin": "ETH", "side": -1}, "no_inst")
        tr.save()
        self.assertEqual(total(), 2)
        self.now += 25 * 3_600_000
        tr.count_skip({"coin": "SOL", "side": 1}, "no_inst")
        tr.save()
        self.assertEqual(list(self.state()["skips"].values()), [{"no_inst": 1}], "старше суток — убрано")

    def test_other_order_error_pauses_coin_15_min(self) -> None:
        self.ex.reject["BTC-USDT-SWAP"] = "51008"  # мало маржи — не про бумагу
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        b = self.state()["blocked"]["BTC-USDT-SWAP"]
        self.assertFalse(b["permanent"])
        self.assertIn("маржи", b["why"])
        self.now += 16 * MIN
        del self.ex.reject["BTC-USDT-SWAP"]
        self.assertEqual(tr.try_enter({"coin": "BTC", "side": 1, "ts": self.now, "whales": 2, "ref_px": 100_000}), "")


class RecoverTest(Base):
    """Служба упала между рыночным ордером и записью сделки: позиция есть,
    бот её «не знает». После перезапуска — узнаёт свою по метке ордера и
    ставит тейк; ручную позицию владельца своей не считает."""

    def crash_after_order(self) -> lv.Trader:
        tr = self.trader(self.whales())
        self.on()
        real_order = tr.okx.order

        def order_then_crash(body):
            real_order(body)
            if body["ordType"] == "ioc":
                raise SystemExit("упала")
            return ""

        tr.okx.order = order_then_crash  # type: ignore[method-assign]
        with self.assertRaises(SystemExit):
            tr.step()
        return tr

    def test_restart_adopts_own_position_and_places_tp(self) -> None:
        self.crash_after_order()
        self.assertEqual(len(self.ex.pos), 1)
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [], "тейка нет")
        st = self.state()
        self.assertIsNone(st["open"])
        self.assertEqual(st["entering"]["inst"], "BTC-USDT-SWAP")
        # Перезапуск службы: новый трейдер с тем же каталогом.
        tr = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                       clock=lambda: self.now, log=self.logs.append)
        tr.sync()  # первая сверка шага после перезапуска
        tr.save()
        st = self.state()
        self.assertEqual((st["open"]["inst"], st["open"]["tp"], st["open"]["whales"]), ("BTC-USDT-SWAP", 101500.0, 2))
        self.assertNotIn("entering", st)
        [tp] = [o for o in self.ex.orders if o["ordType"] == "limit"]
        self.assertEqual((tp["side"], tp["px"]), ("sell", "101500"))
        tr.last_sync = 0
        tr.step()
        self.assertEqual(len([o for o in self.ex.orders if o["ordType"] == "limit"]), 1, "тейк не дублируется")
        self.assertEqual(len(self.market_orders()), 1, "повторного входа нет")

    def test_old_version_entering_adopted_with_whales_and_stop(self) -> None:
        """Запись «входим» прежней версии (рыночный вход, без лимита): ордер
        исполнен, позиция есть — принять её с китами и стопом из записи."""
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "10", "posSide": "net", "avgPx": "100000", "markPx": "100000"}]
        self.ex.orders.append({"instId": "BTC-USDT-SWAP", "ordId": "7", "clOrdId": "wtin7", "side": "buy",
                               "ordType": "market", "state": "filled", "accFillSz": "10", "avgPx": "100000", "cTime": str(T0)})
        tr = self.trader(self.whales())
        tr.st["entering"] = {"inst": "BTC-USDT-SWAP", "cl": "wtin7", "at": self.now, "coin": "BTC", "side": 1,
                             "whales": 2, "wallets": {"0xa": 1, "0xb": 2}, "stop": 98_500.0}
        tr.sync()
        [op] = tr.st["opens"]
        self.assertEqual((op["wallets"], op["stop"], op["adopted"]), ({"0xa": 1, "0xb": 2}, 98_500.0, True))
        self.assertNotIn("entering", tr.st)

    def test_lost_record_found_by_order_tag(self) -> None:
        self.crash_after_order()
        os.remove(os.path.join(self.dir, "live", "state.json"))  # и запись «входим» потерялась
        tr = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                       clock=lambda: self.now, log=self.logs.append)
        tr.sync()  # первая сверка шага после перезапуска
        tr.save()
        tr.step()
        self.assertEqual(self.state()["open"]["inst"], "BTC-USDT-SWAP")
        self.assertEqual(len([o for o in self.ex.orders if o["ordType"] == "limit"]), 1)

    def test_our_order_in_other_direction_is_not_adoption(self) -> None:
        """На счёте — лонг владельца; в истории — наш прошлый вход в шорт по той
        же бумаге (давно закрыт): чужую позицию своей не считать."""
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "3", "posSide": "net", "avgPx": "100000", "markPx": "100000"}]
        self.ex.orders.append({"instId": "BTC-USDT-SWAP", "ordId": "77", "clOrdId": "wtin1", "side": "sell",
                               "ordType": "market", "state": "filled", "cTime": str(T0)})
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.assertIsNone(self.state()["open"])
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [])

    def test_manual_position_is_not_adopted(self) -> None:
        self.ex.pos = [{"instId": "ETH-USDT-SWAP", "pos": "-3", "posSide": "net", "avgPx": "3000"}]
        self.ex.orders.append({"instId": "ETH-USDT-SWAP", "ordId": "99", "clOrdId": "", "side": "sell",
                               "ordType": "market", "state": "filled", "cTime": str(T0)})  # руками — без нашей метки
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        # Ручная — не своя: не принята, тейк на неё не ставится; бот входит
        # своей сделкой (5 %), и тейк — только на неё.
        self.assertEqual(self.state()["open"]["inst"], "BTC-USDT-SWAP")
        self.assertEqual([o["instId"] for o in self.ex.orders if o["ordType"] == "limit"], ["BTC-USDT-SWAP"])
        self.assertFalse(any(o.get("instId") == "ETH-USDT-SWAP" and o.get("clOrdId", "").startswith("wt")
                             for o in self.ex.orders))


class ReviewTest(Base):
    """Ошибки, найденные построчной ревизией, — каждая закрыта проверкой."""

    def add_fills(self, rows: list[tuple]) -> None:
        con = sqlite3.connect(self.db)
        con.executemany(INS, rows)
        con.commit()
        con.close()

    def stx(self, tid: int = 10, ago: int = 2) -> list[tuple]:
        return [fill(tid, "0xc", "STX", 1, self.now - ago * MIN - MIN, 50_000, 0.5),
                fill(tid + 1, "0xd", "STX", 1, self.now - ago * MIN, 50_000, 0.5)]

    def test_network_failure_after_entry_order_never_sends_second(self) -> None:
        """Лимит входа ушёл, а проверка исполнения упала обрывом сети: на
        следующем шаге новый сигнал по другой бумаге — второго ордера входа
        нет; своя позиция принята по метке, тейк поставлен."""
        tr = self.trader(self.whales())
        self.on()
        real = tr.okx.get_order
        tr.okx.get_order = mock.Mock(side_effect=OSError("обрыв"))  # type: ignore[method-assign]
        with self.assertRaises(OSError):
            tr.step()
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual(self.state()["entering"]["inst"], "BTC-USDT-SWAP")
        tr.okx.get_order = real  # type: ignore[method-assign]
        # Биржа ещё не показывает позицию в списке — а сигнал по другой бумаге уже есть.
        shown, self.ex.pos = self.ex.pos, []
        self.now += MIN
        self.add_fills(self.stx())
        tr.last_sync = 0
        tr.step()

        def btc(kind: str) -> list:
            return [o for o in self.ex.orders if o["ordType"] == kind and o["instId"] == "BTC-USDT-SWAP"]

        self.assertEqual(len(btc("ioc")), 1, "второго входа в BTC нет")
        self.ex.pos = [*shown, *self.ex.pos]
        tr.last_sync = 0
        tr.step()
        st = self.state()
        self.assertEqual(st["open"]["inst"], "BTC-USDT-SWAP")
        self.assertNotIn("entering", st)
        self.assertEqual(len(btc("limit")), 1, "тейк BTC — один")
        self.assertEqual(len(btc("ioc")), 1)

    def test_gateway_error_on_order_is_not_a_refusal(self) -> None:
        """Шлюз ответил 502 (не JSON), а ордер на бирже исполнился: это не
        отказ — бумага не исключается, следующий сигнал в том же шаге не
        входит, позиция принимается сверкой."""
        tr = self.trader(self.whales() + self.stx())
        self.on()
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["ordType"] == "ioc":
                raise lv.OkxError("502", "HTTP")
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        tr.step()
        self.assertEqual(len(self.market_orders()), 1, "второй сигнал не вошёл")
        st = self.state()
        self.assertIn("entering", st)
        self.assertEqual(st.get("blocked", {}), {}, "бумага не исключена")
        self.assertIn("ещё не исполнен", st["last_skip"]["why"])
        tr.okx.order = real  # type: ignore[method-assign]
        tr.last_sync = 0
        tr.step()
        self.assertIn(self.state()["open"]["inst"], ("BTC-USDT-SWAP", "STX-USDT-SWAP"))
        # Первый вход подтверждён сверкой (повтора ордера нет), второй сигнал
        # ждал и входит — на другую бумагу.
        insts = [o["instId"] for o in self.market_orders()]
        self.assertEqual(sorted(insts), ["BTC-USDT-SWAP", "STX-USDT-SWAP"], "по одному ордеру на бумагу")

    def test_unconfirmed_fill_is_not_recorded_as_position(self) -> None:
        """Биржа приняла ордер входа, он висит (state live, исполнено 0):
        позицию не записывать — ждать сверки."""
        tr = self.trader(self.whales())
        self.on()
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["ordType"] == "ioc":
                self.ex.orders[-1].update(state="live", accFillSz="0")
                self.ex.pos.clear()
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        tr.step()
        st = self.state()
        self.assertIsNone(st["open"])
        self.assertEqual(st["entering"]["inst"], "BTC-USDT-SWAP")
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit"], [])

    def test_unconfirmed_entry_expires_after_10_minutes(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.st["entering"] = {"inst": "BTC-USDT-SWAP", "cl": "wtin404", "at": self.now, "coin": "BTC", "side": 1}
        tr.sync()
        self.assertIn("entering", tr.st, "ещё ждём")
        self.now += 11 * MIN
        tr.sync()
        self.assertNotIn("entering", tr.st)

    def test_tp_filled_while_owner_added_to_position(self) -> None:
        """Режим net: бот в лонге 10, владелец докупил 15 руками; тейк бота
        исполнился — позиция 15 (ручная). Сделка записана, нового тейка на
        ручную часть нет."""
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        tp = next(o for o in self.ex.orders if o["ordType"] == "limit")
        tp.update(state="filled", avgPx="101500", accFillSz="10", pnl="100", fee="-5", fillTime=str(self.now + 5 * MIN))
        self.ex.pos[0]["pos"] = "15"
        self.now += 10 * MIN
        tr.last_sync = 0
        tr.step()
        with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
            [t] = [json.loads(x) for x in f]
        self.assertEqual((t["why"], t["pnl"], t["px_out"]), ("тейк", 100.0, 101500.0))
        self.assertIsNone(self.state()["open"])
        self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"], [])

    def test_long_short_owner_opposite_position_is_not_bots(self) -> None:
        """Режим long/short: бот в лонге BTC, владелец открыл шорт BTC руками.
        Лонг бота закрыт (тейком или руками, тейк снят) — бот видит закрытие,
        а не принимает шорт владельца за свой и не ставит на него тейк."""
        for tp_state, why in (("filled", "тейк"), ("canceled", "закрыта")):
            self.ex = FakeOkx("long_short_mode")
            tr = self.trader(self.whales())
            self.on()
            tr.step()
            next(o for o in self.ex.orders if o["ordType"] == "limit")["state"] = tp_state
            self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "4", "posSide": "short", "avgPx": "100500",
                            "markPx": "100500"}]
            self.now += 10 * MIN
            px = "101500" if tp_state == "filled" else "100200"
            self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "9", "closeAvgPx": px}]
            tr.last_sync = 0
            tr.step()
            self.assertIsNone(self.state()["open"], tp_state)
            self.assertEqual([o for o in self.ex.orders if o["ordType"] == "limit" and o["state"] == "live"], [], tp_state)
            with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
                self.assertEqual(json.loads(f.readlines()[-1])["why"], why)
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "live", "state.json"))

    def test_cancel_failure_after_close_records_trade_once(self) -> None:
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        self.ex.pos = []
        self.now += 10 * MIN
        self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "-3", "closeAvgPx": "99990"}]
        tr.okx.cancel = mock.Mock(side_effect=lv.OkxError("50001", "сервис занят"))  # type: ignore[method-assign]
        for _ in range(3):
            tr.last_sync = 0
            tr.step()
        with open(os.path.join(self.dir, "live", "trades.jsonl"), encoding="utf-8") as f:
            self.assertEqual(len(f.readlines()), 1, "закрытие записано один раз")
        self.assertTrue(any("остаток тейка не снят" in x for x in self.logs))

    def test_history_failure_blocks_entries_until_checked(self) -> None:
        """Позиция на счёте, история ордеров недоступна: своя она или ручная —
        неизвестно; новых входов нет, пока не проверено."""
        self.ex.pos = [{"instId": "ETH-USDT-SWAP", "pos": "-3", "posSide": "net", "avgPx": "3000"}]
        tr = self.trader(self.whales())
        self.on()
        real = tr.okx.history
        tr.okx.history = mock.Mock(side_effect=lv.OkxError("50013", "занято"))  # type: ignore[method-assign]
        tr.step()
        self.assertEqual(self.market_orders(), [])
        self.assertIn("не удалось проверить", self.state()["last_skip"]["why"])
        tr.okx.history = real  # type: ignore[method-assign]
        self.now += MIN
        self.add_fills(self.stx(20))
        tr.last_sync = 0
        tr.step()
        # Проверено — входы снова: STX и BTC (его сигнал ждал, ещё свеж).
        self.assertEqual(sorted(o["instId"] for o in self.market_orders()), ["BTC-USDT-SWAP", "STX-USDT-SWAP"])
        self.assertEqual(self.state()["open"]["margin_pct"], 5.0)

    def test_late_whale_fill_is_counted(self) -> None:
        """Сделка кита пришла в базу позже следующей (бот записал её с
        задержкой): она всё равно считается в объёме за 2 часа — лонги
        становятся сильной стороной, и ждущий сигнал входит."""
        tr = self.trader([fill(1, "0xa", "BTC", 1, self.now - 2 * MIN, 50_000, 100_000),
                          fill(9, "0xs", "BTC", -1, self.now - 30 * MIN, 100_000, 100_000)])
        self.on()
        tr.step()
        self.assertEqual(self.market_orders(), [], "шорты сильнее")
        # Время — на 12 минут раньше уже прочитанной: опоздала дольше любого «нахлёста».
        self.add_fills([fill(2, "0xb", "BTC", 1, self.now - 14 * MIN, 80_000, 100_000)])
        self.now += MIN
        tr.last_sync = 0
        tr.step()
        self.assertEqual(len(self.market_orders()), 1)

    def test_contract_size_one_rule_for_entry_average_and_backtest(self) -> None:
        """Объём в контрактах — одна функция для входа, усреднения и бэктеста:
        десятичными, вниз по шагу; контракт в монете или в долларах; меньше
        минимума или мусор в параметрах — 0."""
        btc = {"ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "lotSz": "0.01", "minSz": "0.01"}
        self.assertEqual(lv.contract_size(btc, 10_000, 100_000), Decimal("10"))       # 0,1 BTC = 10 контрактов
        self.assertEqual(lv.contract_size(btc, 10_050, 100_000), Decimal("10.05"))    # вниз по шагу 0,01
        usd = {"ctVal": "0.00001", "ctMult": "10000000", "ctValCcy": "USD", "lotSz": "1", "minSz": "1"}
        self.assertEqual(lv.contract_size(usd, 10_000, 3), Decimal("100"), "ровно 100, а не 99,999…")
        self.assertEqual(lv.contract_size({**btc, "minSz": "1"}, 50, 100_000), Decimal(0), "0,05 — меньше минимального ордера 1")
        for bad in ({**btc, "lotSz": "0"}, {**btc, "ctVal": "nan"}, {**btc, "minSz": None}):
            self.assertEqual(lv.contract_size(bad, 10_000, 100_000), Decimal(0), bad)
        self.assertEqual(lv.contract_size(btc, 10_000, 0), Decimal(0))

    def test_window_keeps_time_order_for_late_items(self) -> None:
        import autotrade_core as core
        w = core.Window(1000 * 10**9)
        w.add(T0, "0xa", 5000 * 10**9, 0.05)
        w.add(T0 - 90 * MIN, "0xb", 5000 * 10**9, 0.05)  # опоздавшая — старше
        self.assertEqual(w.count, 2)
        w.expire(T0 - 60 * MIN)                          # уходит именно она, а не новая
        self.assertEqual(w.count, 1)
        w.expire(T0 + MIN)
        self.assertEqual(w.count, 0)

    def test_missing_db_is_an_error_not_exit(self) -> None:
        with self.assertRaises(OSError):
            lv.Signals(os.path.join(self.tmp.name, "нет.db")).poll(self.now)

    def test_corrupted_state_file_does_not_stop_trading(self) -> None:
        """state.json испорчен (правка руками, обрыв): служба не падает на
        каждом шаге; испорченная запись позиции забыта — своя позиция
        находится по метке ордера."""
        tr = self.trader(self.whales())
        self.on()
        tr.step()
        good = self.state()
        for bad in ({"entered": [], "events": "x", "blocked": 5, "open": {"inst": 1}},
                    {"open": {**good["open"], "side": 0}}, {"open": "мусор", "entering": "x", "error": None}, []):
            with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
                json.dump(bad, f)
            tr = lv.Trader(lv.Okx("K", "S", "P", False, self.ex), lv.Signals(self.db), self.dir,
                           clock=lambda: self.now, log=self.logs.append)
            tr.last_sync = 0
            tr.step()
            self.assertEqual(self.state()["open"]["inst"], "BTC-USDT-SWAP", str(bad))
        self.assertEqual(len(self.market_orders()), 1)

    def test_janitor_survives_garbage_state_and_drops_expired_blocks(self) -> None:
        tr = self.trader(self.whales())
        now_ms = self.now
        tr.st["entered"] = {"BTC": "мусор", "ETH": now_ms}
        tr.st["blocked"] = {"A": {"at": now_ms - 20 * MIN, "permanent": False},
                            "B": {"at": now_ms - 20 * MIN, "permanent": True},
                            "C": {"at": now_ms - 8 * 86_400_000, "permanent": True}, "D": "мусор"}
        lv.Janitor(self.dir, rss=lambda: 10.0).run(tr, None, now_ms / 1000)
        self.assertEqual(tr.st["entered"], {"ETH": now_ms})
        self.assertEqual(sorted(tr.st["blocked"]), ["B"])


class JanitorTest(Base):
    def test_cleans_windows_lists_logs_cache_and_asks_restart_when_fat(self) -> None:
        tr = self.trader(self.whales())
        tr.sig.poll(self.now)
        self.assertTrue(tr.sig.windows)
        tr.st["entered"] = {"OLD": self.now - 4 * 3_600_000, "NEW": self.now - 3_600_000,
                            "FRESH": self.now + 2 * 3_600_000}  # за час до очистки — остаётся
        live_log = os.path.join(tr.dir, "live.log")
        with open(live_log, "wb") as f:
            f.write(b"x" * (lv.LOG_MAX_BYTES + 1))
        cache = os.path.join(self.dir, "cache")
        os.makedirs(cache)
        now = self.now / 1000 + 3 * 3600  # через 3 часа — окна старше 2 часов пусты
        for name, age_days, size in (("old.json", 40, 10), ("a.json", 3, 300 << 20), ("b.json", 1, 300 << 20)):
            path = os.path.join(cache, name)
            with open(path, "wb") as f:
                f.truncate(size)
            os.utime(path, (now - age_days * 86400, now - age_days * 86400))
        jan = lv.Janitor(self.dir, rss=lambda: 120.0)
        self.assertTrue(jan.due(now))
        self.assertFalse(jan.run(tr, None, now))
        self.assertFalse(jan.due(now + 1))
        self.assertEqual(tr.sig.windows, {})
        self.assertEqual(list(tr.st["entered"]), ["FRESH"])  # пауза 3 часа прошла — убраны; свежий вход — на месте
        self.assertTrue(os.path.exists(live_log + ".1"))
        self.assertFalse(os.path.exists(live_log))
        self.assertEqual(sorted(os.listdir(cache)), ["b.json"])  # старше 30 дней и сверх 500 МБ — убраны, старые первыми
        self.assertEqual(tr.st["janitor"]["rss_mb"], 120.0)
        # Разрослась — просит перезапуск; но не посреди пересчёта и не посреди входа.
        fat = lv.Janitor(self.dir, rss=lambda: lv.RSS_MAX_MB + 1)
        self.assertTrue(fat.run(tr, None, now))

        class Busy:
            proc = object()

        os.utime(os.path.join(cache, "b.json"), (now - 40 * 86400, now - 40 * 86400))
        self.assertFalse(fat.run(tr, Busy(), now))
        self.assertTrue(os.path.exists(os.path.join(cache, "b.json")), "кеш во время пересчёта не трогаем")
        tr.st["entering"] = {"inst": "X"}
        self.assertFalse(fat.run(tr, None, now))

    def test_old_cache_removed_even_when_small(self) -> None:
        cache = os.path.join(self.dir, "cache")
        os.makedirs(cache)
        now = self.now / 1000
        for name, age in (("old.json", 31), ("new.json", 29)):
            path = os.path.join(cache, name)
            with open(path, "w") as f:
                f.write("{}")
            os.utime(path, (now - age * 86400, now - age * 86400))
        self.assertEqual(lv.Janitor.clean_cache(cache, now), 2)
        self.assertEqual(os.listdir(cache), ["new.json"])

    def test_rss_is_measured(self) -> None:
        self.assertGreater(lv.rss_mb(), 1)


FAKE_BT = """
import json, os, sys, time
out = sys.argv[sys.argv.index("--out") + 1]
mode = open(os.path.join(os.path.dirname(out), "mode")).read().strip()
if mode == "sleep":
    time.sleep(60)
if mode == "progress":
    os.makedirs(out, exist_ok=True)
    json.dump({"stage": "повтор", "done": 250, "total": 1000, "trades": 3, "requests": 17},
              open(os.path.join(out, "progress.json"), "w"))
    time.sleep(60)
code = int(mode)
if code == 0:
    os.makedirs(out, exist_ok=True)
    json.dump({"verdict": True, "args": sys.argv[1:]}, open(os.path.join(out, "summary.json"), "w"))
sys.exit(code)
"""


class BacktestServiceTest(unittest.TestCase):
    """Бэктест — в службе торговли, не в API: по запросу и ночью, пока
    модуль включён; итог — latest/prev; «Стоп» прерывает; предел памяти
    службы меньше нужного — не запускается и говорит, что делать."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.script = os.path.join(self.dir, "fake_bt.py")
        with open(self.script, "w") as f:
            f.write(FAKE_BT)

    def bts(self, mode: str, limit: float = 4096) -> lv.Backtests:
        with open(os.path.join(self.dir, "mode"), "w") as f:
            f.write(mode)
        b = lv.Backtests(self.dir, "/db/hyperliquid.db", self.script, limit_mb=lambda: limit)
        b.st["next"] = 2**40  # ночь далеко — только по запросу
        return b

    def request(self) -> None:
        with open(os.path.join(self.dir, "run.request"), "w") as f:
            f.write("{}")

    def status(self) -> dict:
        with open(os.path.join(self.dir, "backtest_status.json")) as f:
            return json.load(f)

    def finish(self, b: lv.Backtests) -> None:
        b.proc.wait(timeout=30)
        b.tick(True)

    def test_request_runs_and_success_becomes_latest(self) -> None:
        b = self.bts("0")
        b.tick(True)
        self.assertIsNone(b.proc, "без запроса и не ночью — не запускается")
        self.request()
        b.tick(True)
        self.assertIsNotNone(b.proc)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "run.request")))
        self.assertTrue(self.status()["running"])
        self.finish(b)
        with open(os.path.join(self.dir, "latest", "summary.json")) as f:
            args = json.load(f)["args"]
        self.assertEqual(args[args.index("--pause") + 1], str(lv.BT_PAUSE_SEC))
        self.assertEqual(args[args.index("--max-mem-mb") + 1], str(lv.BT_MEM_MB))
        self.assertEqual((self.status()["running"], self.status()["error"]), (False, ""))
        # Следующий — с ошибкой: прежний итог на месте; ещё удачный — прежний в prev.
        with open(os.path.join(self.dir, "mode"), "w") as f:
            f.write("2")
        self.request()
        b.tick(True)
        self.finish(b)
        self.assertIn("кодом 2", self.status()["error"])
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "latest", "summary.json")))
        with open(os.path.join(self.dir, "mode"), "w") as f:
            f.write("3")
        self.request()
        b.tick(True)
        self.finish(b)
        self.assertIn("предела памяти", self.status()["error"])
        with open(os.path.join(self.dir, "mode"), "w") as f:
            f.write("0")
        self.request()
        b.tick(True)
        self.finish(b)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "prev", "summary.json")))

    def test_stop_interrupts_and_off_ignores_request(self) -> None:
        b = self.bts("sleep")
        self.request()
        b.tick(True)
        proc = b.proc
        b.tick(False)  # «Стоп»
        self.assertIsNone(b.proc)
        self.assertIsNotNone(proc.poll())
        self.assertIn("Стоп", self.status()["error"])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "latest")))
        self.request()
        b.tick(False)
        self.assertIsNone(b.proc)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "run.request")))

    def test_nightly_and_memory_guard(self) -> None:
        b = self.bts("0", limit=1792)
        b.st["next"] = 1
        b.tick(True, now=1000.0)
        self.assertIsNotNone(b.proc, "ночь наступила — пересчёт")
        self.assertEqual(b.st["next"], lv.next_run(1000.0))
        self.finish(b)
        small = self.bts("0", limit=384)  # старая служба: MemoryMax=384M
        self.request()
        small.tick(True)
        self.assertIsNone(small.proc)
        self.assertIn("переустановите", self.status()["error"])

    def test_corrupted_status_file_is_sanitized(self) -> None:
        with open(os.path.join(self.dir, "backtest_status.json"), "w") as f:
            json.dump({"next": "завтра", "started": [1], "finished": None, "error": 5}, f)
        b = lv.Backtests(self.dir, "/db/hyperliquid.db", self.script, limit_mb=lambda: 4096)
        self.assertIsInstance(b.st["next"], int)
        self.assertGreater(b.st["next"], 0)
        self.assertEqual((b.st["started"], b.st["finished"], b.st["error"]), (0, 0, ""))
        b.tick(True, now=1000.0)  # не падает на сравнении строки с числом

    def test_stubborn_process_is_killed(self) -> None:
        """Пересчёт не вышел по terminate за 30 с — kill, а не исключение из службы."""
        calls = []

        class P:
            def terminate(self) -> None:
                calls.append("term")

            def kill(self) -> None:
                calls.append("kill")

            def wait(self, timeout: float) -> int:
                calls.append("wait")
                if calls.count("wait") == 1:
                    raise lv.subprocess.TimeoutExpired("bt", timeout)
                return -9

        lv.Backtests._stop(P(), terminate=True)  # type: ignore[arg-type]
        self.assertEqual(calls, ["term", "wait", "kill", "wait"])

    def test_cgroup_garbage_is_no_limit(self) -> None:
        import io
        files = [io.StringIO("0::/system.slice/x\n"), io.StringIO("мусор\n")]
        with mock.patch("builtins.open", side_effect=lambda *a, **k: files.pop(0)):
            self.assertEqual(lv.cgroup_limit_mb(), float("inf"))

    def test_progress_shown_and_runs_replay_with_live_rules(self) -> None:
        """Ход пересчёта — строкой во вкладку (раньше — только «считается»
        часами); бэктест — повтор по правилам живого бота, капитал — как у
        счёта сейчас, последние 30 дней."""
        os.makedirs(os.path.join(self.dir, "live"))
        with open(os.path.join(self.dir, "live", "state.json"), "w") as f:
            json.dump({"equity": 124.83}, f)
        b = self.bts("progress")
        self.request()
        b.tick(True)
        args = b.proc.args
        self.assertEqual((args[args.index("--since-days") + 1], args[args.index("--deposit") + 1]), ("30", "124.83"))
        self.assertNotIn("--variants", args, "вариантов нет — один расчёт по текущим правилам")
        for _ in range(100):
            b.tick(True)
            if "25 %" in self.status().get("progress", ""):
                break
            lv.time.sleep(0.05)
        self.assertEqual(self.status()["progress"], "повтор: 25 % (250 из 1 000 сделок китов), сделок 3, запросов к OKX 17")
        b.st["started"] -= 120   # 2 минуты на четверть — осталось ≈ 6
        b._progress()
        self.assertEqual(self.status()["progress"],
                         "повтор: 25 % (250 из 1 000 сделок китов), осталось ≈ 6 мин, сделок 3, запросов к OKX 17")
        b.tick(False)
        self.assertEqual(self.status()["progress"], "")
        self.assertTrue(lv.Backtests(self.dir, "/db").script.endswith("autotrade_replay.py"))
        self.assertTrue(os.path.isfile(lv.Backtests(self.dir, "/db").script))

    def test_code_update_restarts_running_backtest(self) -> None:
        """Код обновился посреди пересчёта: пересчёт остановлен и заказан
        заново — новая служба сразу начнёт его новым кодом."""
        b = self.bts("sleep")
        self.request()
        b.tick(True)
        proc = b.proc
        self.assertIsNotNone(proc)
        b.restart_for_update()
        self.assertIsNone(b.proc)
        self.assertIsNotNone(proc.poll(), "старый пересчёт остановлен")
        self.assertIn("код обновился", self.status()["error"])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "run.request")))
        b2 = self.bts("sleep")
        b2.tick(True)
        self.assertIsNotNone(b2.proc, "новая служба начинает заново")
        b2.tick(False)
        b.restart_for_update()   # пересчёта нет — ничего

    def test_code_updated_restarts_service_and_backtest(self) -> None:
        """Файл кода изменился — служба выходит (systemd поднимет новую), идущий
        пересчёт остановлен и заказан заново; не изменился — работаем дальше."""
        src = os.path.join(self.dir, "code.py")
        with open(src, "w") as f:
            f.write("1")
        me = [src, os.path.join(self.dir, "нет.py")]
        stamp = lv.mtimes(me)
        b = self.bts("sleep")
        self.request()
        b.tick(True)
        logs: list[str] = []
        tr = lv.Trader(lv.Okx("K", "S", "P", False, FakeOkx()), lv.Signals(os.path.join(self.dir, "db")), self.dir,
                       log=logs.append)
        self.assertFalse(lv.code_updated(me, stamp, b, tr))
        self.assertIsNotNone(b.proc)
        os.utime(src, (1, 1))
        self.assertTrue(lv.code_updated(me, stamp, b, tr))
        self.assertIsNone(b.proc, "пересчёт остановлен")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "run.request")), "и заказан заново")
        self.assertTrue(any("код обновился" in x for x in logs))

    def test_deposit_unknown_is_1000(self) -> None:
        self.assertEqual(lv.Backtests(self.dir, "/db").deposit(), 1000.0)

    def test_next_run_nightly_utc(self) -> None:
        day = 1_800_000_000 // 86400 * 86400
        at = day + 3 * 3600 + 17 * 60
        self.assertEqual((lv.next_run(day), lv.next_run(at), lv.next_run(at - 1)), (at, at + 86400, at))

    def test_unit_gives_room_for_backtest(self) -> None:
        with open(os.path.join(ROOT, "deploy", "whale-autotrade.service"), encoding="utf-8") as f:
            unit = f.read()
        mem = int(next(ln for ln in unit.splitlines() if ln.startswith("MemoryMax=")).split("=")[1].rstrip("M"))
        self.assertGreaterEqual(mem, lv.BT_NEED_MB)
        self.assertGreater(lv.BT_NEED_MB, lv.BT_MEM_MB)


class SignalsDbTest(Base):
    def test_backtest_keeps_one_connection_service_opens_each_time(self) -> None:
        """keep — одно соединение с базой на все запросы; без keep (служба) —
        своё на каждый запрос."""
        make_db(self.db, self.whales())
        for keep, want in ((True, 1), (False, 3)):
            sig = lv.Signals(self.db, keep=keep)
            with mock.patch.object(lv.core, "open_ro", wraps=lv.core.open_ro) as opened:
                for _ in range(3):
                    sig.poll(self.now)
            self.assertEqual(opened.call_count, want, keep)
            sig.close()
            sig.close()   # повторно — без ошибки


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_live: {r.testsRun} проверок на поддельной OKX — без сети, ключей и денег")
    sys.exit(0 if r.wasSuccessful() else 1)
