#!/usr/bin/env python3
"""Проверки копирования спота на BSC (tools/bsccopy_*.py) — без сети, ключей и денег.
Узел BSC подменён целиком (Node): блоки, остатки, обмен, очередь транзакций.
На каждое правило владельца 27.12.2026 — тест, который без него падает."""
from __future__ import annotations

import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import pwd
import queue
import re
import socket
import stat
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import bsccopy_core as core  # noqa: E402
import bsccopy_live as live  # noqa: E402

HE, HE2 = "0x" + "a1" * 20, "0x" + "a2" * 20
COIN, COIN2, COIN3 = "0x" + "c1" * 20, "0x" + "c2" * 20, "0x" + "c3" * 20
RARE, RARE2 = "0x" + "d1" * 20, "0x" + "d2" * 20                  # редкие монеты, за которые продают другие
POOL, URL = "0x" + "99" * 20, "https://node.test"
KEY = core.Key(b"\x11" * 32)
ME = KEY.address
USD, WEI = 500.0, 10**18


def must(ok: bool) -> None:
    """Подменённый контракт получил не то, что ждёт настоящий."""
    if not ok:
        raise AssertionError("вызов не по правилам контракта")


def unrlp(b: bytes) -> list[int | bytes]:
    """Поля подписанной транзакции."""
    def item(i: int) -> tuple[bytes, int, int]:
        p = b[i]
        if p < 0x80:
            return b, i, i + 1
        if p < 0xB8 or 0xC0 <= p < 0xF8:
            n = p - (0x80 if p < 0xB8 else 0xC0)
            return b, i + 1, i + 1 + n
        k = p - (0xB7 if p < 0xC0 else 0xF7)
        n = int.from_bytes(b[i + 1:i + 1 + k], "big")
        return b, i + 1 + k, i + 1 + k + n
    _, at, end = item(0)
    out: list[int | bytes] = []
    while at < end:
        _, x, y = item(at)
        out.append(b[x:y])
        at = y
    return out


class Down(BaseException):
    """Служба убита (kill -9)."""


class Node:
    """Сеть BSC в памяти за теми же запросами, что шлёт служба."""

    def __init__(self) -> None:
        self.block, self.t0 = 1000, 1_800_000_000
        self.st: dict[str, Any] = {"bnb": {ME: WEI}, "tok": {}, "ok": {}, "nonce": {ME: 0}}
        self.hist: dict[int, Any] = {}
        self.logs: list[dict[str, Any]] = []
        self.txs: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, Any]] = {}
        self.pool: dict[int, tuple[int, str, dict[str, Any]]] = {}
        self.sent: list[str] = []
        self.mined: list[dict[str, Any]] = []
        self.rate = {COIN: 1e6, COIN2: 1e6, COIN3: 1e6}      # монет за 1 BNB
        self.tax: dict[str, float] = {}
        self.names: dict[str, str] = {}                       # ответы symbol()
        self.decs: dict[str, str] = {}                        # ответы decimals(), если не 18
        self.stuck: set[str] = set()                          # не продаётся
        self.max_sell: dict[str, int] = {}
        self.broken: dict[str, str] = {}                      # остаток монеты: "revert" или "gone" (контракта нет)
        self.liar: set[str] = set()                           # allowance() всегда 0
        self.trap: set[str] = set()                           # в пробе продаётся, в сети — нет
        self.memory = 10**9                                   # сколько блоков помнят узлы
        self.portal = {COIN, COIN2, COIN3}
        self.four: dict[str, str] = {}                        # монеты four.meme: "four" — за BNB, "fourx" — за другую монету
        self.rare: dict[str, tuple[str, str, str, int]] = {}  # пул → где, монета, монета, комиссия
        self.flap: set[str] = set()                           # пулы вида v2, которые на деле — кривая Flap
        self.dust = 0                                         # осело в чужих контрактах
        self.ways: dict[str, Any] = {}                        # монета → маршрут его сделок
        self.auto, self.down, self.nologs, self.dead = True, False, False, 0
        self.calls: list[str] = []
        self.save()

    def now(self) -> float:
        return self.t0 + self.block * 0.5

    def save(self) -> None:
        self.hist[self.block] = copy.deepcopy(self.st)

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            self.block += 1
            if self.auto:
                self.mine()
            self.save()

    def bal(self, t: str, who: str) -> int:
        return int(self.st["tok"].get((t, who), 0))

    def add(self, st: Any, t: str, who: str, v: int) -> None:
        st["tok"][t, who] = st["tok"].get((t, who), 0) + v

    def lg(self, t: str, a: str, b: str, v: int) -> dict[str, Any]:
        return {"address": t, "topics": [live.T_TRANSFER, "0x" + core.word(a), "0x" + core.word(b)], "data": "0x" + core.word(v)}

    # контракты
    def run(self, st: Any, c: dict[str, Any]) -> tuple[bool, str, list[dict[str, Any]]]:
        me, to, value = c["from"], c["to"], int(c.get("value", "0x0"), 16)
        sel, args = c["data"][2:10], [int(c["data"][i:i + 64], 16) for i in range(10, len(c["data"]) // 64 * 64 + 10, 64) if c["data"][i:i + 64]]
        ad = lambda n: "0x" + f"{n:040x}"[-40:]  # noqa: E731
        s = core.selector
        if to in (live.SETTLER, live.HOLDER):
            return self.settle(st, me, to, c["data"], value)
        if to in self.rare and sel in (s("token0()"), s("token1()"), s("fee()")):
            v, a, b, fee = self.rare[to]
            if v == "v2" and sel == s("fee()"):
                return False, "0x", []
            return True, "0x" + core.word({s("token0()"): a, s("token1()"): b, s("fee()"): fee}[sel]), []
        if to == live.MULTICALL:
            return True, "0x" + core.word(st["bnb"].get(ad(args[0]), 0)), []
        if sel == s("balanceOf(address)") and to in self.broken:
            return self.broken[to] == "gone", "0x", []
        if sel == s("allowance(address,address)") and to in self.liar:
            return True, "0x" + core.word(0), []
        if sel == s("balanceOf(address)"):
            return True, "0x" + core.word(st["tok"].get((to, ad(args[0])), 0)), []
        if sel == s("symbol()") and to in self.names:
            return True, self.names[to], []
        if sel == s("decimals()"):
            return True, self.decs.get(to, "0x" + core.word(18)), []
        if sel == s("allowance(address,address)"):
            return True, "0x" + core.word(st["ok"].get((to, ad(args[0]), ad(args[1])), 0)), []
        if sel == s("approve(address,uint256)"):
            st["ok"][to, me, ad(args[0])] = args[1]
            return True, "0x" + core.word(1), []
        if sel == s("getAmountsOut(uint256,address[])"):
            return True, "0x" + core.word(32) + core.word(2) + core.word(WEI) + core.word(int(USD * WEI)), []
        if to == live.PORTAL:
            a, b, amount, least = ad(args[1]), ad(args[2]), args[3], args[4]
            coin, buying = (b, True) if int(a, 16) == 0 else (a, False)
            if coin not in self.portal:
                return False, "0x", []
        elif to in (live.FOUR, live.FOUR_HELP):
            coin, amount, least, buying = ad(args[1]), args[-2], args[-1], sel in (s("buyTokenAMAP(address,uint256,uint256)"), s("buyWithEth(uint256,address,address,uint256,uint256)"))
            if to == live.FOUR and buying:
                coin = ad(args[0])
            else:
                must(buying or sel == s("sellToken(uint256,address,uint256,uint256)" if to == live.FOUR else "sellForEth(uint256,address,uint256,uint256)"))
                must(args[0] == 0 and (not buying or ad(args[2]) == me))
            must(not buying or amount == value)
            if self.four.get(coin) != ("four" if to == live.FOUR else "fourx") or (not buying and amount % 10**9):
                return False, "0x", []
        elif to == live.V2_ROUTER and sel == "b6f9de95":
            coin, buying, amount, least = ad(args[-1]), True, value, args[0]
        elif to == live.V2_ROUTER:
            coin, buying, amount, least = ad(args[6]), False, args[0], args[1]
        else:
            return False, "0x", []
        if to == live.V2_ROUTER and (coin in self.portal or coin in self.ways or coin in self.four or args[5 if not buying else 4] != 2):
            return False, "0x", []
        keep = 1 - self.tax.get(coin, 0)
        if buying:
            out = int(amount * self.rate[coin] * keep)
            if out < least or st["bnb"].get(me, 0) < value:
                return False, "0x", []
            st["bnb"][me] -= value
            self.add(st, coin, me, out)
            return True, "0x" + core.word(out), [self.lg(coin, POOL, me, out)]
        spends = live.FOUR if to == live.FOUR_HELP else to
        if (coin in self.stuck or st["ok"].get((coin, me, spends), 0) < amount or st["tok"].get((coin, me), 0) < amount
                or amount > self.max_sell.get(coin, amount)):
            return False, "0x", []
        gross = int(amount / self.rate[coin] * (1 if to == live.FOUR else keep))
        out = int(gross * keep) * 99 // 100 if to == live.FOUR else gross      # кривая сверяет минимум до комиссии и налога
        if gross < least:
            return False, "0x", []
        st["ok"][coin, me, spends] -= amount
        self.add(st, coin, me, -amount)
        st["bnb"][me] = st["bnb"].get(me, 0) + out
        return True, "0x" + core.word(out), [self.lg(coin, me, POOL, amount), {"address": live.FOUR, "topics": [live.T_FOUR], "data": "0x" + core.word(coin) + core.word(me) + core.word(0) * 2 + core.word(gross) + core.word(0) * 3} if spends == live.FOUR
                                             else {"address": POOL, "topics": [sorted(live.T_TRADE)[0]], "data": "0x"}]

    def settle(self, st: Any, me: str, to: str, data: str, value: int) -> tuple[bool, str, list[dict[str, Any]]]:
        """0x Settler и AllowanceHolder: шаги по одному, каждый отдаёт долю остатка (1 000 000 — всё), не вышло — отмена всего."""
        s, no = core.selector, (False, "0x", [])
        w = lambda h, i: int(h[i * 64:i * 64 + 64], 16)  # noqa: E731
        ad = lambda x: f"0x{x:040x}"  # noqa: E731
        raw = lambda h, at: h[at * 2 + 64:at * 2 + 64 + 2 * int(h[at * 2:at * 2 + 64], 16)]  # noqa: E731
        may: tuple[str, int] = ("", 0)
        b = data[10:]
        if to == live.HOLDER:
            must(data[2:10] == s("exec(address,address,uint256,address,bytes)"))
            must(ad(w(b, 0)) == ad(w(b, 3)) == live.SETTLER)
            may, b = (ad(w(b, 1)), w(b, 2)), raw(b, w(b, 4))
            data, b = "0x" + b, b[8:]
        must(data[2:10] == s("execute((address,address,uint256),bytes[],bytes32)"))
        who, want, least, at = ad(w(b, 0)), ad(w(b, 1)), w(b, 2), w(b, 3)
        must(who == me)
        arr = b[at * 2 + 64:]
        steps = [raw(arr, w(arr, i)) for i in range(w(b[at * 2:], 0))]
        box: dict[str, int] = {live.ETH: value}
        logs: list[dict[str, Any]] = []
        if st["bnb"].get(me, 0) < value:
            return no
        st["bnb"][me] -= value
        for x in steps:
            y = x[8:]
            if x[:8] == s("TRANSFER_FROM(address,((address,uint256),uint256,uint256),bytes)"):
                t, v = ad(w(y, 1)), w(y, 2)
                if (t, v) != may or t in self.stuck or st["ok"].get((t, me, live.HOLDER), 0) < v or st["tok"].get((t, me), 0) < v:
                    return no
                st["ok"][t, me, live.HOLDER] -= v
                self.add(st, t, me, -v)
                box[t] = v
                logs.append(self.lg(t, me, live.SETTLER, v))
                continue
            must(x[:8] == s("BASIC(address,uint256,address,uint256,bytes)"))
            t, where, off, inner = ad(w(y, 0)), ad(w(y, 2)), w(y, 3), raw(y, w(y, 4))
            amount = box.get(t, 0) * w(y, 1) // 1_000_000
            box[t] = box.get(t, 0) - amount
            inner = inner[:off * 2] + core.word(amount) + inner[off * 2 + 64:]
            z = inner[8:]
            if where == live.WBNB:
                must(inner[:8] in (s("deposit()"), s("withdraw(uint256)")))
                out = live.WBNB if t == live.ETH else live.ETH
                box[out] = box.get(out, 0) + amount
                continue
            if where == live.PORTAL:
                v, a, o, fee, put = "portal", ad(w(z, 1)), ad(w(z, 2)), 0, w(z, 3)
            elif where == live.V2_ROUTER:
                v, a, o, fee, put = "v2", ad(w(z, 6)), ad(w(z, 7)), 0, w(z, 0)
                must(ad(w(z, 3)) == live.SETTLER)
            else:
                p = raw(z[64:], w(z, 1))
                v, a, o, fee, put = {live.SMART_ROUTER: "pcs3", live.UNI_ROUTER: "uni3"}[where], "0x" + p[:40], "0x" + p[46:], int(p[40:46], 16), w(z, 3)
                must(ad(w(z, 2)) == live.SETTLER)
            must((a, put) == (t, amount))
            pool = next((k for k, (pv, p0, p1, pf) in self.rare.items() if {p0, p1} == {a, o} and pf == fee and (pv == v or (pv == "v2" and k in self.flap and v == "portal"))
                         and not (pv == "v2" and k in self.flap and v == "v2")), None)
            if pool is None:
                return no
            rate = {live.WBNB: 1.0, live.USDT: USD, **self.rate}
            box[o] = box.get(o, 0) + int(amount / rate[a] * rate[o] * (1 - self.tax.get(o, 0) - self.tax.get(a, 0)))
            logs.append({"address": pool, "topics": [{"v2": live.T_V2, "pcs3": live.T_PCS3, "uni3": live.T_UNI3}[self.rare[pool][0]]], "data": "0x"})
        if box.get(want, 0) < least:
            return no
        if want == live.ETH:
            st["bnb"][me] += box.pop(want, 0)
        else:
            self.add(st, want, me, box[want])
            logs.append(self.lg(want, live.SETTLER, me, box.pop(want)))
        self.dust += sum(box.values())
        return True, "0x", logs

    def put(self, h: str, c: dict[str, Any], ok: bool, logs: list[dict[str, Any]], fee: int = 0) -> str:
        n = {"blockNumber": hex(self.block), "transactionIndex": hex(len([1 for r in self.receipts.values() if r["blockNumber"] == hex(self.block)])),
             "transactionHash": h}
        logs = [{**x, **n} for x in logs]
        self.logs += logs
        self.txs[h] = {"hash": h, "from": c["from"], "to": c["to"], "value": c.get("value", "0x0")}
        self.receipts[h] = {**n, "status": "0x1" if ok else "0x0", "logs": logs, "gasUsed": hex(100000), "effectiveGasPrice": hex(fee // 100000)}
        return h

    def mine(self) -> None:
        while (n := self.st["nonce"][ME]) in self.pool:
            price, h, c = self.pool.pop(n)
            self.st["nonce"][ME] = n + 1
            trial = copy.deepcopy(self.st)
            ok, _, logs = self.run(trial, c) if c["data"] != "0x" else (True, "0x", [])
            ok = ok and not (c["value"] == "0x0" and any(core.word(x) in c["data"] for x in self.trap) and c["to"] in (live.PORTAL, live.V2_ROUTER, live.HOLDER))
            if ok:
                self.st = trial
            self.st["bnb"][ME] -= 100000 * price
            self.put(h, c, ok, logs if ok else [], 100000 * price)
            self.mined.append({**c, "ok": ok, "hash": h, "nonce": n, "price": price})

    # что делает он
    def tx_of_his(self, c: dict[str, Any], logs: list[dict[str, Any]] | None = None) -> str:
        self.tick()
        h = "0x" + hashlib.sha256(f"{self.block}{len(self.txs)}".encode()).hexdigest()
        self.st["bnb"].setdefault(c["from"], 10**6 * WEI)
        ok = True
        if logs is None:
            ok, _, logs = self.run(self.st, c)
            if not ok:
                raise AssertionError("его сделка не прошла")
        self.save()
        return self.put(h, c, ok, logs)

    def curve(self, coin: str, kind: str) -> None:
        """Монета на кривой four.meme."""
        self.portal.discard(coin)
        self.four[coin] = kind

    def pair(self, coin: str = COIN, *more: tuple[str, str, str, int], quote: str = RARE, flap: bool = True) -> None:
        """Монета продаётся только за редкую quote; more — где берут саму quote, по порядку от BNB или доллара."""
        self.portal.discard(coin)
        self.rate.setdefault(quote, 50.0)
        self.rate.setdefault(RARE2, 7.0)
        self.rare["0x" + "e0" * 20] = ("pcs3", live.USDT, live.WBNB, 100)
        hops = [*more, ("v2", quote, coin, 0)]
        for i, h in enumerate(hops):
            self.rare["0x" + coin[2:22] + f"{i:020x}"] = h
        if flap:
            self.flap.add("0x" + coin[2:22] + f"{len(more):020x}")
        self.ways[coin] = live.via([*live.START[more[0][1]], *more, ("portal" if flap else "v2", quote, coin, 0)])

    def way(self, coin: str) -> dict[str, Any]:
        if coin in self.ways:
            return dict(self.ways[coin])
        if coin in self.four:
            return {"k": self.four[coin]}
        return {"k": "portal"} if coin in self.portal else {"k": "v2", "path": [live.WBNB, coin]}

    def he_buys(self, coin: str = COIN, bnb: float = 0.5, who: str = HE) -> str:
        return self.tx_of_his(live.buy_call(self.way(coin), coin, who, int(bnb * WEI), 1))

    def he_sells(self, coin: str = COIN, part: float = 1.0, who: str = HE) -> str:
        r, amount = self.way(coin), min(self.bal(coin, who), int(self.bal(coin, who) * part))
        self.st["ok"][coin, who, live.spender(r)] = amount
        return self.tx_of_his(live.sell_call(r, coin, who, amount, 0))

    def he_moves(self, coin: str = COIN, who: str = HE) -> str:
        v = self.bal(coin, who)
        self.add(self.st, coin, who, -v)
        return self.tx_of_his({"from": who, "to": coin}, [self.lg(coin, who, "0x" + "55" * 20, v),
                                                          {"address": POOL, "topics": [sorted(live.T_TRADE)[0]], "data": "0x"}])

    # узел
    def answer(self, m: str, p: list[Any]) -> Any:
        self.calls.append(m)
        if self.down or (self.nologs and m == "eth_getLogs"):
            raise core.RpcError("узел лежит")
        def at(x: str) -> dict[str, Any]:
            if x != "latest" and self.block - int(x, 16) > self.memory:
                raise core.RpcError("missing trie node")
            got: dict[str, Any] = self.st if x == "latest" else self.hist[int(x, 16)]
            return got
        if m == "eth_blockNumber":
            return hex(self.block)
        if m == "eth_gasPrice":
            return hex(10**8)
        if m == "eth_getBalance":
            return hex(at(p[1])["bnb"].get(p[0], 0))
        if m == "eth_getTransactionCount":
            return hex(self.st["nonce"][ME])
        if m == "eth_getTransactionByHash":
            return self.txs.get(p[0])
        if m == "eth_getTransactionReceipt":
            return self.receipts.get(p[0])
        if m == "eth_getBlockByNumber":
            return {"timestamp": hex(int(self.t0 + int(p[0], 16) * 0.5))}
        if m == "eth_call":
            ok, ret, _ = self.run(copy.deepcopy(at(p[1])), {"from": ME, **p[0]})
            if not ok:
                raise core.RpcRevert("execution reverted")
            return ret
        if m == "eth_simulateV1":
            st, out = copy.deepcopy(self.st), []
            for who, o in p[0]["blockStateCalls"][0].get("stateOverrides", {}).items():
                st["bnb"][who] = int(o["balance"], 16)
            for c in p[0]["blockStateCalls"][0]["calls"]:
                t = copy.deepcopy(st)
                ok, ret, logs = self.run(t, c)
                st = t if ok else st
                out.append({"status": "0x1" if ok else "0x0", "returnData": ret, "logs": logs, "gasUsed": hex(100000)})
            return [{"number": hex(self.block + 1), "calls": out}]
        if m == "eth_getLogs":
            f, a, b = p[0], int(p[0]["fromBlock"], 16), int(p[0]["toBlock"], 16)
            hits = [x for x in self.logs if a <= int(x["blockNumber"], 16) <= b and f.get("address", x["address"]) == x["address"]
                    and len(x["topics"]) == 3 and all(w is None or x["topics"][i] in w for i, w in enumerate(f["topics"]))]
            return hits
        if m == "eth_sendRawTransaction":
            f = unrlp(bytes.fromhex(p[0][2:]))
            n, price = int.from_bytes(f[0], "big"), int.from_bytes(f[1], "big")
            h = "0x" + core.keccak(bytes.fromhex(p[0][2:])).hex()
            self.sent.append(h)
            if n < self.st["nonce"][ME]:
                raise core.RpcError("nonce too low")
            if n not in self.pool or self.pool[n][0] < price:
                self.pool[n] = price, h, {"from": ME, "to": "0x" + f[3].hex(), "value": hex(int.from_bytes(f[4], "big")), "data": "0x" + f[5].hex()}
            return h
        raise AssertionError(m)


class FakeRpc(core.Rpc):
    def __init__(self, node: Node, urls: Any, clock: Any) -> None:
        super().__init__(urls, clock=clock)
        self.node = node

    def _post(self, url: str, body: bytes) -> Any:
        def one(q: dict[str, Any]) -> dict[str, Any]:
            try:
                return {"id": q["id"], "result": copy.deepcopy(self.node.answer(q["method"], q["params"]))}
            except core.RpcRevert as e:
                return {"id": q["id"], "error": {"code": 3, "message": str(e)}}
            except core.RpcError as e:
                return {"id": q["id"], "error": {"code": -1, "message": str(e)}}
        q = json.loads(body)
        return [one(x) for x in q] if isinstance(q, list) else one(q)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.n = Node()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "x.db")
        self.late = 0.0
        self.out = io.StringIO()
        r = contextlib.redirect_stdout(self.out)
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)
        self.boot()
        live.command(self.s, ["add", HE])
        live.command(self.s, ["start"])
        self.go(1)

    def clock(self) -> float:
        return self.n.now() + self.late

    def boot(self) -> None:
        """Запуск службы: память чистая, база та же."""
        self.s = live.Store(self.path)
        self.addCleanup(self.s.db.close)
        ch = live.Chain(FakeRpc(self.n, [URL], self.clock), {URL: 500}, {URL: 5000}, [URL], clock=self.clock)
        ch.logs, ch.far, ch.sender = (FakeRpc(self.n, [URL], self.clock) for _ in range(3))
        self.c = live.Copier(self.s, ch, KEY, clock=self.clock)
        self.c.adopt()

    def go(self, n: int = 12, blocks: int = 4) -> None:
        for _ in range(n):
            self.n.tick(blocks)
            self.c._poll = 0.0
            with contextlib.suppress(core.RpcError):
                self.c.step()

    def deals(self, coin: str = COIN) -> list[str]:
        return [r["state"] for r in self.s.q("SELECT state FROM deals WHERE token=? ORDER BY id", coin)]

    def why(self, coin: str = COIN) -> str:
        return str(self.s.one("SELECT reason FROM deals WHERE token=? ORDER BY id DESC", coin))

    def buys(self) -> list[dict[str, Any]]:
        return [x for x in self.n.mined if int(x["value"], 16) > 0]

    def put(self, k: str, v: str) -> None:
        live.command(self.s, ["set", k, v])


class Rules(Case):
    def test_buys_five_dollars_whatever_his_size(self) -> None:
        self.n.he_buys(bnb=0.5)
        self.go()
        self.n.he_buys(COIN2, bnb=30)
        self.go()
        self.assertEqual([int(x["value"], 16) / WEI * USD for x in self.buys()], [5.0, 5.0])
        self.assertEqual(self.deals() + self.deals(COIN2), ["OPEN", "OPEN"])

    def test_part_sold_we_sell_all_and_ignore_the_rest(self) -> None:
        self.n.he_buys()
        self.go()
        self.assertGreater(self.n.bal(COIN, ME), 0)
        self.n.he_sells(part=0.05)
        self.go()
        self.assertEqual((self.n.bal(COIN, ME), self.deals()), (0, ["CLOSED"]))
        n = len(self.n.mined)
        self.n.he_sells(part=0.5)
        self.go()
        self.n.he_sells()
        self.go()
        self.assertEqual((len(self.n.mined), self.deals()), (n, ["CLOSED"]))

    def test_buys_again_after_close(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.5)
        self.go()
        self.n.he_buys()
        self.go()
        self.assertEqual((self.deals(), len(self.buys())), (["CLOSED", "OPEN"], 2))

    def test_rebuy_while_we_still_sell(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.5)
        self.n.he_buys()
        self.go(20)
        self.assertEqual(self.deals(), ["CLOSED", "OPEN"])

    def test_holds_forever(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.rate[COIN] *= 1000
        self.late += 400 * 86400
        self.go(20)
        self.assertEqual((self.deals(), len(self.n.mined)), (["OPEN"], 2))      # покупка и разрешение

    def test_more_of_open_coin_is_not_repeated(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_buys()
        self.go()
        self.assertEqual((self.deals(), len(self.buys())), (["OPEN"], 1))

    def test_no_money_waits_and_does_not_catch_up(self) -> None:
        self.n.he_buys()
        self.go()
        kept = self.n.st["bnb"][ME]
        self.n.st["bnb"][ME] = int(0.012 * WEI)                    # 6 $: на покупку хватит, на запас — нет
        self.n.he_buys(COIN2)
        self.go()
        self.assertEqual((self.deals(COIN2), len(self.buys())), (["SKIPPED"], 1))
        self.assertIn("нет денег", self.why(COIN2))
        self.n.he_sells()                                           # продажа открытой идёт и без денег на покупки
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])
        self.n.st["bnb"][ME] = kept
        self.n.he_buys(COIN2)                                       # докупка пропущенной — не догоняем
        self.go()
        self.assertEqual(self.deals(COIN2), ["SKIPPED"])
        self.n.he_buys(COIN3)                                       # новая — снова по 5 $
        self.go()
        self.assertEqual(self.deals(COIN3), ["OPEN"])

    def test_reserve_grows_with_open_coins(self) -> None:
        self.put("gas_gwei", "5")
        one = self.c.reserve()
        self.n.he_buys()
        self.go()
        self.assertGreater(self.c.reserve(), one)

    def test_price_limit(self) -> None:
        for coin, k, want in ((COIN, 1.35, "SKIPPED"), (COIN2, 1.25, "OPEN")):
            self.n.he_buys(coin)
            self.n.rate[coin] /= k
            self.go()
            self.assertEqual(self.deals(coin), [want])
        self.assertIn("выше его цены", self.why())
        self.put("max_above_pct", "0")
        self.n.he_buys(COIN3)
        self.n.rate[COIN3] /= 3
        self.go()
        self.assertEqual(self.deals(COIN3), ["OPEN"])

    def test_least_amount_is_in_the_transaction(self) -> None:
        self.n.he_buys()
        self.go()
        least = int(self.buys()[0]["data"][10 + 64 * 4:10 + 64 * 5], 16)
        self.assertAlmostEqual(least / (0.01 * WEI * 1e6), 0.9, 3)
        self.n.he_sells()
        self.go()
        self.assertEqual(int(self.n.mined[-1]["data"][10 + 64 * 4:10 + 64 * 5], 16), 0)     # правило владельца 29.12.2026: продажа — по рынку

    def test_tax_and_honeypot_only_noted(self) -> None:
        self.n.tax[COIN] = 0.12
        self.n.stuck.add(COIN2)
        self.n.tax[COIN3] = 0.08
        for c in (COIN, COIN2, COIN3):
            self.n.he_buys(c)
            self.go()
        self.assertEqual((self.deals(), self.deals(COIN2), self.deals(COIN3)), (["OPEN"], ["OPEN"], ["OPEN"]))
        self.assertIn("налог", self.why())
        self.assertIn("пробная продажа", self.why(COIN2))
        self.assertEqual(self.why(COIN3), "")
        self.n.he_sells()
        self.go()
        self.assertIn("налог", self.why())

    def test_no_other_limits(self) -> None:
        """«Без никаких правил»: много покупок и большие потери копирование не останавливают."""
        coins = ["0x" + f"{i:02x}" * 20 for i in range(0x20, 0x20 + 14)]
        for c in coins:
            self.n.rate[c] = 1e6
            self.n.portal.add(c)
            self.n.he_buys(c)
            self.go(6)
            self.n.rate[c] *= 1000
        self.s.db.execute("UPDATE deals SET cost_usd=1000")
        self.n.he_buys()
        self.go()
        self.assertEqual((self.deals(), len(self.buys())), (["OPEN"], 15))
    def test_stop_keeps_selling(self) -> None:
        self.n.he_buys()
        self.go()
        live.command(self.s, ["stop"])
        self.n.he_buys(COIN2)
        self.go()
        self.n.he_sells()
        self.go()
        self.assertEqual((self.deals(COIN2), self.deals(), self.n.bal(COIN, ME)), (["SKIPPED"], ["CLOSED"], 0))

    def test_off_by_default(self) -> None:
        self.assertFalse(live.SETTINGS["enabled"][0])

    def test_moved_coin_waits_for_no_loss(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.rate[COIN] *= 1.5                                    # мы в минусе
        self.n.he_moves()
        self.n.t0 += 86400
        self.go(20)
        self.assertEqual((self.deals(), len(self.n.mined)), (["OPEN"], 2))
        self.n.rate[COIN] = 1e6                                     # цена входа: комиссии ещё не отбиты
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])
        self.n.rate[COIN] = 0.98e6
        self.go()
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))
        self.assertGreaterEqual(self.s.one("SELECT got_usd-cost_usd FROM deals"), 0)

    def test_moved_coin_in_profit_is_sold(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.rate[COIN] /= 2
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])                    # сам по себе плюс — не выход (правило 6)
        self.c._moved = float("inf")                                # очередная сверка цены ещё не скоро: в плюсе продаём сразу
        self.n.he_moves()
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])
        self.assertIn("перевёл", self.why())

    def test_moved_coin_price_falls_before_sale_is_mined(self) -> None:
        """Предел в самой транзакции: в убыток не продаст, даже если цена ушла по дороге."""
        self.n.he_buys()
        self.go()
        self.n.rate[COIN] *= 0.97
        self.n.he_moves()
        self.n.auto = False
        for _ in range(8):                                          # пока продажа не окажется в очереди сети
            if not self.n.pool:
                self.go(1)
        self.assertEqual((self.deals(), len(self.n.pool)), (["SELLING"], 1))
        self.n.rate[COIN] = 1.02e6                                  # минус, но в пределах проскальзывания
        self.n.auto = True
        self.go(20)
        self.assertEqual((self.n.mined[-1]["ok"], self.deals()), (False, ["OPEN"]))
        self.n.rate[COIN] = 0.9e6
        self.go(20)
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_sale_goes_through_at_any_price(self) -> None:
        """Правило владельца 29.12.2026: «продаем все сразу по стакану и все»: цена рухнула, пока продажа шла, — продаёт первая же."""
        for coin, drop in ((COIN, 1.2), (COIN2, 20.0)):
            with self.subTest(drop=drop):
                self.n.he_buys(coin)
                self.go()
                self.n.he_sells(coin, part=0.5)
                self.n.auto = False
                self.go(1)
                self.assertEqual(self.s.one("SELECT kind FROM txs WHERE state='pending'"), "sell")
                self.n.rate[coin] *= drop
                self.n.auto = True
                self.go()
                self.assertEqual((self.deals(coin), self.n.bal(coin, ME)), (["CLOSED"], 0))
                self.assertEqual([x["ok"] for x in self.n.mined], [True] * len(self.n.mined))

    def test_sale_stays_with_the_guard_for_ten_seconds(self) -> None:
        """Правило владельца 29.12.2026: «10 секунд пусть пробует»: продажа без минимальной цены не выходит к чужим ботам раньше."""
        for kind in ("buy", "sell"):
            with self.subTest(kind):
                self.n.auto = False
                _ = self.n.he_buys() if kind == "buy" else self.n.he_sells()
                self.go(1)
                t = self.s.q("SELECT * FROM txs WHERE state='pending'")[0]
                self.assertEqual(t["kind"], kind)
                got: list[tuple[int, bool]] = []
                with mock.patch.object(self.c.c, "send", side_effect=lambda raw, everywhere, t=t, got=got: got.append((int(self.clock() - t["first"]), everywhere))):
                    for _ in range(14):
                        self.late += 1
                        self.c.settle()
                self.assertGreaterEqual(len(got), 3)                             # и не молчит: повторяет каждые 3–4 секунды
                self.assertEqual([wide for _, wide in got], [kind == "buy" or at >= 10 for at, _ in got])
                self.assertTrue(got[-1][1])
                self.n.auto = True
                self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_moved_then_sold_sells_at_any_price(self) -> None:
        self.n.he_buys()
        self.go()
        left = self.n.bal(COIN, HE)
        self.n.rate[COIN] *= 1.5
        self.n.he_moves()
        self.go()
        self.n.add(self.n.st, COIN, HE, left)
        self.n.he_sells()
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_sold_while_we_exit_without_loss(self) -> None:
        self.n.he_buys()
        self.go()
        left = self.n.bal(COIN, HE)
        self.n.rate[COIN] *= 0.97
        self.n.he_moves()
        self.n.auto = False
        for _ in range(8):
            if not self.n.pool:
                self.go(1)
        self.n.rate[COIN] = 1.5e6
        self.n.add(self.n.st, COIN, HE, left)
        self.n.he_sells()
        self.go(2)
        self.n.auto = True
        self.go(20)
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))

    def test_coin_he_had_before_is_not_new(self) -> None:
        self.n.add(self.n.st, COIN, HE, 10**30)
        self.n.save()
        self.n.he_buys()
        self.go()
        self.assertEqual(self.deals(), ["SKIPPED"])
        self.assertIn("до начала", self.why())

    def test_late_signal_is_not_bought(self) -> None:
        self.n.he_buys()
        self.late += 700
        self.go()
        self.assertEqual(self.deals(), ["SKIPPED"])

    def test_sold_before_we_bought(self) -> None:
        self.n.he_buys()
        self.n.he_sells()
        self.go()
        self.assertEqual((self.deals(), self.buys()), (["CLOSED"], []))

    def test_removed_wallet(self) -> None:
        self.n.he_buys()
        self.go()
        live.command(self.s, ["remove", HE])
        self.n.he_buys(COIN2)
        self.go()
        self.n.he_sells()
        self.go()
        self.assertEqual((self.deals(), self.deals(COIN2)), (["CLOSED"], ["SKIPPED"]))

    def test_two_wallets_same_coin(self) -> None:
        live.command(self.s, ["add", HE2])
        self.go(2)
        self.n.he_buys()
        self.go()
        self.n.he_buys(who=HE2)
        self.go()
        both = self.n.bal(COIN, ME)
        self.n.he_sells()
        self.go()
        self.assertEqual(self.deals(), ["CLOSED", "OPEN"])
        self.assertAlmostEqual(self.n.bal(COIN, ME) / both, 0.5, 3)
        self.n.he_sells(who=HE2)
        self.go()
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED", "CLOSED"], 0))

    def test_plain_dex_coin(self) -> None:
        self.n.portal.discard(COIN)
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.3)
        self.go()
        self.assertEqual((self.deals(), {x["to"] for x in self.n.mined} - {COIN}), (["CLOSED"], {live.V2_ROUTER}))

    def test_moved_from_curve_to_dex_while_open(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.portal.discard(COIN)
        self.n.he_sells()
        self.go(16)
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))


class Safety(Case):
    def test_approve_is_exact(self) -> None:
        self.n.he_buys()
        self.go()
        self.assertEqual(self.n.st["ok"][COIN, ME, live.PORTAL], self.n.bal(COIN, ME))

    def test_same_trade_heard_twice(self) -> None:
        h = self.n.he_buys()
        for _ in range(3):
            self.c.bell.put((HE, h, self.n.block, 0))
        self.go()
        self.c.bell.put((HE, h, self.n.block, 0))
        self.s.db.execute("UPDATE seen SET done=0")
        self.go()
        self.assertEqual((self.deals(), len(self.buys())), (["OPEN"], 1))

    def test_killed_before_and_after_sending(self) -> None:
        for lost in (True, False):
            self.setUp()
            real = self.c.c.send

            def die(raw: str, everywhere: bool, lost: bool = lost, real: Any = real) -> None:
                if not lost:
                    real(raw, everywhere)
                raise Down
            self.n.auto = False
            self.n.he_buys()
            self.c.c.send = die     # type: ignore[method-assign]
            with self.assertRaises(Down):
                self.go()
            if not lost:                                  # пока служба лежала, покупка прошла
                self.n.auto = True
                self.n.tick(3)
            self.boot()                                   # перезапуск
            self.go(3)
            self.n.auto = True
            self.go()
            self.assertEqual((self.deals(), len(self.buys())), (["OPEN"], 1))
            self.assertEqual(len({x["nonce"] for x in self.n.mined}), len(self.n.mined))

    def test_stuck_buy_is_cancelled_with_same_nonce(self) -> None:
        self.n.auto = False
        self.n.he_buys()
        self.go(12)
        self.n.auto = True
        self.go(12)
        self.assertEqual((self.deals(), self.buys()), (["SKIPPED"], []))
        self.assertEqual((self.n.mined[0]["nonce"], self.n.mined[0]["to"], len(self.n.mined)), (0, ME, 1))

    def test_stuck_sell_is_replaced_not_doubled(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.auto = False
        self.n.he_sells()
        self.go(12)
        self.n.auto = True
        self.go()
        sells = self.n.mined[2:]
        self.assertEqual((self.deals(), len(sells)), (["CLOSED"], 1))
        self.assertGreater(sells[0]["price"], self.n.mined[0]["price"])

    def test_one_transaction_in_flight(self) -> None:
        self.n.auto = False
        self.n.he_buys()
        self.n.he_buys(COIN2)
        self.go(3)
        self.assertEqual(len(self.n.pool), 1)

    def test_wallet_used_by_hand(self) -> None:
        """Наш nonce заняла чужая транзакция: сверка с кошельком, без второй покупки."""
        self.n.auto = False
        self.n.he_buys()
        self.go(2)
        self.n.pool.clear()
        self.n.st["nonce"][ME] += 1
        self.go(20)
        self.assertEqual((self.deals(), len(self.n.pool)), (["SKIPPED"], 0))

    def test_buy_reverted_is_retried_once(self) -> None:
        self.n.auto = False
        self.n.he_buys()
        self.go(1)
        self.n.rate[COIN] /= 1.2                                    # цена ушла за 10 % проскальзывания
        self.n.auto = True
        self.go()
        self.assertEqual([x["ok"] for x in self.buys()], [False, True])
        self.assertEqual(self.deals(), ["OPEN"])

    def test_failed_sale_is_repeated_at_once(self) -> None:
        """Правило владельца 28.12.2026: «убрать паузу если продажа сорвалась»; с третьего отказа — с паузой."""
        self.n.he_buys()
        self.go()
        self.n.trap.add(COIN)                                       # в сети продажа срывается каждый раз
        self.n.he_sells()
        waits: list[float] = []
        for _ in range(60):
            was = self.s.one("SELECT COUNT(*) FROM txs WHERE kind='sell' AND state='fail'")
            with mock.patch.object(self.c, "sell"):                 # только разбор ответа сети, без новой продажи
                self.go(1)
            if self.s.one("SELECT COUNT(*) FROM txs WHERE kind='sell' AND state='fail'") > was:
                waits.append(round(self.s.one("SELECT next_try FROM deals") - self.c.clock()))
            self.go(1)
        self.assertEqual(waits[:2], [0, 0])
        self.assertGreater(waits[2], 3)

    def test_restart_catches_up_missed_sale(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.1)
        self.n.tick(9000)                                           # служба лежала больше часа
        self.boot()
        self.go(20)
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))

    def test_cursor_waits_for_logs(self) -> None:
        cur = self.s.meta("cursor")
        self.n.nologs = True
        self.n.he_buys()
        self.go(3)
        self.assertEqual(self.s.meta("cursor"), cur)
        self.n.nologs = False
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])

    def test_balance_drop_without_logs_is_a_sale(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.nologs = True
        self.n.he_sells(part=0.5)
        self.n.logs.clear()                                         # узлы продажу так и не показали
        self.n.nologs = False
        for _ in range(8):
            self.late += 30
            self.go(3)
        self.assertEqual(self.deals(), ["CLOSED"])
        self.assertIn("остаток упал", self.why())

    def test_sale_retries_until_done(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        self.n.stuck.add(COIN)
        self.go()
        self.assertEqual(self.deals(), ["SELLING"])
        self.n.stuck.clear()
        self.late += 700
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_one_broken_coin_does_not_hold_the_others(self) -> None:
        for c in (COIN, COIN2):
            self.n.he_buys(c)
            self.go()
        real = self.c.quote_sell

        def broken(d: Any, amount: int) -> Any:
            if d["token"] == COIN:
                raise core.RpcError("узлы не отвечают по этой монете")
            return real(d, amount)
        with mock.patch.object(self.c, "quote_sell", broken):
            self.n.he_sells()
            self.n.he_sells(COIN2)
            self.go()
        self.assertEqual((self.deals(), self.deals(COIN2)), (["SELLING"], ["CLOSED"]))

    def test_sells_in_parts_when_all_is_refused(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        self.n.max_sell[COIN] = self.n.bal(COIN, ME) // 3
        for _ in range(20):
            self.late += 700
            self.go(3)
        self.assertEqual(self.deals(), ["CLOSED"])
        self.assertLess(self.n.bal(COIN, ME), 0.01 * WEI * 1e6 / 99)

    def test_money_is_counted_from_the_wallet(self) -> None:
        start = self.n.st["bnb"][ME]
        self.n.tax[COIN] = 0.05
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        self.go()
        self.assertAlmostEqual(self.s.one("SELECT TOTAL(cost_usd-got_usd) FROM deals"), (start - self.n.st["bnb"][ME]) / WEI * USD, 6)

    def test_new_wallet_key(self) -> None:
        self.n.he_buys()
        self.go()
        self.s.put("me", HE2)
        self.boot()
        self.assertEqual(self.deals(), ["CLOSED"])
        self.assertIn(HE2, self.why())

    def test_node_behind_is_not_trusted(self) -> None:
        with self.assertRaises(core.RpcError):
            self.c.c.simulate(ME, [[live.bnb_call(ME)]], self.n.block + 5)

    def test_reorged_transaction_does_not_block_forever(self) -> None:
        self.c.bell.put((HE, "0x" + "ee" * 32, 1, 0))
        self.go(3)
        self.n.he_buys()
        self.s.db.execute("UPDATE seen SET tries=400")
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])

    def test_key_never_in_log_or_base(self) -> None:
        self.n.he_buys()
        self.go()
        with open(self.path, "rb") as f:
            blob = f.read() + self.out.getvalue().encode() + repr(KEY).encode()
        self.assertNotIn(("11" * 32).encode(), blob)
        self.assertNotIn(b"\x11" * 32, blob)
        with self.assertRaises(TypeError):
            copy.copy(KEY)


class RealTransactions(unittest.TestCase):
    """Настоящие транзакции кошелька владельца (BSC, декабрь 2026)."""

    WHO = "0xd0a5eff0d988997bbef7aa3f58f5c2d46513b8a6"

    def test_all(self) -> None:
        with open(os.path.join(ROOT, "tests/fixtures/bsccopy_txs.json"), encoding="utf-8") as f:
            fx = json.load(f)
        want = {"buy_portal": ["buy"], "buy_v2": ["buy"], "sell_portal": ["sell"], "sell_dex": ["sell"], "sell_v2": ["sell"],
                "sell_dex_tax": ["sell"], "transfer_tax": ["transfer"], "spam": [], "incoming_transfer": []}
        got = {k: live.classify(v["tx"], v["receipt"], self.WHO, lambda: 470.0) for k, v in fx.items()}
        self.assertEqual({k: [e["kind"] for e in v] for k, v in got.items()}, want)
        self.assertAlmostEqual(got["buy_v2"][0]["rate"] * 0.3659, 2730264, delta=1500)
        fx["buy_v2"]["receipt"]["status"] = "0x0"
        self.assertEqual(live.classify(fx["buy_v2"]["tx"], fx["buy_v2"]["receipt"], self.WHO, lambda: 470.0), [])

    def test_airdrop_paid_by_stranger_is_not_a_buy(self) -> None:
        r = {"status": "0x1", "logs": [Node().lg(COIN, POOL, HE, 841 * WEI)]}
        tx = {"from": HE2, "to": POOL, "value": hex(WEI // 100)}        # такие рассылки ему и приходят
        self.assertEqual(live.classify(tx, r, HE, lambda: 500.0), [])
        self.assertEqual(len(live.classify({**tx, "from": HE}, r, HE, lambda: 500.0)), 1)

    def test_paid_with_stable(self) -> None:
        n = Node()
        tx = {"from": HE, "to": live.SMART_ROUTER, "value": "0x0"}
        r = {"status": "0x1", "logs": [n.lg(live.USDT, HE, POOL, 100 * WEI), n.lg(COIN, POOL, HE, 4000 * WEI)]}
        e = live.classify(tx, r, HE, lambda: 500.0)
        self.assertEqual((e[0]["kind"], round(e[0]["rate"])), ("buy", 20000))
        r["logs"][0] = n.lg(COIN2, HE, POOL, 5)
        r["logs"].append({"address": POOL, "topics": [sorted(live.T_TRADE)[0]], "data": "0x"})
        self.assertEqual([(x["kind"], x["rate"]) for x in live.classify(tx, r, HE, lambda: 500.0)], [("sell", None), ("buy", None)])


class Core(unittest.TestCase):
    def test_vectors(self) -> None:
        self.assertEqual(core.keccak(b"").hex(), "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")
        for n in (135, 136, 137):        # границы блока: два слоя сборки не сходятся случайно
            self.assertEqual(len(core.keccak(b"a" * n)), 32)
        self.assertEqual(core.selector("transfer(address,uint256)"), "a9059cbb")
        self.assertEqual(live.T_TRANSFER, live.topic("Transfer(address,address,uint256)"))
        self.assertEqual(core.Key(core.key_from_phrase("Test  test test test test test test test test test test junk\n")).address,
                         "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266")
        raw, _ = core.sign_tx(core.Key(b"\x46" * 32), nonce=9, gas_price=20 * 10**9, gas=21000, to="0x" + "35" * 20, value=WEI, data="0x", chain_id=1)
        self.assertEqual(raw, "0xf86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a76400008025a0"  # EIP-155
                              "28ef61340bd939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9d8997f761aecb703304b3800ccf555c9f3dc64214b297fb1966a3b6d83")
        self.assertEqual(core.hd_key(bytes(range(16)), [2**31, 1]).hex(), "3c6cb8d0f6a264c91ea8b5030fadaa8e538b020f0a387421a12de9319dc93368")  # BIP-32

    def test_signature_is_low_s(self) -> None:
        """Сеть не берёт s из верхней половины; без проверки так вышла бы каждая вторая подпись."""
        for i in range(12):
            self.assertLessEqual(KEY.sign(bytes([i]) * 32)[1], core.N // 2)

    def test_long_data_tx(self) -> None:
        raw, _ = core.sign_tx(KEY, nonce=0, gas_price=1, gas=2, to=COIN, value=0, data="0x" + "ab" * 300)
        self.assertEqual(unrlp(bytes.fromhex(raw[2:]))[5], b"\xab" * 300)

    def test_bad_secrets(self) -> None:
        for bad in (b"", b"\0" * 32, b"\xff" * 32):
            with self.assertRaises(ValueError):
                core.Key(bad)
        with self.assertRaises(ValueError):
            core.key_from_phrase("one two three")
        for w in (-1, 1 << 256):
            with self.assertRaises(ValueError):
                core.word(w)

    def test_v3_calls(self) -> None:
        r = {"k": "v3", "path": [live.WBNB, COIN], "fees": [2500]}
        b, s = live.buy_call(r, COIN, ME, 5, 1)["data"], live.sell_call(r, COIN, ME, 7, 3)["data"]
        self.assertIn(live.WBNB[2:] + "0009c4" + COIN[2:], b)
        self.assertIn(COIN[2:] + "0009c4" + live.WBNB[2:], s)
        self.assertEqual(s[2:10], "ac9650d8")
        self.assertIn("49404b7c" + core.word(3) + core.word(ME), s)      # предел и получатель — в unwrapWETH9

    def test_rpc_falls_back_and_rests(self) -> None:
        asked: list[str] = []

        class R(core.Rpc):
            def _post(self, url: str, body: bytes) -> Any:
                asked.append(url)
                return {"error": {"code": -32005, "message": "limit exceeded"}} if url == "a" else {"result": "0x1"}
        r = R(["a", "b"], clock=lambda: 100.0)
        self.assertEqual([r.call("m", []), r.call("m", [])], ["0x1", "0x1"])
        self.assertEqual(asked, ["a", "b", "b"])
        with self.assertRaises(core.RpcRevert):
            r._unwrap({"error": {"code": 3, "message": "x"}})
        for bad in (None, {}, {"error": "no"}):
            with self.assertRaises(core.RpcError):
                r._unwrap(bad)
        with self.assertRaises(core.RpcError):
            core._dial("http://example.com", 1)
        with self.assertRaises(core.RpcError):
            live.num("0x")

    def test_rpc_over_http(self) -> None:
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)

        def serve() -> None:
            for reply in (b'{"result":"0x2a"}', b'[{"id":0,"result":"0x1"},{"id":1,"error":{"code":3,"message":"no"}}]'):
                c, _ = srv.accept()                       # соединение закрывается: второй запрос — заново
                c.recv(65536)
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(reply)).encode() + b"\r\n\r\n" + reply)
                c.close()
        threading.Thread(target=serve, daemon=True).start()
        r = core.Rpc([f"http://127.0.0.1:{srv.getsockname()[1]}/x?y=1"], 5)
        self.assertEqual(r.call("m", []), "0x2a")
        a, b = r.many([("m", []), ("m", [])])
        self.assertEqual((a, type(b)), ("0x1", core.RpcRevert))

    def test_websocket_bell(self) -> None:
        a, b = socket.socketpair()
        lg = {"topics": [live.T_TRANSFER, "0x" + core.word(POOL), "0x" + core.word(HE)], "transactionHash": "0xabc",
              "blockNumber": "0x5", "transactionIndex": "0x1"}

        def frame(op: int, d: bytes) -> bytes:
            return bytes([0x80 | op]) + (bytes([len(d)]) if len(d) < 126 else b"\x7e" + len(d).to_bytes(2, "big")) + d

        def serve() -> None:
            req = b.recv(4096).decode()
            k = re.search(r"Key: (\S+)", req)
            ok = base64.b64encode(hashlib.sha1((k[1] if k else "").encode() + core._WS_GUID.encode(), usedforsecurity=False).digest())
            b.sendall(b"HTTP/1.1 101 X\r\nSec-WebSocket-Accept: " + ok + b"\r\n\r\n" + frame(9, b"\xff")
                      + frame(1, json.dumps({"params": {"result": lg}}).encode())
                      + frame(1, json.dumps({"params": {"result": {**lg, "removed": True}}}).encode()) + frame(8, b""))
        threading.Thread(target=serve, daemon=True).start()
        q: queue.Queue[Any] = queue.Queue()
        ring = threading.Event()
        bell = live.Bell("wss://x/", lambda: [HE], q, ring, dial=lambda _u: a)
        with self.assertRaises(OSError):
            bell.session()
        self.assertEqual((q.get_nowait(), q.qsize(), ring.is_set()), ((HE, "0xabc", 5, 1), 0, True))
        with self.assertRaises(OSError):
            bell.take({"error": "x"}, [HE])
        b.close()


class Tab(Case):
    """Закрытая вкладка владельца 27.12.2026: «чтобы я добавлял кошельки и все что нужно видел»."""

    def test_snapshot_shows_everything(self) -> None:
        text = "<b>ПЕПЕ\u202e</b>".encode()
        self.n.names[COIN] = "0x" + core.word(32) + core.word(len(text)) + text.hex().ljust(64, "0")
        self.n.names[COIN2] = "0x" + b"MKR".hex().ljust(64, "0")
        self.n.he_buys()
        self.go()
        self.n.he_buys(COIN2)
        self.go()
        self.n.rate[COIN2] /= 2                                     # подорожала вдвое
        self.n.he_sells(COIN2)
        self.go()
        self.put("max_above_pct", "1")
        self.n.he_buys(COIN3)
        self.n.rate[COIN3] /= 2
        self.late += 100
        self.go(30)
        self.late += 100
        self.go(30)
        x = live.snapshot(self.s)
        self.assertEqual([(d["token"], d["sym"], d["state"]) for d in x["open"]], [(COIN, "bПЕПЕb", "OPEN")])
        self.assertEqual([(d["token"], d["sym"]) for d in x["closed"]], [(COIN2, "MKR")])
        self.assertEqual([(d["token"], d["sym"]) for d in x["skipped"]], [(COIN3, "")])
        self.assertIn("выше его цены", x["skipped"][0]["why"])
        o, c, tot = x["open"][0], x["closed"][0], x["total"]
        self.assertAlmostEqual(o["cost"], 5, delta=0.1)
        self.assertAlmostEqual(c["got"] - c["cost"], 5, delta=0.1)
        # Просьба владельца 29.12.2026: «по какой цене купили и по какой продали» — без комиссии сети.
        self.assertAlmostEqual(o["buy_px"] * 1e6, USD, delta=USD / 1000)            # монет за BNB — миллион
        self.assertAlmostEqual(o["sell_px"] * 1e6, USD, delta=USD / 1000)           # открытая: сколько дадут сейчас
        self.assertAlmostEqual(c["buy_px"] * 1e6, USD, delta=USD / 1000)
        self.assertAlmostEqual(c["sell_px"] * 1e6, 2 * USD, delta=USD / 1000)
        self.assertEqual([x["skipped"][0][k] for k in ("buy_px", "sell_px", "his_px")], [0, 0, 0])
        # Просьба владельца 30.12.2026: цена трейдера — чтобы видеть разницу с нашим входом.
        self.assertAlmostEqual(o["his_px"] * 1e6, USD, delta=USD / 1000)
        self.assertAlmostEqual(c["his_px"] * 1e6, USD, delta=USD / 1000)            # вдвое дорожало уже после
        self.assertEqual((tot["live"], tot["closed"], tot["wins"], tot["skipped"]), (1, 1, 1, 1))
        self.assertAlmostEqual(tot["closed_net"], c["got"] - c["cost"])
        self.assertAlmostEqual(tot["cost"], o["cost"] + c["cost"])
        self.assertAlmostEqual(tot["mark"], o["mark"])
        self.assertEqual((x["on"], x["me"], [(w["addr"], w["active"], w["cost"]) for w in x["leaders"]]), (True, ME, [(HE, True, tot["cost"])]))
        self.assertEqual(x["set"]["amount_usd"], {"v": 5.0, "lo": 1.0, "hi": 50.0})

        # Договор с вкладкой: тот же файл лежит в Wallet-Tracker, по нему её тесты.
        with open(os.path.join(ROOT, "tests", "fixtures", "bsccopy_tab.json"), encoding="utf-8") as f:
            sample = json.load(f)
        shape = lambda v: {k: shape(w) for k, w in v.items()} if isinstance(v, dict) else [shape(v[0])] if isinstance(v, list) else type(v)  # noqa: E731
        x.update(bnb=0.1, bnb_usd=500.0, reserve=0.005, beat=1)        # их пишет serve()
        self.assertEqual(shape(json.loads(json.dumps(x))), shape(sample))

    def test_wallets_and_their_own_totals(self) -> None:
        self.n.he_buys()
        self.go()
        self.assertEqual(live.panel(self.s, {"cmd": ["add", HE2]})["leaders"][1]["cost"], 0)     # чужой итог не приписан
        x = live.panel(self.s, {"cmd": ["remove", HE]})
        self.assertEqual([(w["addr"], w["active"], w["live"]) for w in x["leaders"]], [(HE, False, 1), (HE2, True, 0)])
        x = live.panel(self.s, {"cmd": ["remove", HE2]})
        self.assertEqual([w["addr"] for w in x["leaders"]], [HE])                                 # снятый без монет — не показываем

    def test_commands_and_limits(self) -> None:
        self.assertIs(live.panel(self.s, {"cmd": ["stop"]})["on"], False)
        self.assertIs(live.panel(self.s, {"cmd": ["start"]})["on"], True)
        self.assertEqual(live.panel(self.s, {"cmd": ["set", "amount_usd", "7"]})["set"]["amount_usd"]["v"], 7)
        for bad in (None, [], {}, {"cmd": []}, {"cmd": "start"}, {"cmd": ["set", "amount_usd", "51"]}, {"cmd": ["set", "amount_usd"]},
                    {"cmd": ["set", "enabled", "0"]}, {"cmd": ["set", "reserve_bnb", "1"]}, {"cmd": ["setkey", "/x"]}, {"cmd": ["serve"]},
                    {"cmd": ["add", "0x12"]}, {"cmd": ["add", ME]}, {"cmd": ["add", live.Z]}, {"cmd": ["add", 5]}, {"cmd": ["remove", HE2]}):
            self.assertEqual(live.panel(self.s, bad), {"ok": False, "error": "bad"}, bad)
        x = live.snapshot(self.s)
        self.assertEqual((x["on"], x["set"]["amount_usd"]["v"], [w["addr"] for w in x["leaders"]]), (True, 7, [HE]))

    def ask(self, path: str, data: bytes) -> bytes:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(5)
            c.connect(path)
            out = b""
            with contextlib.suppress(OSError):
                c.sendall(data)
                while x := c.recv(65536):
                    out += x
            return out

    def test_socket(self) -> None:
        d = os.path.dirname(self.path)
        me = pwd.getpwuid(os.getuid()).pw_name
        path = os.path.join(d, "panel.sock")
        for _ in range(2):                                          # перезапуск: старый файл сокета не мешает
            live.open_panel(self.path, {"RUNTIME_DIRECTORY": d, "BSCCOPY_PANEL_USER": me})
        for junk in (b"{\n", b"x" * 9000 + b"\n", b"\xff\n"):
            self.assertEqual(self.ask(path, junk), b"")
        got = json.loads(self.ask(path, b'{"cmd":["status"]}\n'))
        self.assertEqual((got["ok"], got["leaders"][0]["addr"]), (True, HE))
        live.Panel(self.path, path + "2", os.getuid() + 1).start()    # не пользователь API — ни ответа, ни команды
        self.assertEqual(self.ask(path + "2", b'{"cmd":["stop"]}\n'), b"")
        self.assertTrue(self.s.get("enabled"))
        live.open_panel(self.path, {"RUNTIME_DIRECTORY": d, "BSCCOPY_PANEL_USER": "нет-такого"})      # без вкладки служба живёт
        self.assertIn("без вкладки", self.out.getvalue())

    def test_name_failure_does_not_hold_the_price(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.rate[COIN] /= 2
        self.late += 100
        with mock.patch.object(self.c, "name", side_effect=core.RpcError("узел лежит")):
            self.go()
            self.late += 100
            self.go()
        self.assertAlmostEqual(live.snapshot(self.s)["open"][0]["mark"], 10, delta=0.1)

    def test_prices_in_odd_cases(self) -> None:
        """Знаки не 18, мусор вместо знаков, первая покупка не прошла, продажа по частям."""
        for coin, raw in ((COIN, "0x" + core.word(9)), (COIN2, "0x" + core.word(37)), (COIN3, "0x")):
            self.n.decs[coin] = raw
            self.n.he_buys(coin)
            self.go()
        for _ in range(4):
            self.late += 100
            self.go(4)
        px = {d["token"]: (d["buy_px"] * 1e15, d["sell_px"] * 1e15) for d in live.snapshot(self.s)["open"]}
        self.assertAlmostEqual(px[COIN][0], USD, delta=USD / 1000)
        self.assertEqual((px[COIN2], px[COIN3]), ((0, 0), (0, 0)))                  # не знаем — не выдумываем
        self.s.db.execute("INSERT INTO txs SELECT 99,wallet,deal,kind,0,dst,data,value,gas,gas_price,pre_qty,9*bnb_usd,'fail',hashes,raws,sent,first,checks FROM txs WHERE kind='buy' AND deal=1")
        self.assertAlmostEqual(live.snapshot(self.s)["open"][-1]["buy_px"] * 1e15, USD, delta=USD / 1000)      # сорвавшаяся попытка — не плата
        his = lambda: live.snapshot(self.s)["open"][-1]["his_px"] * 1e15                                       # noqa: E731
        self.assertAlmostEqual(his(), USD, delta=USD / 1000)                        # и курс — не её
        self.s.put("bnb_usd", 3 * USD)
        self.assertAlmostEqual(his(), USD, delta=USD / 1000)                        # курс дня покупки, а не сегодняшний
        self.s.db.execute("UPDATE deals SET rate=2*rate WHERE id=1")
        self.assertAlmostEqual(his(), USD / 2, delta=USD / 1000)                    # он взял вдвое дешевле нас
        self.s.db.execute("UPDATE deals SET rate=NULL WHERE id=1")
        self.assertEqual(his(), 0)                                                  # его цены не видно — не выдумываем
        self.n.he_sells()
        self.n.max_sell[COIN] = self.n.bal(COIN, ME) // 2 + 1
        for _ in range(10):
            self.late += 100
            self.go(6)
        got = next(d for d in live.snapshot(self.s)["closed"] if d["token"] == COIN)
        self.assertGreater(self.s.one("SELECT COUNT(*) FROM txs WHERE deal=1 AND kind='sell' AND state='ok'"), 1)
        self.assertAlmostEqual(got["sell_px"] * 1e15, USD, delta=USD / 50)

    def test_junk_names(self) -> None:
        for raw in (None, "0x", "0xzz", "0x" + core.word(32) + core.word(2**255), "0x" + "ff" * 32):
            self.assertEqual(live.clean_name(raw), "")
        self.assertEqual(live.clean_name("0x" + core.word(32) + core.word(50) + b"A".hex() * 50), "A" * 16)


class Owner(unittest.TestCase):
    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = d.name

    def test_settings(self) -> None:
        s = live.Store(os.path.join(self.d, "x.db"))
        self.addCleanup(s.db.close)
        self.assertEqual(s.get("amount_usd"), 5.0)
        for k, v in (("amount_usd", "500"), ("amount_usd", "nan"), ("enabled", "да"), ("нет", "1"), ("max_age_sec", "x")):
            with self.assertRaises(ValueError):
                live.command(s, ["set", k, v])
        self.assertEqual(live.command(s, ["set", "amount_usd", "7"]), "amount_usd = 7.0")
        for bad in (["add", "0x12"], ["remove", HE], [], ["купи"]):
            with self.assertRaises(ValueError):
                live.command(s, bad)
        live.command(s, ["add", HE.upper().replace("0X", "0x")])
        self.assertEqual(s.leaders(), [HE])
        self.assertIn(HE, live.command(s, ["status"]))

    def test_key_file(self) -> None:
        path = os.path.join(self.d, "wallet_key")
        phrase = "test test test test test test test test test test test junk"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                live.set_key(path, lambda _p: phrase, lambda _p: "нет")
            self.assertEqual(os.listdir(self.d), [])
            addr = live.set_key(path, lambda _p: phrase, lambda _p: "да")
            with self.assertRaises(SystemExit):
                live.set_key(path, lambda _p: "0x" + "22" * 32, lambda _p: "нет")
            with self.assertRaises(SystemExit) as e:
                live.set_key(path, lambda _p: "секрет " * 5, lambda _p: "да")
        self.assertNotIn("секрет", str(e.exception))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, encoding="ascii") as f:
            saved = f.read()
        self.assertNotIn("junk", saved)                                  # на диске — ключ одного адреса, не фраза
        self.assertNotIn(saved.strip(), out.getvalue())
        key = live.load_key({"CREDENTIALS_DIRECTORY": self.d})
        self.assertEqual(key and key.address, addr)
        self.assertIsNone(live.load_key({}))
        with open(path, "w", encoding="ascii") as f:
            f.write("мусор".encode().hex())
        self.assertIsNone(live.load_key({"CREDENTIALS_DIRECTORY": self.d}))

    def test_second_own_wallet(self) -> None:
        """Просьба владельца 28.12.2026: второй свой кошелёк повторяет за теми же; ключ у каждого свой."""
        one, two = os.path.join(self.d, "wallet_key"), os.path.join(self.d, "wallet_key-2")
        with contextlib.redirect_stdout(io.StringIO()):
            live.set_key(one, lambda _p: "11" * 32, lambda _p: "да")
            with self.assertRaisesRegex(SystemExit, "уже торгует"):              # тот же ключ в двух службах — спор за номера транзакций
                live.set_key(two, lambda _p: "0x" + "11" * 32, lambda _p: "да")
            self.assertEqual(os.listdir(self.d), ["wallet_key"])
            live.set_key(two, lambda _p: "22" * 32, lambda _p: "да")
            live.set_key(two, lambda _p: "22" * 32, lambda _p: "да")            # тот же ключ на своё место — можно
            with open(os.path.join(self.d, "tmpabc"), "w", encoding="ascii") as f:
                f.write("33" * 32)                                              # недописанный файл — не кошелёк
            live.set_key(one, lambda _p: "33" * 32, lambda _p: "да")
            with self.assertRaisesRegex(SystemExit, "уже торгует"):
                live.set_key(one, lambda _p: "22" * 32, lambda _p: "да")
        src = os.path.join(self.d, "1.db")
        a, b = live.Store(src), live.Store(":memory:")
        self.assertIn("никем", live.like(b, src))
        a.db.execute("INSERT INTO leaders VALUES(?,1,0)", (HE2,))
        with mock.patch.object(live.Store, "own", return_value={HE2}):           # среди трейдеров первого — свой же кошелёк: без него
            self.assertIn("никем", live.like(b, src))
        for c in (["add", HE], ["add", HE2], ["remove", HE2], ["start"], ["set", "amount_usd", "7"]):
            live.command(a, c)
        self.assertIn(HE, live.like(b, src))
        self.assertEqual((b.leaders(), b.get("amount_usd"), b.get("enabled")), ([HE], 7.0, False))      # включает владелец сам
        live.command(a, ["add", HE2])
        live.command(a, ["set", "amount_usd", "9"])
        live.like(b, src)                                                        # повторная установка ключа своих настроек не трогает
        self.assertEqual((b.leaders(), b.get("amount_usd")), ([HE], 7.0))
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": self.d}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(live.main(["like", src]), 0)
        self.assertIn(HE2, out.getvalue())

    def test_no_key_no_network(self) -> None:
        with mock.patch.object(live.time, "sleep", side_effect=Down), mock.patch.object(core, "_dial", side_effect=AssertionError), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(Down):
            live.serve(os.path.join(self.d, "x.db"), {})

    def test_separate_from_autotrade_and_bot(self) -> None:
        for name in ("tools/bsccopy_live.py", "tools/bsccopy_core.py", "deploy/whale-bsccopy.service", "tools/bsccopy-install.sh"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = f.read()
            for bad in ("import autotrade", "autotrade_data", "whale-autotrade.env", "BOT_TOKEN", "OKX_API", "hyperliquid.db"):
                self.assertNotIn(bad, text, name)
        with open(os.path.join(ROOT, "chains.cpp"), encoding="utf-8") as f:
            bot = f.read()
        for u in (*live.SIM_URLS, *live.LOG_URLS):                       # лимиты узлов бота не занимаем
            self.assertNotIn(f'"{u}"', bot)


if __name__ == "__main__":
    unittest.main()
