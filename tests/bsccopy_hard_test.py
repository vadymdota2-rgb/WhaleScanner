#!/usr/bin/env python3
"""Копирование спота на BSC: ревизия 27.12.2026 до уровня карточки халвинга.

Враждебные монеты и узлы, мусор на входе, случайные сценарии с проверкой денег до
цента и правила самого кода. Сеть подменена (tests/bsccopy_test.py: Node)."""
from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import io
import itertools
import json
import os
import queue
import random
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator
from typing import Any
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "tests"), os.path.join(ROOT, "tools")]
import bsccopy_core as core  # noqa: E402
import bsccopy_live as live  # noqa: E402
from bsccopy_test import (  # noqa: E402
    COIN,
    COIN2,
    COIN3,
    HE,
    HE2,
    KEY,
    ME,
    POOL,
    RARE,
    RARE2,
    URL,
    USD,
    WEI,
    Case,
    Down,
    FakeRpc,
    Node,
)

WORK = ("tools/bsccopy_live.py", "tools/bsccopy_core.py")


class HostileCoins(Case):
    """Монету пишет кто угодно: одна сломанная не должна держать остальные."""

    def open_two(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_buys(COIN2)
        self.go()
        self.assertEqual(self.deals() + self.deals(COIN2), ["OPEN", "OPEN"])

    def test_balance_breaks_right_after_we_bought(self) -> None:
        for how in ("revert", "gone"):
            with self.subTest(how):
                coin = {"revert": COIN, "gone": COIN2}[how]
                self.n.he_buys(coin)
                self.n.auto = False
                self.go(2)
                self.n.broken[coin] = how
                self.n.auto = True
                self.go()
                self.assertEqual(self.deals(coin), ["CLOSED"])
                self.assertIn("сломан", self.why(coin))
        self.n.he_buys(COIN3)
        self.go()
        self.n.he_sells(COIN3)
        self.go()
        self.assertEqual(self.deals(COIN3), ["CLOSED"])
        self.assertAlmostEqual(self.s.one("SELECT TOTAL(cost_usd) FROM deals WHERE token<>?", COIN3), 10, delta=0.1)

    def test_balance_breaks_while_selling(self) -> None:
        self.open_two()
        self.n.he_sells()
        self.n.auto = False
        self.go(2)
        self.n.broken[COIN] = "revert"
        self.n.auto = True
        self.n.he_sells(COIN2)
        self.go()
        self.assertEqual(self.deals() + self.deals(COIN2), ["CLOSED", "CLOSED"])

    def test_balance_broken_before_sale_does_not_hold_others(self) -> None:
        self.open_two()
        self.n.broken[COIN] = "gone"
        self.n.he_sells(COIN2)
        self.go()
        self.assertEqual(self.deals(COIN2), ["CLOSED"])

    def test_balance_broken_before_approve(self) -> None:
        self.n.he_buys()
        with mock.patch.object(self.c, "approve", side_effect=core.RpcRevert("нет")):
            self.go(20)
        self.n.he_buys(COIN2)
        self.go()
        self.assertEqual(self.deals() + self.deals(COIN2), ["OPEN", "OPEN"])

    def test_his_balance_unreadable_is_not_a_stop(self) -> None:
        self.n.broken[COIN] = "revert"
        self.n.he_buys(COIN2)
        self.n.he_buys()
        self.go()
        self.assertEqual(self.deals(COIN2), ["OPEN"])
        self.assertEqual(self.deals(), ["SKIPPED"])                    # остаток не читается — и сколько купим, не узнать

    def test_liar_about_allowance_is_not_paid_forever(self) -> None:
        self.n.liar.add(COIN)
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        self.go(40)
        self.assertEqual(self.deals(), ["CLOSED"])
        n = self.s.one("SELECT COUNT(*) FROM txs WHERE kind='approve'")
        self.assertLessEqual(n, live.APPROVES)

    def test_trap_in_the_network_costs_little(self) -> None:
        self.n.trap.add(COIN)                                           # проба проходит, настоящая продажа — нет
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        for _ in range(24):                                              # сутки
            self.late += 3600
            self.go(6)
        fails = self.s.one("SELECT COUNT(*) FROM txs WHERE kind='sell' AND state='fail'")
        self.assertGreaterEqual(fails, 6)                                # не бросаем
        self.assertLessEqual(fails, 16)                                  # но и BNB остальных монет не жжём
        self.n.trap.clear()
        self.late += 22000
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_buy_trouble_does_not_hold_other_buys_or_sales(self) -> None:
        real = self.c.find_buy

        def find(groups: Any, token: str, value: int, block: int) -> Any:
            if token == COIN:
                raise core.RpcError("узлы думают вечно")
            return real(groups, token, value, block)
        with mock.patch.object(self.c, "find_buy", side_effect=find) as f:
            self.n.he_buys()
            self.n.he_buys(COIN2)
            self.go(30, blocks=1)
            self.assertEqual(self.deals(COIN2), ["OPEN"])
            tries = sum(c.args[1] == COIN for c in f.call_args_list)
            self.assertLess(tries, 8)                                    # паузы растут
        self.late += 60
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])                         # отказ сети — не отказ от покупки
        self.assertEqual(self.c._bad.get(1), 5 if tries == 5 else tries)

    def test_network_trouble_does_not_spend_tries(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        with mock.patch.object(self.c, "quote_sell", side_effect=core.RpcError("узлы молчат")):
            self.go(10)
        self.assertEqual(self.s.one("SELECT tries FROM deals"), 0)
        self.late += 60
        self.go()
        self.assertEqual((self.deals(), self.c._bad), (["CLOSED"], {}))

    def test_gas_has_room_for_a_coin_that_dumps_its_tax(self) -> None:
        """Живой случай 28.12.2026: проба 351 924 газа, через блок монета распродавала налог внутри нашей продажи — нужно 642 773."""
        self.n.he_buys()
        self.go()
        self.n.he_sells()
        self.go()
        for kind in ("buy", "sell"):
            self.assertGreater(self.s.one("SELECT gas FROM txs WHERE kind=?", kind) / 100000, 642773 / 351924 * 1.3, kind)

    def test_own_wallet_is_never_a_trader(self) -> None:
        """Два своих кошелька друг за другом покупали бы каждую монету по второму разу."""
        with tempfile.TemporaryDirectory() as d:
            for n, who in (("", ME), ("-2", HE2), ("-3", None)):
                os.mkdir(os.path.join(d, "whale-bsccopy" + n))
                x = live.Store(os.path.join(d, "whale-bsccopy" + n, "bsccopy.db"))
                if who:
                    x.put("me", who)
            os.mkdir(os.path.join(d, "whale-bsccopy-4"))
            with open(os.path.join(d, "whale-bsccopy-4", "bsccopy.db"), "wb") as f:
                f.write(b"junk" * 1000)                                  # битая соседняя база своей службе не мешает
            one = live.Store(os.path.join(d, "whale-bsccopy", "bsccopy.db"))
            self.assertEqual(one.own(), {ME, HE2})
            for a in (ME, HE2):
                with self.assertRaises(ValueError):
                    live.command(one, ["add", a])
            live.command(one, ["add", HE])
        with mock.patch.object(self.s, "own", return_value={HE}):       # трейдера уже копировали, а потом его ключ ввели вторым кошельком
            self.n.he_buys()
            self.go()
        self.assertEqual((self.deals(), self.why()), (["SKIPPED"], "это свой же кошелёк"))

    def test_gas_burner_fits_the_network_limit(self) -> None:
        self.c.submit(1, "sell", live.approve_call(COIN, ME, POOL, 1), 10**9, 0)
        self.assertEqual(self.s.one("SELECT gas FROM txs"), live.GAS_LIMIT)
        self.assertLess(live.GAS_LIMIT, 2**24)


class Recovery(Case):
    def test_unreadable_transaction_does_not_stop_sales(self) -> None:
        self.n.he_buys(COIN2)
        self.go()
        live.command(self.s, ["add", HE2])
        self.n.he_buys(who=HE2)
        h = next(reversed(self.n.txs))
        self.n.receipts[h] = {**self.n.receipts[h], "logs": [{"topics": 5}]}
        self.n.he_sells(COIN2)
        self.go()
        self.assertEqual(self.deals(COIN2), ["CLOSED"])
        self.assertEqual(self.deals(), [])
        self.go(300, blocks=0)
        self.assertEqual(self.s.one("SELECT done FROM seen WHERE tx=?", h), 1)      # и вечно её не ждём

    def test_one_leaders_network_trouble_does_not_stop_others(self) -> None:
        self.n.he_buys(COIN2)
        self.go()
        live.command(self.s, ["add", HE2])
        real = self.c.read
        with mock.patch.object(self.c, "read", side_effect=lambda r: real(r) if r["leader"] == HE else self.fail_net()):
            self.n.he_buys(who=HE2)
            self.n.he_sells(COIN2)
            self.go()
        self.assertEqual(self.deals(COIN2), ["CLOSED"])
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])

    @staticmethod
    def fail_net() -> None:
        raise core.RpcError("узлы не помнят")

    def test_long_outage_with_transaction_in_flight(self) -> None:
        """Служба лежала, прошлых остатков узлы уже не помнят: сделка всё равно закрывается, сумма — верная."""
        self.n.he_buys()
        self.go()
        self.n.rate[COIN] /= 2
        self.n.he_sells()
        with mock.patch.object(self.c, "settle", side_effect=Down), contextlib.suppress(Down):
            self.go()
        self.assertEqual(self.s.one("SELECT COUNT(*) FROM txs WHERE state='pending'"), 0)
        self.c.sell(self.s.q("SELECT * FROM deals")[0])
        self.n.tick(200)
        self.n.memory = 128
        self.boot()
        self.go(2)
        self.assertEqual(self.deals(), ["SELLING"])                      # сначала ждём узел, который помнит
        self.late += live.HIST_SEC + 1
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])
        self.assertAlmostEqual(self.s.one("SELECT got_usd FROM deals"), 10, delta=0.1)

    def test_transaction_is_final_only_two_blocks_deep(self) -> None:
        self.n.he_buys()
        self.go(1, blocks=1)
        while not self.n.mined:
            self.n.tick()
        self.c.step()
        self.assertEqual(self.deals(), ["BUYING"])
        self.n.tick(live.CONFIRM)
        self.c.step()
        self.assertEqual(self.deals(), ["OPEN"])

    def test_no_bnb_for_fee_does_not_raise_the_price(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.auto = False
        self.n.he_sells()
        self.go(3)
        self.n.st["bnb"][ME] = 1000
        for _ in range(20):
            self.late += 16
            self.go(1)
        self.assertEqual(self.s.one("SELECT gas_price FROM txs WHERE state='pending'"), self.c.gas_price())
        self.assertIn("пополните кошелёк", self.out.getvalue())
        self.n.st["bnb"][ME] = WEI
        self.n.auto = True
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_lagging_node_after_our_transaction(self) -> None:
        self.n.he_buys()
        self.go()
        self.assertGreater(self.c.c.floor, 0)
        self.c.c.floor = self.n.block + 100
        for ask in (lambda: self.c.c.balance(COIN, ME), lambda: self.c.c.bnb(ME), lambda: self.c.c.nonce(ME),
                    lambda: self.c.c.simulate(ME, [[live.bal_call(COIN, ME)]], 0)):
            with self.assertRaisesRegex(core.RpcError, "отстал"):
                ask()

    def test_outage_after_buy(self) -> None:
        self.n.he_buys()
        self.go(1, blocks=1)
        self.n.tick(200)
        self.n.memory = 128
        self.late += live.HIST_SEC + 1
        self.boot()
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])
        self.assertEqual(int(self.s.one("SELECT qty FROM deals")), self.n.bal(COIN, ME))
        self.assertAlmostEqual(self.s.one("SELECT cost_usd FROM deals"), 5, delta=0.1)

    def test_two_transactions_of_a_stuck_leader_keep_order(self) -> None:
        self.n.he_buys()
        self.n.he_sells()
        with mock.patch.object(self.c, "read", side_effect=core.RpcError("нет")) as r:
            self.c.poll()
            r.reset_mock()
            self.c.digest()
        self.assertEqual(r.call_count, 1)
        self.go()
        self.assertEqual(self.n.bal(COIN, ME), 0)

    def test_sale_heard_before_the_buy(self) -> None:
        """WebSocket принёс продажу раньше покупки (узел отдал блоки не по порядку): не покупаем."""
        buy, sell = self.n.he_buys(), self.n.he_sells()
        at = {h: int(self.n.receipts[h]["blockNumber"], 16) for h in (buy, sell)}
        self.c.enqueue([(HE, sell, at[sell], 0)])
        self.c.digest()
        self.c.enqueue([(HE, buy, at[buy], 0)])
        self.c.digest()
        self.assertEqual((self.deals(), self.why()), (["SKIPPED"], "он уже продаёт"))

    def test_new_buy_waits_for_the_old_sale(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.5)
        self.n.stuck.add(COIN)
        self.go(3)
        self.n.he_buys()
        self.go(3)
        self.assertEqual(self.deals(), ["SELLING", "BUYING"])
        self.n.stuck.clear()
        self.late += 60
        self.go()
        self.assertEqual(self.deals(), ["CLOSED", "OPEN"])

    def test_balance_of_our_block_is_waited_for(self) -> None:
        self.n.he_buys()
        self.go(1, blocks=1)
        real = self.c.c.balance
        with mock.patch.object(self.c.c, "balance", side_effect=lambda t, w, b=None: self.fail_net() if b else real(t, w)):
            self.go(5)
            self.assertEqual(self.deals(), ["BUYING"])
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])

    def test_lost_sale_is_tried_again(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.auto = False
        self.n.he_sells()
        self.go(2)
        self.c.lost(self.s.q("SELECT * FROM txs WHERE state='pending'")[0])
        self.assertEqual(self.deals(), ["SELLING"])
        self.n.pool.clear()
        self.s.db.execute("DELETE FROM txs WHERE state='lost'")              # номер в подменённой сети никто не занял
        self.n.auto = True
        self.late += 10
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_refusal_of_a_node_is_logged(self) -> None:
        with mock.patch.object(self.c.c.sender, "at", side_effect=[core.RpcError("insufficient funds"), core.RpcError("already known")]):
            self.c.c.send("0x", everywhere=False)
            self.c.c.send("0x", everywhere=False)
        self.assertEqual(self.out.getvalue().count("не принял"), 1)

    def test_nonce_behind_ours(self) -> None:
        self.n.he_buys()
        self.go()
        with mock.patch.object(self.c.c, "account", return_value=(0, WEI)), self.assertRaisesRegex(core.RpcError, "старый nonce"):
            self.c.submit(1, "sell", live.approve_call(COIN, ME, POOL, 1), 1, 0)

    def test_receipt_seen_only_by_a_far_node(self) -> None:
        """Номер занят, свой узел чека не даёт: спросили все — чек нашёлся, сделка учтена, а не потеряна."""
        self.n.he_buys()
        self.go(1, blocks=1)
        self.n.tick(4)
        real = self.c.c.receipt
        with mock.patch.object(self.c.c, "receipt", side_effect=lambda h, everywhere=False: real(h) if everywhere else None):
            self.go(12)
            self.late += 30
            self.go(3)
        self.assertEqual(self.deals(), ["OPEN"])
        self.assertAlmostEqual(self.s.one("SELECT cost_usd FROM deals"), 5, delta=0.1)

    def test_lost_buy_that_did_arrive(self) -> None:
        self.n.he_buys()
        self.n.auto = False
        self.go(2)
        t = self.s.q("SELECT * FROM txs")[0]
        self.n.add(self.n.st, COIN, ME, 777)
        self.c.lost(t)
        self.assertEqual((self.deals(), self.s.one("SELECT qty FROM deals"), self.s.one("SELECT cost_usd FROM deals")), (["OPEN"], "777", 5.0))

    def test_second_move_while_selling_changes_nothing(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.5)
        self.n.auto = False
        self.go(3)
        self.n.he_moves()
        self.go(3)
        self.assertEqual([tuple(r) for r in self.s.q("SELECT state,moved FROM deals")], [("SELLING", 0)])
        self.n.auto = True
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_moved_coin_trouble(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_moves()
        self.go(2)
        self.n.broken[COIN] = "revert"
        self.c.moved()
        self.assertEqual(self.deals(), ["OPEN"])
        self.assertIn("reverted", self.out.getvalue())

    def test_sale_through_another_venue(self) -> None:
        """Прежний маршрут умер, на новом два пути: берём тот, где дадут больше."""
        self.n.portal.discard(COIN)
        self.n.he_buys()
        self.go()
        d = dict(self.s.q("SELECT * FROM deals")[0])
        d["route"] = None
        r = self.c.quote_sell(d, self.n.bal(COIN, ME))  # type: ignore[arg-type]
        self.assertEqual(r and r[0]["k"], "v2")
        rows = [[{"status": "0x1", "returnData": hex(v), "gasUsed": "0x1"} for v in (0, 0, 0, out)] for out in (5, 9, 7)]
        with mock.patch.object(live, "routes", return_value=[[{"k": "v2", "path": [live.WBNB, x]} for x in (COIN, COIN2, COIN3)]]), \
                mock.patch.object(self.c.c, "simulate", return_value=rows):
            r = self.c.quote_sell(d, 5)  # type: ignore[arg-type]
        self.assertEqual(r and (r[0]["path"][1], r[1]), (COIN2, 9))
        rows = [[{"status": "0x1", "returnData": hex(v), "gasUsed": "0x1"} for v in (1, 0, out)] for out in (5, 9, 7)]
        with mock.patch.object(live, "routes", return_value=[[{"k": "v2", "path": [live.WBNB, x]} for x in (COIN, COIN2, COIN3)]]), \
                mock.patch.object(self.c.c, "simulate", return_value=rows):
            b = self.c.find_buy(live.routes(COIN), COIN, 5, 1)
        self.assertEqual(b and (b[0]["path"][1], b[1]), (COIN2, 8))

    def test_status_text(self) -> None:
        self.n.he_buys()
        self.go()
        text = live.command(self.s, ["status"])
        self.assertIn(COIN + " OPEN −5.0", text)
        self.assertIn("открыто 1", text)

    def test_lost_with_broken_coin(self) -> None:
        self.n.he_buys()
        self.n.auto = False
        self.go(2)
        t = self.s.q("SELECT * FROM txs")[0]
        self.n.broken[COIN] = "revert"
        self.c.lost(t)
        self.assertEqual(self.deals(), ["SKIPPED"])

    def test_cancelled_after_he_sold(self) -> None:
        self.n.he_buys()
        self.n.auto = False
        self.go(2)
        self.n.he_sells()
        self.go(1)
        self.assertEqual(self.deals(), ["SELLING"])
        self.late += 20
        self.go(2)
        self.n.auto = True
        self.go()
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))
        self.assertIn("не успела", self.why())

    def test_price_cap_of_fee_only_repeats(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.auto = False
        self.n.he_sells()
        self.go(2)
        for _ in range(40):
            self.late += 16
            self.go(1)
        self.assertEqual(self.s.one("SELECT gas_price FROM txs WHERE state='pending'"), int(live.GAS_MAX_GWEI * 1e9))
        n = len(json.loads(self.s.one("SELECT raws FROM txs WHERE state='pending'")))
        self.assertLess(n, 20)

    def test_empty_wallet_and_small_paths(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.st["tok"][COIN, ME] = 0                                  # продали руками
        self.n.he_sells()
        for _ in range(8):
            self.late += 100
            self.go(1)
        self.assertEqual((self.deals(), self.why()), (["CLOSED"], "монет в кошельке уже нет"))
        self.c.watch()
        self.c.mark()
        self.assertIsNone(self.s.one("SELECT 1 FROM deals WHERE state='OPEN'"))

    def test_watch_skips_coin_that_does_not_answer(self) -> None:
        self.n.he_buys()
        self.go()
        self.n.he_buys(COIN2)
        self.go()
        for how in ("revert", "gone"):
            self.n.broken[COIN] = how
            for _ in range(6):
                self.c.watch()
            self.assertEqual(self.deals(), ["OPEN"])
        self.n.nologs = True                                            # другую монету он продал, журнал молчит
        self.n.he_sells(COIN2)
        self.n.tick(10)
        for _ in range(6):
            self.c.watch()
        self.assertEqual(self.deals(COIN2), ["SELLING"])

    def test_no_price_of_his_no_buy(self) -> None:
        self.n.tx_of_his({"from": HE, "to": POOL}, [self.n.lg(COIN2, HE, POOL, 5), self.n.lg(COIN, POOL, HE, 10**24)])
        self.n.add(self.n.st, COIN, HE, 10**24)
        self.n.save()
        self.go()
        self.assertEqual((self.deals(), self.why()), (["SKIPPED"], "не видно его цены"))


class Money(unittest.TestCase):
    """Случайная жизнь: покупки, продажи, переводы, сбои узлов, перезапуски, зависшие транзакции."""

    with open(os.path.join(ROOT, "tests", "fixtures", "bsccopy_tab.json"), encoding="utf-8") as _f:
        SAMPLE = json.load(_f)
    SEEDS = int(os.environ.get("BSCCOPY_SEEDS", "25"))

    def life(self, seed: int) -> None:
        rnd = random.Random(seed)  # noqa: S311
        w = Case()
        w.setUp()
        try:
            n = w.n
            start, coins = n.st["bnb"][ME], [COIN, COIN2, COIN3]
            if seed % 3 == 1:                                              # монеты four.meme, одна — с налогом
                n.curve(COIN, "four")
                n.curve(COIN3, "fourx")
                n.tax[COIN] = 0.03
            if seed % 3 == 0:
                n.pair(COIN2, ("uni3", live.USDT, RARE, 10000))
            live.command(w.s, ["add", HE2])
            for _ in range(40):
                coin, who, act = rnd.choice(coins), rnd.choice([HE, HE2]), rnd.random()
                held = n.bal(coin, who) > 0
                if act < 0.35:
                    n.he_buys(coin, rnd.choice([0.01, 0.5, 20]), who)
                elif act < 0.6 and held:
                    n.he_sells(coin, rnd.choice([0.1, 0.5, 1]), who)
                elif act < 0.65 and held:
                    n.he_moves(coin, who)
                elif act < 0.75:
                    n.rate[coin] *= rnd.choice([0.5, 0.9, 1.1, 2])
                elif act < 0.8:
                    w.boot()
                elif act < 0.82:
                    n.four.pop(coin, None)                                  # ушла с кривой на DEX
                n.auto, n.nologs, n.down = rnd.random() > 0.15, rnd.random() < 0.1, rnd.random() < 0.05
                w.late += rnd.choice([0, 0, 1, 20])
                w.go(rnd.randint(1, 6), rnd.randint(1, 6))
                self.check(w)
            n.auto, n.nologs, n.down = True, False, False
            for coin in coins:
                for who in (HE, HE2):
                    if n.bal(coin, who):
                        n.he_sells(coin, 1, who)
            w.late += 700                                                  # пропущенные покупки устарели
            for _ in range(12):
                w.late += 61
                w.go(8)
            self.check(w)
            left = [tuple(r) for r in w.s.q("SELECT id,state,moved,reason FROM deals WHERE state IN ('BUYING','SELLING') OR (state='OPEN' AND moved=0)")]
            self.assertEqual(left, [], f"зерно {seed}: он вышел, а мы нет")
            # Деньги: сколько BNB ушло из кошелька, столько и в итоге сделок.
            row = w.s.q("SELECT TOTAL(got_usd-cost_usd) FROM deals")[0][0]
            self.assertAlmostEqual(row, (n.st["bnb"][ME] - start) / WEI * USD, delta=0.02, msg=f"зерно {seed}")
        finally:
            w.doCleanups()

    def same_shape(self, got: Any, want: Any, at: str) -> None:
        """Тип в тип, как в образце вкладки: приложение отвергает ответ целиком, если хоть одно поле не то."""
        if isinstance(want, dict):
            self.assertEqual(set(got), set(want), at)
            for k in want:
                self.same_shape(got[k], want[k], f"{at}.{k}")
        elif isinstance(want, list):
            self.assertIsInstance(got, list, at)
            for x in got:
                self.same_shape(x, want[0], at + "[]")
        elif isinstance(want, (str, bool)):
            self.assertIs(type(got), type(want), at)
        else:
            self.assertIn(type(got), (int, float), at)

    def check(self, w: Case) -> None:
        snap = json.loads(json.dumps(live.snapshot(w.s), allow_nan=False))
        for k in ("bnb", "bnb_usd", "reserve"):                          # до первого круга службы их ещё нет
            snap[k] = 1 if snap[k] is None else snap[k]
        self.same_shape(snap, self.SAMPLE, "ответ")
        self.assertLessEqual(w.s.one("SELECT COUNT(*) FROM txs WHERE state='pending'"), 1)
        self.assertEqual(w.s.q("SELECT leader,token FROM deals WHERE state IN ('BUYING','OPEN') GROUP BY leader,token HAVING COUNT(*)>1"), [])
        spent = [int(x["value"], 16) for x in w.n.mined if x["ok"] and int(x["value"], 16)]
        self.assertTrue(all(v == int(5 / USD * WEI) for v in spent), spent)
        self.assertEqual(w.s.q("SELECT deal FROM txs WHERE kind='buy' AND state='ok' GROUP BY deal HAVING COUNT(*)>1"), [], "две покупки на одну сделку")
        nonces = [x["nonce"] for x in w.n.mined]
        self.assertEqual(nonces, sorted(set(nonces)))

    def test_many_lives(self) -> None:
        for seed in range(self.SEEDS):
            with self.subTest(seed):
                self.life(seed)


class RarePairs(Case):
    """Просьба владельца 27.12.2026: «Добавь покупку через редкие пары»."""
    HIS = ("uni3", live.USDT, RARE, 10000)

    def test_bought_and_sold_in_one_transaction_each(self) -> None:
        self.n.pair(COIN, self.HIS)
        start = self.n.st["bnb"][ME]
        self.n.he_buys()
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])
        self.assertEqual(json.loads(self.s.one("SELECT route FROM deals"))["hops"],
                         [["pcs3", live.WBNB, live.USDT, 100], ["uni3", live.USDT, RARE, 10000], ["portal", RARE, COIN, 0]])
        self.assertAlmostEqual(self.n.bal(COIN, ME) / 1e6 * USD / WEI, 5, delta=0.01)
        self.assertEqual(self.n.st["ok"][COIN, ME, live.HOLDER], self.n.bal(COIN, ME))      # разрешение — ровно на своё
        self.n.he_sells(part=0.3)
        self.go()
        self.assertEqual((self.deals(), self.n.bal(COIN, ME), self.n.st["ok"][COIN, ME, live.HOLDER]), (["CLOSED"], 0, 0))
        self.assertEqual([x["to"] for x in self.n.mined], [live.SETTLER, COIN, live.HOLDER])
        self.assertAlmostEqual(self.s.one("SELECT got_usd-cost_usd FROM deals"), (self.n.st["bnb"][ME] - start) / WEI * USD, delta=0.01)
        self.assertEqual(self.n.dust, 0)                                                     # в чужих контрактах не осело ничего

    def test_other_shapes_of_the_chain(self) -> None:
        self.n.pair(COIN, ("pcs3", live.WBNB, RARE2, 500), ("pcs3", RARE2, RARE, 500), flap=False)     # две редкие подряд, монета уже на DEX
        self.n.pair(COIN2, ("v2", live.USDC, RARE, 0))
        self.n.rare["0x" + "e2" * 20] = ("v2", live.WBNB, live.USDC, 0)
        self.n.rate[live.USDC] = USD
        self.n.he_buys(COIN)
        self.n.he_buys(COIN2)
        self.go(24)
        self.assertEqual(self.deals() + self.deals(COIN2), ["OPEN", "OPEN"])
        self.n.he_sells(COIN)
        self.n.he_sells(COIN2)
        self.go(24)
        self.assertEqual((self.deals() + self.deals(COIN2), self.n.dust), (["CLOSED", "CLOSED"], 0))

    def test_his_pool_is_of_unknown_kind(self) -> None:
        """Редкую монету он взял в пуле v4 (его мы не умеем) — берём её в обычном пуле v3."""
        self.n.pair(COIN, self.HIS)
        logs = [{"address": next(iter(self.n.flap)), "topics": [live.T_V2], "data": "0x"}, {"address": POOL, "topics": [], "data": "0x"},
                self.n.lg(COIN, POOL, HE, 10**23)]
        self.n.add(self.n.st, COIN, HE, 10**23)
        self.n.tx_of_his({"from": HE, "to": POOL, "value": hex(WEI // 10)}, logs)
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])

    def test_pool_dried_up_before_the_sale(self) -> None:
        self.n.pair(COIN, self.HIS)
        self.n.he_buys()
        self.go()
        del self.n.rare[next(k for k, x in self.n.rare.items() if x == self.HIS)]
        self.n.rare["0x" + "e3" * 20] = ("pcs3", live.WBNB, RARE, 2500)
        self.c.sell(self.s.q("SELECT * FROM deals")[0])
        self.go()
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))
        self.assertEqual(json.loads(self.s.one("SELECT route FROM deals"))["hops"][0], ["pcs3", live.WBNB, RARE, 2500])

    def test_all_rules_stay(self) -> None:
        self.n.pair(COIN, self.HIS)
        self.n.he_buys()
        self.n.rate[COIN] /= 1.5
        self.go()
        self.assertEqual(self.deals(), ["SKIPPED"])
        self.assertIn("выше его цены", self.why())
        self.assertEqual(self.n.mined, [])

    def test_no_way_at_all(self) -> None:
        self.n.pair(COIN, self.HIS)
        self.n.he_buys()
        self.n.rare = {k: v for k, v in self.n.rare.items() if k in self.n.flap}            # редкую монету больше нигде не купить
        self.go()
        self.assertEqual((self.deals(), self.why()), (["SKIPPED"], "нет пути покупки за BNB"))
        with mock.patch.object(self.c.c, "details", return_value=None):
            self.assertEqual(self.c.pools(self.s.q("SELECT * FROM deals")[0]), [])

    def test_poor_direct_pool_next_to_the_rare_pair(self) -> None:
        """Прямой пул есть, но почти пустой: сравниваем с его цепочкой и берём, где монет больше."""
        real = self.c.find_buy
        for got, kind in ((10**21, "via"), (9 * 10**21, "v2")):
            with self.subTest(kind):
                coin = {"via": COIN, "v2": COIN2}[kind]
                self.n.pair(coin, self.HIS)
                direct = {"k": "v2", "path": [live.WBNB, coin]}

                def find(groups: Any, token: str, value: int, block: int, got: int = got, direct: Any = direct) -> Any:
                    return real(groups, token, value, block) if groups[0][0]["k"] == "via" else (direct, got, 100000, 0)
                with mock.patch.object(self.c, "find_buy", side_effect=find) as f, mock.patch.object(self.c, "trial", return_value=None):
                    self.n.he_buys(coin)
                    self.go(3)
                    self.assertEqual(any(c.args[0][0][0]["k"] == "via" for c in f.call_args_list), kind == "via")
                self.assertEqual(json.loads(self.s.one("SELECT route FROM deals WHERE token=?", coin))["k"], kind)
                self.go()

    def test_ordinary_coin_never_asks_for_pools(self) -> None:
        with mock.patch.object(self.c, "pools", side_effect=AssertionError) as p:
            self.n.he_buys()
            self.go()
        p.assert_not_called()
        self.assertEqual(self.deals(), ["OPEN"])

    def test_junk_pools_are_dropped(self) -> None:
        self.n.pair(COIN, self.HIS)
        self.n.he_buys()
        self.go(1)
        d = self.s.q("SELECT * FROM deals")[0]
        self.assertEqual(sorted(self.c.pools(d)), sorted([("pcs3", live.USDT, live.WBNB, 100), self.HIS, ("v2", RARE, COIN, 0)]))
        logs = [{"address": f"0x{i:040x}", "topics": [live.T_UNI3], "data": "0x"} for i in range(50)]
        no = core.RpcRevert("нет")
        for answer in ([no, "0x1", "0x1"], ["0x1", no, "0x1"], ["0x1", "0x1", no]):
            with mock.patch.object(self.c.c, "details", return_value=({}, {"logs": logs}, 0)), \
                    mock.patch.object(self.c.c.rpc, "many", return_value=answer) as m:
                self.assertEqual(self.c.pools(d), [])
                self.assertEqual(m.call_count, 8)                                             # сотня пулов в журнале — не сотня запросов

    def test_chains_of_any_pools_are_sane(self) -> None:
        rnd = random.Random(5)  # noqa: S311
        coins = [COIN, RARE, RARE2, COIN2, live.WBNB, live.USDT, live.USDC]
        seen = 0
        for _ in range(2000):
            edges = [(rnd.choice(("v2", "pcs3", "uni3")), *rnd.sample(coins, 2), 500) for _ in range(rnd.randint(0, 8))]
            groups = live.chains(COIN, edges)
            self.assertLessEqual(len(groups), 7)
            for r in (r for g in groups for r in g):
                seen += 1
                hops = r["hops"]
                self.assertEqual((hops[0][1], hops[-1][2]), (live.WBNB, COIN))
                self.assertTrue(all(a[2] == b[1] for a, b in itertools.pairwise(hops)))
                self.assertLessEqual(len(hops), live.MAX_HOPS + 1)
                self.assertEqual(len({h[2] for h in hops}), len(hops))                       # без кругов
            self.assertTrue(all(len(g) <= 16 for g in groups))
        self.assertGreater(seen, 1000)

    def test_bytes_are_those_checked_in_the_network(self) -> None:
        """Кодировка сверена 27.12.2026 с настоящей сетью (8 его редких монет, eth_simulateV1): менять — только с новой такой проверкой."""
        r = live.via([("pcs3", live.WBNB, live.USDT, 100), ("uni3", live.USDT, RARE, 10000), ("v2", RARE, RARE2, 0), ("portal", RARE2, COIN, 0)])
        got = [core.keccak(bytes.fromhex(x["data"][2:])).hex()[:16] for x in (live.buy_call(r, COIN, ME, 10**16, 7), live.sell_call(r, COIN, ME, 10**18, 9))]
        self.assertEqual(got, ["2752dd2e8219a344", "a1b2ee0a5dd1d68e"])


class FourMeme(Case):
    """Просьба владельца 29.12.2026: монеты four.meme («Добавь пусть будет»)."""

    def test_bought_and_sold(self) -> None:
        for coin, kind, to in ((COIN, "four", live.FOUR), (COIN2, "fourx", live.FOUR_HELP)):
            with self.subTest(kind):
                self.n.curve(coin, kind)
                self.n.rate[coin] = 1234567.891                              # монет — не кратно 10^9
                start, mined = self.n.st["bnb"][ME], len(self.n.mined)
                self.n.he_buys(coin)
                self.go()
                d = self.s.q("SELECT * FROM deals WHERE token=?", coin)[0]
                self.assertEqual((d["state"], json.loads(d["route"]), d["reason"]), ("OPEN", {"k": kind}, ""))
                self.assertEqual(int(d["qty"]), self.n.bal(coin, ME))
                self.assertGreater(int(d["qty"]) % 10**9, 0)
                self.assertEqual(self.n.st["ok"][coin, ME, live.FOUR], int(d["qty"]))       # разрешение — кривой и ровно на своё
                self.n.he_sells(coin, part=0.3)
                self.go()
                self.assertEqual(self.deals(coin), ["CLOSED"])
                self.assertLess(self.n.bal(coin, ME), 10**9)
                self.assertEqual([(x["to"], x["ok"]) for x in self.n.mined[mined:]], [(to, True), (coin, True), (to, True)])
                self.assertAlmostEqual(self.s.one("SELECT got_usd-cost_usd FROM deals WHERE token=?", coin),
                                       (self.n.st["bnb"][ME] - start) / WEI * USD, delta=0.01)

    def test_minimum_counts_fees_and_tax_of_the_curve(self) -> None:
        """Кривая сверяет минимум до комиссии и налога: предел, посчитанный по полученному, пропустил бы продажу дешевле."""
        for coin, kind, tax in ((COIN, "four", 0.1), (COIN2, "fourx", 0.1), (COIN3, "four", 0.0)):
            with self.subTest(kind, tax=tax):
                self.n.curve(coin, kind)
                self.n.he_buys(coin)
                self.go()
                self.n.tax[coin] = tax
                d = self.s.q("SELECT * FROM deals WHERE token=?", coin)[0]
                r, out, _, gross = self.c.quote_sell(d, int(d["qty"])) or ({}, 0, 0, 0)
                self.assertAlmostEqual(gross / out, 1 / (1 - tax) / 0.99 if kind == "four" else 1, delta=1e-6)
                floor = out * 9 // 10
                self.s.deal(d["id"], moved=1)                                          # предел есть только у переведённой им монеты
                with mock.patch.object(self.c, "submit") as sent, mock.patch.object(self.c, "even", return_value=floor):
                    self.c.sell(self.s.q("SELECT * FROM deals WHERE id=?", d["id"])[0])
                least = int(sent.call_args.args[2]["data"][-64:], 16)
                self.assertAlmostEqual(least / gross, 0.9, delta=1e-6)                 # от того, что сверяет площадка
                self.assertEqual(r, {"k": kind})

    def test_sale_record_is_read_only_from_the_curve(self) -> None:
        good = {"address": live.FOUR.upper().replace("0X", "0x"), "topics": [live.T_FOUR], "data": "0x" + "".join(core.word(x) for x in (COIN, ME, 3, 4, 500, 6, 7, 8))}
        self.assertEqual(live.before_fees({"logs": [good]}, ME, 400), 500)
        for logs in ([], [{**good, "address": POOL}], [{**good, "topics": [live.T_SOLD]}], [{**good, "topics": []}],
                     [{**good, "data": good["data"].replace(ME[2:], HE[2:])}]):                 # чужая продажа внутри нашей транзакции — не наша
            self.assertEqual(live.before_fees({"logs": logs}, ME, 400), 400)
        self.assertEqual(live.before_fees({}, ME, 400), 400)
        self.assertEqual(live.before_fees({"logs": [good]}, ME, 600), 600)
        x = live.sell_call({"k": "four"}, COIN, ME, 5 * WEI + 7, 9)["data"]
        self.assertEqual((int(x[-128:-64], 16), int(x[-64:], 16)), (5 * WEI, 9))

    def test_left_the_curve_for_the_dex(self) -> None:
        self.n.curve(COIN, "four")
        self.n.he_buys()
        self.go()
        self.n.four.clear()
        self.n.he_sells()
        self.go(30)
        self.assertEqual((self.deals(), self.n.bal(COIN, ME)), (["CLOSED"], 0))
        self.assertEqual(json.loads(self.s.one("SELECT route FROM deals"))["k"], "v2")

    def test_price_limit_stays(self) -> None:
        self.n.curve(COIN, "fourx")
        self.n.he_buys()
        self.n.rate[COIN] /= 1.72                                            # MOLLOP 29.12.2026: через секунду на 72 % дороже
        self.go()
        self.assertEqual((self.deals(), self.n.mined), (["SKIPPED"], []))
        self.assertIn("72 % выше его цены", self.why())

    def test_his_sale_for_another_coin_is_a_sale(self) -> None:
        """Кривая заплатила ему другой монетой: ни BNB, ни обмена в пуле в журнале нет."""
        sold = {"address": live.FOUR.upper().replace("0X", "0x"), "topics": [live.T_FOUR], "data": "0x"}
        self.assertTrue(live.is_trade({"to": live.FOUR}, {"logs": [sold]}, COIN, HE))
        for other in ({**sold, "address": POOL}, {**sold, "topics": [live.T_SOLD]}, {**sold, "address": live.PORTAL}):
            self.assertFalse(live.is_trade({"to": live.FOUR}, {"logs": [other]}, COIN, HE))

    def test_bytes_are_those_checked_in_the_network(self) -> None:
        """Подписи вызовов сверены 29.12.2026 с настоящей сетью (5 монет, eth_simulateV1): менять — только с новой такой проверкой."""
        calls = [f({"k": k}, COIN, ME, 10**18, 9)["data"][:10] for f in (live.buy_call, live.sell_call) for k in ("four", "fourx")]
        self.assertEqual(calls, ["0x87f27655", "0xc932b37b", "0x0da74935", "0x3bb81549"])
        self.assertEqual(live.T_FOUR[:12], "0x0a5575b364")


class ThirdRevision(Case):
    """Ревизия 29.12.2026."""

    def test_price_rises_between_the_two_trials(self) -> None:
        """Живой случай 29.12.2026: монета продавалась, а в журнале стояло «пробная продажа не проходит»."""
        real = self.c.find_buy

        def find(*a: Any) -> Any:
            got = real(*a)
            self.n.rate[COIN] /= 1.25                                    # пока считали, цена выросла: монет выйдет меньше
            return got
        self.n.he_buys()
        with mock.patch.object(self.c, "find_buy", side_effect=find):
            self.go(1)
        self.assertEqual(self.why(), "")
        self.assertAlmostEqual(self.s.one("SELECT mark_usd FROM deals"), 5 * 1.25, delta=0.01)


class SecondRevision(Case):
    """Ревизия 27.12.2026: дыры, найденные прогоном всех его транзакций за месяц."""

    def test_change_from_the_router_is_not_a_buy(self) -> None:
        """Его сделка 0xea1b5fd3…: купил монету за ZEC, а 2 «копейки» ZEC вернулись сдачей — ZEC он не покупал."""
        tx = {"from": HE, "to": POOL, "value": hex(WEI // 10), "input": "0x" + RARE[2:] + COIN[2:]}
        for back, want in ((2, [COIN]), (10**18 // 100 - 1, [COIN]), (10**18 // 100, sorted([COIN, RARE]))):
            logs = [self.n.lg(RARE, POOL, live.V2_ROUTER, 10**18), self.n.lg(COIN, POOL, HE, 10**23), self.n.lg(RARE, live.V2_ROUTER, HE, back)]
            got = live.classify(tx, {"status": "0x1", "logs": logs}, HE, lambda: 500.0)
            self.assertEqual(sorted(e["token"] for e in got), want, back)

    def test_reward_inside_his_own_swap_is_not_a_buy(self) -> None:
        """Обмен заодно раздал ему награду другой монетой: в его вызове её адреса нет."""
        for data, want in ((COIN[2:].upper(), [COIN]), ("", sorted([COIN, RARE])), (COIN[2:] + RARE[2:], sorted([COIN, RARE]))):
            logs = [self.n.lg(COIN, POOL, HE, 10**23), self.n.lg(RARE, POOL, HE, 10**17)]
            tx = {"from": HE, "to": POOL, "value": hex(WEI // 10), "input": "0x" + data}
            self.assertEqual(sorted(e["token"] for e in live.classify(tx, {"status": "0x1", "logs": logs}, HE, lambda: 500.0)), want)
        logs = [self.n.lg(COIN, HE, POOL, 10**23), self.n.lg(RARE, POOL, HE, 10**17), {"address": POOL, "topics": [live.T_V2], "data": "0x"}]
        tx = {"from": HE, "to": POOL, "value": "0x0", "input": "0x" + COIN[2:]}
        self.assertEqual([(e["kind"], e["token"]) for e in live.classify(tx, {"status": "0x1", "logs": logs}, HE, lambda: 500.0)], [("sell", COIN)])
        tx["input"] = "0x" + RARE[2:]                                        # продажу видим, даже если её адреса в вызове нет
        self.assertEqual([e["kind"] for e in live.classify(tx, {"status": "0x1", "logs": logs}, HE, lambda: 500.0)], ["sell", "buy"])

    def test_empty_pool_next_door_waits_for_the_real_one(self) -> None:
        """Свой путь на миг отказал, а рядом почти пустой пул: ждём свой около минуты, потом берём что есть."""
        self.n.he_buys()
        self.go()
        d = self.s.q("SELECT * FROM deals")[0]
        own, junk = json.loads(d["route"]), {"k": "v2", "path": [live.WBNB, COIN]}
        self.c.exit(d, "он продал")
        cheap = int(d["cost_usd"] / USD * WEI * 0.4)
        with mock.patch.object(self.c, "quote_sell", return_value=(junk, cheap, 100000, cheap)), mock.patch.object(self.c, "submit") as go:
            for i in range(live.WAIT_BEST):
                d = self.s.q("SELECT * FROM deals")[0]
                self.assertEqual(d["tries"], i)
                self.c.sell(d)
                go.assert_not_called()
                self.assertEqual(self.s.one("SELECT next_try FROM deals") - self.c.clock(), min(16, 2 ** (i + 1)))
            self.c.sell(self.s.q("SELECT * FROM deals")[0])
            go.assert_called_once()                                          # дождались — продаём туда, куда берут
        self.s.deal(d["id"], tries=0)
        for r, out in ((own, cheap), (junk, int(cheap * 1.5))):              # свой путь и честная цена не ждут ничего
            with mock.patch.object(self.c, "quote_sell", return_value=(r, out, 100000, out)), mock.patch.object(self.c, "submit") as go:
                self.c.sell(self.s.q("SELECT * FROM deals")[0])
                go.assert_called_once()
            self.s.deal(d["id"], tries=0)

    def test_spare_way_keeps_the_last_pool(self) -> None:
        """Монета торгуется к редкой в пуле v3: запасные цепочки кончаются в нём же, а не в несуществующем v2."""
        got = live.chains(COIN, [("pcs3", RARE, COIN, 2500)])
        self.assertEqual([{tuple(r["hops"][-1]) for r in g} for g in got], [{("pcs3", RARE, COIN, 2500)}])
        for v in ("v2", "portal"):
            self.assertEqual([g[0]["hops"][-1][0] for g in live.chains(COIN, [(v, RARE, COIN, 0)])], ["portal", "v2"])

    def test_unreadable_transaction_does_not_hold_the_wallet_forever(self) -> None:
        self.go(1)
        self.c.enqueue([(HE, "0x" + "bad".zfill(64), self.n.block, 0)])
        self.n.he_buys()
        real = self.c.read

        def read(r: Any) -> Any:
            if r["tx"].endswith("bad"):
                raise core.RpcError("не прочесть")
            return real(r)
        with mock.patch.object(self.c, "read", side_effect=read):
            with mock.patch.object(self.c.c, "head", side_effect=core.RpcError("сети нет")):
                self.c.digest()
            self.assertEqual(self.s.one("SELECT MAX(tries) FROM seen"), 0)   # сети нет — ждём сколько нужно
            for _ in range(301):
                self.c.digest()
            self.assertEqual(self.deals(), [])
            self.c.poll()
            self.c.digest()
        self.assertEqual(self.deals(), ["BUYING"])

    def test_unforeseen_failure_of_one_coin_stops_nothing_else(self) -> None:
        """Холостой прогон 28.12.2026: сбой на одной транзакции останавливал весь цикл вместе с продажами."""
        for coin in (COIN, COIN2, COIN3):
            self.n.he_buys(coin)
        self.go(40)
        self.assertEqual([self.deals(c) for c in (COIN, COIN2, COIN3)], [["OPEN"]] * 3)
        for name in ("sell", "read"):
            real = getattr(self.c, name)
            where = {"sell": lambda x: x["token"] == COIN, "read": lambda x: x["tx"].endswith("bad")}[name]

            def odd(x: Any, real: Any = real, where: Any = where) -> Any:
                if where(x):
                    raise ZeroDivisionError
                return real(x)
            with mock.patch.object(self.c, name, side_effect=odd):
                if name == "sell":
                    self.n.he_sells(COIN)
                    self.n.he_sells(COIN2)
                else:
                    self.c.enqueue([("0x" + "77" * 20, "0x" + "bad".zfill(64), 1, 0)])
                    self.n.he_sells(COIN3)
                self.go(20)
        self.assertEqual([self.deals(c) for c in (COIN2, COIN3)], [["CLOSED"]] * 2)
        self.go(60)
        self.assertEqual(self.deals(COIN), ["CLOSED"])                       # сбой прошёл — продаётся и она
        self.n.he_buys(COIN)
        with mock.patch.object(self.c, "buy", side_effect=TypeError):
            self.go(3)
        self.go(30)
        self.assertEqual(self.deals(COIN), ["CLOSED", "OPEN"])

    def test_sale_paid_in_bare_bnb_is_a_sale(self) -> None:
        """Его продажи 0xc3e8b904… и 0x18ff29ce…: Four.meme платит BNB без следа в журнале — это продажа, а не перевод."""
        fee = 10**14
        for coin, to, sender, change, kind in ((COIN, POOL, HE, WEI // 10 - fee, "sell"), (COIN2, POOL, HE, -fee, "transfer"),
                                               (COIN3, COIN3, HE, WEI, "transfer"), (RARE, POOL, HE2, WEI, "transfer"),
                                               (RARE2, POOL, HE, -fee // 2, "sell")):         # выручка меньше комиссии — тоже продажа
            with self.subTest(coin):
                self.n.st["bnb"].setdefault(HE, WEI)
                self.n.tick()
                self.n.save()
                self.n.st["bnb"][HE] += change
                h = self.n.tx_of_his({"from": sender, "to": to}, [self.n.lg(coin, HE, POOL, 10**20)])
                self.n.receipts[h] |= {"gasUsed": hex(10**5), "effectiveGasPrice": hex(fee // 10**5)}
                self.go(2)
                self.assertEqual(self.s.one("SELECT kind FROM events WHERE tx=?", h), kind)

    def test_long_stuck_queue_does_not_hide_other_wallets(self) -> None:
        other = "0x" + "77" * 20
        self.c.enqueue([(other, f"0x{i:064x}", 1, i) for i in range(250)])
        self.n.he_buys()
        self.c.poll()
        real = self.c.read
        with mock.patch.object(self.c, "read", side_effect=lambda r: None if r["leader"] == other else real(r)):
            self.c.digest()
        self.assertEqual(self.deals(), ["BUYING"])

    def test_late_old_sale_does_not_close_the_new_deal(self) -> None:
        """Ревизия 28.12.2026: узел с опозданием показал его продажу, что была до новой покупки, — она о прошлой сделке."""
        self.n.he_buys()
        self.go()
        self.n.he_sells(part=0.5)
        self.go()
        for late in (self.n.he_sells, self.n.he_moves):
            old = late()
            buy = self.n.he_buys()
            with mock.patch.object(self.c, "poll"):
                for h in (buy, old):
                    r = self.n.receipts[h]
                    self.c.enqueue([(HE, h, int(r["blockNumber"], 16), int(r["transactionIndex"], 16))])
                    self.go()
            self.assertEqual(self.deals()[-1], "OPEN")
            self.assertEqual(self.s.one("SELECT moved FROM deals ORDER BY id DESC"), 0)
            self.n.he_sells(part=0.5)                                        # а новая его продажа — продажа
            self.go()
            self.assertEqual(self.deals()[-1], "CLOSED")

    def test_pauses_of_a_buy_do_not_slow_the_sale(self) -> None:
        """Ревизия 28.12.2026: узлы отказывали при покупке — первый отказ при продаже всё равно ждёт секунду, а не минуту."""
        self.n.he_buys()
        with mock.patch.object(self.c, "find_buy", side_effect=core.RpcError("узлы молчат")):
            self.go(30, blocks=1)
        self.late += 60
        self.go()
        self.assertEqual(self.deals(), ["OPEN"])
        self.n.he_sells()
        with mock.patch.object(self.c, "quote_sell", side_effect=core.RpcError("узлы молчат")):
            self.go(1)
        self.assertEqual(self.s.one("SELECT next_try FROM deals") - self.clock(), 1)
        self.go()
        self.assertEqual(self.deals(), ["CLOSED"])

    def test_odd_transfer_log_does_not_drop_the_bell(self) -> None:
        """Ревизия 28.12.2026: чужая монета пишет Transfer без получателя — звонок не обрывается, а его адрес в нём виден."""
        q: queue.Queue[Any] = queue.Queue()
        bell = live.Bell("wss://x", lambda: [HE], q, threading.Event())
        lg = {**self.n.lg(COIN, HE, POOL, 1), "transactionHash": "0x1", "blockNumber": "0x5", "transactionIndex": "0x0"}
        for n in (2, 3):
            bell.take({"params": {"result": {**lg, "topics": lg["topics"][:n]}}}, [HE])
            self.assertEqual(q.get_nowait(), (HE, "0x1", 5, 0))

    def test_endless_websocket_message(self) -> None:
        w = core.Ws.__new__(core.Ws)
        w.sock, w.buf, w.part = mock.Mock(), bytearray(b"\x01\x04abcd" * 5), bytearray()
        with mock.patch.object(core, "MAX_REPLY", 16), self.assertRaisesRegex(OSError, "без конца"):
            w.recv(1)


class HostileNodes(unittest.TestCase):
    JUNK: tuple[Any, ...] = (None, 0, -1, 1.5, True, "", "0x", "0xzz", "x" * 100, [], {}, [None], [[]], {"a": 1}, {"calls": 5},
                             [{"calls": [{}]}], {"status": "0x1"}, {"logs": [1]}, "0x" + "f" * 200)

    def setUp(self) -> None:
        r = contextlib.redirect_stdout(io.StringIO())
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)

    def test_junk_instead_of_answers(self) -> None:
        """Любой ответ узла — либо данные, либо RpcError/RpcRevert, и никогда другое падение."""
        rnd = random.Random(7)  # noqa: S311
        node = Node()
        ch = live.Chain(FakeRpc(node, [URL], node.now), {URL: 500}, {URL: 5000}, [URL], clock=node.now)
        ch.logs, ch.far, ch.sender = (FakeRpc(node, [URL], node.now) for _ in range(3))
        call = live.bal_call(COIN, ME)
        asks = [ch.bnb_usd, lambda: ch.simulate(ME, [[call]], 1), lambda: ch.balance(COIN, ME), lambda: ch.balance(COIN, ME, 5),
                lambda: ch.bnb(ME), lambda: ch.nonce(ME), ch.head, ch.gas, lambda: ch.moves([HE], 1),
                lambda: ch.moves([HE], 1, token=COIN, far=True)]
        n = 0
        for ask in asks:
            for _ in range(150):
                with mock.patch.object(node, "answer", side_effect=lambda _m, _p: rnd.choice(self.JUNK)):
                    ch._usd = ch._gas = (0, -1e9)
                    try:
                        ask()
                    except (core.RpcError, core.RpcRevert):
                        n += 1
        self.assertGreater(n, 1000)
        with mock.patch.object(node, "answer", side_effect=lambda _m, _p: rnd.choice([{}, {"timestamp": "zz"}])):
            for _ in range(20):
                with self.assertRaises(core.RpcError):
                    ch.details("0x1", 1)

    def test_junk_transactions_never_break_classify(self) -> None:
        rnd = random.Random(9)  # noqa: S311
        words: tuple[Any, ...] = (live.T_TRANSFER, "0x" + core.word(HE), "0x" + core.word(POOL), "", None, 5, "0x")
        seen = 0
        for _ in range(3000):
            logs = [{"address": rnd.choice([COIN, live.WBNB, live.USDT, HE] * 5 + [None]), "data": rnd.choice(["0x" + core.word(rnd.getrandbits(256))] * 9 + ["0x", None]),
                     "topics": [rnd.choice(words) for _ in range(rnd.randint(0, 4))] if rnd.random() < 0.2
                     else [live.T_TRANSFER, *rnd.sample([words[1], words[2]], 2)]} for _ in range(rnd.randint(0, 5))]
            tx = {"from": rnd.choice([HE, ME]), "to": rnd.choice([POOL, COIN, None]), "value": rnd.choice(["0x0", hex(WEI)])}
            try:
                out = live.classify(tx, {"status": "0x1", "logs": logs}, HE, lambda: 500.0)
            except core.ODD:
                continue
            for e in out:
                seen += 1
                self.assertIn(e["kind"], ("buy", "sell", "transfer"))
                self.assertNotIn(e["token"], live.BASE)
                if e["kind"] == "buy":
                    self.assertTrue(tx["from"] == HE and e["got"] > 0 and (e["rate"] is None or e["rate"] > 0))
        self.assertGreater(seen, 100)
        self.assertEqual(live.classify({}, {"status": "0x0"}, HE, lambda: 1.0), [])

    def test_portal_sale_and_stranger_pool(self) -> None:
        sold = {"address": live.PORTAL.upper().replace("0X", "0x"), "topics": [live.T_SOLD], "data": "0x"}
        self.assertTrue(live.is_trade({"to": POOL}, {"logs": [sold]}, COIN, HE))
        self.assertFalse(live.is_trade({"to": POOL}, {"logs": [{**sold, "address": POOL}, {"topics": [], "address": POOL}]}, COIN, HE))

    def test_simulation_shape(self) -> None:
        node = Node()
        ch = live.Chain(FakeRpc(node, [URL], node.now), {URL: 1}, {URL: 1}, [URL], clock=node.now)
        good = {"status": "0x1", "returnData": "0x", "gasUsed": "0x5"}
        real = node.answer
        call = live.bal_call(COIN, ME)
        for calls, ok in (([good], True), ([], False), ([good, good], False), ([{**good, "gasUsed": 5}], False), ([{**good, "returnData": None}], False),
                          ([{**good, "status": None}], False), ([{"status": "0x1"}], False)):
            with self.subTest(calls), mock.patch.object(node, "answer", side_effect=lambda m, p, c=calls: [{"calls": c}] if m == "eth_simulateV1" else real(m, p)):
                if ok:
                    self.assertEqual(ch.simulate(ME, [[call]], 1), [[good]])
                    continue
                with self.assertRaises(core.RpcError):
                    ch.simulate(ME, [[call]], 1)

        def revert(m: str, p: list[Any]) -> Any:
            if m == "eth_simulateV1":
                raise core.RpcRevert("execution reverted")
            return real(m, p)
        with mock.patch.object(node, "answer", side_effect=revert), self.assertRaises(core.RpcError):
            ch.simulate(ME, [[call]], 1)

    def test_dead_node_goes_last(self) -> None:
        r = core.Rpc(["a", "b"], clock=lambda: 0.0)
        r.tired("a")
        self.assertEqual(r.order(), ["b", "a"])
        with self.assertRaisesRegex(core.RpcError, "узлов нет"):
            core.Rpc([]).call("m", [])

    def test_absurd_bnb_price(self) -> None:
        node = Node()
        ch = live.Chain(FakeRpc(node, [URL], node.now), {URL: 1}, {URL: 1}, [URL], clock=node.now)
        for p in (0, 5, 10**6):
            with mock.patch.object(node, "answer", return_value="0x" + core.word(32) + core.word(2) + core.word(WEI) + core.word(p * WEI)), \
                    self.assertRaisesRegex(core.RpcError, "не похоже"):
                ch.bnb_usd()

    def test_receipt_everywhere_and_refusals(self) -> None:
        node = Node()
        ch = live.Chain(FakeRpc(node, [URL, "https://b.test"], node.now), {URL: 1}, {URL: 1}, [URL], clock=node.now)
        self.assertIsNone(ch.receipt("0x1", everywhere=True))
        good = {"status": "0x1", "blockNumber": "0x1", "gasUsed": "0x1", "effectiveGasPrice": "0x1"}
        for bad in ({"x": 1}, {**good, "status": "0x2"}, {**good, "gasUsed": None}, 5):
            node.receipts["0x1"] = bad  # type: ignore[assignment]
            for wide in (True, False):
                with self.subTest(bad), self.assertRaises(core.RpcError):
                    ch.receipt("0x1", everywhere=wide)
        node.receipts["0x1"] = good
        self.assertEqual(ch.receipt("0x1", everywhere=True), good)
        node.down = True
        with self.assertRaises(core.RpcError):
            ch.receipt("0x1", everywhere=True)
        node.down = False
        ch.logs = FakeRpc(node, [URL], node.now)
        with self.assertRaisesRegex(core.RpcError, "отстал"):
            ch.moves([HE], node.block + 5)


class Wire(unittest.TestCase):
    """Настоящие сокеты: узел врёт, цедит, шлёт мусор."""

    def http(self, *replies: bytes, slow: float = 0) -> str:
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def serve() -> None:
            with contextlib.suppress(OSError):
                for x in replies:
                    c, _ = srv.accept()
                    with c, contextlib.suppress(OSError):
                        c.recv(65536)
                        for i in range(0, len(x), 1 if slow else len(x)):
                            c.sendall(x[i:i + (1 if slow else len(x))])
                            if slow and stop.wait(slow):
                                return
        threading.Thread(target=serve, daemon=True).start()
        return f"http://127.0.0.1:{srv.getsockname()[1]}/"

    @staticmethod
    def page(body: bytes) -> bytes:
        return b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body

    def test_answers_that_are_not_answers(self) -> None:
        for body in (b"<html>", b"5", b'{"id":1}', b'{"error":"busy"}', b'{"error":{"message":"limit"}}', b"[" * 100000, b"\xff"):
            with self.subTest(body[:20]), self.assertRaises(core.RpcError):
                core.Rpc([self.http(self.page(body))], 2).call("m", [])
        with self.assertRaises(core.RpcRevert):
            core.Rpc([self.http(self.page(b'{"error":{"code":3,"message":"no"}}'))], 2).call("m", [])
        for body in (b'{"error":"no batch"}', b'{"result":1}', b"[]", b"[5]"):
            with self.subTest(body), self.assertRaises(core.RpcError):
                core.Rpc([self.http(self.page(body))], 2).many([("m", [])])

    def test_drip_and_flood_are_cut(self) -> None:
        with self.assertRaisesRegex(core.RpcError, "долгий"):
            core.Rpc([self.http(self.page(b'{"result":"' + b"x" * 500 + b'"}'), slow=0.01)], 0.1).call("m", [])
        with mock.patch.object(core, "MAX_REPLY", 100), self.assertRaisesRegex(core.RpcError, "большой"):
            core.Rpc([self.http(self.page(b'{"result":"' + b"x" * 500 + b'"}'))], 2).call("m", [])

    def test_only_https_outside(self) -> None:
        with self.assertRaisesRegex(core.RpcError, "https"):
            core.Rpc(["http://example.test/"]).call("m", [])
        c = core._dial("https://example.test/x", 1)
        ctx = getattr(c, "_context")  # noqa: B009
        self.assertTrue(ctx.check_hostname and ctx.verify_mode)

    def ws(self, *after: bytes, status: bytes = b"101") -> core.Ws:
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)

        def serve() -> None:
            k = re.search(rb"Key: (\S+)", b.recv(4096))
            ok = base64.b64encode(hashlib.sha1((k[1] if k else b"") + core._WS_GUID.encode(), usedforsecurity=False).digest())
            b.sendall(b"HTTP/1.1 " + status + b" X\r\nSec-WebSocket-Accept: " + ok + b"\r\n\r\n")
            for x in after:
                b.sendall(x)
            if after and after[-1] == b"":
                b.close()
        threading.Thread(target=serve, daemon=True).start()
        self.peer = b
        return core.Ws("wss://x/", lambda _u: a)

    def test_websocket_frames(self) -> None:
        big = b"y" * 70000
        w = self.ws(b"\x01\x02ab", b"\x80\x01c", b"\x81\x7e" + (300).to_bytes(2, "big") + b"z" * 300, b"\x81\x7f" + len(big).to_bytes(8, "big") + big)
        self.assertEqual([w.recv(5), w.recv(5), w.recv(5)], ["abc", "z" * 300, big.decode()])
        self.assertIsNone(w.recv(0.05))
        self.peer.sendall(b"\x81\x7e\x00")                                             # кадр оборвался на длине
        self.assertIsNone(w.recv(0.05))
        self.peer.sendall(b"\x7e" + b"k" * 126)
        self.assertEqual(w.recv(5), "k" * 126)
        w.send(b"q" * 200)
        self.assertEqual(self.peer.recv(1000)[:2], b"\x81\xfe")
        w.close()

    def test_websocket_refuses_junk(self) -> None:
        for bad in (b"\x81\xff" + b"\0" * 12, b"\x81\x7f" + (2**40).to_bytes(8, "big"), b"\x88\x00", b""):
            with self.subTest(bad), self.assertRaises(OSError):
                self.ws(bad).recv(5)
        with self.assertRaises(OSError):
            self.ws(status=b"403")
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        threading.Thread(target=lambda: b.sendall(b"x" * 100000), daemon=True).start()
        with self.assertRaises(OSError):
            core.Ws("wss://x", lambda _u: a)
        b.close()

    def test_ws_dial_checks_the_certificate(self) -> None:
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)

        def serve() -> None:
            c, _ = srv.accept()
            c.recv(100)
            c.sendall(b"HTTP/1.1 400\r\n\r\n")
            c.close()
        threading.Thread(target=serve, daemon=True).start()
        with self.assertRaises(OSError):
            core.ws_dial(f"wss://127.0.0.1:{srv.getsockname()[1]}/")
        ctx = mock.Mock()
        with mock.patch.object(core.socket, "create_connection") as conn, mock.patch.object(core.ssl, "create_default_context", return_value=ctx):
            self.assertIs(core.ws_dial("wss://node.test/"), ctx.wrap_socket.return_value)
            conn.assert_called_once_with(("node.test", 443), timeout=10)
            ctx.wrap_socket.assert_called_once_with(conn.return_value, server_hostname="node.test")

    def test_bell_lives_through_everything(self) -> None:
        q: queue.Queue[Any] = queue.Queue()
        live.Bell("wss://x", lambda: [], q, threading.Event()).session()            # не за кем следить — и не звоним
        bell = live.Bell("wss://x", lambda: [HE], q, threading.Event(), dial=mock.Mock(side_effect=ValueError))
        with mock.patch.object(live.time, "sleep", side_effect=[None, Down]) as nap, contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(Down):
            bell.run()
        self.assertEqual(nap.call_count, 2)

        class Quiet:
            def __init__(self) -> None:
                self.said: list[int] = []

            def send(self, _d: bytes, op: int = 1) -> None:
                self.said.append(op)

            def recv(self, _t: float) -> str | None:
                return None

            def close(self) -> None:
                self.said.append(-1)
        quiet = Quiet()
        with mock.patch.object(core, "Ws", return_value=quiet):
            live.Bell("wss://x", lambda: [HE], q, threading.Event()).session()
        self.assertEqual(quiet.said, [1, 1, 9, 9, 9, -1])                              # тишина — пинг, трижды — заново


class Crypto(unittest.TestCase):
    def test_curve_edges(self) -> None:
        g = core._G
        minus = (g[0], core._P - g[1])
        self.assertIsNone(core._add(g, minus))
        self.assertEqual((core._add(None, g), core._add(g, None)), (g, g))
        self.assertEqual(core._mul(core.N - 1), minus)
        self.assertEqual(core._mul(core.N + 5), core._mul(5))
        with self.assertRaises(ValueError):
            core._mul(core.N)

    def test_point_outside_the_order_is_retried(self) -> None:
        real, n = core._mul, 0

        def mul(k: int, p: Any = core._G) -> tuple[int, int]:
            nonlocal n
            n += 1
            return (core.N + 1, 2) if n == 1 else real(k, p)
        with mock.patch.object(core, "_mul", side_effect=mul):
            r, _, _ = KEY.sign(b"\1" * 32)
        self.assertEqual(n, 2)
        self.assertNotEqual(r, 1)

    def test_signature_verifies_for_random_keys(self) -> None:
        rnd = random.Random(1)  # noqa: S311
        for _ in range(12):
            k = core.Key(rnd.randbytes(32))
            z = rnd.getrandbits(256)
            r, s, odd = k.sign(z.to_bytes(32, "big"))
            self.assertLessEqual(s, core.N // 2)
            y = pow(pow(r, 3, core._P) + 7, (core._P + 1) // 4, core._P)              # как восстановит узел
            point = (r, y if y & 1 == odd else core._P - y)
            inv = pow(r, -1, core.N)
            q = core._add(core._mul(s * inv % core.N, point), core._mul(-z * inv % core.N))
            x, yy = q or (0, 0)
            self.assertEqual("0x" + core.keccak(x.to_bytes(32, "big") + yy.to_bytes(32, "big"))[12:].hex(), k.address)

    def test_sign_retries_a_bad_number(self) -> None:
        real, n = core.hmac.digest, 0

        def digest(k: bytes, m: bytes, h: str) -> bytes:
            nonlocal n
            n += 1
            return b"\xff" * 32 if n == 5 else real(k, m, h)                            # k ≥ N — берём следующее
        with mock.patch.object(core.hmac, "digest", side_effect=digest):
            r, s, _ = KEY.sign(b"\1" * 32)
        self.assertTrue(0 < r < core.N and 0 < s <= core.N // 2)
        self.assertGreater(n, 6)


class Service(unittest.TestCase):
    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = d.name
        self.out = io.StringIO()
        r = contextlib.redirect_stdout(self.out)
        r.__enter__()
        self.addCleanup(r.__exit__, None, None, None)

    @contextlib.contextmanager
    def notified(self, name: str) -> Iterator[socket.socket]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.bind(name)
            s.settimeout(1)
            yield s
            s.settimeout(0)
            self.beats = 0
            with contextlib.suppress(OSError):
                while s.recv(100) == b"WATCHDOG=1":
                    self.beats += 1

    def test_serve_runs_survives_and_reports(self) -> None:
        with open(os.path.join(self.d, "wallet_key"), "w", encoding="ascii") as f:
            f.write("11" * 32)
        path = os.path.join(self.d, "x.db")
        node = Node()
        s = live.Store(path)
        self.addCleanup(s.db.close)
        steps = [None, None, core.RpcError("узлы молчат"), KeyError("секретное"), Down()]

        def chain(*_a: Any) -> live.Chain:
            ch = real(FakeRpc(node, [URL], node.now), {URL: 500}, {URL: 5000}, [URL], clock=node.now)
            return ch
        real = live.Chain
        with self.notified(os.path.join(self.d, "n")) as n, mock.patch.object(live, "Chain", side_effect=chain), \
                mock.patch.object(live.Bell, "start") as bells, mock.patch.object(live.time, "sleep") as nap, \
                mock.patch.object(live.Copier, "step", side_effect=steps), self.assertRaises(Down):
            live.serve(path, {"CREDENTIALS_DIRECTORY": self.d, "NOTIFY_SOCKET": n.getsockname()})
        with self.subTest("итог"):
            self.assertEqual((bells.call_count, [c.args for c in nap.call_args_list]), (2, [(1,), (5,)]))
            self.assertEqual((s.meta("me"), float(s.meta("bnb") or 0), float(s.meta("bnb_usd") or 0)), (ME, 1.0, USD))
            self.assertEqual(self.beats, 4)                      # сторож systemd слышит каждый круг, и удачный, и нет
            text = self.out.getvalue()
            self.assertIn("сеть: узлы молчат", text)
            self.assertIn("сбой: KeyError", text)
            self.assertNotIn("секретное", text)

    def test_key_appears_later(self) -> None:
        dials: list[Any] = []

        class B:
            def __init__(self, _u: str, leaders: Any, *_a: Any) -> None:
                dials.append(leaders())

            def start(self) -> None:
                pass
        with mock.patch.object(live, "load_key", side_effect=[None, KEY]), mock.patch.object(live.time, "sleep") as nap, \
                mock.patch.object(live, "Bell", B), mock.patch.object(live.Copier, "step", side_effect=Down), self.assertRaises(Down):
            live.serve(os.path.join(self.d, "x.db"), {})
        nap.assert_called_once_with(60)
        self.assertEqual(dials, [[], []])

    def test_watchdog(self) -> None:
        for name, env in ((os.path.join(self.d, "w"), os.path.join(self.d, "w")), ("\0bsccopy-test", "@bsccopy-test")):
            with self.notified(name) as s:
                live.notify({"NOTIFY_SOCKET": env})
                self.assertEqual(s.recv(100), b"WATCHDOG=1")
        live.notify({})
        live.notify({"NOTIFY_SOCKET": "/nonexistent/x"})

    def test_main(self) -> None:
        with mock.patch.dict(os.environ, {"STATE_DIRECTORY": self.d}), mock.patch.object(os, "umask") as um:
            self.assertEqual(live.main(["add", HE]), 0)
            um.assert_called_with(0o077)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(live.main(["купи"]), 1)
            self.assertIn("команды:", err.getvalue())
            with mock.patch.object(live, "serve", side_effect=Down) as srv, self.assertRaises(Down):
                live.main(["serve"])
            self.assertEqual(srv.call_args.args[0], os.path.join(self.d, "bsccopy.db"))
            with mock.patch.object(live, "set_key") as sk:
                self.assertEqual(live.main(["setkey", "/x"]), 0)
            sk.assert_called_once_with("/x")

    def test_store_rolls_back(self) -> None:
        s = live.Store(os.path.join(self.d, "x.db"))
        self.addCleanup(s.db.close)
        with self.assertRaises(Down), s.tx():
            s.put("a", 1)
            raise Down
        self.assertIsNone(s.meta("a"))

    def test_text_setting(self) -> None:
        s = live.Store(os.path.join(self.d, "x.db"))
        self.addCleanup(s.db.close)
        with self.assertRaises(ValueError):
            s.set("enabled", "yes")
        for k, (v, lo, hi, _) in live.SETTINGS.items():                                 # значения по умолчанию — внутри своих пределов
            if not isinstance(v, bool):
                self.assertTrue(lo <= v <= hi, k)


class Policy(unittest.TestCase):
    """Правила кода: их не обойти «тихой» правкой."""

    @staticmethod
    def tree(path: str) -> ast.Module:
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            return ast.parse(f.read())

    def test_imports_are_on_the_list(self) -> None:
        allowed = {
            WORK[0]: {"__future__", "contextlib", "fnmatch", "getpass", "glob", "json", "os", "pwd", "queue", "re", "socket", "sqlite3", "struct", "sys", "tempfile",
                      "threading", "time", "traceback", "collections.abc", "typing", "bsccopy_core"},
            WORK[1]: {"__future__", "base64", "hashlib", "hmac", "http.client", "json", "os", "socket", "ssl", "threading", "time", "unicodedata",
                      "collections.abc", "typing", "urllib.parse"}}
        for path, ok in allowed.items():
            got = {a.name for n in ast.walk(self.tree(path)) if isinstance(n, ast.Import) for a in n.names}
            got |= {n.module or "" for n in ast.walk(self.tree(path)) if isinstance(n, ast.ImportFrom)}
            self.assertEqual(got, ok, path)

    def test_no_dangerous_calls(self) -> None:
        for path in WORK:
            for n in ast.walk(self.tree(path)):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                    self.assertNotIn(n.func.id, {"eval", "exec", "compile", "__import__", "globals", "setattr", "delattr"}, f"{path}:{n.lineno}")
                if isinstance(n, ast.Attribute):
                    self.assertNotIn(n.attr, {"system", "popen", "CERT_NONE", "_create_unverified_context", "check_hostname", "verify_mode"}, f"{path}:{n.lineno}")

    def test_secret_is_touched_only_where_it_must_be(self) -> None:
        where = set()
        for path in WORK:
            for f in ast.walk(self.tree(path)):
                if isinstance(f, ast.FunctionDef) and any(isinstance(n, ast.Attribute) and n.attr == "_d" for n in ast.walk(f)):
                    where.add(f.name)
        self.assertEqual(where, {"__init__", "sign", "set_key"})
        for n in ast.walk(self.tree(WORK[0])):                                           # в журнал — ни ключа, ни подписанной транзакции
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "log":
                names = {x.id for x in ast.walk(n) if isinstance(x, ast.Name)} | {x.attr for x in ast.walk(n) if isinstance(x, ast.Attribute)}
                self.assertFalse(names & {"raw", "key", "secret", "_d"} - ({"key"} if "address" in names else set()), n.lineno)

    def test_every_address_is_https_and_known(self) -> None:
        hosts = {"bsc-dataseed2.bnbchain.org", "bsc-dataseed1.ninicoin.io", "bsc-dataseed2.defibit.io", "api.zan.top", "bsc.api.pocket.network",
                 "bsc-mainnet.gateway.tatum.io", "public-bsc-mainnet.fastnode.io", "bsc.drpc.org", "nodes.sequence.app", "bsc-rpc.publicnode.com",
                 "bscrpc.pancakeswap.finance"}
        got = set()
        for path in WORK:
            for n in ast.walk(self.tree(path)):
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and "://" in n.value and " " not in n.value:
                    self.assertRegex(n.value, r"^(https|wss)://")
                    got.add(n.value.split("/")[2])
        self.assertEqual(got, hosts)

    def test_money_goes_only_to_known_contracts(self) -> None:
        """Подписывается только вызов Portal, four.meme, роутеров PancakeSwap, 0x Settler, approve им же или пустой перевод себе."""
        via = live.via([("pcs3", live.WBNB, RARE, 500), ("uni3", RARE, RARE2, 3000), ("portal", RARE2, COIN, 0)])
        self.assertEqual((live.buy_call(via, COIN, ME, 1, 1)["to"], live.sell_call(via, COIN, ME, 1, 1)["to"], live.spender(via)),
                         (live.SETTLER, live.HOLDER, live.HOLDER))
        for r in [x for g in live.routes(COIN) for x in g]:
            self.assertIn(live.buy_call(r, COIN, ME, 1, 1)["to"], (live.PORTAL, live.FOUR, live.FOUR_HELP, live.V2_ROUTER, live.SMART_ROUTER))
            sell = live.sell_call(r, COIN, ME, 1, 1)
            self.assertEqual((sell["to"], sell["value"]), (live.FOUR_HELP if r["k"] == "fourx" else live.spender(r), "0x0"))
        self.assertEqual((live.FOUR, live.FOUR_HELP, live.spender({"k": "fourx"})), (
            "0x5c952063c7fc8610ffdb798152d69f0b9550762b", "0xf251f83e40a78868fcfa3fa4599dad6494e46034", live.FOUR))
        signs = [f.name for f in ast.walk(self.tree(WORK[0])) if isinstance(f, ast.FunctionDef)
                 and any(isinstance(n, ast.Attribute) and n.attr == "sign_tx" for n in ast.walk(f))]
        self.assertEqual(signs, ["submit", "replace"])
        callers = [ast.unparse(n.args[2]) for n in ast.walk(self.tree(WORK[0])) if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute) and n.func.attr == "submit"]
        self.assertEqual(sorted(x.split("(")[0] for x in callers), ["approve_call", "buy_call", "sell_call"])
        with open(os.path.join(ROOT, WORK[0]), encoding="utf-8") as f:
            text = f.read()
        self.assertEqual((live.SETTLER, live.HOLDER, live.UNI_ROUTER), (
            "0x3e62e6b1d3f22408f24f052b5451cdaee061badc", "0x0000000000001ff3684f28c67538d4d072c22734", "0xb971ef87ede563556b2ed4b1c0b0019111dd85d2"))
        self.assertEqual((live.PORTAL, live.V2_ROUTER, live.SMART_ROUTER), (
            "0xe2ce6ab80874fa9fa2aae65d277dd6b8e65c9de0", "0x10ed43c718714eb63d5aa57b78b54704e256024e", "0x13f4ea83d0bd40e75c8222255bc855a974568dd4"))
        self.assertNotIn("transfer(address,uint256)\"", text)                             # вывод монет на чужой адрес не написан вообще

    def test_service_file(self) -> None:
        with open(os.path.join(ROOT, "deploy", "whale-bsccopy.service"), encoding="utf-8") as f:
            unit = f.read()
        for line in ("User=whale-bsccopy", "StateDirectoryMode=0700", "LoadCredential=wallet_key:/etc/whale-bsccopy/wallet_key", "UMask=0077", "LimitCORE=0",
                     "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "CapabilityBoundingSet=", "SystemCallFilter=@system-service",
                     "MemoryDenyWriteExecute=yes", "WatchdogSec=300", "NotifyAccess=main", "Restart=always"):
            self.assertIn("\n" + line + "\n", unit)
        self.assertNotRegex(unit, r"(?i)environment=.*(key|secret|token|phrase)")

    def test_second_wallet_service_differs_only_in_its_own_places(self) -> None:
        with open(os.path.join(ROOT, "tools", "bsccopy-install.sh"), encoding="utf-8") as f:
            sh = f.read()
        rules = re.findall(r"-e '([^']+)'", sh)
        path = os.path.join(ROOT, "deploy", "whale-bsccopy.service")
        out = subprocess.run(["sed", *(x for r in rules for x in ("-e", r)), path], capture_output=True, text=True, check=True).stdout
        with open(path, encoding="utf-8") as f:
            pairs = [(a, b) for a, b in zip(f.read().splitlines(), out.splitlines(), strict=True) if a != b]
        self.assertEqual([b for _, b in pairs], ["Description=Whale BSC spot copy (owner only), wallet %i", "StateDirectory=whale-bsccopy-%i",
                                                 "RuntimeDirectory=whale-bsccopy-%i", "LoadCredential=wallet_key:/etc/whale-bsccopy/wallet_key-%i"])


if __name__ == "__main__":
    unittest.main()
