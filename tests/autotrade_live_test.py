#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Реальная торговля — копирование трейдеров (tools/autotrade_live.py) — на
поддельной OKX, поддельном Hyperliquid и синтетической базе: без сети, без
ключей, без денег.

Проверяется: подпись запросов OKX и поиск адреса ключа; отбор трейдеров;
вход по рынку (цена не хуже «его вход ± 0,7 %»), ожидание цены 2 часа за
всеми трейдерами; размер по его ликвидации, плечо 10×; доливки и частичные
закрытия вслед за ним, выход целиком (закрыл, развернул, 90 %); зеркало
раз в 30 секунд по Hyperliquid; выход по рынку только своего объёма, повтор
при сбое и потерянном ответе; ордер входа висит, исполнен частью, не найден;
отказы OKX по бумаге и по ключу; европейский счёт (XPERP); восстановление
после падения службы; ручная позиция владельца; режим long/short; kPEPE →
PEPE × 1000; испорченные файлы; автоочистка; без ключей —
понятная ошибка; секреты не попадают в файлы.
"""
import base64
import contextlib
import hashlib
import hmac
import json
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import ClassVar
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import autotrade_live as lv  # noqa: E402

SIEVE_REAL = dict(lv.core.SIEVE)   # сито службы — до подмены в проверках (Base: механика — на строгих порогах)

T0 = 1_800_000_000_000


def _no_ws() -> object:
    raise OSError("WebSocket в тестах — без сети")


_NO_NET = mock.patch.object(lv, "hl_ws_open", _no_ws)


def setUpModule() -> None:   # служба в тестах в сеть не ходит: дверь WebSocket — отказ (наблюдатель — по опросу)
    _NO_NET.start()


def tearDownModule() -> None:
    _NO_NET.stop()
MIN = 60_000
BOOK = object()   # Hyperliquid отвечает позициями из сделок трейдеров в сценарии (Base.his)


class PrimedScan(dict):
    """Опрос по кругу в сценариях: кошелёк, которого ещё не опрашивали, — как
    будто в прошлый раз позиций не было (сценарий открывает позицию после
    старта службы; первый опрос «только запомнить» проверяет свой тест)."""

    def get(self, k, default=None):
        return super().get(k, {})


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
        self.eq = 120_000.0                # капитал: стойло — треть, 40 000 (изолированная его доля × плечо до 5× — те же 50 000 $)
        self.pos: list[dict] = []
        self.orders: list[dict] = []
        self.history: list[dict] = []
        self.calls: list[tuple[str, str, dict]] = []
        self.pos_mode = pos_mode
        self.n = 0
        self.reject: dict[str, str] = {}   # бумага → код отказа OKX на ордер
        self.hold = False                  # ордер входа висит (не исполняется сразу)
        self.lever: dict[str, int] = {}    # бумага → плечо (set-leverage) — маржа изолированной позиции
        self.bid: dict[str, float] = {}    # стакан: лучшие цены покупателя и продавца (нет — цена сделки)
        self.ask: dict[str, float] = {}
        self.vol: dict[str, float] = {}    # оборот за 24 ч, $ (нет — 1 млрд: ликвидная)
        self.rest = False                  # лимиты мейкера висят (не исполняются сразу)
        self.perm = "read_only,trade"      # права ключа (account/config)
        self.uid: str | None = None        # uid счёта OKX (account/config)
        self.ip: str | None = None         # привязка ключа к IP (account/config)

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
        if p == "/api/v5/market/ticker":
            last = self.last[q["instId"]]
            return ok([{"instId": q["instId"], "last": str(last), "bidPx": str(self.bid.get(q["instId"], last)),
                        "askPx": str(self.ask.get(q["instId"], last)),
                        "volCcy24h": str(self.vol.get(q["instId"], 1e9) / last) if isinstance(last, float) and last else "0"}])
        if p == "/api/v5/account/config":
            return ok([{"posMode": self.pos_mode, "acctLv": "2", "perm": self.perm,
                        **{k: v for k, v in (("uid", self.uid), ("ip", self.ip)) if v is not None}}])
        if p == "/api/v5/account/balance":
            return ok([{"totalEq": str(self.eq)}])
        if p == "/api/v5/account/positions":
            return ok(self.pos)
        if p == "/api/v5/account/trade-fee":   # у OKX минус — плата
            return ok([{"instType": q["instType"], "taker": "", "maker": "", "takerU": "-0.0005", "makerU": "-0.0002"}])
        if p == "/api/v5/account/position/margin-balance":
            for x in self.pos:
                if x["instId"] == b["instId"] and x.get("posSide", "net") == b["posSide"] and "margin" in x:
                    x["margin"] = str(float(x["margin"]) + float(b["amt"]))
            return ok([{"instId": b["instId"], "amt": b["amt"], "type": b["type"]}])
        if p == "/api/v5/account/set-leverage":
            self.lever[b["instId"]] = int(b["lever"])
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
            # Вход и выход — рыночные: исполняются сразу по цене сделки. Долив и
            # убавка — лимит мейкера (post_only): исполнен по своей цене. hold —
            # вход висит, rest — лимит мейкера висит, пока тест не исполнит или не снимет.
            kind, fill = b["ordType"], self.last[b["instId"]]
            if (self.hold and kind == "market" and not closing) or (self.rest and kind == "post_only"):
                self.orders.append(o)
                return ok([{"ordId": o["ordId"], "clOrdId": b.get("clOrdId", ""), "sCode": "0"}])
            if kind == "post_only":
                kind, fill = "market", float(b["px"])
            if kind == "market" and closing:
                # Закрытие: уменьшить свою позицию (не открыть встречную).
                px = fill   # рыночный — по цене сделки, лимит — по своей
                o.update(state="filled", avgPx=str(px), accFillSz=b["sz"], fillTime=str(T0))
                for p in self.pos:
                    if p["instId"] == b["instId"] and p.get("posSide", "net") == b.get("posSide", "net"):
                        left = abs(float(p["pos"])) - float(b["sz"])
                        sign = 1 if float(p["pos"]) > 0 else -1
                        o["pnl"] = str(round(float(b["sz"]) * (px - float(p["avgPx"])) * (1 if b["side"] == "sell" else -1)
                                             * float(self.instr[b["instId"]]["ctVal"]), 6))
                        p["pos"] = str(sign * left)
                        p["closed_pnl"] = float(p.get("closed_pnl", 0)) + float(o["pnl"])
                        if abs(left) <= 1e-12:   # закрыта целиком — в истории позиций (итог всей позиции)
                            self.history.insert(0, {"instId": b["instId"], "type": "2", "uTime": str(T0 + 1),
                                                    "realizedPnl": str(p["closed_pnl"]), "closeAvgPx": str(px),
                                                    "fee": "0", "fundingFee": "0"})
                self.pos = [p for p in self.pos if abs(float(p["pos"])) > 1e-12]
            elif kind == "market" and any(
                    p["instId"] == b["instId"] and p.get("posSide", "net") == b.get("posSide", "net")
                    and (b.get("posSide") or (float(p["pos"]) > 0) == (b["side"] == "buy")) for p in self.pos):
                # Докупка в ту же позицию: объём растёт, средняя — взвешенная.
                o.update(state="filled", avgPx=str(fill), accFillSz=b["sz"], fillTime=str(T0))
                p = next(p for p in self.pos if p["instId"] == b["instId"] and p.get("posSide", "net") == b.get("posSide", "net"))
                old, add = abs(float(p["pos"])), float(b["sz"])
                p["avgPx"] = str((float(p["avgPx"]) * old + fill * add) / (old + add))
                p["pos"] = str((1 if float(p["pos"]) > 0 else -1) * (old + add))
                if "margin" in p:   # изолированная — маржа растёт с позицией
                    p["margin"] = str(float(p["margin"]) + add * float(self.instr[b["instId"]]["ctVal"]) * fill / float(p["lever"]))
            elif kind == "market":
                o.update(state="filled", avgPx=str(fill), accFillSz=b["sz"], fillTime=str(T0))
                sign = 1 if b["side"] == "buy" else -1
                lever = self.lever.get(b["instId"], 10)
                # Изолированная позиция держит свою маржу (позиция / плечо) — её нет в доступной.
                margin = float(b["sz"]) * float(self.instr[b["instId"]]["ctVal"]) * fill / lever
                self.pos.append({"instId": b["instId"], "pos": str(sign * float(b["sz"]) if self.pos_mode == "net_mode"
                                                                      else float(b["sz"])),
                                 "posSide": b.get("posSide", "net"), "avgPx": o["avgPx"], "markPx": o["avgPx"],
                                 "upl": "0", "lever": str(lever), "mgnMode": b["tdMode"], "cTime": "1",
                                 **({"margin": str(margin)} if b["tdMode"] == "isolated" else {"imr": str(margin)})})
            self.orders.append(o)
            return ok([{"ordId": o["ordId"], "clOrdId": b.get("clOrdId", ""), "sCode": "0"}])
        if p == "/api/v5/trade/order":
            o = next((o for o in self.orders if (o["ordId"] == q["ordId"] if q.get("ordId") else o.get("clOrdId") == q.get("clOrdId"))), None)
            return ok([o] if o else [])
        if p == "/api/v5/account/positions-history":
            # Как OKX: вид контракта должен совпадать с бумагой (XPERP — FUTURES).
            kind = self.instr.get(q["instId"], {}).get("instType", "SWAP")
            if q.get("instType", kind) != kind:
                return ok([])
            return ok([h for h in self.history if h["instId"] == q["instId"]])
        if p == "/api/v5/trade/orders-history":
            return ok([o for o in reversed(self.orders) if o["instId"] == q["instId"] and o["state"] != "live"])
        if p == "/api/v5/trade/cancel-order":
            for o in self.orders:
                if o["ordId"] == b["ordId"]:
                    o["state"] = "canceled"
            return ok([{"ordId": b["ordId"], "sCode": "0"}])
        return {"code": "50000", "msg": f"нет такого адреса: {p}", "data": []}


def make_db(path: str, fills: list[tuple]) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE hl_fills (tid INTEGER PRIMARY KEY, wallet TEXT, coin TEXT, dir_code INTEGER, "
                "ts INTEGER, notional_nanos INTEGER, sz TEXT, closed_pnl_nanos INTEGER NOT NULL DEFAULT 0, "
                # как в базе бота: позиция до сделки, сторона, цена, плечо, капитал — для копирования
                "side TEXT NOT NULL DEFAULT '', px TEXT NOT NULL DEFAULT '', flat INTEGER NOT NULL DEFAULT 0, "
                "start_pos_nanos INTEGER, leverage INTEGER NOT NULL DEFAULT 0, account_value_nanos INTEGER NOT NULL DEFAULT 0, "
                "oid INTEGER NOT NULL DEFAULT 0, dir TEXT NOT NULL DEFAULT '')")
    con.executemany("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz) VALUES (?,?,?,?,?,?,?)", fills)
    con.commit()
    con.close()


ACCT = 200.0   # капитал трейдера в сделках отбора, $: 10 плюсов по 5 $ — ROI 25 % (не меньше TRADER_MIN_ROI)


def close_fill(path: str, tid: int, wallet: str, coin: str, code: int, ts: int, pnl_usd: float, acct: float = ACCT) -> None:
    """Закрытие кошелька (3/4 — закрытие лонга/шорта) с итогом pnl_usd — для отбора трейдеров:
    позиция 0,05 открыта минутой раньше и закрыта целиком — один заход."""
    long = code in (3, 6)
    con = sqlite3.connect(path)
    # Открытие за минуту до закрытия (свой номер — 10⁶ + tid): заход целиком.
    con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, start_pos_nanos, side) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (10**6 + tid, wallet, coin, 1 if long else 2, ts - MIN, 5000 * 10**9, "0.05", 0,
                                               "B" if long else "A"))
    con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, closed_pnl_nanos, account_value_nanos, "
                "start_pos_nanos, side) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (tid, wallet, coin, code, ts, 5000 * 10**9, "0.05", int(pnl_usd * 1e9), int(acct * 1e9),
                 50_000_000 if long else -50_000_000, "A" if long else "B"))
    con.commit()
    con.close()


class Base(unittest.TestCase):
    """Сценарий: отобранный трейдер 0xt (10 закрытий в плюс до начала суток —
    в базе, для отбора) открыл позицию; Hyperliquid (поддельный) отвечает его
    позициями из сделок сценария (his) — опрос по кругу видит её, сигнал;
    в тестах опрос — на каждом шаге (SCAN_SEC = 0): 0,5 BTC по 100 000 при
    плече 10 и капитале 20 000 — его маржа 5 000 $ = 25 % капитала; у нас —
    25 % стойла (трети капитала 120 000 = 40 000) = 10 000 $ при плече 5×
    (изолированная — не выше 5×) — 50 000 $ = 50 контрактов."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "hl.db")
        self.dir = os.path.join(self.tmp.name, "data")
        os.makedirs(self.dir)
        self.now = T0
        self.day = self.now // lv.core.DAY_MS * lv.core.DAY_MS
        self.tid = 5000
        self.ex = FakeOkx()
        self.logs: list[str] = []
        self.hl_orders: object = BOOK
        self.hl_calls: list[dict] = []
        self.book: dict[str, dict[str, list]] = {}   # кошелёк → бумага → [размер со знаком, средняя цена, плечо]
        self.book_acct: dict[str, float] = {}
        self.cross: set[str] = set()   # трейдеры на кросс-марже Hyperliquid (остальные — изолированная)
        # Механика правил — на строгих порогах (сито = сверка); ослабленное сито — test_sieve_values.
        for patch in (mock.patch.object(lv.time, "sleep", lambda _s: None), mock.patch.object(lv, "SCAN_SEC", 0),
                      mock.patch.object(lv, "KEPT_SEC", 0), mock.patch.object(lv.core, "SIEVE", {})):
            patch.start()
            self.addCleanup(patch.stop)

    def on(self, value: bool = True) -> None:
        with open(os.path.join(self.dir, "switch.json"), "w") as f:
            json.dump({"on": value}, f)

    def hl(self, payload: dict) -> object:
        if payload.get("type") == "candleSnapshot":   # свечи BTC для сверки — ровная цена (не в счёт запросов сценария)
            r = payload["req"]
            return [{"t": t, "c": "100"} for t in range(r["startTime"], r["endTime"], lv.core.DAY_MS)]
        self.hl_calls.append(payload)
        if isinstance(self.hl_orders, Exception):
            raise self.hl_orders
        if callable(self.hl_orders):   # ответ по кошельку
            return self.hl_orders(payload)
        if self.hl_orders is BOOK:
            return self.book_state(payload)
        return self.hl_orders

    def book_state(self, payload: dict) -> dict:
        """Состояние счёта трейдера на Hyperliquid — из его сделок в сценарии."""
        dex = payload.get("dex", "")
        pos = [(c, p) for c, p in self.book.get(payload["user"], {}).items() if (c.split(":", 1)[0] if ":" in c else "") == dex]
        return {"marginSummary": {"accountValue": repr(self.book_acct.get(payload["user"], 0.0))},
                "assetPositions": [{"type": "oneWay", "position": {
                    "coin": c, "szi": repr(p[0]), "entryPx": repr(p[1]),
                    "leverage": {"type": "cross" if payload["user"] in self.cross else "isolated", "value": p[2]},
                    "marginUsed": repr(abs(p[0]) * p[1] / p[2])}} for c, p in pos]}

    def trader(self) -> lv.Trader:
        """Служба (новая или после перезапуска) на той же базе и каталоге."""
        tr = lv.Trader(lv.Okx("KEY-x", "SECRET-very-private", "PASS-x", False, self.ex), lv.Signals(self.db), self.dir,
                       clock=lambda: self.now, log=self.logs.append, hl=self.hl)
        tr.scan_pos = PrimedScan()
        tr.kept = lv.Kept(self.dir, clock=lambda: self.now / 1000)   # сохранённые — торгуем только с ними
        one = tr.scan

        def lap() -> list:
            # Сценарии: за шаг — весь круг отобранных (порядок и «раз в минуту»
            # проверяет test_scan_picked_on_hyperliquid_round_robin).
            return [s for _ in range(max(1, len(tr.leaders))) for s in one()]

        tr.scan = lap  # type: ignore[method-assign]
        return tr

    def go(self, on: bool = True) -> lv.Trader:
        """Пустая база, отобранный трейдер 0xt, модуль включён."""
        make_db(self.db, [])
        tr = self.trader()
        self.picked()
        if on:
            self.on()
        return tr

    def his(self, wallet: str, coin: str, start: float, sz: float, side: str, px: float, ago: int = 0,
            lev: int = 10, acct: float = 20_000.0) -> None:
        """Сделка трейдера: позиция до неё start (монет, лонг > 0), размер, сторона
        (B/A) — в базе (отбор) и в его позициях на Hyperliquid (book)."""
        self.tid += 1
        after = start + (sz if side == "B" else -sz)
        b = self.book.setdefault(wallet, {})
        cur = b.get(coin)
        if abs(after) < 1e-12:
            b.pop(coin, None)
        elif cur is None or (cur[0] > 0) != (after > 0):
            b[coin] = [after, px, lev]
        else:
            if abs(after) > abs(cur[0]):
                cur[1] = (abs(cur[0]) * cur[1] + (abs(after) - abs(cur[0])) * px) / abs(after)
            cur[0], cur[2] = after, lev
        self.book_acct[wallet] = acct
        code = (1 if after > 0 else 2) if start == 0 or abs(after) > abs(start) else (3 if start > 0 else 4)
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, side, px, start_pos_nanos, "
                    "leverage, account_value_nanos) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.tid, wallet, coin, code, self.now - ago, int(sz * px * 1e9), repr(sz), side, repr(px),
                     round(start * 1e9), lev, int(acct * 1e9)))
        con.commit()
        con.close()

    def opened(self, tr: lv.Trader, coin: str = "BTC", sz: float = 0.5, side: str = "B", px: float = 100_000.0) -> None:
        """Трейдер 0xt открыл позицию минуту назад — бот входит."""
        self.his("0xt", coin, 0, sz, side, px, ago=MIN)
        tr.step()

    def picked(self, wallet: str = "0xt", wins: int = 30, n: int = 30, save: bool = True, hold: int = 2 * 3_600_000,
               win_px: str = "2020") -> None:
        """Его сделки до начала суток — по одной в 5 дней (полгода, давно
        торгует, торговал на этой неделе — проходит отбор, правила владельца
        11.12.2026): лонг 0,05 ETH по 2000 открыт и через hold закрыт целиком
        — каждая сделка отдельный заход; в плюс — по win_px (+5 $), в минус —
        по 1990 (−1 $), капитал — ACCT. save — владелец сохранил его (торгуем
        только с сохранёнными, правило 06.12.2026)."""
        if save:
            self.save_trader(wallet)
        con = sqlite3.connect(self.db)
        for i in range(n):
            ts = self.day - (i + 1) * 5 * lv.core.DAY_MS + i * MIN   # дни — разные, доходы по дням — не одинаковые
            win = i < wins
            self.tid += 2
            con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, start_pos_nanos, side, px, "
                        "account_value_nanos) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (self.tid - 1, wallet, "ETH", 1, ts - hold, 5000 * 10**9, "0.05", 0, "B", "2000", int(ACCT * 1e9)))
            con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, closed_pnl_nanos, "
                        "account_value_nanos, start_pos_nanos, side, px) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (self.tid, wallet, "ETH", 3, ts, 5000 * 10**9,
                         "0.05", int((5.0 + i % 3 if win else -1.0) * 1e9), int(ACCT * 1e9), 50_000_000, "A",
                         win_px if win else "1990"))
        con.commit()
        con.close()

    def save_trader(self, wallet: str) -> None:
        """Владелец сохранил трейдера (kept_added.json — как пишет API)."""
        path = os.path.join(self.dir, "kept_added.json")
        added = {}
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                added = json.load(f)
        added[wallet] = self.now - 1
        with open(path, "w", encoding="utf-8") as f:
            json.dump(added, f)

    def step(self, tr: lv.Trader, dt: int = MIN) -> None:
        self.now += dt
        tr.last_sync = 0
        tr.step()

    def state(self) -> dict:
        with open(os.path.join(self.dir, "live", "state.json"), encoding="utf-8") as f:
            return json.load(f)

    def open(self) -> dict | None:
        opens = self.state()["opens"]
        return opens[0] if opens else None

    def trades(self) -> list[dict]:
        path = os.path.join(self.dir, "live", "trades.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def market_orders(self) -> list[dict]:
        """Вход и выход по рынку, доливы и убавки лимитом мейкера."""
        return [o for o in self.ex.orders if o["ordType"] in ("market", "post_only")]

    def entry(self) -> dict:
        return next(o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtin"))

    def entries(self) -> list[dict]:
        """Ордера входа (рыночные, метка wtin)."""
        return [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtin")]

    def state_hl(self, *pos: tuple[str, ...], acct: str = "10000", px: str = "100000") -> dict:
        """Ответ Hyperliquid clearinghouseState: позиции (бумага, szi[, цена
        ликвидации[, плечо, маржа позиции[, rawUsd изолированной]]]), их
        средняя цена входа и капитал."""
        return {"marginSummary": {"accountValue": acct},
                "assetPositions": [{"type": "oneWay", "position": {
                    "coin": p[0], "szi": p[1], "entryPx": px, "liquidationPx": p[2] if len(p) > 2 else None,
                    **({"leverage": {"type": "isolated", "value": int(p[3]), **({"rawUsd": p[5]} if len(p) > 5 else {})},
                        "marginUsed": p[4]} if len(p) > 4 else {})}}
                    for p in pos]}

    def reset(self) -> None:
        """Новый сценарий в том же тесте: пустые база, каталог модуля и биржа."""
        if os.path.exists(self.db):
            os.remove(self.db)
        shutil.rmtree(os.path.join(self.dir, "live"), ignore_errors=True)
        self.ex = FakeOkx()
        self.now = T0
        self.hl_orders = BOOK
        self.book, self.book_acct, self.cross = {}, {}, set()


class SignTest(unittest.TestCase):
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
    """Вход по сигналу копирования и общие правила счёта."""

    def test_entry_size_leverage_and_account_reads(self) -> None:
        """Вход: по рынку (цена не хуже «его вход × 1,007»), 50 контрактов,
        изолированная маржа, плечо 10;
        позиции счёта — все виды (без фильтра), во вкладку — только бумага и
        итог; ручная позиция владельца на другой бумаге входу не мешает."""
        self.ex.pos = [{"instId": "ETH-USDT-250328", "instType": "FUTURES", "pos": "-3", "posSide": "net", "avgPx": "3000"}]
        tr = self.go()
        self.opened(tr)
        [m] = self.market_orders()
        self.assertEqual((m["instId"], m["side"], m["tdMode"], m["ordType"], m.get("px"), m["sz"]),
                         ("BTC-USDT-SWAP", "buy", "isolated", "market", None, "50"))
        self.assertIn(("POST", "/api/v5/account/set-leverage", {"instId": "BTC-USDT-SWAP", "lever": "5", "mgnMode": "isolated"}),
                      self.ex.calls)
        op = self.open()
        self.assertEqual((op["inst"], op["px"], op["size"], op["notional"], op["wallet"], op["td"], op["lev"]),
                         ("BTC-USDT-SWAP", 100_000.0, 50.0, 50_000.0, "0xt", "isolated", 5))
        q = [c[2] for c in self.ex.calls if c[1] == "/api/v5/account/positions"]
        self.assertTrue(q and all("instType" not in x for x in q))
        self.assertEqual({k for p in self.state()["positions"] for k in p}, {"instId", "upl"}, "во вкладку — только то, что она читает")

    def test_switch_off_no_entry_but_follows_open_position(self) -> None:
        """«Стоп» — новых входов нет; открытую позицию бот ведёт вслед за
        трейдером до выхода."""
        tr = self.go(on=False)
        self.opened(tr)
        self.assertEqual(self.market_orders(), [])
        self.on()
        self.reset()
        tr = self.go()
        self.opened(tr)
        self.on(False)
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last["ordType"], last.get("reduceOnly")), ("sell", "market", True))
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")

    def test_same_instrument_as_manual_is_skipped(self) -> None:
        """Ручная позиция на той же бумаге: сделка бота смешалась бы с ней
        (в режиме net — вычлась бы)."""
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "2", "posSide": "net", "avgPx": "90000", "markPx": "100000"}]
        tr = self.go()
        self.opened(tr)
        self.assertEqual(self.market_orders(), [])
        self.assertEqual(self.state()["last_skip"]["code"], "manual_same")
        self.assertIn("уже ваша позиция", self.state()["last_skip"]["why"])

    def test_other_asset_no_inst_and_no_equity(self) -> None:
        """Цена OKX дальше 10 % от его — другой актив; бумаги нет на OKX;
        капитал 0 — не входим."""
        for case, want in (("asset", "other_asset"), ("inst", "no_inst"), ("eq", "no_equity")):
            self.reset()
            tr = self.go()
            if case == "asset":
                self.ex.last["BTC-USDT-SWAP"] = 89_000.0
            if case == "eq":
                self.ex.eq = 0.0
            self.opened(tr, coin="DOGE" if case == "inst" else "BTC", px=0.2 if case == "inst" else 100_000.0)
            self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], want), case)

    def test_short_in_long_short_mode_and_pepe_scale(self) -> None:
        """Шорт kPEPE (на Hyperliquid 1 kPEPE = 1000 PEPE, цена 0,01): режим
        long/short — posSide short; вход по рынку (цена не ниже его входа ÷ 1000 × 0,993); размер
        — его плечо 0,5 (2 500 000 kPEPE × 0,01 / 50 000) от 20 000 — 10 000 $ =
        100 контрактов по 100 $."""
        self.ex = FakeOkx("long_short_mode")
        tr = self.go()
        self.his("0xt", "kPEPE", 0, 2_500_000.0, "A", 0.01, ago=MIN, acct=50_000.0)
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["instId"], m["side"], m["posSide"], m["sz"], m["ordType"], m.get("px")),
                         ("PEPE-USDT-SWAP", "sell", "short", "100", "market", None))
        self.assertNotIn("reduceOnly", m)
        self.his("0xt", "kPEPE", -2_500_000.0, 2_500_000.0, "B", 0.01)
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last["posSide"], last["sz"]), ("buy", "short", "100"))
        self.assertNotIn("reduceOnly", last, "в режиме long/short закрытие — по posSide")

    def test_closed_by_hand_records_trade_and_next_signal_enters(self) -> None:
        """Позицию закрыли руками (или ликвидация): позиции нет — сделка из
        истории позиций («закрыта»); следующий сигнал входит сразу."""
        tr = self.go()
        self.opened(tr)
        self.ex.pos = []
        self.now += 30 * MIN
        self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "88.5",
                            "closeAvgPx": "101500", "fee": "-9", "fundingFee": "-2.5"}]
        self.step(tr)
        [t] = self.trades()
        self.assertEqual((t["why"], t["pnl"], t["side"], t["px_in"], t["px_out"], t["fee"], t["funding"], t["wallet"]),
                         ("закрыта", 88.5, 1, 100_000.0, 101_500.0, -9.0, -2.5, "0xt"))
        self.assertIsNone(self.open())
        self.his("0xt", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr, 1000)
        self.assertEqual(self.open()["inst"], "STX-USDT-SWAP")

    def test_position_not_shown_yet_or_history_late(self) -> None:
        """Только что открытую позицию биржа ещё не показала (минута) — не
        закрытие; позиции нет, а истории ещё нет — ждём до 5 минут, потом
        запись без итога."""
        tr = self.go()
        self.opened(tr)
        self.ex.pos = []
        self.step(tr, 30_000)
        self.assertIsNotNone(self.open(), "меньше минуты — биржа ещё не показала")
        self.step(tr, 2 * MIN)
        self.assertIsNotNone(self.open(), "истории нет — ждём")
        self.step(tr, 6 * MIN)
        self.assertEqual((self.open(), self.trades()[-1]["pnl"]), (None, 0.0))

    def test_secrets_never_in_files(self) -> None:
        tr = self.go()
        self.opened(tr)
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
        self.assertEqual(self.state()["opens"], [])


class ExitTest(Base):
    """Выход по рынку вслед за трейдером: только свой объём, повтор при сбое
    не чаще раза в минуту, потерянный ответ не закрывает лишнего."""

    def out(self, tr: lv.Trader) -> None:
        """Трейдер закрыл всё."""
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0, ago=-1000)

    def test_failed_close_keeps_trying_once_a_minute(self) -> None:
        tr = self.go()
        self.opened(tr)
        real = tr.okx.order
        tries = []

        def order(body):
            if body["ordType"] == "market":
                tries.append(body)
                raise lv.OkxError("50001", "сервис занят")
            return real(body)

        tr.okx.order = order  # type: ignore[method-assign]
        self.out(tr)
        self.step(tr)
        self.assertIn("exit", self.open())
        self.assertTrue(any("не вышло" in e for e in self.state()["events"]))
        for _ in range(3):
            self.step(tr, 15_000)
        self.assertEqual(len(tries), 1, "повтор — не чаще раза в минуту")
        tr.okx.order = real  # type: ignore[method-assign]
        self.step(tr)
        self.assertIsNone(self.open())
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")

    def test_close_only_bots_share_when_owner_added(self) -> None:
        """Владелец докупил руками на той же бумаге (позиция 75, у бота 50):
        по выходу закрываются только 50 бота; ручную часть бот своей не
        принимает (вход этой сделки уже закрыт)."""
        tr = self.go()
        self.opened(tr)
        self.ex.pos[0]["pos"] = "75"
        self.out(tr)
        self.step(tr)
        [ex] = [o for o in self.ex.orders if o["ordType"] == "market" and o["side"] == "sell"]
        self.assertEqual(ex["sz"], "50")
        self.assertEqual(self.ex.pos[0]["pos"], "25.0", "ручная часть осталась")
        for _ in range(2):
            tr._checked.clear()
            self.step(tr, 2 * MIN)
        self.assertIsNone(self.open())
        self.assertEqual(len(self.trades()), 1)

    def test_lost_reply_on_exit_does_not_close_owner_part(self) -> None:
        """Ордер выхода исполнился, а ответ не дошёл (ошибка шлюза); владелец
        докупил руками (75, у бота 50). Повтор через минуту находит ордер по
        метке и не закрывает ещё 50 — из ручной части."""
        tr = self.go()
        self.opened(tr)
        self.ex.pos[0]["pos"] = "75"
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["clOrdId"].startswith("wtex"):
                raise lv.OkxError("502", "HTTP")
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        self.out(tr)
        self.step(tr)
        self.assertEqual(self.ex.pos[0]["pos"], "25.0")
        for _ in range(3):
            self.step(tr, 61_000)
        exits = [o for o in self.ex.orders if o["ordType"] == "market" and o["side"] == "sell"]
        self.assertEqual(len(exits), 1, "второго ордера выхода нет")
        self.assertEqual(self.ex.pos[0]["pos"], "25.0", "ручная часть цела")
        self.assertIsNone(self.open())
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")

    def test_exit_order_still_filling_waits(self) -> None:
        """Ордер выхода ещё исполняется (висит) — второй не идёт; исполнился —
        ждём историю позиций OKX до 5 минут; её нет — сделка записана по нашим
        ордерам: итог выхода и частичных закрытий с комиссиями входа,
        подстроек и выхода."""
        tr = self.go()
        self.opened(tr)
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["clOrdId"].startswith("wtex"):
                self.ex.orders[-1].update(state="live", accFillSz="0")
                self.ex.history.clear()
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        tr.st["opens"][0]["copy"].update(realized=5.0, fees=-1.0)   # частичное закрытие и комиссии подстроек
        tr.st["opens"][0]["fee_in"] = -2.0                            # комиссия входа
        self.out(tr)
        self.step(tr)
        self.step(tr, 61_000)
        self.assertEqual(len([o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtex")]), 1)
        ex = next(o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtex"))
        ex.update(state="filled", accFillSz="50", avgPx="100000", pnl="12", fee="-3")
        self.step(tr, 61_000)
        self.assertIsNotNone(self.open(), "истории ещё нет — ждём")
        self.step(tr, 5 * MIN)
        # 12 выхода + 5 частичного − комиссии: 3 выхода, 1 подстроек, 2 входа.
        self.assertEqual((self.open(), self.trades()[-1]["pnl"], self.trades()[-1]["fee"]), (None, 11.0, -6.0))

    def test_exit_result_from_okx_position_history(self) -> None:
        """Итог сделки — как у биржи: из истории позиций OKX (с комиссиями
        входа, доливов, выхода и фандингом), а не только PnL ордеров; в записи —
        сигнал трейдера (его сделка), наша маржа и плечо."""
        tr = self.go()
        self.opened(tr)
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["clOrdId"].startswith("wtex"):
                self.ex.history[0].update(realizedPnl="-7.5", fee="-2", fundingFee="-0.5")
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        self.out(tr)
        self.step(tr)
        [t] = self.trades()
        self.assertEqual((t["pnl"], t["fee"], t["funding"], t["why"]), (-7.5, -2.0, -0.5, "трейдер вышел"))
        self.assertEqual(t["wallet"], "0xt")

    def test_crash_before_record_keeps_copy(self) -> None:
        """Служба упала между ордером входа и его проверкой: после перезапуска
        запись «входим» разобрана по метке ордера — позиция с копией трейдера,
        и выходит вместе с ним."""
        tr = self.go()
        tr.okx.get_order = mock.Mock(side_effect=OSError("обрыв"))  # type: ignore[method-assign]
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        with self.assertRaises(OSError):
            tr.step()
        tr = self.trader()
        tr.sync()   # первая сверка шага после перезапуска
        op = tr.st["opens"][0]
        self.assertEqual((op["wallet"], op["copy"]["our_prev"]), ("0xt", 50.0), "из записи «входим» — с трейдером")
        self.out(tr)
        self.step(tr)
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")


class EntryOrderTest(Base):
    """Ордер входа — рыночный (цена OKX не хуже 0,7 % от его входа): исполнен
    — позиция; ещё исполняется — ждём; биржа сняла с частью — позиция на
    исполненную часть, без сделки — входа нет."""

    def pending(self) -> lv.Trader:
        self.ex.hold = True
        tr = self.go()
        self.opened(tr)
        self.assertEqual(self.state()["opens"], [])
        self.assertIn("entering", self.state())
        return tr

    def test_market_entry_without_price(self) -> None:
        """Вход — рыночный ордер (без цены) в его сторону; в записи «входим» —
        цена OKX на решении; исполнение — по цене сделки."""
        for side in ("B", "A"):
            self.reset()
            self.ex.hold = True
            self.ex.last["BTC-USDT-SWAP"] = now = 100_100.0 if side == "B" else 99_900.0
            tr = self.go()
            self.opened(tr, side=side)
            e = self.entry()
            self.assertEqual((e["ordType"], e.get("px"), e["side"]), ("market", None, "buy" if side == "B" else "sell"))
            self.assertEqual((self.state()["entering"]["last"], self.state()["entering"]["ordered"]), (now, e["sz"]))
            self.assertTrue(any("по рынку" in x and f"цена {now:.6g}" in x and "не хуже 0.7 %" in x for x in self.state()["events"]))
            e.update(state="filled", accFillSz="50", avgPx="100000", fillTime=str(T0))
            self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "50" if side == "B" else "-50", "posSide": "net",
                            "avgPx": "100000", "markPx": "100000"}]
            self.step(tr, 0)
            self.assertAlmostEqual(self.open()["px"], 100_000.0)

    def test_waits_then_fills(self) -> None:
        """Пока ордер входа висит — позиции нет, второй вход не идёт («по
        одному»); исполнился — позиция по цене и объёму исполнения, и только
        тогда — вход по второму сигналу."""
        self.ex.hold = True
        tr = self.go()
        self.picked("0xu")
        self.opened(tr)
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr, 0)
        self.assertEqual(self.state()["last_skip"]["code"], "entering")
        self.assertEqual(len(self.entries()), 1)
        self.entry().update(state="filled", accFillSz="50", avgPx="100010", fillTime=str(T0))
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "50", "posSide": "net", "avgPx": "100010", "markPx": "100010"}]
        self.step(tr, 0)
        op = self.open()
        self.assertEqual((op["inst"], op["size"], op["px"]), ("BTC-USDT-SWAP", 50.0, 100_010.0))
        self.assertEqual([o["instId"] for o in self.entries()], ["BTC-USDT-SWAP", "STX-USDT-SWAP"],
                         "после исполнения первого — второй (позиций до 3)")

    def test_partial_fill_then_canceled_keeps_filled_part(self) -> None:
        """Исполняется (30 из 50) — ждём, остаток не снимаем; биржа сняла
        остаток — позиция на исполненные 30, бумага не исключена."""
        tr = self.pending()
        self.entry().update(state="partially_filled", accFillSz="30", avgPx="100000")
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "30", "posSide": "net", "avgPx": "100000", "markPx": "100000"}]
        self.step(tr, 5 * MIN)
        self.assertEqual((self.state()["opens"], self.entry()["state"]), ([], "partially_filled"), "исполняется — ждём")
        self.entry().update(state="canceled")
        self.step(tr, 0)
        self.assertEqual((self.open()["size"], self.open()["copy"]["our_prev"]), (30.0, 30.0))
        self.assertEqual(self.state().get("blocked", {}), {}, "бумага не исключена")

    def test_market_not_filled_is_a_miss_and_retried_after_a_minute(self) -> None:
        """Биржа сняла рыночный ордер входа без сделки: пропуск «limit_miss» в
        том же шаге; тот же сигнал — не раньше чем через минуту
        (MISS_WAIT_MS), а не на каждом опросе."""
        tr = self.go()
        real = tr.okx.order
        moved = []

        def order(body):
            got = real(body)
            if str(body.get("clOrdId", "")).startswith("wtin") and not moved:
                moved.append(1)
                self.ex.orders[-1].update(state="canceled", accFillSz="0")
                self.ex.pos.clear()
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        self.opened(tr)
        st = self.state()
        self.assertEqual((st["opens"], st["last_skip"]["code"]), ([], "limit_miss"))
        self.assertIn("рыночный ордер не исполнился (биржа сняла без сделки)", st["last_skip"]["why"])
        self.assertNotIn("entering", st)
        for dt in (5_000, 50_000):
            self.now += dt
            tr.step()
            self.assertEqual(len(self.entries()), 1, f"+{dt} мс — ещё ждём")
        self.now += 6_000
        tr.step()
        self.assertEqual(len(self.entries()), 2, "минута прошла — снова")
        self.assertIsNotNone(self.open())

    def test_never_more_than_ordered_and_garbage_price(self) -> None:
        tr = self.pending()
        self.entry().update(state="filled", accFillSz="1000", avgPx=str(10**20))   # порча ответа
        self.step(tr)
        op = self.open()
        self.assertEqual((op["size"], op["px"]), (50.0, 100_000.0), "не больше заказанного; цена — сделки на решении")

    def test_check_error_waits(self) -> None:
        """Проверка ордера входа — отказ OKX: запись остаётся, повтор на сверке."""
        tr = self.pending()
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("50011", "часто")):
            self.step(tr)
        self.assertIn("entering", self.state())
        self.assertTrue(any("ордер входа не проверен" in x for x in self.state()["events"]))
        self.entry().update(state="filled", accFillSz="50", avgPx="100000")
        self.step(tr)
        self.assertEqual(len(self.state()["opens"]), 1)

    def test_order_never_found_dropped_after_10_minutes(self) -> None:
        """Ордера входа нет (не дошёл до биржи; OKX 51603 «ордера нет» — то же):
        ждём 10 минут, потом запись снята."""
        for gone in ("clear", "51603"):
            self.reset()
            tr = self.pending()
            if gone == "clear":
                self.ex.orders.clear()
                self.step(tr, 9 * MIN)
            else:
                with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "Order does not exist")):
                    self.step(tr, 9 * MIN)
            self.assertIn("entering", self.state(), gone)
            with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "Order does not exist")):
                self.step(tr, 2 * MIN)
            self.assertNotIn("entering", self.state(), gone)
            self.assertFalse(any("ордер входа не проверен" in x for x in self.state()["events"]), gone)

    def test_unconfirmed_fill_is_not_recorded_as_position(self) -> None:
        """Биржа приняла ордер входа, он висит (state live, исполнено 0):
        позицию не записывать — ждать сверки."""
        tr = self.go()
        real = tr.okx.order

        def order(body):
            got = real(body)
            if str(body.get("clOrdId", "")).startswith("wtin"):
                self.ex.orders[-1].update(state="live", accFillSz="0")
                self.ex.pos.clear()
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        self.opened(tr)
        st = self.state()
        self.assertEqual((st["opens"], st["entering"]["inst"]), ([], "BTC-USDT-SWAP"))

    def test_entering_record_without_tag_or_price_dropped(self) -> None:
        """Запись «входим» без метки ордера или цены на решении (порча) —
        снята сразу, а не через 10 минут: свою позицию сверка узнаёт по метке."""
        for bad in ({"last": 100_000.0}, {"cl": "wtin404"}, {"cl": "wtin404", "last": "x"}):
            self.reset()
            tr = self.go()
            tr.st["entering"] = {"inst": "BTC-USDT-SWAP", "at": self.now, "coin": "BTC", "side": 1, **bad}
            tr.sync()
            self.assertNotIn("entering", tr.st, bad)


class EeaTest(Base):
    X = "BTC-USD_UM_XPERP-310815"

    def xperp(self, ccy: str = "BTC", ct_val: str = "0.0001") -> None:
        self.ex = FakeOkx("long_short_mode")
        self.ex.reject["BTC-USDT-SWAP"] = "50124"
        self.ex.instr[self.X] = {"instId": self.X, "instType": "FUTURES", "state": "live", "ctVal": ct_val, "ctMult": "1",
                                 "ctValCcy": ccy, "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
        self.ex.last[self.X] = 100_000.0

    def test_european_account_trades_xperp_not_usdt_swap(self) -> None:
        """OKX EEA: бессрочные — FUTURES «BTC-USD_UM_XPERP-310815», а
        BTC-USDT-SWAP в каталоге есть, но торговать им нельзя (50124). Бот
        берёт XPERP; размер контракта может быть в монете или в долларах."""
        for ccy, ct_val in (("BTC", "0.0001"), ("USD", "100")):
            self.reset()
            self.xperp(ccy, ct_val)
            tr = self.go()
            self.opened(tr)
            [m] = self.market_orders()
            # 50 000 $ позиции: контракт 0,0001 BTC × 100 000 = 10 $ → 5000; контракт 100 $ → 500.
            ct_usd = float(ct_val) * (1 if ccy == "USD" else 100_000)
            self.assertEqual((m["instId"], m["sz"], m["posSide"]), (self.X, str(int(50_000 / ct_usd)), "long"), ccy)
            self.assertAlmostEqual(self.open()["notional"], 50_000, delta=1)
            self.assertFalse(any(c[2].get("instId") == "BTC-USDT-SWAP" for c in self.ex.calls if c[1] == "/api/v5/trade/order"))
            self.assertFalse(os.path.exists(os.path.join(tr.dir, "catalog.json")), "каталог бумаг не пишем — его никто не читает")

    def test_xperp_liquidity_by_coin_usdt_swap(self) -> None:
        """Неликвидная монета — по обороту монеты: у европейского контракта
        оборот мал (1 000 $), а у BTC-USDT-SWAP — 1 млрд $ — входим; у обоих
        мало — пропуск «illiquid»; USDT-SWAP не ответил — по обороту XPERP."""
        self.xperp()
        self.ex.vol[self.X] = 1_000.0
        tr = self.go()
        self.opened(tr)
        self.assertEqual([m["instId"] for m in self.market_orders()], [self.X])
        for swap in (2_000.0, None):
            self.reset()
            self.xperp()
            self.ex.vol[self.X] = 1_000.0
            tr = self.go()
            if swap is not None:
                self.ex.vol["BTC-USDT-SWAP"] = swap
                self.opened(tr)
            else:
                real = tr.okx.quote

                def quote(inst: str, real=real) -> tuple[float, float]:
                    if inst == "BTC-USDT-SWAP":
                        raise lv.OkxError("50001", "сбой")
                    return real(inst)
                with mock.patch.object(tr.okx, "quote", side_effect=quote):
                    self.opened(tr)
            self.assertEqual(self.market_orders(), [], swap)
            skip = self.state()["last_skip"]
            self.assertEqual(skip["code"], "illiquid")
            self.assertIn(f"{self.X}: неликвидная монета — оборот OKX за 24 часа "
                          f"{0.002 if swap else 0.001:.1f} млн $ (нужно от 3 млн $)", skip["why"])

    def test_xperp_close_recorded_from_futures_history(self) -> None:
        self.xperp()
        tr = self.go()
        self.opened(tr)
        self.ex.pos = []
        self.now += 10 * MIN
        self.ex.history = [{"instId": self.X, "uTime": str(self.now), "realizedPnl": "77.0", "closeAvgPx": "101500"}]
        self.step(tr)
        [t] = self.trades()
        self.assertEqual((t["inst"], t["pnl"], t["why"]), (self.X, 77.0, "закрыта"))
        self.assertEqual((lv.inst_type(self.X), lv.inst_type("BTC-USDT-SWAP")), ("FUTURES", "SWAP"))
        # OKX ликвидировал (история позиций: type 3 или 4) — в сделке «ликвидация».
        for kind in ("3", "4"):
            self.reset()
            self.xperp()
            tr = self.go()
            self.opened(tr)
            self.ex.pos = []
            self.now += 10 * MIN
            self.ex.history = [{"instId": self.X, "uTime": str(self.now), "realizedPnl": "-30", "closeAvgPx": "90000",
                                "type": kind}]
            self.step(tr)
            self.assertEqual(self.trades()[-1]["why"], "ликвидация", kind)

    def test_catalog_before_fees_even_when_module_is_off(self) -> None:
        """Каталог бумаг — при сверке счёта, и когда модуль выключен «Стопом»:
        у европейского счёта — XPERP; OKX не отдал каталог — запись в журнал,
        шаг идёт. Комиссий счёта служба не спрашивает (были для бэктеста)."""
        self.xperp()
        tr = self.go(on=False)
        self.step(tr)
        self.assertTrue(tr.xperp, "каталог — и при «Стопе»")
        self.assertFalse(any(c[1] == "/api/v5/account/trade-fee" for c in self.ex.calls))
        tr.instr = {}
        with mock.patch.object(tr.okx, "instruments", side_effect=lv.OkxError("50001", "сбой")):
            self.step(tr)
        self.assertTrue(any("каталог бумаг OKX недоступен" in e for e in self.state()["events"]))

    def test_global_account_without_xperp_keeps_usdt_swap(self) -> None:
        tr = self.go()
        self.step(tr)
        self.assertEqual(tr.inst_for("BTC"), "BTC-USDT-SWAP")


class RejectTest(Base):
    def two(self) -> lv.Trader:
        """Два трейдера: BTC (0xt) и STX (0xu — опрошен позже, свежее) — первым пробуем STX."""
        tr = self.go()
        self.picked("0xu")
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=2 * MIN)
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5, ago=MIN)
        tr.step()
        return tr

    def test_refused_instrument_is_excluded_and_next_signal_trades(self) -> None:
        """OKX не даёт торговать самой бумагой (51155 — ограничение по стране):
        позиции нет, бумага исключена на неделю, бот не долбит её ордерами и
        входит по сигналу другого трейдера в другую бумагу."""
        self.ex.reject["STX-USDT-SWAP"] = "51155"
        tr = self.two()
        st = self.state()
        self.assertTrue(st["blocked"]["STX-USDT-SWAP"]["permanent"])
        self.assertNotIn("entering", st)
        self.assertEqual(self.open()["inst"], "BTC-USDT-SWAP", "после отказа — следующий сигнал")
        self.assertTrue(any("исключена на 7 дней" in e for e in st["events"]))
        stx = {"coin": "STX", "side": 1, "ts": self.now, "wallet": "0xu", "ref_px": 0.5,
               "copy": {"wallet": "0xu", "his0": 10**12, "ts": self.now, "px": 0.5, "acct": 0}}
        tr.st["opens"], tr.positions = [], []
        self.assertIn("OKX не даёт торговать", tr.try_enter(stx))
        self.now += 3_600_000   # и через час (не 15-минутная пауза) — всё ещё исключена
        self.assertIn("OKX не даёт торговать", tr.try_enter({**stx, "ts": self.now}))
        self.now += 7 * 86_400_000   # неделя прошла — снова пробуем
        self.ex.reject.clear()
        self.assertEqual(tr.try_enter({**stx, "ts": self.now}), "")
        tries = [c for c in self.ex.calls if c[:2] == ("POST", "/api/v5/trade/order") and c[2].get("instId") == "STX-USDT-SWAP"]
        self.assertEqual(len(tries), 2, "за неделю — ни одного ордера по исключённой бумаге")

    def test_every_instrument_refusal_code_excludes(self) -> None:
        """Каждый отказ OKX по самой бумаге (BLOCK_CODES) — исключение на неделю."""
        for code in sorted(lv.BLOCK_CODES):
            self.reset()
            self.ex.reject["STX-USDT-SWAP"] = code
            self.two()
            self.assertTrue(self.state()["blocked"]["STX-USDT-SWAP"]["permanent"], code)
        self.assertEqual(lv.BLOCK_CODES, {"51001", "51155", "51156", "51010"})

    def test_key_closed_market_pauses_market_not_instruments(self) -> None:
        """OKX отклоняет каждый ордер 50124 («ключу не разрешена торговля на
        рынке»). Это про ключ, не про бумагу: ни одна бумага не исключается;
        рынок — пауза 30 минут (одна проверка ордером, а не по ордеру на каждый
        сигнал); ключ исправили — следующий вход проходит."""
        self.ex.reject["BTC-USDT-SWAP"] = self.ex.reject["STX-USDT-SWAP"] = "50124"
        tr = self.two()
        st = self.state()
        tries = [c for c in self.ex.calls if c[:2] == ("POST", "/api/v5/trade/order")]
        self.assertEqual(len(tries), 1, "второй сигнал — без ордера: рынок на паузе")
        self.assertEqual(st["blocked"], {}, "бумаги не исключены")
        self.assertIn("SWAP", st["market_block"])
        self.assertEqual(st["last_skip"]["code"], "market")
        self.assertIn("ключу OKX закрыт рынок", st["last_skip"]["why"])
        self.assertTrue(any("Бумаги не исключаются" in e for e in st["events"]))
        self.assertIn("50124", st["key_problem"]["why"])
        self.ex.reject.clear()
        # Прежние сигналы за 30 минут паузы истекли (ждём 10 минут) — входит новый.
        self.ex.instr["C0-USDT-SWAP"] = {"instId": "C0-USDT-SWAP", "state": "live", "ctVal": "1", "ctMult": "1",
                                         "lotSz": "1", "minSz": "1", "tickSz": "0.01"}
        self.ex.last["C0-USDT-SWAP"] = 10.0
        tr.instr_at = 0
        self.now += 31 * MIN
        self.his("0xt", "C0", 0, 10.0, "B", 10.0, lev=1)
        self.step(tr)
        self.assertIsNotNone(self.open())
        self.assertNotIn("key_problem", self.state(), "ордер прошёл — проблемы ключа нет")

    def test_closed_swap_market_does_not_stop_xperp(self) -> None:
        """Закрыт один рынок (USDT-SWAP на европейском счёте) — европейские
        бессрочные (FUTURES) торгуются дальше."""
        x = "BTC-USD_UM_XPERP-310815"
        self.ex.instr[x] = {"instId": x, "instType": "FUTURES", "state": "live", "ctVal": "0.0001", "ctMult": "1",
                            "ctValCcy": "BTC", "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
        self.ex.last[x] = 100_000.0
        self.ex.reject["STX-USDT-SWAP"] = "50124"
        self.two()
        self.assertEqual(self.open()["inst"], x)
        self.assertIn("SWAP", self.state()["market_block"])

    def test_other_order_error_pauses_coin_15_min(self) -> None:
        self.ex.reject["BTC-USDT-SWAP"] = "51008"  # мало маржи — не про бумагу
        tr = self.go()
        self.opened(tr)
        b = self.state()["blocked"]["BTC-USDT-SWAP"]
        self.assertFalse(b["permanent"])
        self.assertIn("маржи", b["why"])
        self.step(tr, 10 * MIN)
        self.assertEqual(self.state()["last_skip"]["code"], "blocked")
        del self.ex.reject["BTC-USDT-SWAP"]
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)   # сигнал истёк (10 минут); он закрыл и открыл снова
        self.step(tr, 6 * MIN)
        self.assertIsNone(self.open())
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0)
        self.step(tr)
        self.assertIsNotNone(self.open(), "пауза бумаги 15 минут прошла — новый сигнал входит")

    def test_skip_counter_by_reason_per_hour_for_a_day(self) -> None:
        """Счётчик пропусков: по причинам, один сигнал с одной причиной за час
        — один раз (ожидание цены на каждом шаге не раздувает счёт); старше
        суток — не считается."""
        self.ex.last["BTC-USDT-SWAP"] = 101_000.0
        tr = self.go()
        self.opened(tr)
        for _ in range(3):
            self.step(tr, 5000)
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


class RecoverTest(Base):
    """Служба упала между ордером входа и записью сделки: позиция есть, бот
    её «не знает». После перезапуска — узнаёт свою по метке ордера; ручную
    позицию владельца своей не считает."""

    def crash_after_order(self) -> lv.Trader:
        tr = self.go()
        real_order = tr.okx.order

        def order_then_crash(body):
            real_order(body)
            if str(body.get("clOrdId", "")).startswith("wtin"):
                raise SystemExit("упала")
            return ""

        tr.okx.order = order_then_crash  # type: ignore[method-assign]
        with self.assertRaises(SystemExit):
            self.opened(tr)
        return tr

    def test_restart_resolves_entry_by_order_tag_with_copy(self) -> None:
        self.crash_after_order()
        self.assertEqual(len(self.ex.pos), 1)
        st = self.state()
        self.assertEqual((st["opens"], st["entering"]["inst"]), ([], "BTC-USDT-SWAP"))
        tr = self.trader()
        tr.sync()
        tr.save()
        op = self.open()
        self.assertEqual((op["inst"], op["wallet"], op["copy"]["wallet"]), ("BTC-USDT-SWAP", "0xt", "0xt"))
        self.assertNotIn("entering", self.state())
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "повторного входа нет")

    def test_lost_record_found_by_order_tag(self) -> None:
        """И запись «входим» потерялась: позиция своя по метке ордера —
        принята; трейдер неизвестен — бот говорит закрыть её самому."""
        self.crash_after_order()
        os.remove(os.path.join(self.dir, "live", "state.json"))
        tr = self.trader()
        tr.sync()
        tr.save()
        op = self.open()
        self.assertEqual((op["inst"], "copy" in op, "wallet" in op, op["td"], op["lev"]), ("BTC-USDT-SWAP", False, False, "isolated", 5),
                         "режим маржи и плечо — с позиции на бирже")
        self.assertTrue(any("трейдер неизвестен" in e for e in self.state()["events"]))
        # Вести её не за кем — бот её не закрывает и через трое суток (закроет владелец).
        self.now += 3 * 24 * 3_600_000
        self.step(tr)
        self.assertFalse(any(o.get("reduceOnly") for o in self.market_orders()), "выхода по времени нет")
        self.assertIsNotNone(self.open())

    def test_price_far_from_market_not_adopted_and_blocks_entries(self) -> None:
        """Своя по метке, но цена входа не сходится с рынком (дальше 50 %) —
        не принята; пока она на счёте — новых входов нет."""
        self.crash_after_order()
        os.remove(os.path.join(self.dir, "live", "state.json"))   # и запись «входим» потерялась
        self.ex.pos[0]["avgPx"] = "10"
        tr = self.trader()
        self.on()
        self.his("0xt", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        st = self.state()
        self.assertEqual((st["opens"], st["last_skip"]["code"]), ([], "own_unknown"))
        self.ex.pos = []
        self.step(tr)
        self.assertEqual(self.open()["inst"], "STX-USDT-SWAP", "позиции нет — входы снова")

    def test_our_order_in_other_direction_is_not_adoption(self) -> None:
        """На счёте — лонг владельца; в истории — наш прошлый вход в шорт по той
        же бумаге (давно закрыт): чужую позицию своей не считать."""
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "3", "posSide": "net", "avgPx": "100000", "markPx": "100000"}]
        self.ex.orders.append({"instId": "BTC-USDT-SWAP", "ordId": "77", "clOrdId": "wtin1", "side": "sell",
                               "ordType": "market", "state": "filled", "cTime": str(T0)})
        tr = self.go()
        tr.step()
        self.assertIsNone(self.open())

    def test_manual_position_is_not_adopted(self) -> None:
        self.ex.pos = [{"instId": "ETH-USDT-SWAP", "pos": "-3", "posSide": "net", "avgPx": "3000"}]
        self.ex.orders.append({"instId": "ETH-USDT-SWAP", "ordId": "99", "clOrdId": "", "side": "sell",
                               "ordType": "market", "state": "filled", "cTime": str(T0)})  # руками — без нашей метки
        tr = self.go()
        self.opened(tr)
        self.assertEqual([o["inst"] for o in self.state()["opens"]], ["BTC-USDT-SWAP"])
        self.assertFalse(any(o.get("instId") == "ETH-USDT-SWAP" and o.get("clOrdId", "").startswith("wt")
                             for o in self.ex.orders))

    def test_just_opened_not_checked_in_history(self) -> None:
        """Только что открытая (меньше минуты) и биржа ещё не показала позицию —
        не «закрыта»: историю позиций даже не спрашиваем."""
        tr = self.go()
        self.opened(tr)
        self.ex.pos = []
        self.step(tr, dt=30_000)   # исполнение — в T0: прошло 30 с
        self.assertFalse([c for c in self.ex.calls if c[1] == "/api/v5/account/positions-history"])
        self.assertIsNotNone(self.open())
        self.assertEqual(self.trades(), [])

    def test_restart_keeps_records_and_drops_garbage(self) -> None:
        """Перезапуск: записи своих позиций — как были; порча (повтор бумаги,
        мусор, нет полей) — забыта; больше OPENS_KEEP — не бывает."""
        tr = self.go()
        self.opened(tr)
        st = self.state()
        self.assertEqual([o["inst"] for o in self.trader().st["opens"]], ["BTC-USDT-SWAP"])
        op = st["opens"][0]
        bad = {**st, "opens": [op, op, "x", {**op, "inst": "STX-USDT-SWAP", "side": 0},
                               *({**op, "inst": f"C{i}-USDT-SWAP"} for i in range(15))]}
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(bad, f)
        tr2 = self.trader()
        self.assertEqual([o["inst"] for o in tr2.st["opens"]], ["BTC-USDT-SWAP", *(f"C{i}-USDT-SWAP" for i in range(11))],
                         "повтор бумаги — одна запись; больше 12 — нет")

    def test_recorded_own_never_readopted(self) -> None:
        """Сверка после перезапуска: на счёте своя записанная и ручная — своя
        не принимается заново (запись с копией трейдера не теряется), ручная
        остаётся ручной."""
        self.ex.pos = [{"instId": "STX-USDT-SWAP", "pos": "5", "posSide": "net", "avgPx": "0.5", "markPx": "0.5"}]
        tr = self.go()
        self.opened(tr)
        before = self.state()["opens"]
        tr2 = self.trader()
        self.now += MIN
        tr2.sync()
        self.assertEqual([(o["inst"], o["copy"]["wallet"]) for o in tr2.st["opens"]],
                         [(o["inst"], o["copy"]["wallet"]) for o in before])


class ReviewTest(Base):
    """Ошибки, найденные построчной ревизией, — каждая закрыта проверкой."""

    def test_network_failure_after_entry_order_never_sends_second(self) -> None:
        """Ордер входа ушёл, а проверка исполнения упала обрывом сети: пока
        его итог не узнан, новый сигнал другого трейдера — второго ордера входа
        нет; узнали — своя позиция принята по метке, а другой трейдер входит
        в своё стойло."""
        tr = self.go()
        real = tr.okx.get_order
        tr.okx.get_order = mock.Mock(side_effect=OSError("обрыв"))  # type: ignore[method-assign]
        with self.assertRaises(OSError):
            self.opened(tr)
        self.assertEqual(len(self.market_orders()), 1)
        self.assertEqual(self.state()["entering"]["inst"], "BTC-USDT-SWAP")
        tr.okx.get_order = mock.Mock(side_effect=lv.OkxError("net", "обрыв"))  # type: ignore[method-assign]
        shown, self.ex.pos = self.ex.pos, []   # биржа ещё не показывает позицию
        self.picked("0xu")
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "итог первого не узнан — второго входа нет")
        tr.okx.get_order = real  # type: ignore[method-assign]
        self.ex.pos = shown
        self.step(tr)
        self.assertEqual({o["inst"] for o in self.state()["opens"]}, {"BTC-USDT-SWAP", "STX-USDT-SWAP"})
        self.assertNotIn("entering", self.state())
        self.assertEqual([m["instId"] for m in self.market_orders()], ["BTC-USDT-SWAP", "STX-USDT-SWAP"],
                         "первый принят по метке (не повторён), другой трейдер — в своё стойло")

    def test_gateway_error_on_order_is_not_a_refusal(self) -> None:
        """Шлюз ответил 502 (не JSON), а ордер на бирже исполнился: это не
        отказ — бумага не исключается, позиция принимается сверкой."""
        tr = self.go()
        real = tr.okx.order

        def order(body):
            got = real(body)
            if str(body.get("clOrdId", "")).startswith("wtin"):
                raise lv.OkxError("502", "HTTP")
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        self.opened(tr)
        st = self.state()
        self.assertIn("entering", st)
        self.assertEqual(st.get("blocked", {}), {}, "бумага не исключена")
        self.assertEqual(st["last_skip"]["code"], "unconfirmed")
        tr.okx.order = real  # type: ignore[method-assign]
        self.step(tr)
        self.assertEqual(self.open()["inst"], "BTC-USDT-SWAP")
        self.assertEqual(len(self.market_orders()), 1, "повтора ордера нет")

    def test_long_short_owner_opposite_position_is_not_bots(self) -> None:
        """Режим long/short: бот в лонге BTC, владелец открыл шорт BTC руками.
        Лонг бота закрыт руками — бот видит закрытие, а не принимает шорт
        владельца за свой."""
        self.ex = FakeOkx("long_short_mode")
        tr = self.go()
        self.opened(tr)
        self.ex.pos = [{"instId": "BTC-USDT-SWAP", "pos": "4", "posSide": "short", "avgPx": "100500", "markPx": "100500"}]
        self.now += 10 * MIN
        self.ex.history = [{"instId": "BTC-USDT-SWAP", "uTime": str(self.now), "realizedPnl": "9", "closeAvgPx": "100200"}]
        self.step(tr)
        self.assertIsNone(self.open())
        self.assertEqual(self.trades()[-1]["why"], "закрыта")

    def test_history_failure_blocks_entries_until_checked(self) -> None:
        """Позиция на счёте, история ордеров недоступна: своя она или ручная —
        неизвестно; новых входов нет, пока не проверено."""
        self.ex.pos = [{"instId": "ETH-USDT-SWAP", "pos": "-3", "posSide": "net", "avgPx": "3000"}]
        tr = self.go()
        real = tr.okx.history
        tr.okx.history = mock.Mock(side_effect=lv.OkxError("50013", "занято"))  # type: ignore[method-assign]
        self.opened(tr)
        self.assertEqual(self.market_orders(), [])
        self.assertIn("не удалось проверить", self.state()["last_skip"]["why"])
        tr.okx.history = real  # type: ignore[method-assign]
        self.step(tr)
        self.assertEqual([o["instId"] for o in self.market_orders()], ["BTC-USDT-SWAP"], "проверено — сигнал ждал и входит")

    def test_contract_size_one_rule_for_entry_and_adds(self) -> None:
        """Объём в контрактах — одна функция для входа и доливов:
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

    def test_bad_catalog_params_and_tiny_size(self) -> None:
        """Мусор в параметрах бумаги — не входим; позиция меньше минимального
        ордера — не входим."""
        for min_sz, code in (("nan", "bad_params"), ("1000", "min_size")):
            self.reset()
            self.ex.instr["BTC-USDT-SWAP"]["minSz"] = min_sz
            tr = self.go()
            self.opened(tr)
            self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], code), min_sz)

    def test_missing_db_is_an_error_not_exit(self) -> None:
        with self.assertRaises(OSError):
            lv.Signals(os.path.join(self.tmp.name, "нет.db")).leader_results(0, self.now)

    def test_corrupted_state_file_does_not_stop_trading(self) -> None:
        """state.json испорчен (правка руками, обрыв): служба не падает на
        каждом шаге; испорченная запись позиции забыта — своя позиция
        находится по метке ордера."""
        tr = self.go()
        self.opened(tr)
        good = self.state()
        for bad in ({"events": "x", "blocked": 5, "opens": [{"inst": 1}]},
                    {"opens": [{**good["opens"][0], "side": 0}]}, {"opens": "мусор", "entering": "x", "error": None}, []):
            with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
                json.dump(bad, f)
            tr = self.trader()
            self.step(tr, 0)
            self.assertEqual(self.open()["inst"], "BTC-USDT-SWAP", str(bad))
        self.assertEqual(len(self.market_orders()), 1)

    def test_janitor_survives_garbage_state_and_drops_expired_blocks(self) -> None:
        tr = self.go()
        now_ms = self.now
        tr.st["blocked"] = {"A": {"at": now_ms - 20 * MIN, "permanent": False},
                            "B": {"at": now_ms - 20 * MIN, "permanent": True},
                            "C": {"at": now_ms - 8 * 86_400_000, "permanent": True}, "D": "мусор"}
        tr.st["market_block"] = {"SWAP": {"at": now_ms - 31 * MIN}, "FUTURES": {"at": now_ms}, "X": 1}
        lv.Janitor(self.dir, rss=lambda: 10.0).run(tr, now_ms / 1000)
        self.assertEqual((sorted(tr.st["blocked"]), sorted(tr.st["market_block"])), (["B"], ["FUTURES"]))
        tr.st["blocked"], tr.st["market_block"] = "мусор", None
        lv.Janitor(self.dir, rss=lambda: 10.0).run(tr, now_ms / 1000)
        self.assertEqual((tr.st["blocked"], tr.st["market_block"]), ({}, {}))


class JanitorTest(Base):
    def test_cleans_logs_and_asks_restart_when_fat(self) -> None:
        """Журнал — с ротацией; разрослась — просит перезапуск, но не посреди входа."""
        tr = self.go()
        live_log = os.path.join(tr.dir, "live.log")
        with open(live_log, "wb") as f:
            f.write(b"x" * (lv.LOG_MAX_BYTES + 1))
        os.utime(live_log, (self.now / 1000, self.now / 1000))   # свежий: его копия .1 — не «старше 30 дней»
        now = self.now / 1000
        jan = lv.Janitor(self.dir, rss=lambda: 120.0)
        self.assertTrue(jan.due(now))
        self.assertFalse(jan.run(tr, now))
        self.assertFalse(jan.due(now + 1))
        self.assertTrue(os.path.exists(live_log + ".1"))
        self.assertFalse(os.path.exists(live_log))
        self.assertEqual(tr.st["janitor"]["rss_mb"], 120.0)
        fat = lv.Janitor(self.dir, rss=lambda: lv.RSS_MAX_MB + 1)
        self.assertTrue(fat.run(tr, now))
        tr.st["entering"] = {"inst": "X"}
        self.assertFalse(fat.run(tr, now), "посреди входа — не перезапускаемся")

    def test_old_data_of_the_module_pruned(self) -> None:
        """Автоочистка: обрывки записи *.tmp старше часа (свежий — нет: запись идёт),
        старая копия журнала старше 30 дней; сделки и состояние — не трогаются; журнал друга
        ротируется раньше (1 МБ)."""
        tr = self.go()
        now = self.now / 1000
        live = tr.dir

        def put(path: str, age_sec: float, size: int = 2) -> str:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(b"x" * size)
            os.utime(path, (now - age_sec, now - age_sec))
            return path
        keep = [put(os.path.join(live, n), 90 * 86400) for n in ("trades.jsonl", "state.json")]
        keep += [put(os.path.join(live, "state.json.tmp"), 60), put(os.path.join(live, "live.log.1"), 29 * 86400),
                 put(os.path.join(self.dir, "switch.json"), 90 * 86400)]
        gone = [put(os.path.join(live, "catalog.json.tmp"), 2 * 3600),
                put(os.path.join(self.dir, "accounts.json.tmp"), 2 * 3600),
                put(os.path.join(self.dir, "old.log.1"), 31 * 86400)]
        lv.Janitor(self.dir, rss=lambda: 1.0).run(tr, now)
        self.assertEqual([p for p in keep if not os.path.exists(p)], [], "сделки, состояние, свежий обрывок — на месте")
        self.assertEqual([p for p in gone if os.path.exists(p)], [])
        friend_log = put(os.path.join(live, "live.log"), 0, lv.FRIEND_LOG_MAX_BYTES + 1)
        lv.Janitor(self.dir).tidy(tr, now)
        self.assertTrue(os.path.exists(friend_log), "свой журнал — до 5 МБ")
        lv.Janitor(self.dir).tidy(tr, now, log_max=lv.FRIEND_LOG_MAX_BYTES)
        self.assertTrue(os.path.exists(friend_log + ".1") and not os.path.exists(friend_log), "журнал друга — до 1 МБ")
        lv.Janitor(self.dir, rss=lambda: 1.0).run(None, now)   # своего трейдера нет — его каталог всё равно чистится

    def test_rss_is_measured(self) -> None:
        self.assertGreater(lv.rss_mb(), 1)


class DefaultsTest(Base):
    """Так в коде службы (правила владельца 29.11.2026); сценарии тестов
    ставят свои значения сами."""

    def test_default_rules_in_code(self) -> None:
        import ast
        with open(lv.__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = ("MAX_OPEN", "COPY_CHASE", "COPY_MIN_STEP", "MAKER_WAIT_MS", "LEVERAGE", "MARGIN_FRAC",
                 "COPY_POLL_SEC", "COPY_WAIT_MS", "MATCH_TOL", "OPENS_KEEP", "SCAN_SEC")
        got = {x.id: ast.literal_eval(n.value) if isinstance(n.value, ast.Constant) else ast.unparse(n.value)
               for n in tree.body if isinstance(n, ast.Assign) for x in n.targets if isinstance(x, ast.Name) and x.id in names}
        self.assertEqual(got, {"MAX_OPEN": 3, "OPENS_KEEP": 12, "COPY_CHASE": 0.007, "COPY_MIN_STEP": 0.05,
                               "MAKER_WAIT_MS": 20000, "LEVERAGE": "core.COPY_MAX_LEV", "MARGIN_FRAC": 0.05, "COPY_POLL_SEC": 30,
                               "COPY_WAIT_MS": "10 * 60000", "MATCH_TOL": 0.1, "SCAN_SEC": 12},
                         "копирование трейдеров: 3 стойла, вход по рынку не хуже 0,7 %, ждём 10 минут, опрос — "
                         "пять трейдеров в минуту (правила владельца 05.12.2026); выхода по времени нет")
        self.assertEqual(lv.core.COPY_MAX_LEV, 10)
        with open(lv.core.__file__, encoding="utf-8") as f:
            core_tree = ast.parse(f.read())
        rules = {x.id: ast.unparse(n.value) for n in core_tree.body if isinstance(n, ast.Assign) for x in n.targets
                 if isinstance(x, ast.Name) and (x.id.startswith(("LEADER_", "TRADER_", "COPY_")))}
        self.assertEqual(rules, {"LEADER_DAYS": "180", "TRADER_MIN_POSITIONS": "25", "TRADER_MIN_AGE_DAYS": "60",
                                 "TRADER_ACTIVE_DAYS": "14", "TRADER_SHORT_MS": "20 * 60000", "TRADER_SHORT_PCT": "50",
                                 "TRADER_MIN_EDGE_PCT": "0.3",
                                 "TRADER_MAX_LOSS_PCT": "25", "TRADER_AVGDOWN_PART": "3", "TRADER_DEPOSIT_PCT": "25",
                                 "TRADER_MAX_DEPOSITS": "2", "TRADER_MAX_TURNOVER": "50", "TRADER_MIN_PF": "1.5",
                                 "TRADER_MIN_DSR": "50", "TRADER_TWIN_CORR": "0.6", "COPY_CLOSE_PCT": "90",
                                 "COPY_MAX_LEV": "10", "COPY_CROSS_SHARE": "0.5"},
                         "отбор — правила владельца 11.12.2026 («гениальный»: полгода, умение, а не винрейт)")
        iso = {x.id: ast.unparse(n.value) for n in core_tree.body if isinstance(n, ast.Assign) for x in n.targets
               if isinstance(x, ast.Name) and x.id.startswith("ISO_")}
        self.assertEqual(iso, {"ISO_MAX_SHARE": "0.5", "ISO_MAX_LEV": "5"},
                         "изолированная — до половины стойла и плечо до 5× (правило владельца 03.12.2026)")


class RiskTest(Base):
    """Своего выхода по времени нет — держим, сколько держит он (правило
    владельца 29.11.2026)."""

    def test_held_longer_than_a_day_follows_him(self) -> None:
        """Правило владельца 29.11.2026: «не фиксируем по истечении 24 часов,
        полностью следуем за трейдером». Трое суток без его выхода — держим;
        он закрыл — выходим вслед («трейдер вышел»)."""
        tr = self.go()
        self.opened(tr)
        for _ in range(3):
            self.now += 24 * 3_600_000
            self.step(tr)
        self.assertIsNotNone(self.open(), "трое суток — держим")
        self.assertFalse(any(o.get("reduceOnly") for o in self.market_orders()), "выхода по времени нет")
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last.get("reduceOnly")), ("sell", True), "он вышел — закрываем по рынку")
        [t] = self.trades()
        self.assertEqual(t["why"], "трейдер вышел")
        self.assertIsNone(self.open())


class CopyTest(Base):
    """Копирование трейдеров: трейдеры — как рейтинг во вкладке (5–200
    закрытий за 30 дней, винрейт от 99 %), позиции не дольше 14 дней; до 3
    позиций, изолированная маржа — его доля капитала от нашей доступной,
    плечо — его, не выше 10×; доливки и частичные закрытия — в его
    пропорции; закрыл или развернул — выходим."""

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
                ("0xc", "BTC", 0, 1, 0, 0, None, "1", "B"),               # открыта и не закрыта
                ("0xh", "ETH", 5 * h, 1, 0, 0, 0, "1", "B"),              # открыл
                ("0xh", "ETH", 50 * h, 6, 0, -9 * n, n, "1", "A"),        # ликвидирован: −9, на другой день
                ("0xh", "XRP", h, 1, 0, 0, 0, "1", "B"),                  # другая бумага раньше — первая сделка
                ("0xi", "BTC", 2 * h, 3, 0, n, n, "1", "A"),              # закрыл позицию, открытую до окна
                ("0xj", "SOL", 3 * h, 6, 0, 2 * n, None, "1", "A"),         # ADL в плюс — не ликвидация
                ("0xk", "ETH", 4 * h, 1, 0, 0, 0, "1", "B")]                # последняя — открыта к концу окна: 26 ч
        got = lv.core.trader_results(rows, 30 * h)
        self.assertEqual({w: r[:4] for w, r in got.items()},
                         {"0xa": [3, 2, 6.0, 25 * h], "0xb": [1, 1, 1.0, 0], "0xc": [0, 0, 0.0, 30 * h],
                          "0xd": [1, 0, 0.0, 0], "0xe": [1, 0, 0.0, 0], "0xf": [1, 1, 1.0, 2 * h], "0xg": [1, 1, 1.0, 29 * h],
                          "0xh": [1, 0, -9.0, 45 * h], "0xi": [1, 1, 1.0, 2 * h - (30 * h - lv.core.LEADER_DAYS * 24 * h)],
                          "0xj": [1, 1, 2.0, 0], "0xk": [0, 0, 0.0, 26 * h]},
                         "долгая — шорт 25 ч до разворота; лонг после разворота держится 5 ч; 0xc открыт 30 ч")
        # [первая сделка, суток с полными закрытиями, ликвидаций, сумма плюсов, сумма минусов]
        # [..., капитал на самой ранней сделке (в этих строках его нет — 0), её время, полностью закрытых позиций]
        self.assertEqual(got["0xa"][4:13], [0, 2, 0, 7.0, 1.0, 0, 0.0, 0, 2],
                         "три закрытия, но заходов два: BTC закрыт целиком в 3 ч (часть в 2 ч — не заход), ETH развёрнут "
                         "в 25 ч — двое суток")
        self.assertEqual(got["0xh"][4:13], [h, 1, 1, 0.0, 9.0, 0, 0.0, 0, 1], "ликвидация — сделка, минус и ликвидация; первая — по всем бумагам")
        self.assertEqual(got["0xc"][4:13], [0, 0, 0, 0.0, 0.0, 0, 0.0, 0, 0])
        self.assertEqual(got["0xa"][20:22], [0.0, -1.0], "умения до score нет")
        self.assertEqual({w: [r[5], r[12]] for w, r in got.items()},
                         {"0xa": [2, 2], "0xb": [0, 0], "0xc": [0, 0], "0xd": [0, 0], "0xe": [0, 0], "0xf": [1, 1],
                          "0xg": [1, 1], "0xh": [1, 1], "0xi": [1, 1], "0xj": [0, 0], "0xk": [0, 0]},
                         "заход — позиция закрыта целиком или развёрнута; позиция до сделки не видна — заход не засчитан")
        since = 30 * h - lv.core.LEADER_DAYS * 24 * h
        self.assertEqual(got["0xi"][3], 2 * h - since, "позиция до окна — держится как минимум с начала окна")
        self.assertEqual(lv.core.trader_results(rows, 30 * h, since=-h)["0xi"][3], 3 * h, "своё начало окна")
        self.assertEqual(got["0xj"][6], 0, "ADL в плюс — не ликвидация")
        day = 24 * h

        def t(pos: int = 30, hold: int = day, first: int = -100 * day, last: int = -day, liq: int = 0, plus: float = 10.0,
              minus: float = 1.0, dep: int = 0, acct: float = 50.0, short: int = 0, edge: float = 0.01, edge_n: int = 30,
              worst: float = 0.05, down: int = 0, turn: float = 20.0, dsr: float = 0.9) -> list[float]:
            return [pos, pos, plus - minus, hold, first, 10, liq, plus, minus, dep, acct, 0, pos, last, short,
                    edge * edge_n, edge_n, worst, down, turn, 1.0, dsr, 0.18]
        cases = {"ok": t(), "pos24": t(pos=24), "pos25": t(pos=25), "young": t(first=-59 * day), "age60": t(first=-60 * day),
                 "idle": t(last=-14 * day - 1), "last14": t(last=-14 * day), "scalp": t(short=15), "short14": t(short=14),
                 "thin": t(edge=0.0029), "edge": t(edge=0.0031), "noedge": t(edge_n=0), "long": t(hold=14 * day + 1),
                 "liq": t(liq=1), "bomb": t(worst=0.2501), "worst25": t(worst=0.25), "avgdown": t(down=10), "down9": t(down=9),
                 "dep3": t(dep=3), "dep2": t(dep=2), "robot": t(turn=9_000.5), "turn": t(turn=9_000.0),
                 "noacct": t(acct=0.0), "pf": t(plus=1.4, minus=1.0), "pf15": t(plus=1.5, minus=1.0),
                 "noplus": t(plus=0.0, minus=0.0), "dsr49": t(dsr=0.49), "dsr50": t(dsr=0.5),
                 "opens": t(pos=0, plus=0.0, minus=0.0)}   # одни открытия — не «с закрытиями»
        near = {**cases, "two": t(pos=24, first=-59 * day)}
        self.assertEqual(list(lv.core.near_miss(near, 0).items()),
                         [("idle", "торговал за последние 14 дней"), ("young", "торгует от 60 дней"),
                          ("pos24", "от 25 закрытых позиций за 180 дней")],
                         "пограничные: не прошли по базе ровно одно правило о количестве данных; больше позиций — первыми; "
                         "два правила, другое правило или одни открытия — нет")
        with mock.patch.object(lv.core, "NEAR_MAX", 2):
            self.assertEqual(list(lv.core.near_miss(near, 0)), ["idle", "young"], "не больше NEAR_MAX")
        self.assertEqual(sorted(lv.core.pick_traders(cases, 0)),
                         sorted(["age60", "dep2", "down9", "dsr50", "edge", "last14", "long", "ok", "pf15", "pos25", "short14",
                                    "turn", "worst25"]),
                         "правила 11.12.2026 — каждое точно на пороге: 25 позиций, 60 дней, 14 дней, меньше половины коротких, "
                         "ход от 0,3 %, долгие позиции — можно (правило снято 11.12.2026), без ликвидаций, убыток позиции до 25 %, доливы в минус реже трети, "
                         "пополнения до 2, оборот до 50 капиталов в сутки (капитал известен), профит-фактор от 1,5, умение от 50 %")
        funnel = lv.core.trader_funnel(cases, 0)
        self.assertEqual(funnel["steps"], [["все кошельки с закрытиями", 28], ["от 25 закрытых позиций за 180 дней", 27],
                                           ["торгует от 60 дней", 26], ["торговал за последние 14 дней", 25],
                                           ["не скальпер: позиций короче 20 минут — меньше 50 %", 24],
                                           ["запас на опоздание: ход в его пользу от 0.3 % за позицию", 22],
                                           ["без ликвидаций", 21], ["убыток позиции не больше 25 % капитала", 20],
                                           ["не усредняет убытки: доливал в минус реже чем в каждой третьей позиции", 19],
                                           ["пополнял счёт в убытке не больше 2 раз", 18],
                                           ["оборот не больше 50 капиталов в сутки", 16], ["профит-фактор от 1.5", 14],
                                           ["умение доказано: дефлированный Шарп от 50 %", 13]],
                         "по шагам — сколько прошло правило и все прежние; последний — отобранные")
        self.assertEqual(funnel["without"], [["торгует от 60 дней", 14], ["без ликвидаций", 14],
                                             ["убыток позиции не больше 25 % капитала", 14],
                                             ["не усредняет убытки: доливал в минус реже чем в каждой третьей позиции", 14],
                                             ["пополнял счёт в убытке не больше 2 раз", 14], ["профит-фактор от 1.5", 15]],
                         "без одного правила «залётных» — сколько было бы (noplus не прошёл бы и так: ни плюсов, ни умения — нет)")
        self.assertEqual(lv.core.position_after(None, "1", "B"), None)
        self.assertEqual(lv.core.position_after(0, "x", "B"), None)
        self.assertEqual(lv.core.position_after(0, "1", "?"), None)

    def test_deposits_while_losing(self) -> None:
        """Пополнение в убытке (правило владельца 30.11.2026): сделка по его
        открытой позиции, когда она в убытке (цена этой сделки хуже его
        средней), а его капитал на TRADER_DEPOSIT_PCT % (25 %) и больше выше,
        чем при открытии позиции, — он докладывал деньги; позиция — один раз.
        В плюсе, рост меньше 25 %, капитала нет в базе или новая позиция — не
        пополнение. Доливы в убыток — не фильтр (правило владельца 06.12.2026)."""
        h, n = lv.core.HOUR_MS, 10**9

        def row(w: str, ts: int, start: float, sz: str, side: str, px: str, acct: float, code: int = 1) -> tuple:
            return (w, "BTC", ts * h, code, 0, 0, int(start * n), sz, side, px, int(acct * n))
        rows = [row("0xm", 0, 0, "1", "B", "100", 10_000), row("0xm", 1, 1, "1", "B", "90", 12_500),   # −10, капитал +25 %
                row("0xm", 2, 2, "2", "A", "110", 12_000, 3),
                row("0xn", 0, 0, "1", "B", "100", 10_000), row("0xn", 1, 1, "1", "B", "90", 12_499),   # +24,99 % — нет
                row("0xo", 0, 0, "1", "B", "100", 10_000), row("0xo", 1, 1, "1", "B", "110", 20_000),  # в плюсе — нет
                row("0xp", 0, 0, "1", "A", "100", 10_000), row("0xp", 1, -1, "1", "A", "110", 20_000),  # шорт в минусе
                row("0xq", 0, 0, "1", "B", "100", 0), row("0xq", 1, 1, "1", "B", "90", 20_000),        # капитала нет
                row("0xr", 0, 0, "1", "B", "100", 10_000), row("0xr", 1, 1, "1", "B", "80", 10_000),    # долил: средняя 90
                row("0xr", 2, 2, "1", "A", "85", 20_000, 3),                                           # 85 < 90 — пополнял
                row("0xr", 3, 1, "1", "A", "84", 30_000, 3)]                                           # та же позиция — один раз
        got = lv.core.trader_results(rows, 30 * h)
        self.assertEqual({w: r[9] for w, r in got.items()}, {"0xm": 1, "0xn": 0, "0xo": 0, "0xp": 1, "0xq": 0, "0xr": 1})
        # ROI (правило 03.12.2026): капитал — на самой ранней сделке окна (строки
        # идут по бумаге: самая ранняя — у первой бумаги, а не у последней прочитанной).
        roi = [("0xr", "AAA", h, 3, 0, 5 * n, None, "1", "A", "100", 300 * n),
               ("0xr", "BBB", 5 * h, 3, 0, 5 * n, None, "1", "A", "100", 100 * n),
               ("0xr", "CCC", 7 * h, 3, 0, 0, None, "1", "A", "100", 0)]
        self.assertEqual(lv.core.trader_results(roi, 30 * h)["0xr"][10:12], [300.0, h], "капитал первой сделки окна")
        self.assertEqual(lv.core.trader_results([r[:9] for r in rows], 30 * h)["0xm"][9], 0, "без цены и капитала — не видно")

    def test_copy_size_math(self) -> None:
        """Размер копии (core.copy_size): изолированная маржа — его доля
        капитала в позиции от стойла, но не больше половины стойла; плечо —
        его, выше 5 — 5 (правило владельца 03.12.2026); его маржи нет —
        позиция / плечо; плечо неизвестно — позиция / 10, наше — 5;
        капитала нет — 0."""
        core = lv.core
        self.assertEqual(core.copy_size(20_000.0, 50_000.0, 10, 20_000.0), (5_000.0, 5), "его 25 % — наши 25 %, плечо 10 — у нас 5")
        self.assertEqual(core.copy_size(20_000.0, 50_000.0, 20, 20_000.0), (2_500.0, 5), "плечо 20 — у нас 5")
        self.assertAlmostEqual(core.copy_size(20_000.0, 30_000.0, 3, 20_000.0)[0], 10_000.0)
        self.assertEqual(core.copy_size(20_000.0, 30_000.0, 3, 20_000.0)[1], 3, "плечо 3 — у нас 3")
        self.assertEqual(core.copy_size(20_000.0, 36_000.0, 3, 20_000.0), (10_000.0, 3), "его 60 % — у нас половина стойла")
        self.assertEqual(core.copy_size(1_000.0, 0.0, 5, 10_000.0, margin=2_000.0), (200.0, 5), "маржа с Hyperliquid — первой")
        for lev in (0, -1, math.nan, math.inf, 0.5):
            self.assertEqual(core.copy_size(1_000.0, 5_000.0, lev, 10_000.0), (50.0, 5), lev)   # плечо неизвестно — 5
        self.assertEqual(core.copy_size(1_000.0, 1e9, 1, 1_000.0), (500.0, 1), "не больше половины стойла")
        self.assertEqual(core.copy_size(1_000.0, 5_000.0, 2.7, 10_000.0)[1], 2, "плечо — целое вниз")
        for avail, acct in ((0.0, 10_000.0), (-5.0, 10_000.0), (1_000.0, 0.0), (1_000.0, math.nan), (math.inf, 1.0)):
            self.assertEqual(core.copy_size(avail, 5_000.0, 5, acct)[0], 0.0, (avail, acct))
        self.assertEqual(core.copy_size(1_000.0, math.nan, 5, 10_000.0), (0.0, 5))
        self.assertEqual(core.copy_size(1_000.0, 0.0, 5, 10_000.0, margin=math.nan), (0.0, 5))
        # Кросс у него — его капитал — половина стойла (вторая — запас): позиция —
        # половина стойла × его позиция / его капитал (не больше 5 стойл), плечо на
        # OKX — 10 (начальная маржа); доливы кросса — до половины стойла.
        self.assertEqual(core.copy_size(20_000.0, 100_000.0, 20, 20_000.0, cross=True), (5_000.0, 10),
                         "его 5× капитала — 5 половин стойла")
        self.assertEqual(core.copy_size(20_000.0, 10_000.0, 3, 100_000.0, margin=9e9, cross=True), (100.0, 10),
                         "его 0,1 капитала — 0,1 половины стойла; его плечо и маржа ни при чём")
        self.assertEqual(core.copy_size(20_000.0, 1e9, 50, 20_000.0, cross=True), (10_000.0, 10), "не больше 5 стойл")
        self.assertEqual((core.copy_add_max(True), core.copy_add_max(False)), (0.5, 0.5), "доливы — до половины стойла")
        for notional, acct in ((0.0, 10_000.0), (math.nan, 10_000.0), (5_000.0, 0.0)):
            self.assertEqual(core.copy_size(1_000.0, notional, 5, acct, cross=True), (0.0, 10), (notional, acct))

    def test_selection_from_db(self) -> None:
        """Отбор из базы: забаненный бот — нет; позиции по минуте — скальпер
        (копия не успеет); по 2 часа с ходом +1 % — да, и с одной позицией на
        14 дней и 1 ч — тоже (правило «не дольше 14 дней» снято 11.12.2026)."""
        make_db(self.db, [])
        tr = self.trader()
        self.picked("0xt")
        self.picked("0xbot")
        self.picked("0xlong")
        self.picked("0xscalp", hold=MIN)   # минута — скальпер (не успеем)
        h = lv.core.HOUR_MS
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE hl_banned (wallet TEXT PRIMARY KEY, banned_at INTEGER, trades INTEGER)")
        con.execute("INSERT INTO hl_banned VALUES ('0xbot', 0, 0)")
        con.executemany("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, side, px, start_pos_nanos) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        [(1, "0xlong", "SOL", 1, self.day - 351 * h, 0, "1", "B", "150", 0),   # держал 337 ч — больше 14 дней
                         (2, "0xlong", "SOL", 3, self.day - 14 * h, 0, "1", "A", "151", 10**9)])
        con.commit()
        con.close()
        self.on()
        tr.step()
        st = self.state()["leaders"]
        self.assertEqual((st["count"], sorted(w["wallet"] for w in st["top"])), (2, ["0xlong", "0xt"]), "скальпер и бот — нет")
        tops = {w["wallet"]: w for w in st["top"]}
        self.assertEqual((tops["0xt"]["trades"], tops["0xt"]["wins"], tops["0xt"]["hold_h"]), (30, 30, 2.0))
        self.assertEqual(tops["0xlong"]["hold_h"], 337.0, "держал 337 ч — можно")

    def test_copy_size_lev_and_follow(self) -> None:
        """Трейдер: лонг 0,5 BTC по 100 000 при плече 10 и капитале 20 000 —
        его маржа 5 000 $ = 25 % капитала: у нас изолированная маржа — 25 %
        стойла (40 000: 10 000 $) при плече 5 (не выше 5×) — 50 000 $ = 50 контрактов. Долил
        на 50 % (по Hyperliquid) — доливаем 25; закрыл половину — закрываем
        половину; закрыл — выходим."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["ordType"], m["sz"], m.get("px")), ("buy", "market", "50", None), "по рынку — цена не хуже +0,5 % от его входа")
        self.assertEqual([c[2]["lever"] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"], ["5"])
        op = self.open()
        self.assertEqual((op["margin_pct"], op["lev"], op["copy"]["our_prev"], op["wallet"], op["td"]), (8.33, 5, 50.0, "0xt", "isolated"))
        self.assertTrue(any("стойло 1: изолированная маржа 10000.00 $ — 8.33 % капитала, плечо 5×" in e for e in self.state()["events"]))
        self.ex.last["BTC-USDT-SWAP"] = 101_000.0
        self.his("0xt", "BTC", 0.5, 0.25, "B", 101_000.0)
        self.step(tr)
        add = self.market_orders()[-1]
        self.assertEqual((add["side"], add["ordType"], add["sz"], add["clOrdId"][:4], add["tdMode"]), ("buy", "post_only", "25", "wtad", "isolated"))
        self.assertEqual(add["px"], "101000", "лимит мейкера — по лучшей цене покупателя")
        op = self.open()
        self.assertEqual(op["size"], 75.0)
        self.assertAlmostEqual(op["px"], (50 * 100_000 + 25 * 101_000) / 75)
        self.ex.last["BTC-USDT-SWAP"] = 102_000.0
        self.his("0xt", "BTC", 0.75, 0.375, "A", 102_000.0)
        self.step(tr)
        cut = self.market_orders()[-1]
        self.assertEqual((cut["side"], cut["ordType"], cut["sz"], cut.get("reduceOnly")), ("sell", "post_only", "37.5", True))
        self.assertEqual(self.open()["size"], 37.5)
        part = float(cut["pnl"])
        self.assertAlmostEqual(self.open()["copy"]["realized"], part)
        self.ex.last["BTC-USDT-SWAP"] = 102_500.0
        self.his("0xt", "BTC", 0.375, 0.1875, "A", 102_500.0)
        self.step(tr)
        cut2 = self.market_orders()[-1]
        self.assertEqual(cut2["sz"], "18.75")
        part += float(cut2["pnl"])
        self.assertAlmostEqual(self.open()["copy"]["realized"], part, msg="итог частичных — копится")
        self.ex.last["BTC-USDT-SWAP"] = 103_000.0
        self.his("0xt", "BTC", 0.1875, 0.1875, "A", 103_000.0)
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last["sz"], last.get("reduceOnly"), last["tdMode"]), ("sell", "18.75", True, "isolated"))
        self.assertTrue(any("трейдер 0xt… закрыл BTC (по Hyperliquid) — выходим вместе с ним" in e for e in self.state()["events"]))
        [t] = self.trades()
        self.assertEqual(t["why"], "трейдер вышел")
        self.assertAlmostEqual(t["pnl"], round(part + float(last["pnl"]), 4))
        self.assertIsNone(self.open())
        # Новая его позиция — с плечом 3: у нас тоже 3×; маржа — его доля:
        # 10 000 $ / 3 = 3 333 $ — 1/6 капитала → у нас 1/6 стойла (40 000) × 3 = 20 000 $.
        self.ex.last["BTC-USDT-SWAP"] = 100_000.0
        self.his("0xt", "BTC", 0, 0.1, "B", 100_000.0, lev=3)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "20")
        self.assertEqual([c[2]["lever"] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"], ["5", "3"])
        self.assertEqual(self.open()["lev"], 3)

    def test_size_from_hl_and_adds_in_his_proportion(self) -> None:
        """С Hyperliquid при входе — его плечо 5, маржа позиции 2 000 $ при
        капитале 10 000 $ (20 %): у нас 20 % стойла 40 000 = 8 000 $ × 5 =
        40 000 $ — 40 контрактов, плечо 5 (как у него — и ликвидация как у
        него). Долил вдвое — доливаем вдвое (маржа 16 000 — меньше половины
        стойла); закрыл половину — половину."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.hl_orders = self.state_hl(("BTC", "0.5", "81000", "5", "2000"))
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["sz"], m["tdMode"]), ("40", "isolated"))
        self.assertEqual([c[2]["lever"] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"], ["5"])
        op = self.open()
        self.assertEqual((op["lev"], op["margin_pct"], op["copy"]["his_prev"], op["td"]), (5, 6.67, 5 * 10**8, "isolated"))
        self.hl_orders = self.state_hl(("BTC", "1.0", "88000", "5", "4000"))
        self.step(tr)
        add = self.market_orders()[-1]
        self.assertEqual((add["side"], add["sz"], add["clOrdId"][:4]), ("buy", "40", "wtad"))
        self.assertEqual(self.open()["size"], 80.0)
        self.hl_orders = self.state_hl(("BTC", "0.5", "88000", "5", "2000"))
        self.step(tr)
        cut = self.market_orders()[-1]
        self.assertEqual((cut["side"], cut["sz"], cut.get("reduceOnly")), ("sell", "40", True))

    def test_isolated_margin_top_up_followed(self) -> None:
        """Изолированная: он доложил маржу в позицию (размер тот же) — и мы
        (правило владельца 30.11.2026): его маржа 10 000 на 50 000 (20 %) — у
        нас 8 000 на 40 000; стала 15 000 (30 %; по rawUsd — без текущего
        итога позиции, marginUsed с ним не в счёт) — докладываем 4 000 $ до
        30 % от нашей; разница меньше 5 % нашей маржи — не гоняем; больше
        половины стойла — не докладываем (до 20 000, правило 03.12); кросс —
        не докладываем."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.hl_orders = self.state_hl(("BTC", "0.5", "81000", "5", "10000"), acct="50000")
        tr.step()
        self.assertEqual(self.market_orders()[0]["sz"], "40")

        def adds() -> list[dict]:
            return [c[2] for c in self.ex.calls if c[1] == "/api/v5/account/position/margin-balance"]
        self.hl_orders = self.state_hl(("BTC", "0.5", "70000", "5", "99999", "-35000"), acct="50000")
        self.step(tr)
        self.assertEqual(adds(), [{"instId": "BTC-USDT-SWAP", "posSide": "net", "type": "add", "amt": "4000.00"}])
        self.assertTrue(any("доложил маржу в позицию — докладываем и мы 4000.00 $" in e for e in self.state()["events"]))
        self.hl_orders = self.state_hl(("BTC", "0.5", "70000", "5", "99999", "-34750"), acct="50000")   # 30,5 % — мелочь
        self.step(tr)
        self.assertEqual(len(adds()), 1)
        self.hl_orders = self.state_hl(("BTC", "0.5", "1", "5", "99999", "50000"), acct="50000")   # 200 % — до половины стойла
        self.step(tr)
        self.assertEqual(adds()[-1]["amt"], "8000.00")
        self.step(tr)
        self.assertEqual(len(adds()), 2, "половина стойла: дальше не докладываем")
        self.reset()
        tr = self.go()
        self.cross.add("0xt")
        self.his("0xt", "BTC", 0, 1.0, "B", 100_000.0, ago=MIN)
        tr.step()
        self.hl_orders = self.state_hl(("BTC", "1.0", "1", "5", "99999", "50000"), acct="20000")
        self.step(tr)
        self.assertEqual(adds(), [], "кросс — маржу держит весь счёт")

    def test_one_slot_per_trader_up_to_three(self) -> None:
        """Три стойла по трети капитала, одно стойло — на трейдера (правила
        владельца 29.11 и 03.12.2026): первый сигнал трейдера занимает
        свободное стойло, и для него треть — как весь депозит; следующие его
        позиции — в том же стойле, каждая в своей доле, вместе — не больше
        стойла; по одной на бумагу; все три стойла у трёх трейдеров —
        четвёртый ждёт; стойло освободилось — в него его ждущий сигнал."""
        tr = self.go()
        for w in ("0xu", "0xv", "0xw"):
            self.picked(w)
        for i in range(6):
            self.ex.instr[f"C{i}-USDT-SWAP"] = {"instId": f"C{i}-USDT-SWAP", "state": "live", "ctVal": "1", "ctMult": "1",
                                                 "lotSz": "1", "minSz": "1", "tickSz": "0.01"}
            self.ex.last[f"C{i}-USDT-SWAP"] = 10.0
        self.opened(tr)   # 0xt: 25 % стойла (120 000 / 3 = 40 000) — маржа 10 000 $, 50 контрактов
        tr.sync()
        self.assertAlmostEqual(tr.available(), 110_000.0)
        self.his("0xu", "STX", 0, 10_000.0, "B", 0.5, lev=5)   # его 5 000 / 5 = 1 000 $ = 5 % капитала 20 000
        self.step(tr)
        stx = self.market_orders()[-1]
        self.assertEqual((stx["instId"], stx["sz"], stx["tdMode"]), ("STX-USDT-SWAP", "2000", "isolated"),
                         "5 % стойла 40 000 = 2 000 $ × 5 = 10 000 $ = 2 000 контрактов по 10 STX × 0,5")
        self.his("0xu", "BTC", 0, 0.5, "B", 100_000.0)   # BTC уже наша — по одной на бумагу
        self.step(tr)
        self.assertEqual(self.state()["last_skip"]["code"], "own_same")
        self.his("0xu", "C0", 0, 10.0, "B", 10.0, lev=1)   # его вторая позиция — 0,5 % капитала
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "20", "0,5 % стойла = 200 $ × 1 = 20 контрактов по 10")
        slots = {o["inst"]: (o["slot"], o["slot_cap"], o["wallet"]) for o in self.state()["opens"]}
        self.assertEqual(slots, {"BTC-USDT-SWAP": (0, 40_000.0, "0xt"), "STX-USDT-SWAP": (1, 40_000.0, "0xu"),
                                 "C0-USDT-SWAP": (1, 40_000.0, "0xu")}, "вторая позиция 0xu — в его стойле")
        self.his("0xv", "C1", 0, 10.0, "B", 10.0, lev=1)
        self.step(tr)
        self.assertEqual(next(o["slot"] for o in self.state()["opens"] if o["inst"] == "C1-USDT-SWAP"), 2, "новый трейдер — стойло 3")
        self.his("0xw", "C2", 0, 10.0, "B", 10.0, lev=1)
        self.step(tr)

        def skipped(code: str) -> int:
            return sum(int(b.get(code, 0)) for b in self.state()["skips"].values())
        self.assertFalse(any(m["instId"] == "C2-USDT-SWAP" for m in self.market_orders()))
        self.assertEqual(skipped("own_open"), 1, "четвёртый трейдер — все 3 стойла заняты, ждёт")
        # Его стойло — не больше стойла: половина его капитала — у нас половина
        # стойла (20 000 $); ещё половина — уже только остаток стойла (17 800 $);
        # стойло занято целиком — дальше не входим.
        self.his("0xu", "C3", 0, 1000.0, "B", 10.0, lev=1)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "2000")
        self.his("0xu", "C4", 0, 1000.0, "B", 10.0, lev=1)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "1780", "остаток стойла: 40 000 − 2 000 − 200 − 20 000")
        n = len(self.market_orders())
        self.his("0xu", "C5", 0, 10.0, "B", 10.0, lev=1)
        self.step(tr)
        self.assertEqual((len(self.market_orders()), skipped("slot_full")), (n, 1), "стойло 0xu занято целиком")
        stx_op = next(o for o in tr.st["opens"] if o["inst"] == "STX-USDT-SWAP")
        self.assertGreater(lv.core.copy_add_max(False) * 40_000 - tr.op_margin(stx_op), 0, "своя половина пустила бы долив")
        self.assertEqual(tr.slot_room(stx_op), 0.0, "но стойло 0xu занято целиком — его доливы не берём")
        # Стойло 3 (0xv) освободилось — в него ждущий сигнал 0xw.
        self.ex.pos = [p for p in self.ex.pos if p["instId"] != "C1-USDT-SWAP"]
        self.ex.history.insert(0, {"instId": "C1-USDT-SWAP", "type": "2", "uTime": str(self.now), "realizedPnl": "0",
                                   "closeAvgPx": "10", "fee": "0", "fundingFee": "0"})
        self.step(tr, 2 * MIN)
        self.assertEqual(next(o["slot"] for o in self.state()["opens"] if o["inst"] == "C2-USDT-SWAP"), 2,
                         "освободилось стойло 3 — в него ждущий сигнал четвёртого трейдера")

    def test_scan_picked_on_hyperliquid_round_robin(self) -> None:
        """Отобранные — прямо с Hyperliquid по кругу (правило владельца
        29.11.2026), единственный источник входов: один кошелёк в минуту, по
        порядку, без ускорения (круг — столько минут, сколько трейдеров), за
        визит — основная площадка и xyz. Первый опрос — только запомнить
        позиции (0xv уже держал ETH — не сигнал); новая позиция с прошлого
        опроса — сигнал: вход по его средней цене с Hyperliquid; вышел, пока
        ждали цену, — сигнал снят на его следующем опросе."""
        lap = lv.Trader.scan
        tr = self.go()
        tr.scan = lap.__get__(tr)  # type: ignore[method-assign]
        tr.scan_pos = {}
        self.picked("0xu")
        self.picked("0xv")
        book = {"0xt": [], "0xu": [], "0xv": [("ETH", "2", "0", "10", "600")], "0xv:xyz": [("xyz:XYZ100", "1")]}

        def answer(payload: dict) -> dict:
            key = payload["user"] + (":" + payload["dex"] if payload.get("dex") else "")
            return self.state_hl(*book.get(key, []), acct="20000")

        self.hl_orders = answer
        with mock.patch.object(lv, "SCAN_SEC", 60):
            for _ in range(4):
                self.step(tr, 20_000)
            self.assertEqual([(c["user"], c.get("dex", "")) for c in self.hl_calls],
                             [("0xt", ""), ("0xt", "xyz"), ("0xu", ""), ("0xu", "xyz")], "раз в минуту: 0xt, через минуту 0xu")
            for _ in range(9):
                self.step(tr, 20_000)
            self.assertEqual([c["user"] for c in self.hl_calls][::2], ["0xt", "0xu", "0xv", "0xt", "0xu"], "по кругу, по порядку")
            self.assertEqual(self.state()["scan"], {"at": self.now // MIN * MIN, "wallet": "0xu", "wallets": 3, "hot": 0, "ok": True},
                             "по часам: в минуту m — номер m mod 3")
            self.assertEqual((self.market_orders(), tr.watch), ([], {}), "позиции первого опроса — не сигнал")
            book["0xu"] = [("BTC", "0.5", "0", "10", "5000")]   # открыл BTC: 25 % капитала при 10×
            self.ex.last["BTC-USDT-SWAP"] = 101_000.0             # цена хуже 0,7 % — ждём
            while not tr.watch and len(self.hl_calls) < 40:
                self.step(tr, 20_000)
            self.assertEqual((list(tr.watch), self.market_orders()), ([("BTC", 1, "0xu")], []))
            self.ex.last["BTC-USDT-SWAP"] = 100_000.0
            self.step(tr, 20_000)
            [m] = self.market_orders()
            self.assertEqual((m["instId"], m["side"], m["sz"]), ("BTC-USDT-SWAP", "buy", "50"), "25 % стойла 40 000 × 5")
            self.assertEqual((self.open()["wallet"], self.open()["slot"]), ("0xu", 0))
            book["0xv"] = [("ETH", "2", "0", "10", "600"), ("SOL", "-5", "0", "10", "600")]
            self.ex.last["SOL-USDT-SWAP"] = 120.0   # нет на OKX — пропуск, но сигнал ждёт
            self.ex.instr["SOL-USDT-SWAP"] = {**self.ex.instr["STX-USDT-SWAP"], "instId": "SOL-USDT-SWAP"}
            while ("SOL", -1, "0xv") not in tr.watch and len(self.hl_calls) < 80:
                self.step(tr, 20_000)
            self.assertIn(("SOL", -1, "0xv"), tr.watch, "его средняя цена 100 000 против 120 на OKX — другой актив: ждёт")
            book["0xv"] = [("ETH", "2", "0", "10", "600")]   # закрыл SOL, пока ждали
            while ("SOL", -1, "0xv") in tr.watch and len(self.hl_calls) < 120:
                self.step(tr, 20_000)
            self.assertNotIn(("SOL", -1, "0xv"), tr.watch, "вышел — сигнал снят на его следующем опросе")
            self.assertEqual(self.state()["last_skip"]["code"], "whale_out")
        self.hl_orders = ["мусор"]
        with mock.patch.object(lv, "SCAN_SEC", 60):
            for _ in range(3):
                self.step(tr, 20_000)
        self.assertEqual(self.state()["scan"]["ok"], False, "сбой Hyperliquid — следующий кошелёк, ничего не сломано")

    def test_scan_by_clock_survives_restart(self) -> None:
        """Круг — по часам: в минуту m — отобранный номер m mod N, перезапуск
        его не сдвигает. Позиции с прошлого
        опроса — в state.json: открытая между опросами позиция после
        перезапуска — сигнал, а не «первый опрос»; порча записи — без неё."""
        lap = lv.Trader.scan
        tr = self.go()
        tr.scan = lap.__get__(tr)  # type: ignore[method-assign]
        tr.scan_pos = {}
        self.picked("0xu")
        book = {"0xt": [], "0xu": []}
        self.hl_orders = lambda payload: self.state_hl(*book.get(payload["user"], []), acct="20000") \
            if not payload.get("dex") else self.state_hl()
        with mock.patch.object(lv, "SCAN_SEC", 60):
            self.now = self.now // MIN * MIN + MIN   # минута m — нечётная или чётная: номер m mod 2
            self.step(tr, 1000)
            self.step(tr, MIN)
            self.assertEqual(self.state()["scan_pos"], {"0xt": {}, "0xu": {}}, "оба опрошены — пусто")
            book["0xt"] = [("BTC", "0.5", "0", "10", "5000")]   # открыл между опросами
            first = self.hl_calls[0]["user"]
            self.ex.last["BTC-USDT-SWAP"] = 101_000.0   # цена хуже — сигнал ждёт
            tr2 = lv.Trader(lv.Okx("KEY-x", "SECRET-very-private", "PASS-x", False, self.ex), lv.Signals(self.db), self.dir,
                            clock=lambda: self.now, log=self.logs.append, hl=self.hl)   # перезапуск: позиции — из state.json
            tr2.kept = lv.Kept(self.dir, clock=lambda: self.now / 1000)
            self.assertEqual(tr2.scan_pos, {"0xt": {}, "0xu": {}})
            calls = len(self.hl_calls)
            self.step(tr2, MIN)
            self.assertEqual(self.hl_calls[calls]["user"], first, "после перезапуска — тот же круг по часам")
            while ("BTC", 1, "0xt") not in tr2.watch and len(self.hl_calls) < calls + 8:
                self.step(tr2, MIN)
            self.assertIn(("BTC", 1, "0xt"), tr2.watch, "позиция, открытая до перезапуска, — сигнал")
        st = self.state()
        st["scan_pos"] = {"0xt": {"BTC": "nan", "ETH": "-1.5", "X": 2}, "0xu": "мусор", "7": {}}
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)
        self.assertEqual(self.trader().st["scan_pos"], {"0xt": {"ETH": "-1.5"}, "7": {}})

    def test_add_from_db_by_proportion_and_margin_limit(self) -> None:
        """Доливка из базы — в его пропорции; маржа позиции — не больше
        половины её стойла (правило 03.12.2026; дальше не усредняем); цены
        OKX нет — повтор позже."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.his("0xt", "BTC", 0.5, 0.25, "B", 100_000.0)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "25", "× 1,5")
        tr.st["opens"][0]["slot_cap"] = 32_000.0   # стойло 32 000: занято 15 000 (75 контрактов при 5×), до половины — 1 000 $
        self.his("0xt", "BTC", 0.75, 0.75, "B", 100_000.0)
        with mock.patch.object(tr.okx, "book", side_effect=lv.OkxError("50001", "занято")):
            self.step(tr)
        self.assertEqual(len(self.market_orders()), 2, "стакана нет — ждём")
        self.step(tr, 2 * MIN)
        self.assertEqual((self.market_orders()[-1]["sz"], self.open()["size"]), ("5", 80.0), "× 2 — но до половины стойла")
        self.his("0xt", "BTC", 1.5, 1.5, "B", 100_000.0)   # занято 16 000 = половина — дальше не усредняем
        self.step(tr, 2 * MIN)
        self.assertEqual((len(self.market_orders()), self.open()["size"]), (3, 80.0))

    def test_cross_add_limited_to_half_slot(self) -> None:
        """Кросс: доливы — пока маржа позиции меньше половины её стойла
        (core.COPY_CROSS_SHARE; вторая половина — запас против ликвидации):
        стойло 22 000, занято 10 000 (50 контрактов) — долив только на
        1 000 $ (при плече 10 — 10 контрактов), хоть он и удвоил позицию."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        tr.st["opens"][0].update(td="cross", slot_cap=22_000.0, lev=10)
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
        self.step(tr)
        self.assertEqual((self.market_orders()[-1]["sz"], self.open()["size"]), ("10", 60.0), "× 2 — но до половины стойла")

    def test_several_at_once_and_only_picked(self) -> None:
        """У обоих отобранных цена годная — входим в обе (по одной за шаг, после
        сверки счёта); не отобранный — нет; его сигнал не мешает."""
        tr = self.go()
        self.picked("0xu")
        self.his("0xz", "STX", 0, 1000.0, "B", 0.5, ago=2 * MIN)      # не отобран
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        tr.step()
        self.assertEqual(len(self.market_orders()), 1, "за шаг — один вход")
        self.step(tr)
        self.assertEqual(sorted(m["instId"] for m in self.market_orders()), ["BTC-USDT-SWAP", "STX-USDT-SWAP"])
        self.assertEqual(list(tr.watch), [], "вошли — эти сигналы сняты; не отобранного опрос по кругу не видит")
        self.assertNotIn("0xz", {o.get("wallet") for o in self.state()["opens"]})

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
        """Долил в позицию, которая была у него и на прошлом опросе, — не новая
        позиция: не входим; развернул — новая, входим."""
        tr = self.go()
        tr.scan_pos = {"0xt": {"BTC": Decimal("0.5")}}
        self.his("0xt", "BTC", 0.5, 0.25, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), tr.watch), ([], {}))
        self.his("0xt", "BTC", 0.75, 1.75, "A", 100_000.0)
        self.step(tr)
        self.assertEqual([(m["side"], m["instId"]) for m in self.market_orders()], [("sell", "BTC-USDT-SWAP")])

    def test_mirror_by_time_from_hl(self) -> None:
        """Раз в 30 с — его позиция с Hyperliquid: сработал его тейк на
        половину — мы закрываем половину сразу; позиции нет — выходим."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        self.hl_orders = self.state_hl(("ETH", "-3"), ("BTC", "0.5"), acct="20000")   # чужая бумага — первой: берём только свою
        tr.step()
        tr.scan = lambda: []   # дальше — только опрос позиции открытой копии  # type: ignore[method-assign]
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
        self.his("0xt", "BTC", 0.5, 0.1, "A", 100_000.0, ago=5_000)     # в базе — его закрытие: для ведения копии не читается
        self.step(tr)
        self.assertEqual((len(self.market_orders()), self.open()["size"]), (2, 25.0), "база бота — не источник")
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
            self.assertEqual((len(self.market_orders()), self.open()["size"]), (1, 50.0), repr(bad))
        self.assertTrue(any("позиция трейдера не получена" in x for x in self.logs))

    def test_short_flip_on_dex_coin(self) -> None:
        """Шорт по xyz: — запрос с dex; он развернулся в лонг — выходим."""
        tr = self.go()
        self.ex.instr["XYZ100-USDT-SWAP"] = {"instId": "XYZ100-USDT-SWAP", "state": "live", "ctVal": "1", "ctMult": "1",
                                             "lotSz": "1", "minSz": "1", "tickSz": "0.1"}
        self.ex.last["XYZ100-USDT-SWAP"] = 20_000.0
        self.ex.vol["XYZ100-USDT-SWAP"] = 0.0   # HIP-3 (индекс) — правило оборота только для крипты
        with mock.patch.dict(lv.core.OKX_ALIASES, {"XYZ100": "XYZ100"}):
            self.his("0xt", "xyz:XYZ100", 0, 2.0, "A", 20_000.0, ago=MIN, lev=10, acct=20_000.0)
            tr.step()
            self.assertEqual(self.market_orders()[0]["side"], "sell")
            self.hl_orders = self.state_hl(("xyz:XYZ100", "-1"))
            self.step(tr)
            self.assertIn({"type": "clearinghouseState", "user": "0xt", "dex": "xyz"}, self.hl_calls)
            self.assertEqual((self.market_orders()[-1]["side"], self.market_orders()[-1]["sz"]), ("buy", "1"), "половину — откупили")
            self.hl_orders = self.state_hl(("xyz:XYZ100", "3"))
            self.step(tr)
        self.assertTrue(any("трейдер 0xt… развернул xyz:XYZ100 (по Hyperliquid)" in e for e in self.state()["events"]))

    def test_opened_and_closed_between_visits_is_unseen(self) -> None:
        """Открыл и закрыл между двумя опросами по кругу — бот этой позиции не
        видел: сигнала нет (база бота для входов не читается)."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=2 * MIN)
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), tr.watch), ([], {}))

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
            self.assertEqual(self.open()["size"], want, szi)
        self.assertEqual(self.open()["copy"]["his_max"], 10**9)
        self.hl_orders = self.state_hl(("BTC", "0.1"))
        self.step(tr)
        last = self.market_orders()[-1]
        self.assertEqual((last["side"], last["sz"], last.get("reduceOnly")), ("sell", "15", True))
        self.assertTrue(any("трейдер 0xt… закрыл 90 % BTC и больше — закрываем всё вместе с ним" in e
                            for e in self.state()["events"]))
        [t] = self.trades()
        self.assertEqual(t["why"], "трейдер вышел")
        self.assertIsNone(self.open())

    def test_ninety_percent_closed_on_hyperliquid_exits_all(self) -> None:
        """По Hyperliquid 0,5 → 0,05 (закрыл 90 %) — выходим целиком; правило
        «закрыл 90 %» — целыми, по модулю."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.now += 1_000
        self.his("0xt", "BTC", 0.5, 0.45, "A", 100_000.0)
        self.step(tr)
        self.assertEqual((self.market_orders()[-1]["sz"], self.trades()[0]["why"]), ("50", "трейдер вышел"))
        self.assertTrue(lv.core.copy_closed(10**8, 10**9) and not lv.core.copy_closed(10**8 + 1, 10**9))

    def test_illiquid_crypto_not_entered(self) -> None:
        """Правило владельца 04.12.2026 (порог — 06.12.2026: 3 млн $, было 10):
        неликвидная крипта — не входим: оборот монеты на OKX за 24 часа
        (volCcy24h × цена) меньше 3 млн $ — пропуск «illiquid» (сигнал ждёт,
        как с ценой); ровно 3 млн $ — входим, но по рынку не больше 0,1 %
        оборота: 3 000 $ вместо 50 000 $ (3 контракта по 1 000 $). Акции и
        прочее HIP-3 — без этого правила (test_short_flip_on_dex_coin)."""
        tr = self.go()
        self.ex.vol["BTC-USDT-SWAP"] = 2_900_000.0
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "illiquid"))
        self.assertEqual(self.state()["last_skip"]["why"],
                         "BTC-USDT-SWAP: неликвидная монета — оборот OKX за 24 часа 2.9 млн $ (нужно от 3 млн $)")
        self.ex.vol["BTC-USDT-SWAP"] = 3_000_000.0
        self.step(tr)
        [m] = self.market_orders()
        self.assertEqual((m["instId"], m["sz"]), ("BTC-USDT-SWAP", "3"), "урезано до 0,1 % оборота")
        self.assertTrue(any("урезано до 0.1 % суточного оборота монеты 3.0 млн $" in e for e in self.state()["events"]))
        self.assertEqual((lv.core.MIN_VOLUME_USD, lv.core.MAX_VOLUME_SHARE), (3_000_000, 0.001))

    def test_entry_not_worse_than_his_by_0_7_pct(self) -> None:
        """Правило владельца 07.12.2026 (было 0,8 %, потом 0,5 %, 0,6 %): цена хуже его входа больше чем на
        0,7 % — ждём; вернулась — входим рыночным ордером; лучше его входа —
        входим сразу; шорт — зеркально; цена вернулась позже 10 минут — нет."""
        tr = self.go()
        self.ex.last["BTC-USDT-SWAP"] = 101_000.0
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "chase"))
        self.assertIn("хуже входа трейдера 100000 больше чем на 0.7 %", self.state()["last_skip"]["why"])
        self.ex.last["BTC-USDT-SWAP"] = 100_750.0      # +0,75 % — ещё ждём
        self.step(tr)
        self.assertEqual(self.market_orders(), [])
        self.ex.last["BTC-USDT-SWAP"] = 100_700.0      # ровно +0,7 % — можно
        self.step(tr)
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["ordType"], m.get("px")), ("buy", "market", None))
        self.assertTrue(any("(не хуже 0.7 % от входа трейдера; стойло 1: изолированная маржа" in e for e in self.state()["events"]))
        for last, ago, want in ((99_000.0, MIN, 1), (101_000.0, 11 * MIN, 0)):
            self.ex = FakeOkx()
            os.remove(self.db)
            shutil.rmtree(os.path.join(self.dir, "live"))
            tr = self.go()
            self.ex.last["BTC-USDT-SWAP"] = last
            self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=ago)
            tr.step()
            self.assertEqual(len(self.market_orders()), want, (last, ago))
        self.ex = FakeOkx()
        os.remove(self.db)
        shutil.rmtree(os.path.join(self.dir, "live"))
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "A", 100_000.0, ago=MIN)
        for last, want in ((99_250.0, []), (99_300.0, ["sell"])):     # шорт: не ниже его входа × 0,993
            self.ex.last["BTC-USDT-SWAP"] = last
            self.step(tr)
            self.assertEqual([o["side"] for o in self.market_orders()], want, last)

    def test_waits_ten_minutes_for_any_trader(self) -> None:
        """Ждём за всеми отобранными сразу до 10 минут (правило владельца
        03.12.2026: за 2 часа цена может и вырасти, и упасть): BTC — цена +1 %
        от его входа; через 8 минут STX другого трейдера с годной ценой —
        входим в STX, сигнал BTC ждёт дальше. Трейдер вышел, пока ждали, — его
        сигнал снят. Цена вернулась позже 10 минут — нет."""
        tr = self.go()
        self.picked("0xu")
        self.ex.last["BTC-USDT-SWAP"] = 101_000.0
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        for _ in range(4):
            self.now += 2 * MIN
            tr.step()
        self.assertEqual((self.market_orders(), list(tr.watch)), ([], [("BTC", 1, "0xt")]), "ждём 8 минут")
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        self.assertEqual([m["instId"] for m in self.market_orders()], ["STX-USDT-SWAP"])
        self.assertEqual(list(tr.watch), [("BTC", 1, "0xt")])
        for case in ("out", "late"):
            self.ex = FakeOkx()
            os.remove(self.db)
            os.remove(os.path.join(self.dir, "kept_added.json"))   # заново: сохранён только 0xt
            shutil.rmtree(os.path.join(self.dir, "live"))
            tr = self.go()
            self.ex.last["BTC-USDT-SWAP"] = 101_000.0
            self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
            tr.step()
            if case == "out":
                self.now += 5 * MIN
                self.his("0xt", "BTC", 0.5, 0.45, "A", 100_000.0)   # закрыл 90 % — тоже «вышел»
                self.step(tr)
                self.assertEqual((tr.watch, self.state()["last_skip"]["code"]), ({}, "whale_out"), case)
            else:
                self.now += lv.COPY_WAIT_MS + MIN
                self.ex.last["BTC-USDT-SWAP"] = 100_000.0
                self.step(tr)
                self.assertEqual(tr.watch, {}, case)
            self.assertEqual(self.market_orders(), [], case)

    def test_trader_gone_by_hl_before_entry(self) -> None:
        """Опрос по кругу увидел его лонг, а при входе Hyperliquid показывает,
        что он уже закрыл, развернул или закрыл 90 % (0,04 из 0,5), — не
        входим, сигнал снят."""
        for pos in ((("ETH", "1"),), (("BTC", "-0.5", "120000"),), (("BTC", "0.04"),)):
            self.reset()
            self.hl_calls.clear()
            tr = self.go()
            self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)

            def answer(payload: dict, pos: tuple = pos) -> object:
                if len(self.hl_calls) <= len(lv.SCAN_DEXES):   # опрос по кругу — его лонг
                    return self.book_state(payload)
                return self.state_hl(*pos)

            self.hl_orders = answer
            tr.step()
            self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "whale_out"), pos)
            self.assertEqual(tr.watch, {}, pos)

    def test_cross_trader_his_capital_is_our_slot(self) -> None:
        """Трейдер на кросс-марже (Hyperliquid: leverage.type cross) — и мы
        кросс: его капитал — половина стойла (правило владельца 30.11.2026,
        вторая половина — запас): 1 BTC при капитале 20 000 — его позиция 5
        капиталов, у нас 5 половин стойла (20 000 × 5 = 100 000 $ = 100
        контрактов), плечо на OKX — 10 в режиме cross (без стороны), начальная
        маржа — 10 000 $ (четверть стойла); в записи позиции — cross."""
        tr = self.go()
        self.cross.add("0xt")
        self.his("0xt", "BTC", 0, 1.0, "B", 100_000.0, ago=MIN, lev=20)
        tr.step()
        [m] = self.market_orders()
        self.assertEqual((m["tdMode"], m["sz"]), ("cross", "100"))
        lever = [c[2] for c in self.ex.calls if c[1] == "/api/v5/account/set-leverage"]
        self.assertEqual(lever, [{"instId": "BTC-USDT-SWAP", "lever": "10", "mgnMode": "cross"}])
        op = self.open()
        self.assertEqual((op["td"], op["lev"], op["margin_pct"]), ("cross", 10, 8.33), "10 000 $ из 120 000")
        self.assertTrue(any("кросс (его капитал — половина стойла)" in e for e in self.state()["events"]))
        tr.sync()
        self.assertAlmostEqual(tr.available(), 110_000.0, msg="у кросса занята начальная маржа (imr)")
        self.his("0xt", "BTC", 1.0, 1.0, "A", 100_000.0)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["tdMode"], "cross", "выход — в режиме позиции")

    def test_liquidation_price_kept_for_tab(self) -> None:
        """Цена ликвидации позиции (liqPx OKX) — в записи позиции для вкладки
        (разворот друга: где ликвидация); OKX её не дал — не пишем."""
        tr = self.go()
        self.opened(tr)
        self.ex.pos[0]["liqPx"] = "51234.5"
        self.step(tr)
        self.assertEqual(self.state()["opens"][0]["liq"], 51234.5)
        self.ex.pos[0]["liqPx"] = ""
        self.step(tr)
        self.assertNotIn("liq", self.state()["opens"][0], "нет оценки — нет и цены")

    def test_brake_cross_loss_beyond_his_full_liquidation(self) -> None:
        """Стоп-кран (правило владельца 05.12.2026): убыток всех наших
        кросс-копий трейдера больше его полной ликвидации — половины стойла
        (20 000 $) + 10 % = 22 000 $ — зеркало сломано: закрываем все его
        кросс-копии по рынку, хоть он и держит. Ровно предел — держим; каждая
        копия по отдельности меньше предела — считаем вместе. Изолированная —
        без стоп-крана (её убыток не больше маржи)."""
        tr = self.go()
        self.cross.add("0xt")
        self.his("0xt", "BTC", 0, 1.0, "B", 100_000.0, ago=MIN, lev=20)   # у нас 100 000 $, кросс
        tr.step()
        self.his("0xt", "STX", 0, 10_000.0, "B", 0.5, ago=MIN, lev=20)    # вторая его позиция — в том же стойле
        self.step(tr)
        self.assertEqual([m["instId"] for m in self.market_orders()], ["BTC-USDT-SWAP", "STX-USDT-SWAP"])
        upl = {"BTC-USDT-SWAP": "-12000", "STX-USDT-SWAP": "-10000"}
        for p in self.ex.pos:
            p["upl"] = upl[p["instId"]]
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 2, "ровно 22 000 $ — держим")
        self.ex.pos[0]["upl"] = "-12000.5"
        self.step(tr)
        out = self.market_orders()[2:]
        self.assertEqual(sorted((m["instId"], m["side"], m["tdMode"]) for m in out),
                         [("BTC-USDT-SWAP", "sell", "cross"), ("STX-USDT-SWAP", "sell", "cross")], "закрыты обе его копии")
        self.assertTrue(any("стоп-кран: убыток копий трейдера 0xt… 22000.50 $ больше его полной ликвидации "
                            "(22000.00 $: половина стойла + 10 %) — зеркало сломано, выходим" in e
                            for e in self.state()["events"]))
        self.reset()
        tr = self.go()
        self.opened(tr)   # изолированная
        self.ex.pos[0]["upl"] = "-1000000"
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "изолированная — без стоп-крана")
        # У трейдера кросс и изолированная: стоп-кран закрывает только кросс.
        # Изолированная — первой в записи: её шаг идёт раньше, когда кросс
        # ещё открыт и сумма за пределом, — она всё равно остаётся.
        self.reset()
        self.cross.add("0xt")
        tr = self.go()
        self.his("0xt", "STX", 0, 10_000.0, "B", 0.5, ago=MIN, lev=20)
        tr.step()
        self.his("0xt", "BTC", 0, 1.0, "B", 100_000.0, ago=MIN, lev=20)
        self.step(tr)
        self.assertEqual([o["inst"] for o in tr.st["opens"]], ["STX-USDT-SWAP", "BTC-USDT-SWAP"])
        tr.st["opens"][0]["td"] = "isolated"
        upl = {"BTC-USDT-SWAP": "-22000.5", "STX-USDT-SWAP": "-1000"}
        for p in self.ex.pos:
            p["upl"] = upl[p["instId"]]
        self.step(tr)
        self.assertEqual([m["instId"] for m in self.market_orders()[2:]], ["BTC-USDT-SWAP"], "изолированная его копия — остаётся")

    def test_signal_of_dropped_trader_is_not_entered(self) -> None:
        """Ждущий сигнал трейдера, которого больше нет в отобранных (новые
        сутки), — не вход."""
        tr = self.go()
        tr.step()
        his = 5 * 10**8
        # Позиция у него есть (Hyperliquid подтвердил бы) — не входим только потому, что он не отобран.
        self.book["0xz"], self.book_acct["0xz"] = {"BTC": [0.5, 100_000.0, 10]}, 20_000.0
        tr.watch[("BTC", 1, "0xz")] = {"coin": "BTC", "side": 1, "ts": self.now, "wallet": "0xz", "ref_px": 100_000.0,
                                       "copy": {"wallet": "0xz", "his0": his, "his_now": his, "ts": self.now, "lev": 10,
                                                "acct": 20_000 * lv.NANOS, "px": 100_000.0}}
        self.step(tr)
        self.assertEqual(self.market_orders(), [])

    def test_size_without_his_data_and_capped_by_available(self) -> None:
        """Капитала трейдера нет ни на Hyperliquid, ни в опросе — 5 % стойла
        × 5× (2 000 $ → 10 контрактов BTC); доступной маржи счёта 1 000 $
        (ручная позиция заняла 119 000) — его 25 % стойла (10 000 $) урезаны до
        неё: 5 контрактов, а не 50."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN, acct=0.0)
        tr.step()
        self.assertEqual(self.market_orders()[-1]["sz"], "10", "данных нет — 5 % стойла 40 000 × 5")
        self.reset()
        self.ex.pos.append({"instId": "PEPE-USDT-SWAP", "pos": "1", "posSide": "net", "avgPx": "0.00001",
                            "mgnMode": "isolated", "margin": "119000"})
        tr = self.go()
        self.opened(tr)
        self.assertEqual(self.market_orders()[-1]["sz"], "5", "не больше доступной маржи счёта (1 000 $ × 5)")

    def test_failed_resize_retried_after_20_seconds(self) -> None:
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
        real = tr.okx.order
        with mock.patch.object(tr.okx, "order", side_effect=lv.OkxError("50001", "занято")):
            self.step(tr)
        self.assertEqual(self.open()["size"], 50.0)
        tr.okx.order = real  # type: ignore[method-assign]
        self.now += 10_000
        tr.last_sync = 0
        tr.step()
        self.assertEqual(self.open()["size"], 50.0, "через 10 с — ещё нет")
        self.step(tr)
        self.assertEqual(self.open()["size"], 100.0)

    def test_resize_by_maker_limit_repriced_until_filled(self) -> None:
        """Правило владельца 29.11.2026: долив и частичное закрытие — лимитным
        ордером мейкера (post_only) по своей стороне стакана (комиссия меньше):
        покупка — по лучшей цене покупателя, продажа — продавца. Висит —
        ждём 20 с; не исполнился — снимаем, исполненное учитываем, остаток —
        заново по новой цене. Трейдер вышел, пока лимит висит, — лимит снят,
        выход по рынку."""
        tr = self.go()
        self.opened(tr)
        self.ex.rest = True
        self.ex.bid["BTC-USDT-SWAP"], self.ex.ask["BTC-USDT-SWAP"] = 99_990.0, 100_010.0
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)   # долил вдвое — нам +50
        self.step(tr, 30_000)   # его позиция с Hyperliquid — раз в 30 с
        first = self.market_orders()[-1]
        self.assertEqual((first["ordType"], first["side"], first["px"], first["sz"]), ("post_only", "buy", "99990", "50"))
        self.step(tr, 10_000)
        self.assertEqual(len(self.market_orders()), 2, "висит меньше 20 с — ждём")
        first.update(state="partially_filled", accFillSz="20", avgPx="99990")   # исполнилось 20 из 50
        self.ex.pos[0]["pos"] = "70.0"
        self.ex.bid["BTC-USDT-SWAP"] = 99_995.0
        self.step(tr, 15_000)
        self.assertEqual(first["state"], "canceled", "не исполнился за 20 с — снят")
        second = self.market_orders()[-1]
        self.assertEqual((second["px"], second["sz"]), ("99995", "30"), "остаток — по новой цене")
        self.assertEqual(self.open()["size"], 70.0)
        second.update(state="filled", accFillSz="30", avgPx="99995")
        self.ex.pos[0]["pos"] = "100.0"
        self.step(tr, 25_000)
        op = self.open()
        self.assertEqual((op["size"], op["copy"]["his_prev"], op["copy"]["our_prev"]), (100.0, 10**9, 100.0))
        self.assertNotIn("pending", op["copy"])
        n = len(self.market_orders())
        self.step(tr, 25_000)
        self.assertEqual(len(self.market_orders()), n, "цель достигнута — новых ордеров нет")
        # Закрыл половину — продажа по лучшей цене продавца; висит, а он вышел совсем.
        self.his("0xt", "BTC", 1.0, 0.5, "A", 100_000.0)
        self.step(tr, 25_000)
        cut = self.market_orders()[-1]
        self.assertEqual((cut["ordType"], cut["side"], cut["px"], cut["sz"], cut.get("reduceOnly")),
                         ("post_only", "sell", "100010", "50", True))
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)
        tr.st["opens"][0]["copy"]["hl_at"] = 0   # опрос его позиции — сразу: лимит висит 5 с, а не 20
        tr.hl_seen.clear()                          # (и не из ответа опроса трейдеров с копиями)
        self.step(tr, 5_000)
        self.assertEqual(cut["state"], "canceled", "выход — сначала снять лимит подстройки (не ждать 20 с)")
        last = self.market_orders()[-1]
        self.assertEqual((last["ordType"], last["sz"], last.get("reduceOnly")), ("market", "100", True))

    def test_lost_reply_on_add_never_adds_twice(self) -> None:
        """Долив ушёл и исполнился, а ответ не дошёл (ошибка шлюза): через
        минуту бот сначала находит этот ордер по метке и учитывает его — второго
        долива нет."""
        tr = self.go()
        self.opened(tr)
        real = tr.okx.order

        def order(body):
            got = real(body)
            if body["clOrdId"].startswith("wtad"):
                raise lv.OkxError("502", "HTTP")
            return got

        tr.okx.order = order  # type: ignore[method-assign]
        self.now += 1_000
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
        self.step(tr)
        self.assertEqual((self.open()["size"], self.open()["copy"]["pending"]["add"]), (50.0, True))
        tr.okx.order = real  # type: ignore[method-assign]
        for _ in range(3):
            self.step(tr, 61_000)
        adds = [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtad")]
        self.assertEqual((len(adds), self.open()["size"], self.ex.pos[0]["pos"]), (1, 100.0, "100.0"))
        self.assertNotIn("pending", self.open()["copy"])

    def test_crash_after_add_order_resolved_after_restart(self) -> None:
        """Служба упала сразу после ордера долива: после перезапуска его итог —
        по метке из записи (copy.pending), второго долива нет; не найден
        меньше 10 минут — ждём, дольше — запись снята, подстройка заново."""
        tr = self.go()
        self.opened(tr)
        tr.okx.get_order = mock.Mock(side_effect=SystemExit("упала"))  # type: ignore[method-assign]
        self.now += 1_000
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
        with self.assertRaises(SystemExit):
            self.step(tr)
        tr = self.trader()
        self.on()
        self.step(tr, 61_000)
        self.assertEqual((self.open()["size"], len([o for o in self.ex.orders if o["clOrdId"].startswith("wtad")])), (100.0, 1))
        # Ордер подстройки не нашёлся (до биржи не дошёл): 10 минут — ждём, потом заново.
        self.his("0xt", "BTC", 1.0, 0.5, "A", 100_000.0)
        tr.st["opens"][0]["copy"]["pending"] = {"cl": "wtrd404", "add": False, "at": self.now}
        self.step(tr, 61_000)
        self.assertEqual(self.open()["size"], 100.0, "не найден — ждём")
        self.step(tr, 10 * MIN)
        self.assertNotIn("pending", self.open()["copy"], "через 10 минут — запись снята")
        self.step(tr, 61_000)
        self.assertEqual(self.open()["size"], 50.0, "и подстройка заново — закрыли ту же долю")

    def test_only_past_window_count(self) -> None:
        """Сделки старше окна (180 дней до начала суток) и сегодняшние — не в
        отборе: 24 позиции в окне — мало (нужно 25); две — старше окна, две —
        сегодня (до «сейчас»). Наступили новые сутки — сегодняшние в окне."""
        make_db(self.db, [])
        tr = self.trader()
        day = lv.core.DAY_MS
        self.picked("0xb", n=24, save=False)
        for i in range(2):
            close_fill(self.db, 100 + i, "0xb", "SOL", 3, self.day - (181 + i) * day, 5.0)   # старше окна
            close_fill(self.db, 200 + i, "0xb", "SOL", 3, self.day + (i + 1) * MIN, 5.0)    # сегодня — будущее для отбора
        self.assertLess(self.day + 2 * MIN, self.now)
        self.on()
        tr.step()
        self.assertEqual(self.state()["leaders"]["count"], 0)
        funnel = self.state()["leaders"]["funnel"]
        self.assertEqual(funnel["steps"][:2], [["все кошельки с закрытиями", 1], ["от 25 закрытых позиций за 180 дней", 0]],
                         "видно, какое правило отсеяло: 24 позиции")
        self.assertTrue(any("отбор по шагам: все кошельки с закрытиями 1 → от 25 закрытых позиций за 180 дней 0 →" in e
                            for e in self.state()["events"]))
        self.now += day   # новые сутки — новый список: вчерашние закрытия — в окне
        tr.step()
        self.assertEqual(self.state()["leaders"]["count"], 1)
        self.assertEqual(self.state()["leaders"]["funnel"]["steps"][-2:], [["профит-фактор от 1.5", 1],
                                                                           ["умение доказано: дефлированный Шарп от 50 %", 1]])
        self.assertTrue(any("трейдеры на сутки: 1 из 1 кошельков (за 180 дней:" in e and "винрейт" not in e
                            and "не скальпер" in e and "запас на опоздание" in e and "умение доказано" in e
                            for e in self.state()["events"]), "в журнале — все правила отбора, и новые тоже")

    def test_list_once_a_day_and_db_failure_keeps_list(self) -> None:
        tr = self.go()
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

    def test_not_picked_trader_is_no_signal(self) -> None:
        """Новая позиция не отобранного кошелька — не сигнал; пропуска нет."""
        tr = self.go()
        self.his("0xz", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.assertEqual((self.market_orders(), self.state().get("last_skip")), ([], None))


def wait(acc: lv.Accounts) -> None:
    """Дождаться всей работы счетов в пуле (служба при выходе — close)."""
    for f in list(acc.busy.values()):
        f.result()
    acc.busy.clear()


class GeniusTest(Base):
    """Отбор, «который бы сделал гений» (правила владельца 11.12.2026):
    показатели позиции, умение за вычетом беты к BTC, близнецы, фоновый
    расчёт на полгода базы."""

    def test_position_metrics_daily_and_btc(self) -> None:
        core = lv.core
        m, n, day = MIN, 10**9, core.DAY_MS
        t0, t1 = 10 * day, 12 * day

        def row(w: str, coin: str, ts: int, code: int, pnl: float, start: float | None, sz: str, side: str, px: str,
                acct: float = 1000.0) -> tuple:
            return (w, coin, ts, code, 0, int(pnl * n), None if start is None else int(start * n), sz, side, px, int(acct * n))
        rows = [row("0xa", "BTC", t1 + m, 1, 0, 0, "1", "B", "50", 0),                 # кошелёк 0xa: BTC без капитала
                row("0xa", "BTC", t1 + 2 * m, 3, -5, 1, "1", "A", "45", 0),            # убыток, капитала нет — не в счёт
                row("0xa", "ETH", t0, 1, 0, 0, "1", "B", "100"),
                row("0xa", "ETH", t0 + 10 * m, 1, 0, 1, "1", "B", "90"),              # долил в минус: средняя 95
                row("0xa", "ETH", t0 + 20 * m, 3, 15, 2, "1", "A", "110"),            # часть: +15
                row("0xa", "ETH", t0 + 30 * m, 3, 25, 1, "1", "A", "120"),            # закрыл: +25; ход (115 − 95) / 95
                row("0xa", "SOL", t1, 2, 0, 0, "1", "A", "100"),                      # шорт
                row("0xa", "SOL", t1 + 5 * m, 4, -10, -1, "1", "B", "110"),           # закрыл через 5 минут: −10 (1 %)
                row("0xa", "XRP", t0, 3, 2, 1, "1", "A", "1"),                        # позиция до окна — хода нет
                row("0xz", "BTC", t1 + 3 * m, 1, 0, 0, "1", "B", "30000"),
                row("0xz", "BTC", t1 + 9 * m, 3, 0, 1, "1", "A", "31000"),
                row("0xz", "BTC", t1 + 4 * m, 1, 0, None, "1", "B", "29000")]       # раньше в те же сутки — не последняя
        daily: dict[str, dict[int, float]] = {}
        btc: dict[int, tuple[int, float]] = {}
        got = core.trader_results(rows, 20 * day, 0, daily, btc)["0xa"]
        self.assertEqual(got[13], t1 + 5 * m, "последняя сделка окна")
        self.assertEqual(got[14], 2, "короче 20 минут — BTC (минута) и SOL (5 минут); ETH держал 30 минут")
        self.assertEqual(got[16], 3, "ход известен у BTC, ETH и SOL; у позиции до окна (XRP) — нет")
        self.assertAlmostEqual(got[15], -0.1 + (115 - 95) / 95 - 0.1, places=9)
        self.assertAlmostEqual(got[17], 0.01, msg="наибольший убыток — 10 $ при капитале 1000 $")
        self.assertEqual(got[18], 1, "доливал в минус — в одной позиции")
        self.assertAlmostEqual(got[19], (50 + 45 + 100 + 90 + 110 + 120 + 100 + 110 + 1) / 1000,
                               msg="оборот — в его капиталах на сделку; без капитала (BTC) — от капитала на самой ранней")
        self.assertAlmostEqual(got[22], (15 + 25 - 10 + 2 - 5) / 1000, msg="итог — в его капиталах на сделку (ROI копии)")
        self.assertEqual(daily["0xa"], {t0 // day: (15 + 25 + 2) / 1000, t1 // day: -10 / 1000}, "закрытия / капитал по суткам")
        self.assertEqual(btc, {t1 // day: (t1 + 9 * m, 31000.0)}, "цена BTC — последней сделки суток")
        r = core.trader_results(rows[:2], 20 * day, 0)["0xa"]
        self.assertEqual(r[17], 0.0, "капитала при открытии нет — доля убытка неизвестна")

    def test_roi_and_turnover_per_trade_capital(self) -> None:
        """ROI и оборот — каждая сделка от его капитала на неё (проверка на
        сервере 13.12.2026: пополнил с 12 тыс. до 116 тыс. $ — ROI от капитала
        на первой сделке 1128 % вместо 172 %): +10 $ при 100 $ и +100 $ при
        10 000 $ — копия заработала бы 11 %, а не 110 %."""
        core, n, day = lv.core, 10**9, lv.core.DAY_MS

        def row(ts: int, code: int, pnl: float, start: float, side: str, acct: float) -> tuple:
            return ("0xd", "ETH", ts, code, 0, int(pnl * n), int(start * n), "1", side, "100", int(acct * n))
        rows = [row(day, 1, 0, 0, "B", 100), row(day + 1, 3, 10, 1, "A", 100),
                row(2 * day, 1, 0, 0, "B", 10_000), row(2 * day + 1, 3, 100, 1, "A", 10_000)]
        r = core.trader_results(rows, 3 * day, 0)["0xd"]
        self.assertAlmostEqual(r[22], 0.1 + 0.01)
        self.assertAlmostEqual(r[19], 2 * 100 / 100 + 2 * 100 / 10_000, msg="оборот — тоже в его капиталах на сделку")
        card = lv.trader_card(r)
        self.assertEqual((card["roi"], card["acct"]), (11.0, 100.0), "ROI — копии; капитал — на первой сделке, как был")

    def test_score_skill_beyond_btc_twins_and_bar(self) -> None:
        core = lv.core
        day = core.DAY_MS
        start = 400 * day
        span = range(start // day - core.LEADER_DAYS, start // day)
        btc = {d: (d * day, 30000.0 * (1 + 0.02 * (((d * 7919) % 13) - 6) / 6)) for d in range(span[0] - 1, span[-1] + 1)}
        ret = {d: btc[d][1] / btc[d - 1][1] - 1 for d in span}

        def vec(**kw: float) -> list[float]:
            r = [30, 30, 9.0, day, -100 * day + start, 10, 0, 10.0, 1.0, 0, 50.0, 0, 30, start - day, 0, 0.3, 30, 0.05, 0, 20.0,
                 0.0, -1.0, 0.18]
            for k, v in kw.items():
                r[int(k[1:])] = v
            return r
        skill = {d: (0.01 if d % 3 == 0 else -0.002) for d in span}
        other = {d: (0.01 if d % 4 == 1 else -0.001) for d in span}
        res = {"a": vec(), "b": vec(), "c": vec(), "d": vec(), "e": vec(r12=1), "f": vec(r6=1)}
        daily = {"a": skill, "b": dict(skill), "c": {d: 2 * ret[d] for d in span}, "d": other, "e": skill, "f": skill}
        twins = core.score(res, daily, btc, start)
        self.assertEqual(twins, {"b": "a"}, "одинаковый доход — близнец того, кто выше")
        self.assertLess(res["c"][21], 0.5, "доход — это просто BTC с плечом: умения нет")
        self.assertLess(abs(res["c"][20]), 1e-6)
        self.assertGreaterEqual(res["a"][21], 0.5)
        self.assertGreaterEqual(res["d"][21], 0.5)
        self.assertEqual(res["e"][20:22], [0.0, -1.0], "не прошёл обычное правило — умение не считаем")
        self.assertGreater(res["f"][21], 0.0, "не прошёл правило «залётных» — умение есть (для «сколько было бы без него»)")
        self.assertEqual(sorted(core.pick_traders(res, start)), ["a", "b", "d"])
        solo = {"a": vec()}
        core.score(solo, {"a": skill}, {}, start)
        self.assertGreater(solo["a"][21], 0.5, "один кандидат — планка 0; BTC нет — беты нет")
        late = [0.01 if d % 2 else -0.004 for d in range(30)]
        young = {"a": vec()}
        flat = {d: (d * day, 30000.0) for d in range(start // day - 30, start // day)}   # база — 30 суток, BTC стоит
        core.score(young, {"a": dict(zip(range(start // day - 30, start // day), late, strict=True))}, flat, start)
        m, sd, _sk, _ku = core.moments(late)
        self.assertAlmostEqual(young["a"][20], m / sd, msg="сутки до начала базы — не нули: окно — с первой цены BTC")
        one = {"a": vec()}
        core.score(one, {"a": {start // day - 1: 0.01, start // day - 2: -0.002}}, {start // day - 1: (0, 1.0)}, start)
        m, sd, _sk, _ku = core.moments([-0.002, 0.01])
        self.assertAlmostEqual(one["a"][20], m / sd, msg="база — сутки: окно не короче двух суток")
        self.assertEqual((core.moments([]), core.moments([2.0]), core.moments([1.0, 1.0])),
                         ((0.0, 0.0, 0.0, 3.0), (2.0, 0.0, 0.0, 3.0), (1.0, 0.0, 0.0, 3.0)))
        self.assertEqual((core.corr([1.0, 1.0], [1.0, 2.0]), core.sr_bar([0.3])), (0.0, 0.0))
        self.assertGreater(core.sharpe_se(0.2, 100, -1.0, 9.0), core.sharpe_se(0.2, 100, 0.0, 3.0),
                           "минус-перекос и толстые хвосты — оценка ненадёжнее")
        self.assertGreater(core.sr_bar([0.0, 0.1, 0.2] * 100), core.sr_bar([0.0, 0.1, 0.2]), "из многих — выше планка")

    def test_background_selection_pending_ready_and_failure(self) -> None:
        make_db(self.db, [(1, "0xopen", "ETH", 1, self.day - MIN, 0, "1")])   # одни открытия — не «с закрытиями»
        con = sqlite3.connect(self.db)
        con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, start_pos_nanos, side, px) "
                    "VALUES (2, '0xbtc', 'BTC', 1, ?, 0, '1', 0, 'B', '30000')", (self.day - 3 * lv.core.DAY_MS,))
        con.commit()
        con.close()
        self.picked("0xt", save=False)
        start = self.day
        sig = lv.Signals(self.db, background=True)
        with self.assertRaises(lv.Pending):
            sig.leaders(start)
        self.join(sig)
        picked, funnel, wallets = sig.leaders(start)
        self.assertEqual((sorted(picked), wallets), (["0xt"], 1))
        self.assertEqual(funnel["steps"][-1][1], 1)
        self.assertEqual((sig.twins(start), sig.twins(start + lv.core.DAY_MS)), ({}, {}))
        self.assertEqual(sig._btc, {start // lv.core.DAY_MS - 3: (self.day - 3 * lv.core.DAY_MS, 30000.0)},
                         "цена BTC той же базы — для беты в умении")
        gate = threading.Event()
        slow = lv.Signals(self.db, background=True)
        with mock.patch.object(slow, "_leaders_now", side_effect=lambda s: gate.wait(30) and None):
            with self.assertRaises(lv.Pending):
                slow.leaders(start)
            job = slow._job
            with self.assertRaises(lv.Pending):
                slow.leaders(start)
            self.assertIs(slow._job, job, "считает — второй раз не запускаем")
            gate.set()
            self.join(slow)
        bad = lv.Signals(os.path.join(self.tmp.name, "нет.db"), background=True)
        with self.assertRaises(lv.Pending):
            bad.leaders(start)
        self.join(bad)
        for _ in range(2):
            with self.assertRaises(OSError) as e:
                bad.leaders(start)
            self.assertNotIsInstance(e.exception, lv.Pending)
            self.assertIn("нет базы бота", str(e.exception))
        with mock.patch.object(lv.time, "monotonic", return_value=lv.time.monotonic() + 301), \
                self.assertRaises(lv.Pending):
            bad.leaders(start)   # прошло 5 минут — снова в фоне
        self.join(bad)
        tr = self.trader()
        tr.sig = lv.Signals(self.db, background=True)
        logs: list[str] = []
        tr._log = logs.append
        tr.refresh_leaders()
        self.assertTrue(any("отбор за 180 дней считается в фоне" in x and "не отобраны" not in x for x in logs), logs)
        self.join(tr.sig)

    def test_background_db_pass_does_not_block_trading(self) -> None:
        """Проверка на сервере 12.12.2026 (ревизия): проход по базе — минуты; торговые
        шаги (свой счёт и потоки друзей) в это время не ждут: отбор, планка,
        цена BTC, близнецы, пограничные — сразу. Готов — из памяти; тот же отрезок
        вторым вызовом — без второго прохода."""
        make_db(self.db, [])
        self.picked("0xt", save=False)
        start = self.day
        sig = lv.Signals(self.db, background=True)
        real = sig._leader_results
        gate, inside = threading.Event(), threading.Event()
        passes: list[int] = []

        def slow(since: int, until: int) -> tuple:
            inside.set()
            passes.append(until)
            gate.wait(30)
            return real(since, until)
        with mock.patch.object(sig, "_leader_results", side_effect=slow):
            with self.assertRaises(lv.Pending):
                sig.leaders(start)
            self.assertTrue(inside.wait(30))
            t = time.monotonic()
            with self.assertRaises(lv.Pending):
                sig.leaders(start)
            self.assertEqual((sig.bar(start), sig.twins(start), sig.near(start)), (0.0, {}, {}))
            self.assertLess(time.monotonic() - t, 1.0, "проход по базе идёт — торговые вызовы его не ждут")
            gate.set()
            self.join(sig)
            self.assertEqual(sorted(sig.leaders(start)[0]), ["0xt"])
            self.assertIs(sig.leader_results(start - lv.core.LEADER_DAYS * lv.core.DAY_MS, start),
                          sig._leaders[2], "тот же отрезок — из памяти")
        self.assertEqual(passes, [start], "проход по базе — один")

    def test_background_unexpected_failure_logged_and_paused(self) -> None:
        """Непредвиденный сбой фонового отбора (не база) — в журнал (через leaders,
        «трейдеры не отобраны — …») и повтор не раньше LEADER_RETRY_SEC, а не
        молча заново на каждом шаге."""
        make_db(self.db, [])
        start = self.day
        sig = lv.Signals(self.db, background=True)
        with mock.patch.object(lv.core, "score", side_effect=ValueError("сломано")):
            with self.assertRaises(lv.Pending):
                sig.leaders(start)
            self.join(sig)
            job = sig._job
            with self.assertRaises(OSError) as e:
                sig.leaders(start)
        self.assertNotIsInstance(e.exception, lv.Pending)
        self.assertEqual(str(e.exception), "ValueError: сломано")
        self.assertIs(sig._job, job, "повтор — не сразу")

    def join(self, sig: lv.Signals) -> None:
        """Дождаться фонового отбора."""
        job = sig._job
        self.assertIsNotNone(job)
        if job is not None:
            job.join(30)

    def test_candidates_by_skill_with_twin(self) -> None:
        tr = self.trader()
        day = lv.core.DAY_MS

        def vec(dsr: float, sr: float) -> list[float]:
            return [30, 30, 9.0, day, 0, 10, 0, 10.0, 1.0, 0, 50.0, 0, 30, 0, 0, 0.3, 30, 0.05, 0, 20.0, sr, dsr, 0.18]
        picked = {"0xu": vec(0.7, 0.2), "0xv": vec(0.9, 0.1), "0xw": vec(0.9, 0.3)}
        with mock.patch.object(tr.sig, "leaders", return_value=(picked, {"steps": [], "without": []}, 3)), \
                mock.patch.object(tr.sig, "twins", return_value={"0xv": "0xw"}):
            tr.refresh_leaders()
        top = tr.st["leaders"]["top"]
        self.assertEqual([t["wallet"] for t in top], ["0xw", "0xv", "0xu"], "по умению, при равном — по Шарпу")
        self.assertEqual([t.get("twin") for t in top], [None, "0xw", None])
        self.assertEqual(top[0]["dsr"], 90.0)


class KeptCardTest(Base):
    """Карточка отбора у сохранённых (правило владельца 11.12.2026: «всю
    информацию хочу видеть и у сохранённых, и у добавленных вручную»; данные
    — с Hyperliquid): его сделки по страницам, итоги как у кандидата, умение
    — с планкой сегодняшнего отбора, даже не прошедшему правила."""

    REAL_READY = lv.Trader._prof_ready
    REAL_BTC = lv.Trader._btc_day

    def setUp(self) -> None:
        super().setUp()
        # Профиль на сутки (капитал на начало окна) — готов; когда нет — test_waits_for_profile.
        # Свечи BTC с Hyperliquid — ровная цена; настоящие — test_btc_from_hyperliquid.
        for patch in (mock.patch.object(lv.Trader, "_prof_ready", lambda _self, _w, _day: True),
                      mock.patch.object(lv.Trader, "_btc_day", lambda _self, s: {d: (0, 100.0) for d in range(
                          s // lv.core.DAY_MS - 181, s // lv.core.DAY_MS)})):
            patch.start()
            self.addCleanup(patch.stop)

    def cards(self) -> dict:
        with open(os.path.join(self.dir, lv.CARDS_FILE), encoding="utf-8") as f:
            return json.load(f)["traders"]

    def test_core_helpers(self) -> None:
        core = lv.core
        self.assertEqual([core.hl_dir(d) for d in ("Open Long", "Open Short", "Close Long", "Close Short", "Long > Short",
                                                    "Short > Long", "Liquidated Isolated Long", "Liquidated Cross Short",
                                                    "Auto-Deleveraging", "Liquidated", "Settlement", "Buy", "")],
                         [1, 2, 3, 4, 5, 5, 6, 7, 8, 8, 0, 0, 0],
                         "как у бота: ликвидация шорта 7, лонга 6, иная и авто-делевередж 8; Settlement, Buy и прочее — "
                         "обычная сделка, не ликвидация (13.12.2026)")
        settle = [{"coin": "ETH", "time": 1000, "dir": "Settlement", "closedPnl": "-5092.7", "startPosition": "1", "sz": "1",
                   "side": "A", "px": "1", "tid": 1}]
        self.assertEqual(core.trader_results(core.hl_rows("0xa", settle, 100.0), 10_000, 0)["0xa"][6], 0,
                         "расчёт рынка в минус — не ликвидация")
        fills = [{"coin": "ETH", "time": 2000, "dir": "Close Long", "closedPnl": "5.5", "startPosition": "1", "sz": "1",
                  "side": "A", "px": "110", "tid": 2},
                 {"coin": "ETH", "time": 1000, "dir": "Open Long", "closedPnl": "0", "startPosition": "0", "sz": "1",
                  "side": "B", "px": "100", "tid": 1},
                 {"coin": "BTC", "time": 3000, "dir": "Open Short", "startPosition": "мусор", "sz": "1", "side": "A", "px": "1",
                  "tid": 3},
                 {"coin": "@107", "time": 1, "closedPnl": "0"}, {"coin": "ETH", "time": 0, "closedPnl": "0"},
                 {"coin": "ETH", "time": 5, "closedPnl": "x"}, "мусор"]
        rows = core.hl_rows("0xa", fills, 200.0)
        n = core.NANOS
        self.assertEqual(rows, [("0xa", "BTC", 3000, 2, 0, 0, None, "1", "A", "1", 200 * n),
                                ("0xa", "ETH", 1000, 1, 0, 0, 0, "1", "B", "100", 200 * n),
                                ("0xa", "ETH", 2000, 3, 0, int(5.5 * n), n, "1", "A", "110", 200 * n)],
                         "по бумаге и времени; спот, без времени и с мусором в итоге — мимо; позиция до — нано или None")
        r = core.trader_results(rows, 10_000, 0)["0xa"]
        self.assertEqual((r[12], r[16], round(r[15], 3)), (1, 1, 0.1), "заход ETH: ход +10 %")
        self.assertIn("от 25 закрытых позиций за 180 дней", core.trader_fails(r, 10_000))
        self.assertAlmostEqual(core.dsr_of(0.2, 0.1, 0.2), 0.5)
        new, nxt, edge = lv.page_walk(100, {"1"}, [{"coin": "ETH", "time": 100, "tid": 1}, {"coin": "ETH", "time": 300, "tid": 3},
                                                   {"coin": "ETH", "time": 200, "tid": 2}, {"coin": "@1", "time": 300, "tid": 4},
                                                   {"coin": "ETH", "time": 50, "tid": 5}, {"coin": "ETH", "tid": 6}])
        self.assertEqual(([f["tid"] for f in new], nxt, sorted(edge)), ([3, 2, 4], 300, ["3", "4"]),
                         "уже учтённая, раньше начала и без времени — мимо; край — сделки последней мс")
        cap = lv.card_capital
        self.assertEqual(cap({"perp": {"main": {"acct": 150.0}, "xyz": {"acct": 50.0}, "bad": 1},
                              "portfolio": {"perpAllTime": {"avg": 900.0}}})(5), 200.0, "истории нет — нынешний капитал")
        self.assertEqual(cap({"perp": {"main": {"acct": 0.0}}, "portfolio": {"perpAllTime": {"avg": 900.0}}})(5), 900.0,
                         "счёт опустошён — средний за всё время")
        for bad in (None, {"perp": "x", "portfolio": {"perpAllTime": "x"}}, {"portfolio": {"perpAllTime": {"avg": -5}}},
                    {"perp": {"main": {"acct": 9.99}}}):
            self.assertEqual(cap(bad)(5), 0.0, repr(bad))
        prof = {"perp": {"main": {"acct": 7.0}},
                "portfolio": {"perpAllTime": {"avg": 900.0, "hist": [[300, 30.0], [100, 10.0], [200, 0.0], "x", [250, "мусор"], [400, 40.0]]}}}
        self.assertEqual([cap(prof)(t) for t in (50, 100, 200, 350, 400, 10**15)], [10.0, 10.0, 20.0, 35.0, 40.0, 40.0],
                         "на время сделки: между точками с деньгами — по прямой; раньше истории — первая, позже — последняя")
        self.assertEqual([cap({"portfolio": {"perpAllTime": {"hist": [[100, 5.0], [200, 50.0]]}}})(t) for t in (100, 110, 150)],
                         [0.0, 0.0, 27.5], "меньше CARD_MIN_ACCT — нет данных (0), а не делитель")
        rows = lv.core.hl_rows("0xa", [{"coin": "ETH", "time": t, "dir": "Open Long", "closedPnl": "0", "startPosition": "0",
                                        "sz": "1", "side": "B", "px": "1", "tid": t} for t in (100, 150)], cap(prof))
        self.assertEqual([r[10] for r in rows], [10 * lv.core.NANOS, 15 * lv.core.NANOS], "капитал — свой у каждой сделки")

    def test_bar_and_btc_of_selection(self) -> None:
        make_db(self.db, [])
        for w, wins in (("0xt", 30), ("0xu", 28), ("0xv", 26)):   # умение — разное: планка выше нуля
            self.picked(w, wins=wins, save=False)
        con = sqlite3.connect(self.db)
        for i in range(170):   # цена BTC на конец суток — последняя сделка BTC за сутки
            con.execute("INSERT INTO hl_fills(tid, wallet, coin, dir_code, ts, notional_nanos, sz, side, px, account_value_nanos) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)", (9000 + i, "0xb", "BTC", 1, self.day - (i + 1) * lv.core.DAY_MS + MIN,
                                                         10**9, "1", "B", str(100_000 + 1000 * (i % 7)), int(ACCT * 1e9)))
        con.commit()
        con.close()
        start = self.day
        sig = lv.Signals(self.db)
        self.assertEqual(sig.bar(start), 0.0, "отбора ещё нет")
        sig.leaders(start)
        bar = lv.core.skill_bar(sig._picked[0], start)
        self.assertGreater(bar, 0)
        self.assertEqual(sig.bar(start), bar)
        with mock.patch.object(lv.core, "skill_bar", side_effect=AssertionError("за сутки — один раз")):
            self.assertEqual(sig.bar(start), bar)
        self.assertEqual(sig.bar(start + lv.core.DAY_MS), 0.0, "другие сутки — 0")
        self.assertEqual(len(sig._btc), 170, "цена BTC — для умения отбора по базе (сверка — свечи с Hyperliquid)")

    @staticmethod
    def positions(times: list[int], hold: int = 2 * 3_600_000, pnl: Callable[[int], float] = lambda i: 1 + i % 3) -> list[dict]:
        """Позиции ETH: открытие в t, закрытие через hold с ходом +1 %."""
        out: list[dict] = []
        for i, t in enumerate(times):
            out += [{"coin": "ETH", "time": t, "dir": "Open Long", "closedPnl": "0", "startPosition": "0", "sz": "0.05",
                     "side": "B", "px": "2000", "tid": f"{t}o"},
                    {"coin": "ETH", "time": t + hold, "dir": "Close Long", "closedPnl": str(pnl(i)), "startPosition": "0.05",
                     "sz": "0.05", "side": "A", "px": "2020", "tid": f"{t}c"}]
        return out

    @staticmethod
    def fake_hl(fills: dict[str, list[dict]], asked: list[dict], ledger: dict[str, list[dict]] | None = None) -> Callable[[dict], object]:
        """userFillsByTime и userNonFundingLedgerUpdates как у Hyperliquid:
        записи с startTime по endTime включительно, по возрастанию времени, не
        больше HIST_PAGE. asked — только запросы сделок (пополнения — в asked_led)."""
        def hl(q: dict) -> object:
            src = (ledger or {}) if q["type"] == "userNonFundingLedgerUpdates" else fills
            (asked if src is fills else KeptCardTest.asked_led).append(q)
            got = sorted((f for f in src.get(q["user"], []) if q["startTime"] <= f["time"] <= q.get("endTime", 1 << 62)), key=lambda f: f["time"])
            return got[:lv.HIST_PAGE]
        return hl

    asked_led: ClassVar[list[dict]] = []

    def steps(self, tr: lv.Trader, n: int) -> None:
        for _ in range(n):
            self.now += lv.PROFILE_GAP_SEC * 1000
            tr.cards_step()

    def test_skill_with_selection_bar_even_if_rules_fail(self) -> None:
        make_db(self.db, [])
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xs": [1.0], "0xt": [1.0]}
        tr._profiles = {"0xs": {"perp": {"main": {"acct": 1000.0}}}}
        # скальпер: позиции по минуте раз в 3 дня, в плюс — правила не прошёл бы
        fills = self.positions([start - (i + 1) * 3 * day for i in range(40)], hold=MIN, pnl=lambda i: 1 + i % 4)
        daily: dict[int, float] = {}
        for f in fills:
            daily[f["time"] // day] = daily.get(f["time"] // day, 0.0) + float(f["closedPnl"])
        btc, px = {}, 100_000.0
        for d in range(start // day - 181, start // day):   # BTC растёт в его дни: доход наполовину — бета
            px *= 1 + 0.002 * daily.get(d, 0.0) + 0.001 * (d % 3 - 1)
            btc[d] = (0, px)
        btc[start // day - 181] = (0, 1.0)   # до окна — не в счёт (иначе выброс в первые сутки)
        tr._btc_day = lambda _s: dict(btc)   # type: ignore[method-assign]
        mine = {d: v for d, v in btc.items() if d >= start // day - 180}   # окно — с начала 180 дней
        sr, se, _e = lv.core.skill_one(daily, lv.core._skill_base(mine, start))
        self.assertNotEqual(round(sr, 3), round(lv.core.skill_one(daily, lv.core._skill_base({}, start))[0], 3))
        tr.sig.bar = lambda s: sr if s == start else 0.0   # планка — ровно его Шарп: 50 %
        asked: list[dict] = []
        tr.hl = self.fake_hl({"0xs": fills}, asked)
        tr.cards_step()
        self.assertEqual((asked[0]["startTime"], asked[0]["endTime"]), (start - day, start - 1), "сначала — последние сутки")
        self.assertFalse(os.path.exists(os.path.join(self.dir, lv.CARDS_FILE)))
        self.steps(tr, 5)   # и пополнения счёта — по запросу на каждого
        self.assertEqual([(q["user"], q["startTime"], q["endTime"]) for q in asked[1:]],
                         [("0xs", start - 180 * day, start - day - 1), ("0xt", start - day, start - 1),
                          ("0xt", start - 180 * day, start - day - 1)],
                         "в сутках сделок нет — дальше одним окном до начала 180 дней")
        got = self.cards()
        c = got["0xs"]
        self.assertIn("не скальпер: позиций короче 20 минут — меньше 50 %", c["fails"])
        self.assertGreater(sr, 0)
        self.assertEqual((c["sr"], c["dsr"]), (round(sr, 3), 50.0),
                         "умение — с беты к BTC и планки сегодняшнего отбора")
        self.assertNotEqual(c["dsr"], round(100 * lv.core.dsr_of(sr, se, 0.0), 1))
        self.assertEqual((c["from"], c["day"], c["entries"], c["v"], c["unsure"]), (start - 180 * day, start, 40, lv.CARD_V, []))
        self.assertNotIn("capped", c, "окно — всё")
        self.assertEqual((got["0xt"]["entries"], got["0xt"]["roi"], got["0xt"]["worst"]), (0, None, None),
                         "сделок нет, капитала нет — ROI нет, а не 0")
        self.assertEqual(oct(os.stat(os.path.join(self.dir, lv.CARDS_FILE)).st_mode & 0o777), "0o600")
        tr.hl = mock.Mock(side_effect=AssertionError("за сутки — один раз"))
        self.steps(tr, 1)
        tr.leaders = {"0xs": [1.0]}   # удалён из сохранённых — карточка остаётся (сверка один раз, 14.12.2026)
        tr.cards_step()
        self.assertEqual(set(self.cards()), {"0xs", "0xt"})
        tr._ban = frozenset({"0xt"})   # забанен — о нём не храним
        tr.cards_step()
        self.assertEqual(set(self.cards()), {"0xs"})
        tr2 = self.trader()   # после перезапуска — из файла
        tr2._pick, tr2.leaders = (start, {}, {}, 0), {"0xs": [1.0]}
        tr2.hl = mock.Mock(side_effect=AssertionError("уже есть"))
        tr2.cards_step()
        # Сверка — один раз (правило владельца 14.12.2026): ни через неделю, ни кандидатом, ни пограничным — не заново.
        for later, picked, near in ((start + 7 * day, {}, {}), (start + 30 * day, {"0xs": [1.0]}, {}), (start + 400 * day, {}, {"0xs": "п"})):
            tr4 = self.trader()
            tr4._pick, tr4.leaders, tr4.picked, tr4.near = (later, {}, {}, 0), {"0xs": [1.0]}, picked, near
            tr4.hl = mock.Mock(side_effect=AssertionError("сверка — один раз"))
            self.steps(tr4, 2)
            tr4.hl.assert_not_called()
            if picked:
                tr4._leaders_view(tr4._kept_keys)
                self.assertEqual([o["wallet"] for o in self.state_of(tr4)["hl_out"]], ["0xs"], "кандидату — прежняя сверка")
        self.trader().cards_step()   # отбора нет — ничего

    def test_old_card_recounted(self) -> None:
        """Карточка прежнего вида (без v — листали от начала окна) — заново, в те же сутки."""
        make_db(self.db, [])
        start = self.day
        with open(os.path.join(self.dir, lv.CARDS_FILE), "w", encoding="utf-8") as f:
            json.dump({"traders": {"0xo": {"day": start, "entries": 2}}}, f)
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xo": [1.0]}
        asked: list[dict] = []
        tr.hl = self.fake_hl({}, asked)
        self.steps(tr, 3)
        self.assertEqual((len(asked), self.cards()["0xo"]["v"]), (2, lv.CARD_V))

    def test_newest_first_by_pages(self) -> None:
        """1000 позиций с полугода назад до 45 дней назад: последние сутки пусты —
        одним окном до начала 180 дней, в нём две страницы (на стыке — не дважды)."""
        make_db(self.db, [])
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xm": [1.0]}
        tr._profiles = {"0xm": {"perp": {"main": {"acct": 150.0}, "xyz": {"acct": 50.0}}}}
        fills = self.positions([start - 170 * day + i * 3 * 3_600_000 for i in range(lv.HIST_PAGE // 2)])
        fills.append({"coin": "@107", "time": fills[-1]["time"], "tid": "s"})   # спот — время двигает, в сделки не идёт
        asked: list[dict] = []
        hl = self.fake_hl({"0xm": fills}, asked)
        pages = iter([OSError("сеть")])

        def flaky(q: dict) -> object:
            got = next(pages, None)
            if got is not None:
                raise got
            return hl(q)
        tr.hl = flaky
        tr.cards_step()
        self.assertTrue(any("сделки трейдера 0xm… для карточки не получены — сеть" in x for x in self.logs))
        tr.cards_step()
        self.assertEqual(asked, [], "не ответил — повтор не раньше чем через минуту")
        self.steps(tr, 5)   # три страницы, сегодняшние сделки и пополнения
        self.assertEqual([(q["startTime"], q.get("endTime")) for q in asked],
                         [(start - day, start - 1), (start - 180 * day, start - day - 1), (fills[lv.HIST_PAGE - 1]["time"], start - day - 1),
                          (start, None)], "в начале окна сделок нет, а их больше страницы — сколько сегодняшних (card_tail)")
        c = self.cards()["0xm"]
        self.assertEqual((c["entries"], c["acct"], c["edge"], c["from"], c["first"]),
                         (1000, 200.0, 1.0, start - 180 * day, start - 170 * day),
                         "1000 заходов (на стыке страниц — не дважды), капитал — из профиля, ход +1 %; окно — всё")
        self.assertIn("торговал за последние 14 дней", c["fails"], "и правда давно не торговал")
        self.assertNotIn("capped", c)
        self.assertGreater(c["sr"], 0)

    def test_frequent_trader_keeps_newest_and_honest_window(self) -> None:
        """Частый трейдер (проверка на сервере 12.12.2026: листали от начала окна —
        терялись последние месяцы): сделки — от новых; окно, которое не
        долистали до лимита, — вон: сделки сплошь «с from до сегодня»; правила,
        которых по неполному окну не проверить, — не в «не прошёл бы»."""
        make_db(self.db, [])
        start, day, hour = self.day, lv.core.DAY_MS, 3_600_000
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xf": [1.0]}
        tr._profiles = {"0xf": {"perp": {"main": {"acct": 1000.0}}}}
        recent = [start - day + i * hour for i in range(12)]   # последние сутки — позиция раз в 2 часа
        dense = [start - 10 * day + i * MIN for i in range(9 * 24 * 30)]   # раньше — каждые 2 минуты
        fills = self.positions(sorted(dense[::2] + recent[::2]), hold=MIN // 2) + self.positions(recent[1::2], hold=MIN // 2)
        asked: list[dict] = []
        tr.hl = self.fake_hl({"0xf": fills}, asked)
        with mock.patch.object(lv, "CARD_PAGES", 2):
            self.steps(tr, 3)
        self.assertEqual(len(asked), 2, "не больше CARD_PAGES страниц")
        c = self.cards()["0xf"]
        self.assertEqual((c["capped"], c["from"], c["entries"]), (True, start - day, 12),
                         "второе окно не долистали — вон; остались последние сутки целиком")
        self.assertNotIn("торговал за последние 14 дней", c["fails"], "свежие сделки — на месте")
        since_s = lv.datetime.fromtimestamp((start - day) / 1000, lv.timezone.utc).strftime("%d.%m.%Y")
        self.assertEqual(c["unsure"], ["от 25 закрытых позиций за 180 дней", "торгует от 60 дней",
                                       "не скальпер: позиций короче 20 минут — меньше 50 %",
                                       "умение доказано: дефлированный Шарп от 50 %",
                                       f"сделки Hyperliquid не за все 180 дней (сплошь — с {since_s})"],
                         "12 позиций за сутки: доли по позициям (скальпер) — не проверить")
        self.assertIsNone(c["dsr"], "меньше 30 суток — умение не считаем")
        self.assertFalse(set(c["unsure"]) & set(c["fails"]))
        os.remove(os.path.join(self.dir, lv.CARDS_FILE))
        tr2 = self.trader()   # набрали CARD_KEEP сделок — старее Hyperliquid может не отдать: дальше не листаем
        tr2._pick, tr2.leaders = (start, {}, {}, 0), {"0xf": [1.0]}
        tr2._profiles = tr._profiles
        asked2: list[dict] = []
        tr2.hl = self.fake_hl({"0xf": fills}, asked2)
        with mock.patch.object(lv, "CARD_KEEP", 20):
            self.steps(tr2, 2)
        self.assertEqual((len(asked2), self.cards()["0xf"]["from"], self.cards()["0xf"]["capped"]), (1, start - day, True))
        os.remove(os.path.join(self.dir, lv.CARDS_FILE))
        tr3 = self.trader()   # страницы кончились на конце окна — дальше не листаем
        tr3._pick, tr3.leaders = (start, {}, {}, 0), {"0xf": [1.0]}
        asked3: list[dict] = []
        tr3.hl = self.fake_hl({"0xf": fills}, asked3)
        with mock.patch.object(lv, "CARD_PAGES", 1):
            self.steps(tr3, 2)
        self.assertEqual((len(asked3), self.cards()["0xf"]["from"]), (1, start - day))

    def test_turnover_per_covered_day_and_no_capital(self) -> None:
        """Оборот — за сутки, что есть в окне; капитала нет нигде — ROI, худшей
        позиции и оборота нет, правила о капитале — «не проверить»."""
        make_db(self.db, [])
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xa": [1.0], "0xz": [1.0]}
        # капитал — из истории на первую сделку окна (за час до неё — 10 $; раньше — 999 $), не нынешний и не средний
        tr._profiles = {"0xa": {"perp": {"main": {"acct": 5000.0}},
                                "portfolio": {"perpAllTime": {"avg": 777.0, "hist": [[start - 3 * day, 999.0], [start - day + 3_600_000, 10.0]]}}}}
        fills = self.positions([start - day + (i + 2) * 3_600_000 for i in range(10)])   # 10 позиций по 100 $ за последние сутки
        asked: list[dict] = []
        tr.hl = self.fake_hl({"0xa": fills, "0xz": fills}, asked)
        with mock.patch.object(lv, "CARD_KEEP", 5):
            self.steps(tr, 4)
        a, z = self.cards()["0xa"], self.cards()["0xz"]
        self.assertEqual((a["acct"], a["from"]), (10.0, start - day))
        self.assertEqual(a["turn"], round(sum(float(f["sz"]) * float(f["px"]) for f in fills) / 10.0, 1),
                         "оборот — за одни сутки окна, не размазан на 180")
        self.assertIn("оборот не больше 50 капиталов в сутки", a["fails"])
        self.assertEqual((z["acct"], z["roi"], z["worst"], z["turn"]), (0.0, None, None, None))
        self.assertIn("оборот не больше 50 капиталов в сутки", z["unsure"])
        self.assertNotIn("оборот не больше 50 капиталов в сутки", z["fails"])

    def test_waits_for_profile(self) -> None:
        """Карточка — когда есть свежий профиль нынешнего вида (капитал на начало
        окна — из его истории) или профиль за сутки не дался."""
        make_db(self.db, [])
        start = self.day
        self.trader()._leaders_view(frozenset())   # отбора нет — ничего
        real = mock.patch.object(lv.Trader, "_prof_ready", KeptCardTest.REAL_READY)
        real.start()
        self.addCleanup(real.stop)
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xp": [1.0]}
        tr.hl = mock.Mock(return_value=[])
        for prof in (None, {"at": start - 1, "v": lv.PROFILE_V}, {"at": start, "v": lv.PROFILE_V - 1}):
            tr._profiles = {"0xp": prof} if prof is not None else {}
            self.steps(tr, 1)
            self.assertEqual(tr.hl.call_count, 0, repr(prof))
        tr._prof_fail[("0xp", start)] = lv.PROFILE_TRIES - 1
        self.steps(tr, 1)
        self.assertEqual(tr.hl.call_count, 0, "профиль ещё пробуем — ждём")
        tr._prof_fail[("0xp", start)] = lv.PROFILE_TRIES
        self.assertTrue(tr._prof_ready("0xp", start), "профиль не дался — карточка без него")
        tr._prof_fail = {}
        tr._profiles = {"0xp": {"at": start, "v": lv.PROFILE_V}}
        self.assertTrue(tr._prof_ready("0xp", start))
        self.steps(tr, 1)
        self.assertEqual(tr.hl.call_count, 1)

    def test_candidates_rechecked_by_full_hyperliquid_trades(self) -> None:
        """Перепроверка кандидатов (правило владельца 12.12.2026: в базе бота
        сделок трейдера бывает меньше, чем на самом деле): кандидаты — первыми;
        по полным сделкам с Hyperliquid не прошёл правило — не в кандидатах, а в
        hl_out с причиной; прошёл — «ok», ещё не проверен — «wait». После
        перезапуска — из файла."""
        make_db(self.db, [])
        for w in ("0xu", "0xv"):
            self.picked(w, save=False)
        self.picked("0xt")   # сохранённый и в отборе
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr.leaders_day = -1
        tr.refresh_leaders()
        ld = self.state_of(tr)
        self.assertEqual((sorted(r["wallet"] for r in ld["top"]), {r["hl"] for r in ld["top"]}, ld["hl_wait"], ld["hl_ok"], ld["hl_out"]),
                         (["0xt", "0xu", "0xv"], {"wait"}, 3, 0, []), "до перепроверки — все «проверяется»")
        liq = self.positions([start - (i + 1) * 5 * day for i in range(30)])
        liq.append({"coin": "ETH", "time": start - 2 * day, "dir": "Liquidated Isolated Long", "closedPnl": "-50",
                    "startPosition": "0.05", "sz": "0.05", "side": "A", "px": "1500", "tid": "liq"})
        asked: list[dict] = []
        tr.hl = self.fake_hl({"0xu": liq}, asked)
        tr._profiles = {w: {"perp": {"main": {"acct": 1000.0}}} for w in ("0xt", "0xu", "0xv")}
        self.steps(tr, 6)
        self.assertEqual([q["user"] for q in asked], ["0xu", "0xu", "0xv", "0xv"], "кандидаты — первыми, сохранённый — после")
        ld = self.state_of(tr)
        self.assertEqual([r["wallet"] for r in ld["top"]], ["0xt"], "у 0xv на Hyperliquid сделок нет — тоже не прошёл бы")
        out = {o["wallet"]: o["fails"] for o in ld["hl_out"]}
        self.assertEqual(set(out), {"0xu", "0xv"})
        self.assertIn("без ликвидаций", out["0xu"], "в базе бота ликвидации не было — по полным сделкам есть")
        self.assertEqual((ld["hl_wait"], ld["hl_ok"], ld["count"]), (1, 0, 3))
        tr._cards["0xt"] = {**tr._cards["0xu"], "fails": [], "day": start}   # прошёл бы по полным сделкам
        tr._write_cards(os.path.join(self.dir, lv.CARDS_FILE))
        tr._leaders_view(tr._kept_keys)
        ld = self.state_of(tr)
        self.assertEqual(([r["hl"] for r in ld["top"]], ld["hl_ok"], ld["hl_wait"]), (["ok"], 1, 0))
        tr2 = self.trader()   # после перезапуска — перепроверка из файла
        tr2.leaders_day = -1
        tr2.refresh_leaders()
        tr2.hl = mock.Mock(side_effect=AssertionError("уже проверены"))
        tr2._profiles = tr._profiles
        tr2.cards_step()
        self.assertEqual(sorted(o["wallet"] for o in self.state_of(tr2)["hl_out"]), ["0xu", "0xv"])
        tr2.leaders = {}   # выбыли — карточки хранятся (сверка один раз, 14.12.2026); больше CARDS_KEEP — нынешние и свежие
        tr2.picked = {"0xv": tr2.picked["0xv"]}
        tr2._cards["0xu"] = {**tr2._cards["0xu"], "day": start - lv.core.DAY_MS}   # сверен вчера
        tr2._cards["0xv"] = {**tr2._cards["0xv"], "day": start - 2 * lv.core.DAY_MS}   # нынешний кандидат — хоть и раньше всех
        with mock.patch.object(lv, "CARDS_KEEP", 2):
            tr2.cards_step()
        self.assertEqual(set(self.cards()), {"0xv", "0xt"}, "нынешний кандидат и свежий — да; вчерашний выбывший — нет")

    def test_open_loss_and_skill_in_capital_shares(self) -> None:
        """Ревизия 13.12.2026: открытая позиция в минусе — тоже убыток позиции
        (сидящий в открытом −40 % проходил сверку); умение карточки — по
        дневному доходу в долях капитала, как планка базы (было — в $:
        пополнения раздували поздние сутки); капитала нет — умение «не проверить»."""
        self.assertEqual(lv.open_loss(None), 0.0)
        prof = {"perp": {"main": {"acct": 1000.0, "pos": [["ETH", 1, 2000, 2000, -500.0], ["BTC", 1, 1, 1, 300.0], "мусор", [1]]},
                         "xyz": {"acct": 500.0, "pos": [["xyz:TSLA", 1, 1, 1, -100.0]]}, "bad": None}}
        self.assertAlmostEqual(lv.open_loss(prof), 500 / 2000, msg="капитал всех площадок до этого убытка; плюс и мусор — мимо")
        self.assertEqual(lv.open_loss({"perp": {"main": {"acct": 0.0, "pos": [["ETH", 1, 1, 1, -5.0]]}}}), 1.0)
        self.assertEqual(lv.open_loss({"perp": {"main": {"acct": -5.0, "pos": [["ETH", 1, 1, 1, -5.0]]}}}), 0.0, "капитал — мусор")
        make_db(self.db, [])
        start, day = self.day, lv.core.DAY_MS
        good = self.positions([start - (i + 1) * 4 * day for i in range(40)])
        rich = [{"t": start - 200 * day, "v": 1000.0}, {"t": start - 2 * day, "v": 100_000.0}]   # пополнял: 1000 → 100 000 $

        def card(prof: dict | None) -> dict:
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(self.dir, lv.CARDS_FILE))
            tr = self.trader()
            tr._pick, tr.leaders = (start, {}, {}, 0), {"0xs": [1.0]}
            tr._profiles = {"0xs": prof} if prof is not None else {}
            tr.sig.bar = lambda _s: 0.0
            tr.hl = self.fake_hl({"0xs": good}, [])
            self.steps(tr, 6)
            return self.cards()["0xs"]
        c = card({"perp": {"main": {"acct": 1000.0, "pos": [["ETH", 1, 2000, 2000, -400.0]]}}})
        self.assertEqual(c["worst"], round(100 * 400 / 1400, 1))
        self.assertIn("убыток позиции не больше 25 % капитала", c["fails"], "сидит в открытом минусе −29 % — не прошёл бы")
        c = card({"perp": {"main": {"acct": 1000.0}}, "portfolio": {"perpAllTime": {"hist": [[x["t"], x["v"]] for x in rich]}}})
        rows = lv.core.hl_rows("0xs", good, lv.card_capital({"portfolio": {"perpAllTime": {"hist": [[x["t"], x["v"]] for x in rich]}}}))
        daily: dict[str, dict[int, float]] = {}
        lv.core.trader_results(rows, start, start - 180 * day, daily)
        btc = {d: (0, 100.0) for d in range(start // day - 181, start // day)}
        sr = lv.core.skill_one(daily["0xs"], lv.core._skill_base(btc, start))[0]
        dollars = {f["time"] // day: float(f["closedPnl"]) for f in good if float(f["closedPnl"])}
        self.assertNotEqual(round(sr, 3), round(lv.core.skill_one(dollars, lv.core._skill_base(btc, start))[0], 3))
        self.assertEqual(c["sr"], round(sr, 3), "умение — по доле капитала на сделку, не по $")
        c = card(None)
        self.assertEqual((c["dsr"], c["acct"]), (None, 0.0))
        self.assertIn("умение доказано: дефлированный Шарп от 50 %", c["unsure"], "капитала нет — умение не проверить")

    def test_frequent_trader_window_cut_by_todays_fills(self) -> None:
        """Hyperliquid хранит последние CARD_KEEP сделок вместе с сегодняшними
        (проверка на сервере 13.12.2026: у частого к вечеру окно «полное», а в нём
        две позиции): в начале окна пусто, а сделок больше страницы — считаем
        сегодняшние; вместе набралось CARD_KEEP (или не досчитали) — окно сплошь
        только с его самой ранней сделки, правила по данным — «не проверить»."""
        start, day = self.day, lv.core.DAY_MS
        since = start - lv.core.LEADER_DAYS * day
        before = self.positions([start - 2 * day + i * 150_000 for i in range(lv.HIST_PAGE // 2)], hold=60_000)
        old = min(f["time"] for f in before)

        make_db(self.db, [])

        def card(keep: int, today: int, pages: int = lv.CARD_PAGES, first: int = 0) -> tuple[dict, list[dict]]:
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(self.dir, lv.CARDS_FILE))   # карточка — заново
            tr = self.trader()
            tr._pick, tr.leaders = (start, {}, {}, 0), {"0xf": [1.0]}
            tr._profiles = {"0xf": {"perp": {"main": {"acct": 1000.0}}, **({"first": first} if first else {})}}
            asked: list[dict] = []
            tr.hl = self.fake_hl({"0xf": [*before, *self.positions([start + i * 1000 for i in range(today // 2)], hold=500)]}, asked)
            with mock.patch.object(lv, "CARD_KEEP", keep), mock.patch.object(lv, "CARD_PAGES", pages):
                self.steps(tr, 14)
            return self.cards()["0xf"], [q for q in asked if "endTime" not in q]
        c, tail = card(2600, 600)
        self.assertEqual((c["from"], c.get("capped"), [q["startTime"] for q in tail]), (old, True, [start]),
                         "2000 в окне + 600 сегодня = ровно CARD_KEEP: старее его самой ранней — не видно")
        self.assertIn("торгует от 60 дней", c["unsure"], "по неполному окну, без профиля — «не проверить», не «не прошёл бы»")
        self.assertNotIn("торгует от 60 дней", c["fails"])
        # Возраст счёта — из профиля Hyperliquid (правило владельца 14.12.2026): факт и по неполному окну.
        c, _tail = card(2600, 600, first=start - 214 * day)
        self.assertEqual((c["first"], "торгует от 60 дней" in c["unsure"] + c["fails"]), (start - 214 * day, False),
                         "счёту 214 дней — правило прошёл")
        c, _tail = card(2600, 600, first=start - 30 * day)
        self.assertEqual(("торгует от 60 дней" in c["fails"], "торгует от 60 дней" in c["unsure"]), (True, False),
                         "счёту 30 дней — не прошёл бы (факт)")
        c, _tail = card(2600, 600, first=start - day // 2)   # профиль новее окна — первая сделка окна раньше
        self.assertEqual(c["first"], old)
        self.assertTrue(any(u.startswith("сделки Hyperliquid не за все 180 дней") for u in c["unsure"]))
        c, tail = card(2700, 600)
        self.assertEqual((c["from"], c.get("capped"), len(tail)), (since, None, 1), "до CARD_KEEP не дотянули — окно и правда всё")
        c, tail = card(5000, 2500)
        self.assertEqual((c["from"], c.get("capped"), len(tail)), (since, None, 2), "сегодняшние — страницами, пока не кончатся")
        c, tail = card(4000, 2500)
        self.assertEqual((c["from"], len(tail)), (old, 1), "набралось на первой же странице — дальше не листаем")
        c, tail = card(100_000, 12_000, pages=5)   # окно — 4 страницы, сегодняшние — 5 полных и ещё есть
        self.assertEqual((c["from"], len(tail)), (old, 5), "не досчитали (страницы кончились) — строго: не всё окно")
        before.append({**before[0], "time": since + 1000, "tid": "early"})   # окно — с самого начала: сегодняшние не нужны
        c, tail = card(2600, 600)
        self.assertEqual((c["from"], tail), (since, []))
        few = self.positions([start - 2 * day + i * 150_000 for i in range(lv.HIST_PAGE // 2 - 1)], hold=60_000)
        before[:] = few
        c, tail = card(2500, 600)
        self.assertEqual((c["from"], tail), (since, []), "в окне меньше страницы — сегодняшние не считаем")
        before[:] = [*self.positions([start - 2 * day + i * 3_600_000 for i in range(10)], hold=60_000),
                     *({"coin": "@107", "time": start - 2 * day + i * 1000, "tid": f"s{i}"} for i in range(lv.HIST_PAGE))]
        c, _tail = card(2600, 600, first=start - 214 * day)   # частый: 10 позиций в неполном окне, счёту 214 дней
        self.assertEqual((c.get("capped"), "от 25 закрытых позиций за 180 дней" in c["unsure"],
                          "торгует от 60 дней" in c["unsure"] + c["fails"]), (True, True, False),
                         "по профилю — только возраст; позиций по неполному окну — по-прежнему не проверить")
        before[:] = []
        c, _tail = card(2600, 0, first=start - 100 * day)
        self.assertEqual((c["entries"], c["first"]), (0, start - 100 * day), "сделок в окне нет — возраст счёта из профиля")

    def test_btc_from_hyperliquid(self) -> None:
        """Цена BTC для умения сверки — с Hyperliquid (дневные свечи; правило
        владельца 14.12.2026: «после сита все данные — именно с Hyperliquid»),
        один запрос на сутки отбора; свечей нет или сбой — сверка ждёт (последняя
        страница пополнений — снова), бюджет выбран — не неудача."""
        day, start = lv.core.DAY_MS, self.day
        self.assertEqual(lv.hl_btc([{"t": 2 * day, "T": 3 * day - 1, "c": "100"}, {"t": 3 * day, "c": "101"}, {"t": 0, "c": "5"},
                                    {"t": 4 * day, "c": "x"}, "мусор"]), {2: (3 * day - 1, 100.0), 3: (3 * day, 101.0)})
        self.assertEqual(lv.hl_btc("мусор"), {})
        tr = self.trader()
        asked: list[dict] = []

        def hl(q: dict) -> object:
            asked.append(q)
            return [{"t": d * day, "T": (d + 1) * day - 1, "c": str(100 + d % 7)} for d in range(start // day - 181, start // day)]
        tr.hl = hl
        got = KeptCardTest.REAL_BTC(tr, start)
        self.assertEqual((len(got), got[start // day - 1], asked[0]["req"]),
                         (181, ((start // day) * day - 1, 100.0 + (start // day - 1) % 7),
                          {"coin": "BTC", "interval": "1d", "startTime": start - 181 * day, "endTime": start - 1}))
        KeptCardTest.REAL_BTC(tr, start)
        self.assertEqual(len(asked), 1, "на сутки отбора — один запрос")
        tr.hl = mock.Mock(return_value=[])
        with self.assertRaises(ValueError):
            KeptCardTest.REAL_BTC(tr, start + day)
        # Карточка: свечей нет — ждёт (страницы не теряются), бюджет — не неудача; есть — готова.
        make_db(self.db, [])
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xs": [1.0]}
        tr._profiles = {"0xs": {"perp": {"main": {"acct": 1000.0}}}}
        fake = self.fake_hl({"0xs": self.positions([start - (i + 1) * 4 * day for i in range(40)])}, [])
        errors = iter([lv.OkxError("hl_budget", "бюджет"), OSError("сеть")])

        def btc(_self: lv.Trader, s: int) -> dict:
            e = next(errors, None)
            if e is not None:
                raise e
            return {d: (0, 100.0 + d % 5) for d in range(s // day - 181, s // day)}
        with mock.patch.object(lv.Trader, "_btc_day", btc):
            tr.hl = fake
            self.steps(tr, 3)   # два окна и пополнения — свечей нет (бюджет)
            self.assertNotIn("0xs", self.cards() if os.path.exists(os.path.join(self.dir, lv.CARDS_FILE)) else {})
            self.assertEqual(tr._card_fail, {}, "бюджет выбран — не неудача")
            self.steps(tr, 1)   # сбой — неудача
            self.assertEqual(tr._card_fail, {("0xs", start): 1})
            self.assertTrue(any("свечи BTC с Hyperliquid для сверки не получены" in x for x in self.logs))
            self.steps(tr, 2)
        self.assertEqual(self.cards()["0xs"]["v"], lv.CARD_V)

    def test_budget_refusal_is_not_a_failure_and_pace(self) -> None:
        """Бюджет Hyperliquid сервера выбран — не неответ (14.12.2026: три отказа
        бюджета — и трейдер ждал до завтра): сверка и профиль — снова позже, без
        счёта неудач. Страница сверки — раз в CARD_GAP_SEC (было — в минуту)."""
        start = self.day
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xs": [1.0]}
        tr.hl = mock.Mock(side_effect=lv.OkxError("hl_budget", "бюджет Hyperliquid сервера выбран — запрос позже"))
        for _ in range(lv.PROFILE_TRIES + 2):
            self.now += lv.CARD_GAP_SEC * 1000
            tr.cards_step()
        self.assertEqual((tr.hl.call_count, tr._card_fail), (lv.PROFILE_TRIES + 2, {}), "отказ бюджета — не неудача")
        tr._profiles, tr._prof_at = {}, 0
        tr._cards = {"0xs": {"v": lv.CARD_V, "day": start}}   # сверен — а сохранённому профиль всё равно каждые сутки
        tr.hl.reset_mock()
        for _ in range(lv.PROFILE_TRIES + 2):
            self.now += lv.PROFILE_GAP_SEC * 1000
            tr.profiles_step()
        self.assertEqual((tr.hl.call_count, tr._prof_fail), (lv.PROFILE_TRIES + 2, {}))
        tr._cards = {}
        tr._prof_ready = lambda _w, _d: True   # type: ignore[method-assign]
        tr.hl = mock.Mock(return_value=[])
        tr._card_at = self.now
        self.now += lv.CARD_GAP_SEC * 1000 - 1
        tr.cards_step()
        tr.hl.assert_not_called()
        self.now += 1
        tr.cards_step()
        self.assertEqual((tr.hl.call_count, lv.CARD_GAP_SEC), (1, 20), "страница — раз в CARD_GAP_SEC (20 с)")

    def test_cards_queue_candidates_then_saved_then_near(self) -> None:
        """Очередь сверки (проверка на сервере 13.12.2026: после смены вида
        карточки сохранённые ждали за 20 пограничными): кандидаты, затем
        сохранённые (по их карточкам — порядок входов), затем пограничные."""
        def first(leaders: dict, near: dict) -> str:   # кандидаты первыми — test_near_miss_found_…
            tr = self.trader()
            tr._pick, tr.leaders, tr.near = (self.day, {}, {}, 0), leaders, near
            tr.hl = mock.Mock(return_value=[])
            tr.cards_step()
            return str(tr.hl.call_args[0][0]["user"])
        saved, near = {"0xs": [1.0]}, {"0xa": "правило"}
        self.assertEqual([first(saved, near), first({}, near)], ["0xs", "0xa"])

    def test_near_miss_found_by_full_trades_and_candidates_by_card_numbers(self) -> None:
        """«Доведи до идеала» (12.12.2026): база — сито, Hyperliquid — правда.
        Пограничный по базе (20 позиций — «от 25» не прошёл) по полным сделкам
        проходит все правила — кандидат с пометкой; не проходит — не показан.
        У проверенного кандидата цифры — с Hyperliquid, а не из базы."""
        make_db(self.db, [])
        self.picked("0xu", save=False)               # кандидат: в базе 30 позиций
        self.picked("0xn", n=20, save=False)         # пограничный: в базе 20
        self.picked("0xm", n=21, save=False)         # пограничный: по полным сделкам — ликвидация
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr.leaders_day = -1
        tr.refresh_leaders()
        self.assertEqual(tr.near, {"0xm": "от 25 закрытых позиций за 180 дней", "0xn": "от 25 закрытых позиций за 180 дней"})
        ld = self.state_of(tr)
        self.assertEqual(([r["wallet"] for r in ld["top"]], ld["hl_near"], ld["near_total"], ld["near_wait"]), (["0xu"], 0, 2, 2),
                         "пограничные — не в кандидатах, пока не проверены")
        good = self.positions([start - (i + 1) * 4 * day for i in range(40)])
        bad = [*good, {"coin": "ETH", "time": start - 3 * day, "dir": "Liquidated Isolated Long", "closedPnl": "-5",
                       "startPosition": "0.05", "sz": "0.05", "side": "A", "px": "1900", "tid": "liq"}]
        asked: list[dict] = []
        tr.hl = self.fake_hl({"0xu": good, "0xn": good, "0xm": bad}, asked)
        tr._profiles = {w: {"perp": {"main": {"acct": 1000.0}}} for w in ("0xu", "0xn", "0xm")}
        self.steps(tr, 9)
        self.assertEqual([q["user"] for q in asked], ["0xu", "0xu", "0xm", "0xm", "0xn", "0xn"],
                         "кандидаты — первыми, затем пограничные (больше позиций в базе — первыми)")
        cards = self.cards()
        self.assertEqual((cards["0xn"]["fails"], cards["0xn"]["unsure"], cards["0xm"]["fails"]), ([], [], ["без ликвидаций"]))
        ld = self.state_of(tr)
        top = {r["wallet"]: r for r in ld["top"]}
        self.assertEqual(set(top), {"0xu", "0xn"}, "пограничный прошёл по полным сделкам — кандидат; не прошёл — нет")
        self.assertEqual((top["0xn"]["near"], top["0xn"]["hl"], "near" in top["0xu"]), ("от 25 закрытых позиций за 180 дней", "ok", False))
        self.assertEqual((top["0xu"]["entries"], top["0xu"]["hl"], top["0xu"]["dsr"]), (40, "ok", cards["0xu"]["dsr"]),
                         "проверенный кандидат — цифры с Hyperliquid (40 позиций), а не из базы (30)")
        self.assertEqual((ld["hl_near"], ld["near_wait"], ld["hl_ok"], ld["hl_wait"], ld["hl_out"]), (1, 0, 1, 0, []))
        self.assertEqual(ld["near_out"], [{"wallet": "0xm", "rule": "от 25 закрытых позиций за 180 дней", "fails": ["без ликвидаций"]}],
                         "пограничный, не прошедший сверку, — во вкладку с причинами")
        self.assertEqual(lv.card_row("0xz", {"dsr": None, "sr": 0.5, "entries": True, "trades": "x", "pnl": 2.0}, {"hl": "ok"}),
                         ((1.0, -0.5, "0xz"), {"wallet": "0xz", "pnl": 2.0, "sr": 0.5, "hl": "ok"}),
                         "умения нет — в конец; не числа — мимо")
        fresh = {"at": self.now, "v": lv.PROFILE_V}
        tr._profiles, tr._prof_at = {"0xu": fresh, "0xm": fresh, "0xgone": fresh}, 0
        tr.hl = mock.Mock(side_effect=OSError("нет"))
        tr.profiles_step()
        self.assertEqual(set(tr._profiles), {"0xu", "0xm"}, "профили кандидатов и пограничных — храним, выбывших — нет")
        tr.hl.assert_not_called()   # 0xn сверен — профиль ему больше не нужен (сверка один раз, 14.12.2026)
        tr._cards.pop("0xn")
        tr.profiles_step()
        self.assertEqual(tr.hl.call_args[0][0]["user"], "0xn", "не сверен — профиль пограничного (капитал на сделку)")
        ban = os.path.join(self.dir, "kept_banned.json")
        with open(ban, "w", encoding="utf-8") as f:
            json.dump({"0xn": self.now}, f)
        tr.refresh_leaders()
        self.assertNotIn("0xn", tr.near, "забаненный — не пограничный")

    def test_entries_ordered_by_skill(self) -> None:
        """Ревизия 12.12.2026: ждущие сигналы шли по винрейту, а правило
        владельца 11.12.2026 — «порядок — по умению». Умение — из карточки по
        полным сделкам с Hyperliquid (kept_cards.json; читают и счета друзей),
        нет — из отбора по базе, нет и там — последним; при равном — свежий
        сигнал раньше."""
        make_db(self.db, [])
        v = lv.CARD_V
        with open(os.path.join(self.dir, lv.CARDS_FILE), "w", encoding="utf-8") as f:
            json.dump({"traders": {"0xa": {"v": v, "dsr": 80.0}, "0xn": {"v": v, "dsr": None}, "0xo": {"v": v - 1, "dsr": 99.0},
                                   "0xt": {"v": v, "dsr": True}, "0xs": {"v": v, "dsr": "x"}, "0xi": {"v": v, "dsr": math.inf},
                                   "0xm": "мусор"}}, f)
        clock = [1000.0]
        real_sec = mock.patch.object(lv, "KEPT_SEC", 60)   # в тестах по умолчанию 0
        real_sec.start()
        self.addCleanup(real_sec.stop)
        kept = lv.Kept(self.dir, clock=lambda: clock[0])
        self.assertEqual(kept.skills(), {"0xa": 80.0}, "прежний вид, без умения, не число — без строки")
        with open(os.path.join(self.dir, lv.CARDS_FILE), "w", encoding="utf-8") as f:
            json.dump({"traders": {"0xa": {"v": v, "dsr": 10.0}}}, f)
        self.assertEqual(kept.skills(), {"0xa": 80.0}, "файл — не чаще раза в KEPT_SEC")
        clock[0] += lv.KEPT_SEC
        self.assertEqual(kept.skills(), {"0xa": 10.0})
        with open(os.path.join(self.dir, lv.CARDS_FILE), "w", encoding="utf-8") as f:
            f.write("{порча")
        clock[0] += lv.KEPT_SEC
        self.assertEqual(kept.skills(), {})
        tr = self.trader()
        tr.kept = mock.Mock(skills=lambda: {"0xa": 80.0, "0xz": 0.0})
        db = [0.0] * 23
        tr.picked = {"0xb": [*db[:21], 0.6], "0xa": [*db[:21], 0.99], "0xc": [*db[:21], -1.0]}
        self.assertEqual([tr.skill_of(w) for w in ("0xa", "0xb", "0xc", "0xd", "0xz")], [80.0, 60.0, -1.0, -1.0, 0.0],
                         "карточка Hyperliquid — первой; нет — отбор по базе; нет умения нигде — последним")
        tr.kept = None
        self.assertEqual(tr.skill_of("0xa"), 99.0, "карточек нет — из отбора по базе")
        tr.kept = mock.Mock(skills=lambda: {"0xa": 80.0})
        tr.leaders = {w: [1.0, 1.0, 1.0, 0.0] for w in ("0xa", "0xb", "0xc")}
        now = self.now
        sigs = [{"coin": c, "side": 1, "ts": now - i, "wallet": w}
                for i, (c, w) in enumerate((("C1", "0xc"), ("B1", "0xb"), ("B2", "0xb"), ("A1", "0xa")))]
        self.assertEqual([s["coin"] for s in tr.candidates(sigs)], ["A1", "B2", "B1", "C1"],
                         "выше умение — раньше; при равном — свежий раньше")

    def test_card_capital_per_fill_and_spot_only_window(self) -> None:
        """Проверка на сервере 12.12.2026: (1) карточка брала один капитал на все
        сделки — пополнения в убытке не видны, убыток позиции — не от капитала
        при открытии; теперь — свой у каждой сделки, из истории капитала; (2)
        у кого 10 000 последних сделок — спот, окно короче 14 дней и фьючерсных в
        нём нет: «торговал за последние 14 дней» — «не проверить», а не «не
        прошёл бы»."""
        make_db(self.db, [])
        start, day, h = self.day, lv.core.DAY_MS, 3_600_000
        t0 = start - 50 * day
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xd": [1.0], "0xg": [1.0], "0xs": [1.0]}
        prof = {"perp": {"main": {"acct": 5000.0}},
                "portfolio": {"perpAllTime": {"hist": [[t0, 100.0], [t0 + 2 * h, 200.0], [start, 200.0]]}}}
        tr._profiles = {"0xd": prof, "0xg": prof}
        fills = [{"coin": "ETH", "time": t0, "dir": "Open Long", "closedPnl": "0", "startPosition": "0", "sz": "1", "side": "B",
                  "px": "100", "tid": "a"},
                 {"coin": "ETH", "time": t0 + 2 * h, "dir": "Open Long", "closedPnl": "0", "startPosition": "1", "sz": "1",
                  "side": "B", "px": "90", "tid": "b"},   # в убытке долил, а капитал вырос вдвое — пополнял
                 {"coin": "ETH", "time": t0 + 3 * h, "dir": "Close Long", "closedPnl": "-15", "startPosition": "2", "sz": "2",
                  "side": "A", "px": "87.5", "tid": "c"}]
        spot = [{"coin": "@107", "time": start - h + i, "tid": f"s{i}"} for i in range(30)]
        asked: list[dict] = []
        ledger = {"0xd": [{"time": t0 + h, "delta": {"type": "deposit", "usdc": "30"}}]}   # пополнил на 30 % капитала
        tr.hl = self.fake_hl({"0xd": fills, "0xg": fills, "0xs": spot}, asked, ledger)
        with mock.patch.object(lv, "CARD_KEEP", 20):
            self.steps(tr, 9)   # пополнения — до пустой страницы
        d, g, sp = self.cards()["0xd"], self.cards()["0xg"], self.cards()["0xs"]
        self.assertEqual((d["deps"], d["down"], d["worst"], d["acct"], d["v"], d["deposits"]), (1, 1, 15.0, 100.0, lv.CARD_V, 1),
                         "пополнение в убытке — по истории счёта; убыток позиции — от капитала при открытии (100 $), не нынешнего (5000 $)")
        self.assertEqual((g["deps"], g["deposits"]), (0, 0), "капитал вырос (от прибыли), а пополнений не было — не «пополнял»")
        self.assertEqual((sp["entries"], sp["fails"], sp["capped"], sp["from"]), (0, [], True, start - day))
        self.assertIn("торговал за последние 14 дней", sp["unsure"])

    def test_ledger_deposits_and_deposit_rule(self) -> None:
        """«Пополнял в убытке» — по настоящим пополнениям (правило владельца
        13.12.2026): ввод, перевод со спота на фьючерсы и входящие переводы — да;
        выводы, исходящие, перевод на спот, мусор — нет."""
        me, other = "0xMe", "0xother"
        rows = [{"time": 1, "delta": {"type": "deposit", "usdc": "100"}},
                {"time": 2, "delta": {"type": "accountClassTransfer", "usdc": "50", "toPerp": True}},
                {"time": 3, "delta": {"type": "accountClassTransfer", "usdc": "70", "toPerp": False}},
                {"time": 4, "delta": {"type": "send", "user": other, "destination": "0xme", "usdcValue": "30"}},
                {"time": 5, "delta": {"type": "send", "user": "0xme", "destination": other, "usdcValue": "999"}},
                {"time": 6, "delta": {"type": "internalTransfer", "user": other, "destination": me, "usdc": "20"}},
                {"time": 7, "delta": {"type": "subAccountTransfer", "user": other, "destination": me, "usdc": "10"}},
                {"time": 8, "delta": {"type": "spotTransfer", "user": other, "destination": me, "usdcValue": "5", "amount": "1"}},
                {"time": 9, "delta": {"type": "withdraw", "usdc": "500"}},
                {"time": 0, "delta": {"type": "deposit", "usdc": "1"}}, {"time": 10, "delta": "мусор"},
                {"time": 11, "delta": {"type": "deposit", "usdc": "-5"}},
                {"time": 12, "delta": {"type": "internalTransfer", "user": me, "destination": me, "usdc": "40"}},   # себе — не пополнение
                {"time": 13, "delta": {"type": "send", "user": other, "destination": "0xthird", "usdcValue": "7"}},   # не ему
                {"time": 14, "delta": {"type": "vaultWithdraw", "user": "0xME", "netWithdrawnUsd": "60"}},   # из хранилища — себе
                {"time": 15, "delta": {"type": "vaultWithdraw", "user": other, "netWithdrawnUsd": "80"}}]    # чужой вывод — нет
        self.assertEqual(lv.ledger_deposits(me, rows), [(1, 100.0), (2, 50.0), (4, 30.0), (6, 20.0), (7, 10.0), (8, 5.0), (14, 60.0)])
        core = lv.core
        fills = [("0xa", "ETH", 100, 1, 0, 0, 0, "1", "B", "100", 1000 * core.NANOS),
                 ("0xa", "ETH", 300, 1, 0, 0, core.NANOS, "1", "B", "90", 1000 * core.NANOS),   # долил в убытке
                 ("0xa", "ETH", 400, 3, 0, -15 * core.NANOS, 2 * core.NANOS, "2", "A", "92", 1000 * core.NANOS)]
        def deps(led: list[tuple[int, float]], acct: int = 1000) -> float:
            rows_ = [(*f[:10], acct * core.NANOS) for f in fills]
            return core.trader_results(rows_, 10_000, 0, ledger={"0xa": led})["0xa"][9]
        self.assertEqual([deps([(200, 249.0)]), deps([(200, 250.0)]), deps([(50, 9999.0)]), deps([(200, 1.0)], 0),
                          deps([(350, 9999.0)]), deps([(450, 9999.0)]), deps([]), deps([], 0)], [0, 1, 0, 1, 1, 0, 0, 0],
                         "с открытия до сделки в убытке (и закрытие в минус) — от 25 % капитала при открытии; капитал "
                         "неизвестен — любое (но было); до открытия и после закрытия — нет")

    def test_strict_check_and_ledger_pages(self) -> None:
        """Сверка строгая (13.12.2026): «не проверить» — не подтверждён (в hl_out
        с причиной); окно сделок неполное и пополнений больше LEDGER_PAGES
        страниц — тоже «не проверить»."""
        make_db(self.db, [])
        self.picked("0xu", save=False)
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr.leaders_day = -1
        tr.refresh_leaders()
        tr._cards = {"0xu": {"day": start, "v": lv.CARD_V, "fails": [], "unsure": ["торгует от 60 дней"]}}
        tr._leaders_view(tr._kept_keys)
        ld = self.state_of(tr)
        self.assertEqual((ld["top"], ld["hl_out"], ld["hl_ok"]), ([], [{"wallet": "0xu", "fails": ["не проверить: торгует от 60 дней"]}], 0),
                         "по Hyperliquid проверено не всё — не подтверждён")
        tr._cards = {"0xu": {"day": start, "v": lv.CARD_V, "fails": "порча", "unsure": "порча"}}
        tr._leaders_view(tr._kept_keys)
        self.assertEqual(self.state_of(tr)["hl_out"], [{"wallet": "0xu", "fails": ["карточка испорчена"]}])
        tr.near = {"0xn": "правило", "0xk": "правило"}   # пограничные: не проверить — тоже не прошёл; порча — причина
        tr._cards = {"0xn": {"day": start, "v": lv.CARD_V, "fails": [], "unsure": ["торгует от 60 дней"]},
                     "0xk": {"day": start, "v": lv.CARD_V, "fails": "порча", "unsure": "порча"}}
        tr._leaders_view(tr._kept_keys)
        self.assertEqual(self.state_of(tr)["near_out"],
                         [{"wallet": "0xk", "rule": "правило", "fails": ["карточка испорчена"]},
                          {"wallet": "0xn", "rule": "правило", "fails": ["не проверить: торгует от 60 дней"]}])
        tr2 = self.trader()
        tr2._pick, tr2.leaders = (start, {}, {}, 0), {"0xl": [1.0]}
        led = [{"time": start - 100 * day + i, "delta": {"type": "deposit", "usdc": "1"}} for i in range(lv.HIST_PAGE * 3)]
        asked: list[dict] = []
        self.asked_led.clear()
        tr2.hl = self.fake_hl({}, asked, {"0xl": led})
        with mock.patch.object(lv, "LEDGER_PAGES", 2):
            self.steps(tr2, 5)
        c = self.cards()["0xl"]
        self.assertEqual(len(self.asked_led), 2, "не больше LEDGER_PAGES страниц пополнений")
        self.assertEqual(self.asked_led[1]["startTime"], led[lv.HIST_PAGE - 1]["time"] + 1, "следующая — после последней")
        self.assertEqual(c["deposits"], 2 * lv.HIST_PAGE)
        self.assertIn("пополнения счёта — Hyperliquid отдал не все", c["unsure"])
        tr3 = self.trader()   # Hyperliquid отдаёт по 3 записи — листаем до пустой страницы, а не до 2000
        tr3._pick, tr3.leaders = (start, {}, {}, 0), {"0xk": [1.0]}
        led5 = [{"time": start - 100 * day + i, "delta": {"type": "deposit", "usdc": "1"}} for i in range(5)]

        def small(q: dict) -> object:
            if q["type"] != "userNonFundingLedgerUpdates":
                return []
            return [x for x in led5 if q["startTime"] <= x["time"] <= q["endTime"]][:3]
        tr3.hl = small
        self.steps(tr3, 6)
        k = self.cards()["0xk"]
        self.assertEqual((k["deposits"], "пополнения счёта — Hyperliquid отдал не все" in k["unsure"]), (5, False))

    def test_sieve_values(self) -> None:
        """Сито ослаблено (правило владельца 13.12.2026), но ни один порог не
        строже сверки; сверка — строгие пороги (TRADER_*); ключи — правила."""
        core = lv.core
        sieve = dict(SIEVE_REAL)
        self.assertEqual(sieve, {"positions": 20, "age_days": 45, "active_days": 21, "edge_pct": 0.2, "loss_pct": 35,
                                 "avgdown_part": 2, "deposits": 4, "turnover": 100, "pf": 1.3, "dsr": 35})
        strict = {"positions": core.TRADER_MIN_POSITIONS, "age_days": core.TRADER_MIN_AGE_DAYS, "active_days": core.TRADER_ACTIVE_DAYS,
                  "edge_pct": core.TRADER_MIN_EDGE_PCT, "loss_pct": core.TRADER_MAX_LOSS_PCT, "avgdown_part": core.TRADER_AVGDOWN_PART,
                  "deposits": core.TRADER_MAX_DEPOSITS, "turnover": core.TRADER_MAX_TURNOVER, "pf": core.TRADER_MIN_PF,
                  "dsr": core.TRADER_MIN_DSR}
        looser_when_bigger = {"active_days", "loss_pct", "deposits", "turnover"}
        for k, v in sieve.items():
            self.assertTrue(v >= strict[k] if k in looser_when_bigger else v <= strict[k], f"{k}: сито не строже сверки")
        with mock.patch.object(core, "SIEVE", sieve):
            names = [n for n, _, _ in core.trader_rules(0, sieve=True)]
            self.assertIn("не усредняет убытки: доливал в минус реже чем в каждой второй позиции", names)
            self.assertIn("от 20 закрытых позиций за 180 дней", names)
            self.assertIn("от 25 закрытых позиций за 180 дней", [n for n, _, _ in core.trader_rules(0)], "сверка — строгая")
            self.assertIn("не усредняет убытки: доливал в минус реже чем в каждой третьей позиции", [n for n, _, _ in core.trader_rules(0)])
        with mock.patch.object(core, "SIEVE", {"avgdown_part": 4}):
            self.assertIn("не усредняет убытки: доливал в минус реже чем в каждой 4-й позиции", [n for n, _, _ in core.trader_rules(0, sieve=True)])

    def test_sieve_loosened_check_strict(self) -> None:
        """База — сито: её пороги можно ослабить (core.SIEVE); сверка с
        Hyperliquid (trader_fails, карточки) — строгая всегда."""
        core = lv.core
        r = [20, 20, 30.0, 0, -100 * core.DAY_MS, 10, 0, 30.0, 1.0, 0, 50.0, 0, 20, -core.DAY_MS, 0, 0.3, 30, 0.05, 0, 1000.0, 1.0, 0.9]
        with mock.patch.object(core, "SIEVE", {"positions": 20}):
            self.assertIn("w", core.pick_traders({"w": r}, 0), "сито ослаблено: 20 позиций — в отбор по базе")
            self.assertEqual(core.trader_funnel({"w": r}, 0)["steps"][1][0], "от 20 закрытых позиций за 180 дней")
            self.assertIn("от 25 закрытых позиций за 180 дней", core.trader_fails(r, 0), "сверка — по строгим")
        self.assertNotIn("w", core.pick_traders({"w": r}, 0), "сито не ослаблено — как сверка")
        loose = {"positions": 1, "age_days": 1, "active_days": 99, "short_pct": 99, "edge_pct": 0.01, "loss_pct": 99,
                 "avgdown_part": 2, "deposits": 9, "turnover": 999, "pf": 1.1, "dsr": 1}
        with mock.patch.object(core, "SIEVE", loose):
            names = [n for n, _, _ in core.trader_rules(0, sieve=True)]
            self.assertEqual(names, ["от 1 закрытых позиций за 180 дней", "торгует от 1 дней", "торговал за последние 99 дней",
                                     "не скальпер: позиций короче 20 минут — меньше 99 %",
                                     "запас на опоздание: ход в его пользу от 0.01 % за позицию", "без ликвидаций",
                                     "убыток позиции не больше 99 % капитала",
                                     "не усредняет убытки: доливал в минус реже чем в каждой второй позиции",
                                     "пополнял счёт в убытке не больше 9 раз", "оборот не больше 999 капиталов в сутки",
                                     "профит-фактор от 1.1", "умение доказано: дефлированный Шарп от 1 %"])
            self.assertEqual([n for n, _, _ in core.trader_rules(0)], [n for n, _, _ in core.trader_rules(0, sieve=False)])
            self.assertIn("от 25 закрытых позиций за 180 дней", [n for n, _, _ in core.trader_rules(0)])

    def test_unfinished_pages_not_carried_to_next_day(self) -> None:
        """Ревизия 13.12.2026: сверка трейдера не закончилась до полуночи (или
        Hyperliquid не ответил) — на новые сутки его окно — заново от начала
        новых суток, а не дальше вчерашнего."""
        make_db(self.db, [])
        start, day = self.day, lv.core.DAY_MS
        tr = self.trader()
        tr._pick, tr.leaders = (start, {}, {}, 0), {"0xp": [1.0]}
        fills = self.positions([start - day + i * 30_000 for i in range(lv.HIST_PAGE)], hold=10_000)
        asked: list[dict] = []
        tr.hl = self.fake_hl({"0xp": fills}, asked)
        self.steps(tr, 1)
        self.assertEqual((tr._card_hl["0xp"]["day"], asked[-1]["endTime"]), (start, start - 1), "страница полная — дальше в окне")
        tr._pick = (start + day, {}, {}, 0)
        self.steps(tr, 1)
        self.assertEqual((asked[-1]["startTime"], asked[-1]["endTime"], tr._card_hl["0xp"]["day"]),
                         (start, start + day - 1, start + day), "новые сутки — окно заново")

    def state_of(self, tr: lv.Trader) -> dict:
        return tr.st["leaders"]

    def test_hyperliquid_failures_and_corrupt_file(self) -> None:
        make_db(self.db, [])
        start = self.day
        tr2 = self.trader()
        tr2._pick, tr2.leaders = (start, {}, {}, 0), {"0xf": [1.0]}
        tr2.hl = mock.Mock(side_effect=OSError("нет"))
        self.steps(tr2, lv.PROFILE_TRIES + 2)
        self.assertEqual(tr2.hl.call_count, lv.PROFILE_TRIES, "не ответил три раза — до завтра")
        with open(os.path.join(self.dir, lv.CARDS_FILE), "w", encoding="utf-8") as f:
            f.write("{порча")
        tr3 = self.trader()
        tr3._pick, tr3.leaders = (start, {}, {}, 0), {}
        tr3.cards_step()
        self.assertEqual(tr3._cards, {}, "файл испорчен — с нуля")


class AccountsTest(Base):
    """Счета друзей (правило владельца 01.12.2026): ключ — во входящем от API,
    служба сразу шифрует его в хранилище и стирает входящий; на каждый счёт —
    свой трейдер с теми же правилами, свой «Старт»/«Стоп»; ключ с правом
    вывода — нет; сбой счёта друга — пауза только ему."""

    ACC = "0a1b2c3d"
    VAULT = bytes(range(32))

    def setUp(self) -> None:
        super().setUp()
        make_db(self.db, [])
        self.picked()
        self.home = os.path.join(self.dir, "accounts", self.ACC)

    def register(self, *ids: str) -> None:
        with open(os.path.join(self.dir, "accounts.json"), "w", encoding="utf-8") as f:
            json.dump({"accounts": [{"id": i, "name": "Друг"} for i in ids]}, f)

    def inbox(self, body: object) -> str:
        os.makedirs(self.home, exist_ok=True)
        path = os.path.join(self.home, "key.inbox")
        with open(path, "w", encoding="utf-8") as f:
            f.write(body if isinstance(body, str) else json.dumps(body))
        return path

    def accounts(self, vault: bytes | None = VAULT) -> lv.Accounts:
        return lv.Accounts(self.dir, lv.Signals(self.db), vault, clock=lambda: self.now, log=self.logs.append,
                           hl=self.hl, transport=self.ex, kept=lv.Kept(self.dir, clock=lambda: self.now / 1000))

    def friend_state(self) -> dict:
        with open(os.path.join(self.home, "live", "state.json"), encoding="utf-8") as f:
            return json.load(f)

    KEY: ClassVar[dict[str, str]] = {"key": "FRIEND-KEY", "secret": "FRIEND-SECRET-private", "passphrase": "FRIEND-PASS"}

    def test_vault_seal_and_key(self) -> None:
        """Шифр хранилища: тот же ключ — то же; другой ключ, порча, обрезок —
        None; ключ хранилища — 32 байта и больше в hex, иначе None."""
        blob = lv.seal(self.VAULT, b"secret text")
        self.assertNotIn(b"secret", blob)
        self.assertEqual(lv.unseal(self.VAULT, blob), b"secret text")
        self.assertNotEqual(lv.seal(self.VAULT, b"secret text"), blob, "nonce — свой каждый раз")
        self.assertIsNone(lv.unseal(bytes(32), blob))
        self.assertIsNone(lv.unseal(self.VAULT, blob[:20] + bytes([blob[20] ^ 1]) + blob[21:]))
        self.assertIsNone(lv.unseal(self.VAULT, blob[:47]))
        self.assertEqual(lv.unseal(self.VAULT, lv.seal(self.VAULT, b"")), b"")
        long = bytes(range(256)) * 3
        self.assertEqual(lv.unseal(self.VAULT, lv.seal(self.VAULT, long)), long, "больше одного блока потока")
        self.assertEqual(lv.vault_key({lv.VAULT_ENV: "ab" * 32}), bytes([0xAB]) * 32)
        for bad in ("ab" * 31, "zz" * 32, ""):
            self.assertIsNone(lv.vault_key({lv.VAULT_ENV: bad}), bad)
        self.assertIsNone(lv.vault_key({}))

    def test_friend_key_to_vault_and_own_trading(self) -> None:
        """Ключ из входящего — в хранилище (600, зашифрован), входящий стёрт;
        трейдер друга торгует по тем же сигналам от своего капитала, когда у
        него «Старт»; «Стоп» — не входит; удалён из списка — не ведём."""
        self.register(self.ACC)
        inbox = self.inbox(self.KEY)
        acc = self.accounts()
        acc.refresh(0.0)
        self.assertFalse(os.path.exists(inbox), "входящий стёрт")
        vault = os.path.join(self.home, "key.vault")
        self.assertEqual(os.stat(vault).st_mode & 0o777, 0o600)
        with open(vault, "rb") as f:
            raw = f.read()
        self.assertNotIn(b"FRIEND", raw)
        self.assertEqual(json.loads(lv.unseal(self.VAULT, raw)), self.KEY)
        tr = acc.traders[self.ACC]
        self.assertEqual(tr.dir, os.path.join(self.home, "live"))
        self.assertTrue(any("ключ OKX друга принят" in e for e in self.friend_state()["events"]))
        self.assertFalse(any("FRIEND" in x for x in self.logs), "ключ — не в журнал")
        tr.scan_pos = PrimedScan()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        acc.step(0.0)
        self.assertEqual(self.market_orders(), [], "у друга «Стоп» — не входит")
        with open(os.path.join(self.home, "switch.json"), "w") as f:
            json.dump({"on": True}, f)
        for _ in range(3):
            self.now += MIN
            tr.last_sync = 0
            acc.step(0.0)
        [m] = self.market_orders()
        self.assertEqual((m["side"], m["sz"]), ("buy", "50"), "от его капитала: тот же расчёт, что у владельца")
        self.assertEqual(len(self.friend_state()["opens"]), 1)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "live", "state.json")), "свой счёт владельца не тронут")
        self.register()
        acc.refresh(1.0)
        self.assertEqual(acc.traders, {})

    def test_bad_inbox_no_vault_withdraw_and_retry(self) -> None:
        """Входящий испорчен — ошибка во вкладку, стёрт; нет ключа хранилища —
        ключ не сохраняется (и входящий стёрт); ключ с правом вывода — не
        берём; повтор не раньше чем через 5 минут; хранилище другим ключом —
        «не расшифровать»."""
        self.register(self.ACC)
        for body in ("{мусор", {"key": "k", "secret": "", "passphrase": "p"}, {"key": " k", "secret": "s", "passphrase": "p"},
                     {"key": "k" * 129, "secret": "s", "passphrase": "p"}, {"key": "ключ", "secret": "s", "passphrase": "p"}):
            path = self.inbox(body)
            self.accounts().refresh(0.0)
            self.assertFalse(os.path.exists(path), body)
            self.assertIn("испорчен", self.friend_state()["error"], body)
        path = self.inbox(self.KEY)
        self.accounts(vault=None).refresh(0.0)
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(os.path.join(self.home, "key.vault")))
        self.assertIn("нет AUTOTRADE_VAULT_KEY", self.friend_state()["error"])
        self.ex.perm = "read_only,withdraw,trade"
        self.inbox(self.KEY)
        acc = self.accounts()
        acc.refresh(0.0)
        self.assertEqual(acc.traders, {})
        self.assertIn("право вывода", self.friend_state()["error"])
        calls = len(self.ex.calls)
        acc.refresh(299.0)
        self.assertEqual(len(self.ex.calls), calls, "повтор — не раньше 5 минут")
        self.ex.perm = "read_only,trade"
        acc.refresh(300.0)
        self.assertIn(self.ACC, acc.traders)
        other = self.accounts(vault=bytes(32))
        other.refresh(0.0)
        self.assertEqual(other.traders, {})
        self.assertIn("не расшифровать", self.friend_state()["error"])
        os.remove(os.path.join(self.home, "key.vault"))
        self.accounts().refresh(0.0)
        self.assertIn("ключ OKX не задан", self.friend_state()["error"])

    def test_key_failures_keep_positions_and_network_retry(self) -> None:
        """Ключ не принят (порча, нет ключа хранилища, своего ключа нет) —
        ошибка во вкладку, а записи позиций, «входим», uid и опрос по кругу —
        как были (иначе с ключом снова бот не узнал бы свои позиции). OKX не
        ответил при проверке ключа (сеть, а не ключ) — ключ не стёрт, повтор
        через минуту, а не через 5."""
        self.register(self.ACC)
        live = os.path.join(self.home, "live")
        os.makedirs(live)
        op = {"coin": "BTC", "inst": "BTC-USDT-SWAP", "side": 1, "opened": 1, "px": 1.0, "size": 1.0, "notional": 1.0,
              "slot": 0, "copy": {"wallet": "0xt"}}
        kept = {"opens": [op], "uid": "777", "entering": {"cl": "wtin1"}, "scan_pos": {"0xt": {"BTC": "1"}},
                "events": ["было"]}
        with open(os.path.join(live, "state.json"), "w", encoding="utf-8") as f:
            json.dump(kept, f)
        self.inbox("{мусор")
        self.accounts().refresh(0.0)
        st = self.friend_state()
        self.assertIn("испорчен", st["error"])
        self.assertEqual({k: st[k] for k in kept if k != "events"}, {k: v for k, v in kept.items() if k != "events"},
                         "записи позиций, «входим», uid, опрос — как были")
        self.assertEqual(st["events"][0], "было")
        self.assertIn("испорчен", st["events"][-1])
        self.inbox(self.KEY)
        self.accounts(vault=None).refresh(0.0)
        self.assertEqual(self.friend_state()["opens"], [op])
        net = {"down": True}

        def transport(method: str, url: str, headers: dict, body: bytes | None) -> object:
            if net["down"]:
                raise OSError("сеть недоступна")
            return self.ex(method, url, headers, body)
        acc = lv.Accounts(self.dir, lv.Signals(self.db), self.VAULT, clock=lambda: self.now, log=self.logs.append,
                          hl=self.hl, transport=transport)
        self.ex.uid = "777"
        self.inbox(self.KEY)
        acc.refresh(0.0)
        self.assertEqual(acc.traders, {})
        self.assertIn("OKX не ответил", self.friend_state()["error"])
        self.assertTrue(os.path.exists(os.path.join(self.home, "key.next")), "сбой сети — ключ не стёрт")
        net["down"] = False
        acc.refresh(lv.ACCOUNT_NET_RETRY_SEC - 1)
        self.assertEqual(acc.traders, {})
        acc.refresh(lv.ACCOUNT_NET_RETRY_SEC)
        self.assertIn(self.ACC, acc.traders, "повтор через минуту — принят")
        self.assertFalse(os.path.exists(os.path.join(self.home, "key.next")))
        with open(os.path.join(self.home, "key.vault"), "rb") as f:
            self.assertEqual(json.loads(lv.unseal(self.VAULT, f.read())), self.KEY)
        self.assertEqual(acc.traders[self.ACC].st["opens"][0]["copy"], {"wallet": "0xt"}, "позиция — со своим трейдером")
        self.ex.perm = "read_only,withdraw,trade"
        self.register(self.ACC, "1b2c3d4e")
        other = os.path.join(self.dir, "accounts", "1b2c3d4e")
        os.makedirs(other)
        with open(os.path.join(other, "key.inbox"), "w", encoding="utf-8") as f:
            json.dump(self.KEY, f)
        acc.refresh(100.0)
        self.assertNotIn("1b2c3d4e", acc.traders)
        self.assertFalse(os.path.exists(os.path.join(other, "key.next")))
        self.assertTrue(os.path.exists(os.path.join(other, "key.vault")),
                        "прежнего ключа нет — непринятый новый остаётся ключом счёта (право вывода правят на OKX)")
        os.makedirs(os.path.join(self.dir, "live"), exist_ok=True)
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(kept, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith("OKX_")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdout"):
            self.assertIsNone(lv.owner_trader(self.dir, lv.Signals(self.db), lv.Shared(hl=self.hl)))
        st = self.state()
        self.assertIn("нет ключа OKX", st["error"])
        self.assertEqual((st["opens"], st["uid"]), ([op], "777"), "свой счёт без ключа — записи позиций не стёрты")

    def test_repeated_failures_do_not_flood_logs(self) -> None:
        """Сбой, который держится, — одна строка журнала счёта за
        EVENT_REPEAT_SEC, а не по строке на каждую сверку (50 строк журнала —
        для входов и выходов); то же — ключ, который снова и снова не
        принят; в журнал службы — не чаще раза в 10 минут на счёт; строки
        счёта друга в журнале службы — с номером счёта."""
        self.register(self.ACC)
        self.inbox(self.KEY)
        acc = self.accounts()
        acc.refresh(0.0)
        tr = acc.traders[self.ACC]
        n = len(tr.st["events"])
        for _ in range(3):
            tr.event("каталог бумаг OKX недоступен — 50001")
        tr.event("другое")
        tr.event("каталог бумаг OKX недоступен — 50001")
        self.assertEqual(tr.st["events"][n:][0][20:], "каталог бумаг OKX недоступен — 50001")
        self.assertEqual(len(tr.st["events"]) - n, 3, "повтор подряд — одной строкой; после другой — снова")
        old = lv.datetime.fromtimestamp(lv.time.time() - lv.EVENT_REPEAT_SEC - 1, lv.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        tr.st["events"][-1] = old + tr.st["events"][-1][19:]
        tr.event("каталог бумаг OKX недоступен — 50001")
        self.assertEqual(len(tr.st["events"]) - n, 4, "держится дольше 10 минут — строка снова")
        self.assertTrue(any(x.startswith(f"[AUTO-LIVE] счёт {self.ACC}: каталог") for x in self.logs), self.logs[-3:])
        before = len(self.logs)
        with mock.patch.object(tr, "hl", side_effect=OSError("сеть")):
            for _ in range(5):
                self.assertIsNone(tr._hl_state("0xt"))
        self.assertEqual(len(self.logs) - before, 1, "Hyperliquid молчит — в журнал службы раз в 10 минут")
        live = os.path.join(self.dir, "other", "live")
        for _ in range(3):
            lv.note_error(live, "ключ OKX не принят: 50113", 1)
        with open(os.path.join(live, "state.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)["events"]), 1, "ключ снова не принят — та же строка не множится")

    def test_state_written_only_when_changed_or_beat_due(self) -> None:
        """state.json — только когда что-то изменилось или сигналу жизни пора
        (SAVE_BEAT_MS): шаг раз в 5 с × 500 счетов — не 100 записей файла в
        секунду."""
        self.register(self.ACC)
        self.inbox(self.KEY)
        acc = self.accounts()
        acc.refresh(0.0)
        tr = acc.traders[self.ACC]
        with mock.patch.object(lv.os, "replace", wraps=lv.os.replace) as rep:
            tr.save()
            tr.save()
            self.assertEqual(rep.call_count, 0, "ничего не изменилось — не пишем")
            tr.st["last_skip"] = {"coin": "BTC"}
            tr.save()
            self.assertEqual(rep.call_count, 1, "изменилось — пишем")
            beat = self.friend_state()["heartbeat"]
            self.now += lv.SAVE_BEAT_MS - 1
            tr.save()
            self.assertEqual(rep.call_count, 1)
            self.now += 1
            tr.save()
            self.assertEqual(rep.call_count, 2, "сигнал жизни — не реже раза в минуту")
        self.assertEqual(self.friend_state()["heartbeat"], beat + lv.SAVE_BEAT_MS)

    def test_purge_removed_accounts(self) -> None:
        """Автоочистка счетов друзей: каталог счёта, которого нет в списке, —
        стереть (ключи — затереть), если он час не менялся; свежий — нет
        (API как раз добавляет); с позициями бота — нет (только в журнал);
        список не прочитать — ничего не стираем; у счёта из списка — обрывки
        записи (*.tmp, и входящего ключа) старше часа."""
        listed, gone, fresh, held = "0a1b2c3d", "1b2c3d4e", "2c3d4e5f", "3d4e5f60"
        self.register(listed)
        root = os.path.join(self.dir, "accounts")
        for acc in (listed, gone, fresh, held):
            os.makedirs(os.path.join(root, acc, "live"))
            for name in ("key.vault", "key.inbox.tmp"):
                with open(os.path.join(root, acc, name), "wb") as f:
                    f.write(b"secret")
        with open(os.path.join(root, held, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump({"opens": [{"inst": "BTC-USDT-SWAP"}]}, f)
        deal = json.dumps({"wallet": "0x" + "a" * 40, "pnl": 1.0, "opened": 5}) + "\n"
        with open(os.path.join(root, gone, "live", "trades.jsonl"), "w", encoding="utf-8") as f:
            f.write(deal)
        open(os.path.join(root, fresh, "live", "trades.jsonl"), "w").close()   # пустой
        acc = self.accounts()
        later = lv.time.time() + 10   # свежий каталог (только что создан) — моложе часа
        for a in (listed, gone, held):
            for top, _dirs, files in os.walk(os.path.join(root, a)):
                for n in (top, *(os.path.join(top, x) for x in files)):
                    os.utime(n, (later - lv.ORPHAN_SEC - 5, later - lv.ORPHAN_SEC - 5))
        for bad in ("{мусор", '{"accounts": "x"}', "[]"):
            with open(os.path.join(self.dir, "accounts.json"), "w", encoding="utf-8") as f:
                f.write(bad)
            acc.purge(later)
            self.assertEqual(sorted(os.listdir(root)), sorted([listed, gone, fresh, held]), f"список не прочитать — не стираем: {bad}")
        self.register(listed)
        shredded: list[str] = []
        real = lv.shred
        with mock.patch.object(lv, "shred", side_effect=lambda p: (shredded.append(p), real(p))):
            acc.purge(later)
        self.assertEqual(sorted(os.listdir(root)), sorted([listed, fresh, held]))
        self.assertIn(os.path.join(root, gone, "key.vault"), shredded, "ключ удалённого — затёрт, потом стёрт")
        hist = os.path.join(self.dir, lv.KEPT_HISTORY)
        self.assertEqual(os.listdir(hist), [f"{gone}-{int(later * 1000)}.jsonl"], "его сделки — в историю (сохранённые трейдеры)")
        with open(os.path.join(hist, os.listdir(hist)[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), deal)
        self.assertEqual(oct(os.stat(hist).st_mode & 0o777), "0o700")
        self.assertTrue(any(f"счёт {held}: нет в списке, но у бота на нём позиции" in x for x in self.logs))
        self.assertFalse(os.path.exists(os.path.join(root, listed, "key.inbox.tmp")), "обрывок входящего ключа — стёрт")
        self.assertTrue(os.path.exists(os.path.join(root, listed, "key.vault")), "ключ счёта из списка — на месте")

    def test_friend_failure_pauses_only_him_and_registry_guard(self) -> None:
        """Шаг счёта друга упал — в его журнал и пауза ему (минута), не служба;
        список: только id из 8 hex-знаков и не больше ACCOUNTS_MAX."""
        self.register(self.ACC)
        self.inbox(self.KEY)
        acc = self.accounts()
        acc.refresh(0.0)
        tr = acc.traders[self.ACC]
        calls = {"n": 0}

        def boom() -> None:
            calls["n"] += 1
            raise RuntimeError("биржа ответила мусором")
        tr.step = boom  # type: ignore[method-assign]
        acc.step(100.0)
        acc.step(159.0)
        self.assertEqual(calls["n"], 1, "пауза минуту")
        acc.step(160.0)
        self.assertEqual(calls["n"], 2)
        self.assertIn("сбой: биржа ответила мусором", self.friend_state()["events"][-1])
        with open(os.path.join(self.dir, "accounts.json"), "w", encoding="utf-8") as f:
            json.dump({"accounts": [{"id": "../../etc"}, {"id": "ABCDEF12"}, {"id": 5}, "x",
                                    *({"id": f"{i:08x}", "name": "n" * 50} for i in range(lv.ACCOUNTS_MAX + 2))]}, f)
        reg = acc.registry()
        self.assertEqual(sorted(reg), [f"{i:08x}" for i in range(lv.ACCOUNTS_MAX)])
        self.assertEqual({len(n) for n in reg.values()}, {40})
        with open(os.path.join(self.dir, "accounts.json"), "w", encoding="utf-8") as f:
            f.write("[мусор")
        self.assertEqual(acc.registry(), {})

    def test_many_friends_in_parallel_share_public_answers(self) -> None:
        """Много счетов: ключи принимаются и шаги идут параллельно (пул), сбой
        одного — пауза только ему; Hyperliquid и публичный OKX — один запрос на
        все счета (Shared), приватные запросы — у каждого свои. Главный цикл
        работу пула не ждёт: медленный счёт не держит ни свой счёт владельца,
        ни других; пока его шаг идёт — второй ему не ставим."""
        ids = [f"{i:08x}" for i in range(6)]
        self.register(*ids)
        for acc in ids:
            os.makedirs(os.path.join(self.dir, "accounts", acc), exist_ok=True)
            with open(os.path.join(self.dir, "accounts", acc, "key.inbox"), "w", encoding="utf-8") as f:
                json.dump(self.KEY, f)
        shared = lv.Shared(hl=self.hl)
        shared.ws = lv.HlWatch(mock.Mock())
        acc = lv.Accounts(self.dir, lv.Signals(self.db), self.VAULT, clock=lambda: self.now, log=self.logs.append,
                          transport=self.ex, shared=shared, workers=4)
        self.addCleanup(acc.close)
        acc.refresh(0.0)
        wait(acc)
        self.assertEqual(sorted(acc.traders), ids)
        self.assertTrue(all(t.okx.shared is shared for t in acc.traders.values()))
        self.assertTrue(all(t.hot is shared.hot and t.hl_fresh == shared.hl_fresh and t.last_trade is shared.last
                            and t.ws is shared.ws and t.hl_after == shared.hl_after for t in acc.traders.values()),
                        "трейдеры с копиями, подтверждения и последние сделки — общие на все счета")
        hl_before = len(self.hl_calls)
        seen: set[str] = set()

        def step(tr: lv.Trader, me: str) -> None:
            seen.add(threading.current_thread().name)
            tr.hl({"type": "clearinghouseState", "user": "0xt"})
            tr.okx.ticker("BTC-USDT-SWAP")
            tr.okx.equity()
            if me == ids[0]:
                raise RuntimeError("сбой одного")
        for me, tr in acc.traders.items():
            tr.step = (lambda tr=tr, me=me: step(tr, me))  # type: ignore[method-assign]
        calls = len(self.ex.calls)
        acc.step(0.0)
        wait(acc)
        self.assertEqual(len(self.hl_calls) - hl_before, 1, "позиция трейдера — один запрос на все счета")
        got = [c[1] for c in self.ex.calls[calls:]]
        self.assertEqual((got.count("/api/v5/market/ticker"), got.count("/api/v5/account/balance")), (1, 6),
                         "цена — одна на всех; капитал — у каждого свой")
        self.assertTrue(seen and all(n.startswith("friend") for n in seen), seen)
        self.assertEqual(set(acc.paused), {ids[0]})
        acc.step(1.0)
        wait(acc)
        self.assertEqual(len([c for c in self.ex.calls if c[1] == "/api/v5/account/balance"]) - got.count(
            "/api/v5/account/balance") - len([c for c in self.ex.calls[:calls] if c[1] == "/api/v5/account/balance"]), 5,
            "упавший — на паузе, остальные пять — шаг")
        gate, steps = threading.Event(), {a: 0 for a in ids}

        def slow(me: str) -> None:
            steps[me] += 1
            if me == ids[1]:
                gate.wait(5)
        for me, tr in acc.traders.items():
            tr.step = (lambda me=me: slow(me))  # type: ignore[method-assign]
        acc.step(100.0)
        for a in ids:
            if a != ids[1]:
                acc.busy[a].result()
        acc.refresh(100.0)
        acc.step(101.0)   # не ждёт медленного: вернулся, пока его шаг идёт
        self.assertFalse(acc.busy[ids[1]].done(), "медленный ещё идёт — цикл его не ждал")
        gate.set()
        wait(acc)
        self.assertEqual(steps[ids[1]], 1, "пока шаг счёта идёт — второй ему не ставим")
        self.assertEqual(steps[ids[2]], 2, "остальные — каждый круг")

    def test_shared_answers_ttl_and_single_flight(self) -> None:
        """Shared: свежий ответ — из памяти (Hyperliquid — 10 с, каталог OKX —
        10 минут, цена — 1 с), просрочен — запрос заново; прочие пути — без
        памяти; отказ помнится SHARED_ERR_SEC (не дольше срока ответа);
        одновременные одинаковые запросы — один (остальные ждут его, и его
        отказ — тоже: не повторяют по очереди тот же долгий отказ)."""
        t = {"now": 0.0}
        calls: list[dict] = []

        def hl(payload: dict) -> dict:
            calls.append(payload)
            if payload.get("boom"):
                raise OSError("сеть")
            return {"n": len(calls)}
        sh = lv.Shared(hl=hl, clock=lambda: t["now"])
        self.assertEqual(sh.hl({"user": "a"}), {"n": 1})
        self.assertEqual(sh.hl({"user": "a"}), {"n": 1})
        self.assertEqual(sh.hl({"user": "b"}), {"n": 2}, "другой запрос — свой ответ")
        t["now"] = 9.9
        self.assertEqual(sh.hl({"user": "a"}), {"n": 1})
        t["now"] = 10.0
        self.assertEqual(sh.hl({"user": "a"}), {"n": 3}, "срок вышел — заново")
        for _ in range(2):
            with self.assertRaises(OSError):
                sh.hl({"boom": 1})
        self.assertEqual(len(calls), 4, "отказ помнится — второй раз не спрашиваем")
        t["now"] = 10.0 + lv.SHARED_ERR_SEC
        with self.assertRaises(OSError):
            sh.hl({"boom": 1})
        self.assertEqual(len(calls), 5, "отказ — не дольше SHARED_ERR_SEC")
        t["now"] = 100.0
        calls.clear()
        self.assertEqual(sh.hl({"user": "a"}), {"n": 1}, "после отказа — ответ, как только он есть")
        ok = {"v": 0}

        def flaky() -> int:
            ok["v"] += 1
            if ok["v"] == 1:
                raise OSError("сеть")
            return ok["v"]
        sh.paths["/p"] = 1.0
        with self.assertRaises(OSError):
            sh.get("okx https://x/p", flaky)
        t["now"] = 101.0
        self.assertEqual(sh.get("okx https://x/p", flaky), 2, "цена (1 с) — отказ не дольше её срока")
        self.assertEqual(sh._ttl("okx https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP demo"), 1.0,
                         "демо-счёт — свой ключ памяти, тот же срок")
        self.assertEqual(sh._ttl("okx https://www.okx.com/api/v5/public/instruments?instType=SWAP"), 600.0)
        self.assertEqual(sh._ttl("okx https://eea.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP"), 1.0)
        self.assertEqual(sh._ttl("okx https://www.okx.com/api/v5/account/balance"), 0.0)
        n = {"v": 0}
        fetch = lambda: n.__setitem__("v", n["v"] + 1) or n["v"]  # noqa: E731
        self.assertEqual([sh.get("x", fetch), sh.get("x", fetch)], [1, 2], "путь без срока — каждый раз")
        gate = threading.Event()
        slow_calls = {"n": 0}

        def slow() -> str:
            slow_calls["n"] += 1
            gate.wait(2)
            return "ok"
        with ThreadPoolExecutor(4) as pool:
            futs = [pool.submit(sh.get, "hl same", slow) for _ in range(4)]
            gate.set()
            self.assertEqual([f.result() for f in futs], ["ok"] * 4)
        self.assertEqual(slow_calls["n"], 1, "одновременные одинаковые — один запрос")
        gate.clear()
        bad_calls = {"n": 0}

        def slow_bad() -> str:
            bad_calls["n"] += 1
            gate.wait(2)
            raise OSError("тайм-аут")
        with ThreadPoolExecutor(4) as pool:
            futs = [pool.submit(sh.get, "hl bad", slow_bad) for _ in range(4)]
            gate.set()
            for f in futs:
                with self.assertRaises(OSError):
                    f.result()
        self.assertEqual(bad_calls["n"], 1, "ждавшие получают его отказ, а не ждут каждый свой тайм-аут")
        one = lv.Shared(hl=hl)
        okx = lv.Okx("k", "s", "p", False, self.ex, shared=one)
        before = len(self.ex.calls)
        okx.ticker("BTC-USDT-SWAP")
        okx.ticker("BTC-USDT-SWAP")
        okx.equity()
        okx.equity()
        lv.Okx("k", "s", "p", True, self.ex, shared=one).ticker("BTC-USDT-SWAP")
        got = [c[1] for c in self.ex.calls[before:]]
        self.assertEqual(got, ["/api/v5/market/ticker", "/api/v5/account/balance", "/api/v5/account/balance",
                               "/api/v5/market/ticker"], "цена демо-счёта — не из ответа реального")

    def test_one_okx_account_one_trader(self) -> None:
        """Один счёт OKX — один трейдер: ключ счёта владельца или уже
        подключённого друга — нет (метка ордеров одна — путали бы позиции);
        новый ключ от другого счёта, когда на прежнем у бота позиции, — нет;
        ключ без привязки к IP — предупреждение; неожиданный сбой приёма —
        во вкладку друга, а не падение службы."""
        other = "1b2c3d4e"
        self.register(self.ACC, other)
        self.ex.uid, self.ex.ip = "777", "1.2.3.4"
        acc = self.accounts()
        acc.owner_uid = "777"
        self.inbox(self.KEY)
        acc.refresh(0.0)
        self.assertEqual(acc.traders, {})
        self.assertIn("уже подключён", self.friend_state()["error"])
        acc.owner_uid = "1"
        acc.refresh(300.0)
        self.assertEqual(list(acc.traders), [self.ACC])
        self.assertFalse(any("без привязки к IP" in e for e in self.friend_state()["events"]))
        os.makedirs(os.path.join(self.dir, "accounts", other), exist_ok=True)
        with open(os.path.join(self.dir, "accounts", other, "key.inbox"), "w", encoding="utf-8") as f:
            json.dump(self.KEY, f)
        acc.refresh(300.0)
        self.assertEqual(list(acc.traders), [self.ACC], "тот же счёт у второго друга — нет")
        with open(os.path.join(self.dir, "accounts", other, "live", "state.json"), encoding="utf-8") as f:
            self.assertIn("уже подключён", json.load(f)["error"])
        tr = acc.traders[self.ACC]
        tr.st["opens"] = [{"coin": "BTC", "inst": "BTC-USDT-SWAP", "side": 1, "opened": 1, "px": 1.0, "size": 1.0,
                           "notional": 1.0, "slot": 0}]
        tr.save()
        self.ex.uid, self.ex.ip = "888", ""
        vault = os.path.join(self.home, "key.vault")
        with open(vault, "rb") as f:
            was = f.read()
        self.inbox({**self.KEY, "key": "OTHER-ACCOUNT-KEY"})
        acc.refresh(301.0)
        self.assertIs(acc.traders.get(self.ACC), tr, "новый ключ не принят — прежний трейдер ведёт позиции дальше")
        with open(vault, "rb") as f:
            self.assertEqual(f.read(), was, "и прежний ключ на месте")
        self.assertFalse(os.path.exists(os.path.join(self.home, "key.next")), "непринятый новый — стёрт")
        acc.step(301.0)
        self.assertIn("новый ключ не принят: ключ — от другого счёта OKX", self.friend_state()["error"])
        self.assertIn("работает прежний", self.friend_state()["error"])
        self.assertEqual(len(self.friend_state()["opens"]), 1)
        with open(os.path.join(self.home, "live", "state.json"), encoding="utf-8") as f:
            st = json.load(f)
        st["opens"] = []
        with open(os.path.join(self.home, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)
        self.inbox(self.KEY)
        acc.refresh(302.0)
        self.assertIn(self.ACC, acc.traders, "позиций на прежнем нет — новый счёт можно")
        self.assertIsNot(acc.traders[self.ACC], tr, "принят — трейдер новый")
        self.assertEqual(acc.uids, {self.ACC: "888"})
        self.assertEqual(acc.key_error, {}, "принят — прежняя ошибка ключа снята")
        self.assertTrue(any("без привязки к IP" in e for e in self.friend_state()["events"]))
        with mock.patch.object(lv, "Trader", side_effect=RuntimeError("диск")):
            self.inbox(self.KEY)
            acc.refresh(303.0)
        self.assertIn("счёт не запущен: диск", acc.key_error[self.ACC])
        self.register()
        acc.refresh(304.0)
        self.assertEqual(acc.uids, {}, "удалён — его счёт OKX свободен")

    def test_owner_without_key_and_service_beat(self) -> None:
        """Свой ключ: нет — None и ошибка во вкладку (служба ведёт друзей, свой
        пробует снова); счёт владельца уже подключён как счёт друга — свой не
        запускаем. Сигнал жизни службы для API — service.json (600): время и
        есть ли ключ хранилища. «Старт» своего — из switch.json и без трейдера."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("OKX_")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdout"):
            self.assertIsNone(lv.owner_trader(self.dir, lv.Signals(self.db), lv.Shared(hl=self.hl)))
        self.assertIn("нет ключа OKX", self.state()["error"])
        acc = self.accounts()
        acc.uids = {self.ACC: "777"}
        self.ex.uid = "777"
        keys = {"OKX_API_KEY": "k", "OKX_API_SECRET": "s", "OKX_API_PASSPHRASE": "p"}
        with mock.patch.dict(os.environ, keys), mock.patch.object(lv, "http_transport", self.ex), mock.patch("sys.stdout"):
            self.assertIsNone(lv.owner_trader(self.dir, lv.Signals(self.db), lv.Shared(hl=self.hl), acc))
            self.assertIn("уже подключён как счёт друга", self.state()["error"])
            self.ex.uid = "1"
            shared = lv.Shared(hl=self.hl)
            tr = lv.owner_trader(self.dir, lv.Signals(self.db), shared, acc)
        self.assertIsNotNone(tr)
        self.assertIs(tr.last_trade if tr is not None else None, shared.last, "последние сделки — общие со счетами друзей")
        self.assertEqual(acc.owner_uid, "1")
        lv.write_beat(self.dir, acc)
        path = os.path.join(self.dir, "service.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, encoding="utf-8") as f:
            beat = json.load(f)
        self.assertEqual(beat["vault"], True)
        self.assertGreater(beat["at"], 0)
        lv.write_beat(self.dir, self.accounts(vault=None))
        with open(path, encoding="utf-8") as f:
            self.assertIs(json.load(f)["vault"], False, "ключа хранилища нет — API не возьмёт ключ друга (no_vault)")
        self.assertFalse(lv.Janitor(self.dir, rss=lambda: 1.0).run(None, 0.0), "без своего счёта — очистка идёт")

    def test_service_loop_runs_friends_without_waiting_and_closes_pool(self) -> None:
        """Цикл службы: свой счёт — шаг; счета друзей — refresh и step (с
        очисткой Janitor в том же шаге счёта); сигнал жизни для API; выход
        (обновился код) — пул друзей закрывается (идущая работа доделывается)."""
        self.register(self.ACC)
        self.inbox(self.KEY)
        orphan = os.path.join(self.dir, "accounts", "1b2c3d4e")
        os.makedirs(orphan)
        old = lv.time.time() - lv.ORPHAN_SEC - 60
        os.utime(orphan, (old, old))
        seen: dict[str, object] = {}
        real_step, real_close = lv.Accounts.step, lv.Accounts.close

        def step(acc: lv.Accounts, now: float, tidy: object = None) -> None:
            seen["tidy"] = tidy
            seen["traders"] = list(acc.traders)
            real_step(acc, now, tidy)  # type: ignore[arg-type]

        def close(acc: lv.Accounts) -> None:
            seen["closed"] = True
            real_close(acc)
        keys = {"OKX_API_KEY": "k", "OKX_API_SECRET": "s", "OKX_API_PASSPHRASE": "p", lv.VAULT_ENV: "ab" * 32}
        with mock.patch.dict(os.environ, keys), mock.patch.object(lv, "http_transport", self.ex), \
                mock.patch.object(lv, "hl_info", self.hl), mock.patch("sys.stdout"), \
                mock.patch.object(lv.Accounts, "step", step), mock.patch.object(lv.Accounts, "close", close), \
                mock.patch.object(lv, "code_updated", return_value=True):
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertTrue(seen.get("closed"), "выход — пул друзей закрыт")
        self.assertTrue(any("ключ OKX друга принят" in e for e in self.friend_state()["events"]),
                        "приём ключа друга (в пуле) доделан до выхода")
        self.assertTrue(callable(seen["tidy"]), "первый круг — очистка и счетов друзей")
        self.assertFalse(os.path.exists(orphan), "каталог удалённого друга — стёрт автоочисткой")
        self.assertIn("ключ OKX принят", " ".join(self.state()["events"]), "свой счёт — шаг")
        with open(os.path.join(self.dir, "service.json"), encoding="utf-8") as f:
            self.assertTrue(json.load(f)["vault"])

    def test_leaders_once_for_all_accounts(self) -> None:
        """Отбор на сутки — один на все счета: тот же отрезок — из памяти;
        отобранные и отбор по шагам — тоже (500 счетов не пересчитывают
        правила по всем кошелькам каждый)."""
        sig = lv.Signals(self.db)
        with mock.patch.object(lv.core, "pick_traders", wraps=lv.core.pick_traders) as pick, \
                mock.patch.object(lv.core, "trader_funnel", wraps=lv.core.trader_funnel) as fun:
            day = self.now // lv.core.DAY_MS * lv.core.DAY_MS
            first = sig.leaders(day)
            self.assertIs(sig.leaders(day)[0], first[0])
            self.assertEqual((pick.call_count, fun.call_count), (1, 1))
            self.assertEqual(first[0], {"0xt": first[0]["0xt"]})
            sig.leaders(day + lv.core.DAY_MS)
            self.assertEqual(pick.call_count, 2, "другие сутки — заново")
        sig = lv.Signals(self.db)
        with mock.patch.object(lv.core, "trader_results", wraps=lv.core.trader_results) as tr_res:
            first = sig.leader_results(0, 10)
            self.assertIs(sig.leader_results(0, 10), first)
            sig.leader_results(0, 11)
            self.assertEqual(tr_res.call_count, 2)
            with mock.patch.object(lv.time, "monotonic", return_value=lv.time.monotonic() + lv.LEADER_CACHE_SEC + 1):
                sig.leader_results(0, 11)
            self.assertEqual(tr_res.call_count, 3, "из памяти — не дольше LEADER_CACHE_SEC")


class KeptTest(Base):
    """Сохранённые трейдеры — только добавленные владельцем (правило
    владельца 06.12.2026: «других правил быть не должно»; прежнее «больше 3
    сделок в плюс — сохраняем сами» снято): мимо фильтров; статистика — наши
    сделки с ним по всем счетам; удалить — только владелец (kept_removed.json
    от API): после удаления считаются только новые сделки."""

    W, V = "0x" + "a" * 40, "0x" + "b" * 40

    def trade(self, home: str, wallet: str, pnl: float, opened: int) -> None:
        os.makedirs(os.path.join(home, "live"), exist_ok=True)
        with open(os.path.join(home, "live", "trades.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"wallet": wallet, "pnl": pnl, "opened": opened, "coin": "BTC"}) + "\n")

    def stamp(self, name: str, got: dict[str, int]) -> None:
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            json.dump(got, f)

    def test_kept_rows_by_account_and_manual_removal(self) -> None:
        friend = os.path.join(self.dir, "accounts", "0a1b2c3d")
        for i in range(4):
            self.trade(self.dir, self.W, 5.0, 100 + i)     # свой счёт
            self.trade(friend, self.W, 1.0, 100 + i)       # и у друга — статистика по всем счетам
            self.trade(self.dir, self.V, 5.0, 200 + i)     # 4 в плюс, но не сохранён владельцем — нет
        with open(os.path.join(self.dir, "live", "trades.jsonl"), "a", encoding="utf-8") as f:
            f.write("{мусор\n" + json.dumps({"wallet": "../x", "pnl": 9, "opened": 1}) + "\n")
        self.assertEqual(lv.kept_rows(self.dir), {}, "сами не сохраняем — только владелец")
        self.stamp("kept_added.json", {self.W: 50})
        got = lv.kept_rows(self.dir)
        self.assertEqual(list(got), [self.W], "сохранил владелец")
        self.assertEqual(got[self.W], {"wallet": self.W, "trades": 8, "wins": 8, "pnl": 24.0, "accounts": 2, "since": 100})
        self.stamp("kept_removed.json", {self.W: 102})
        self.assertEqual(lv.kept_rows(self.dir), {}, "удалён владельцем")
        self.stamp("kept_added.json", {self.W: 400})
        self.trade(self.dir, self.W, -2.0, 500)
        got = lv.kept_rows(self.dir)
        self.assertEqual((got[self.W]["trades"], got[self.W]["wins"], got[self.W]["pnl"]), (3, 2, 4.0),
                         "добавлен снова — сделки после удаления (103 свой и друга, 500)")

    def test_ban_beats_saved_and_unban(self) -> None:
        """Забаненный (kept_banned.json) — не сохранён, хоть и добавлен раньше;
        разбан (API убрал из файла) — бан не действует."""
        self.trade(self.dir, self.W, 5.0, 100)
        self.stamp("kept_added.json", {self.W: 50, self.V: 50})
        self.stamp("kept_banned.json", {self.W: 60})
        self.assertEqual(list(lv.kept_rows(self.dir)), [self.V])
        self.assertEqual(lv.banned(self.dir), {self.W})
        self.stamp("kept_banned.json", {})
        self.assertEqual(sorted(lv.kept_rows(self.dir)), [self.W, self.V])
        self.assertEqual(lv.kept_rows(self.dir)[self.W]["trades"], 1)

    def test_kept_survives_friend_removal(self) -> None:
        """Сохранённый, сделки с ним — у друга, друга удалили — статистика
        остаётся (его сделки — в kept_history, их тоже считаем); пустой файл — не переносим."""
        friend = os.path.join(self.dir, "accounts", "0a1b2c3d")
        self.stamp("kept_added.json", {self.W: 50, self.V: 50})
        for i in range(4):
            self.trade(friend, self.W, 2.0, 100 + i)
        empty = os.path.join(self.dir, "accounts", "1b2c3d4e")
        os.makedirs(os.path.join(empty, "live"))
        open(os.path.join(empty, "live", "trades.jsonl"), "w").close()   # пустой
        kept = lv.Kept(self.dir, clock=lambda: 1000.0)
        before = kept._signature()
        lv.archive_trades(self.dir, friend, "0a1b2c3d", 7.0)
        lv.archive_trades(self.dir, empty, "1b2c3d4e", 7.0)
        lv.archive_trades(self.dir, os.path.join(self.dir, "nope"), "2c3d4e5f", 7.0)
        shutil.rmtree(os.path.join(self.dir, "accounts"))
        self.assertEqual(os.listdir(os.path.join(self.dir, lv.KEPT_HISTORY)), ["0a1b2c3d-7000.jsonl"])
        with open(os.path.join(self.dir, lv.KEPT_HISTORY, "notes.txt"), "w", encoding="utf-8") as f:
            f.write("".join(json.dumps({"wallet": self.V, "pnl": 1, "opened": i}) + "\n" for i in range(5)))   # не .jsonl — не сделки
        got = lv.kept_rows(self.dir)
        self.assertEqual(got[self.W], {"wallet": self.W, "trades": 4, "wins": 4, "pnl": 8.0, "accounts": 1, "since": 100})
        self.assertEqual(got[self.V]["trades"], 0)
        self.assertNotEqual(kept._signature(), before, "история — в подписи: пересчёт")

    def test_kept_trader_bypasses_filters_and_kept_json(self) -> None:
        """Сохранённый — в трейдерах счёта, хоть фильтры его и не отобрали
        (сегодня у него нет сделок в базе); список — общий (Kept: раз в
        минуту и только когда сделки или списки владельца изменились), в kept.json — для вкладки."""
        for i in range(4):
            self.trade(self.dir, self.W, 5.0, 100 + i)
        t = {"now": 1000.0}
        kept = lv.Kept(self.dir, clock=lambda: t["now"])
        tr = self.go()
        self.save_trader(self.W)
        tr.kept = kept
        tr.step()
        self.assertIn(self.W, tr.leaders, "мимо фильтров")
        self.assertIn("0xt", tr.leaders, "сохранённый владельцем из отобранных")
        self.assertTrue(any("сохранённые трейдеры — торгуем только с ними" in e and self.W[:10] in e for e in self.state()["events"]))
        self.assertEqual(self.state()["leaders"]["kept"], 2)
        with open(os.path.join(self.dir, "kept.json"), encoding="utf-8") as f:
            self.assertEqual([r["wallet"] for r in json.load(f)["kept"]], [self.W, "0xt"])
        with mock.patch.object(lv, "kept_rows", wraps=lv.kept_rows) as rows, mock.patch.object(lv, "KEPT_SEC", 60):
            kept.get()
            t["now"] += lv.KEPT_SEC
            kept.get()
            self.assertEqual(rows.call_count, 0, "сделки не менялись — не пересчитываем")
            with open(os.path.join(self.dir, "kept_removed.json"), "w", encoding="utf-8") as f:
                json.dump({self.W: 10**15}, f)
            kept.get()
            self.assertEqual(rows.call_count, 0, "раньше минуты — из памяти")
            t["now"] += lv.KEPT_SEC
            self.assertEqual(list(kept.get()), ["0xt"], "удалённый — без него; сохранённый владельцем — на месте")
            self.assertEqual(rows.call_count, 1)
            self.stamp("kept_banned.json", {"0xt": 10**15})
            t["now"] += lv.KEPT_SEC
            self.assertEqual(kept.banned(), {"0xt"}, "бан — в подписи: пересчёт")
            self.assertEqual(rows.call_count, 2)
        self.step(tr)
        self.assertNotIn(self.W, tr.leaders, "владелец удалил — с ним не торгуем")
        self.assertNotIn("0xt", tr.leaders, "забанен — не торгуем")

    def test_new_kept_same_day_no_new_pick(self) -> None:
        """Сохранённый появился в те же сутки — в трейдерах сразу, а отбор на
        сутки не повторяется (база — раз в сутки)."""
        t = {"now": 1000.0}
        kept = lv.Kept(self.dir, clock=lambda: t["now"])
        tr = self.go()
        tr.kept = kept
        tr.step()
        self.assertNotIn(self.W, tr.leaders)
        self.save_trader(self.W)
        t["now"] += lv.KEPT_SEC
        with mock.patch.object(tr.sig, "leader_results", wraps=tr.sig.leader_results) as got:
            tr.step()
            self.assertIn(self.W, tr.leaders, "сохранённый — сразу")
            self.assertEqual(got.call_count, 0, "в те же сутки — без нового отбора")


class SignalsDbTest(Base):
    def test_service_opens_db_each_time(self) -> None:
        """База бота — только для отбора: своё соединение на каждый запрос (бот
        мог пересоздать базу; тот же отрезок — из памяти, AccountsTest)."""
        make_db(self.db, [])
        sig = lv.Signals(self.db)
        with mock.patch.object(lv.core, "open_ro", wraps=lv.core.open_ro) as opened:
            for i in range(3):
                sig.leader_results(0, self.now + i)
        self.assertEqual(opened.call_count, 3)
        self.assertFalse(hasattr(lv.Signals, "copy_poll") or hasattr(lv.Signals, "wallet_fills"),
                         "сигналы и ведение копий — только с Hyperliquid")


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_live: {r.testsRun} проверок на поддельной OKX — без сети, ключей и денег")
    sys.exit(0 if r.wasSuccessful() else 1)
