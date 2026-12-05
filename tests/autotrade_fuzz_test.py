#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Фаззинг торговой службы — до уровня карточки халвинга (npm test там,
здесь — run.sh и CI).

Модель угрозы: OKX или Hyperliquid отвечает чем угодно — сбой, подмена,
взлом, обрыв. Генератор детерминированный (зерно SEED): нарушение
воспроизводится по номеру случая в сообщении.

1. Транспорт: враждебные тела ответа (числа вне float, NaN/Infinity,
   сверхглубокая вложенность, тысячи цифр, двоичный мусор, обрывки,
   больше предела) — через настоящий разбор (http_transport, hl_info) и
   клиент OKX: наружу — только OkxError или годный ответ, никогда другое
   исключение (раньше сверхглубокий JSON ронял шаг RecursionError).
2. Сценарии: три трейдера, три бумаги, кросс и изолированная, net и
   long/short; трейдеры открывают, доливают, закрывают часть и всё,
   разворачиваются; цена ходит; OKX и Hyperliquid то честные, то сбой, то
   мусор (CASES случаев по нескольку шагов). Инварианты каждого шага:
   - шаг бросает только OkxError (сбой биржи), ничего другого;
   - каждый ордер: бумага из каталога, объём — конечное положительное
     десятичное, кратное шагу бумаги и не меньше минимума; цена лимита —
     конечная положительная; режим маржи — isolated или cross; метка —
     своя (wt + вид), уникальная, до 32 знаков; выход и убавка — только на
     закрытие (reduceOnly или posSide) и в сторону, обратную входу;
   - позиции бота — не больше стойла: объём записи ≤ его стойло × 10×
     (кросс: половина стойла × 10×; изолированная — меньше), от капитала,
     который видел сам бот;
   - состояние — JSON и загружается новой службой без потерь записей;
   - ключ, секрет и Passphrase — ни в одном файле.
"""
from __future__ import annotations

import io
import json
import os
import random
import re
import sys
import unittest
import urllib.error
from decimal import Decimal, localcontext
from typing import Any, ClassVar
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import autotrade_live as lv  # noqa: E402
from autotrade_live_test import MIN, Base, FakeOkx, make_db  # noqa: E402

SEED = int(os.environ.get("AUTOTRADE_FUZZ_SEED", str(0x5EED_A070)))   # другое зерно — другие случаи
CASES = int(os.environ.get("AUTOTRADE_FUZZ_DEEP", "300"))
TRANSPORT = int(os.environ.get("AUTOTRADE_FUZZ_TRANSPORT", "3000"))
NUM_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
TAG_RE = re.compile(r"^wt(in|ad|rd|ex)[0-9]{1,15}$")
JUNK: list[Any] = [None, True, False, "", "x", "NaN", "inf", "-inf", "1e999", "-1", "0", "1e-30", -5, 0, 0.5, 10**20,
                   -(10**12), [], {}, [1, 2], {"a": 1}, "١٢", "∞", "0x10"]
# Враждебные тела: числа вне float, NaN/Infinity, глубокая вложенность,
# тысячи цифр, нули, суррогаты, BOM.
EVIL = [b'{"code":"0","data":[{"pos":1e400,"avgPx":-1e400}]}', b"1e400", b'{"code":"0","data":NaN}',
        b'{"code":"0","data":[{"last":Infinity}]}', b"[" * 100_000 + b"]" * 100_000,
        b'{"a":' * 50_000 + b"1" + b"}" * 50_000, b"\x00" * 64, b'{"code":"0","data":[' + b"9" * 5000 + b"]}",
        b'"\\ud800"', b"\xef\xbb\xbf{}", b"", b"{", b'{"code":"0","data":[{}]', b"null", b"[]", b'"x"']


class Reply(io.BytesIO):
    def __enter__(self) -> Reply:
        return self

    def __exit__(self, *_a: object) -> None:
        self.close()


def body(r: random.Random) -> bytes:
    """Тело ответа: враждебное, двоичный мусор, обрывок годного или годное с мусором."""
    roll = r.random()
    if roll < 0.35:
        return r.choice(EVIL)
    if roll < 0.5:
        return bytes(r.getrandbits(8) for _ in range(r.randint(0, 64)))
    good = {"code": r.choice(["0", "0", "1", "50011", 0, None]), "msg": r.choice(["", "x", 5]),
            "data": r.choice([[{"pos": r.choice(JUNK), "instId": r.choice(JUNK), "last": r.choice(JUNK),
                                "totalEq": r.choice(JUNK), "state": r.choice(JUNK), "accFillSz": r.choice(JUNK)}],
                              r.choice(JUNK), [r.choice(JUNK)]]),
            "marginSummary": r.choice([{"accountValue": r.choice(JUNK)}, r.choice(JUNK)]),
            "assetPositions": r.choice([[{"position": {"coin": r.choice(["BTC", r.choice(JUNK)]), "szi": r.choice(JUNK),
                                                       "entryPx": r.choice(JUNK), "leverage": r.choice(JUNK)}}],
                                        r.choice(JUNK)])}
    raw = json.dumps(good).encode()
    return raw[: r.randint(0, len(raw))] if roll < 0.65 else raw


class TransportFuzzTest(unittest.TestCase):
    def test_hostile_bodies_never_escape_as_other_errors(self) -> None:
        r = random.Random(SEED)
        okx = lv.Okx("KEY-x", "SECRET-very-private", "PASS-x", False)
        calls = [okx.positions, lambda: okx.quote("BTC-USDT-SWAP"), okx.equity,
                 okx.instruments, lambda: okx.get_order("BTC-USDT-SWAP", cl_id="wtin1"), okx.config,
                 lambda: okx.trade_fee("SWAP"), lambda: okx.closed("BTC-USDT-SWAP"), lambda: okx.history("BTC-USDT-SWAP")]
        tr = lv.Trader.__new__(lv.Trader)   # только разбор ответа Hyperliquid (_hl_state) — без каталога и файлов
        tr.hl = tr.hl_fresh = lv.hl_info
        tr.hl_down_at, tr.hl_down_said, tr._logged, tr.clock = 0, False, {}, lambda: 0
        tr._log = lambda _s: None
        tr.st = {"events": []}
        tr.event = lambda _s: None   # type: ignore[method-assign]
        for case in range(TRANSPORT):
            raw = body(r)
            with mock.patch.object(lv._OPENER, "open", side_effect=lambda *_a, _raw=raw, **_k: Reply(_raw)), \
                    mock.patch.object(lv, "hl_budget_path", None):
                fn = r.choice(calls)
                try:
                    got = fn()
                except lv.OkxError:
                    pass
                except Exception as e:  # noqa: BLE001 — это и есть нарушение
                    self.fail(f"случай {case}: {type(e).__name__}: {e} на {raw[:60]!r}")
                else:
                    self.assertIsInstance(got, (list, dict, tuple, float, type(None)), f"случай {case}")
                try:
                    got_hl = tr._hl_state("0x" + "a" * 40)
                except Exception as e:  # noqa: BLE001
                    self.fail(f"случай {case}: Hyperliquid — {type(e).__name__}: {e} на {raw[:60]!r}")
                if got_hl is not None:
                    pos, acct = got_hl
                    self.assertTrue(all(p[0].is_finite() for p in pos.values()) and acct >= 0, f"случай {case}")

    def test_oversized_and_broken_connections(self) -> None:
        url = "https://www.okx.com/api/v5/account/balance"
        with mock.patch.object(lv._OPENER, "open", return_value=Reply(b" " * (lv.MAX_REPLY + 1))), \
                self.assertRaises(lv.OkxError) as e:
            lv.http_transport("GET", url, {}, None)
        self.assertEqual(e.exception.code, "size")
        for err in (urllib.error.URLError("x"), TimeoutError(), ConnectionResetError(), MemoryError()):
            with mock.patch.object(lv._OPENER, "open", side_effect=err):
                if isinstance(err, MemoryError):
                    with self.assertRaises(MemoryError):   # память кончилась — не маскируем под сбой сети
                        lv.http_transport("GET", url, {}, None)
                else:
                    with self.assertRaises(lv.OkxError):
                        lv.http_transport("GET", url, {}, None)


class ScenarioFuzzTest(Base):
    COINS: ClassVar[dict[str, tuple[str, float, list[float]]]] = {"BTC": ("BTC-USDT-SWAP", 100_000.0, [0.1, 0.5, 1.0]), "STX": ("STX-USDT-SWAP", 0.5, [1000.0, 5000.0]),
             "kPEPE": ("PEPE-USDT-SWAP", 0.01, [1000.0, 50_000.0])}

    def chaos(self, r: random.Random, rate: float) -> Any:
        real = self.ex.__call__

        def t(method: str, url: str, headers: dict[str, str], body_: bytes | None) -> Any:
            if r.random() >= rate:
                return real(method, url, headers, body_)
            kind = r.randrange(8)
            if kind == 0:
                raise lv.OkxError("net", "сеть: обрыв")   # как http_transport при сбое сети
            if kind == 1:
                return r.choice([None, [], "x", 5, {"code": 0}])
            if kind == 2:
                return {"code": "0", "data": r.choice(JUNK)}
            if kind == 3:
                code = r.choice(["1", "50000", "50004", "50011", "50124", "51008", "51001", "50119", "51603"])
                return {"code": code, "msg": "x", "data": [{"sCode": code}]}
            if kind == 4:   # ушло, а ответ потерян (биржа сделала, бот не знает)
                real(method, url, headers, body_)
                raise lv.OkxError("net", "сеть: ответ потерян")
            got = json.loads(json.dumps(real(method, url, headers, body_)))
            data = got.get("data") if isinstance(got, dict) else None
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item:
                        for k in r.sample(list(item), k=min(len(item), r.randint(1, 3))):
                            item[k] = r.choice(JUNK)
                if kind == 7 and data:
                    data.insert(0, r.choice(JUNK))
            return got
        return t

    def hl_chaos(self, r: random.Random, rate: float) -> Any:
        def hl(payload: dict[str, Any]) -> Any:
            if r.random() >= rate:
                return self.book_state(payload)
            kind = r.randrange(5)
            if kind == 0:
                raise lv.OkxError("net", "Hyperliquid: сеть")
            if kind == 1:
                return r.choice(JUNK)
            if kind == 2:
                return {"marginSummary": {"accountValue": r.choice(JUNK)}, "assetPositions": r.choice(JUNK)}
            st = json.loads(json.dumps(self.book_state(payload)))
            for ap in st["assetPositions"]:
                p = ap["position"]
                for k in r.sample(["szi", "entryPx", "leverage", "marginUsed"], k=r.randint(1, 2)):
                    p[k] = r.choice(JUNK)
            if kind == 4:
                st["assetPositions"] = []   # «позиций нет» — неполный ответ
            return st
        return hl

    def act(self, r: random.Random, held: dict[tuple[str, str], float]) -> None:
        """Ход трейдера: открыть, долить, закрыть часть или всё, развернуться."""
        w = r.choice(["0xt", "0xu", "0xv"])
        coin = r.choice(list(self.COINS))
        _inst, px, sizes = self.COINS[coin]
        cur = held.get((w, coin), 0.0)
        roll = r.random()
        if cur == 0 or roll < 0.25:
            sz = r.choice(sizes) + (abs(cur) if cur and roll < 0.1 else 0)   # открыть (или развернуться)
            side = r.choice("BA") if cur == 0 or roll >= 0.1 else ("A" if cur > 0 else "B")
        elif roll < 0.5:
            sz, side = r.choice(sizes), "B" if cur > 0 else "A"           # долить
        else:
            sz = abs(cur) if roll < 0.75 else round(abs(cur) * r.choice([0.3, 0.5, 0.95]), 9)
            side = "A" if cur > 0 else "B"                                 # закрыть всё или часть
        self.his(w, coin, cur, sz, side, px * r.uniform(0.997, 1.003), ago=r.choice([0, MIN]),
                 lev=r.choice([3, 5, 10, 20, 40]), acct=r.choice([5_000.0, 20_000.0, 200_000.0]))
        held[(w, coin)] = round(cur + (sz if side == "B" else -sz), 9)

    def test_scenarios_keep_every_invariant(self) -> None:
        r = random.Random(SEED + 1)
        kinds: dict[str, int] = {}
        for case in range(CASES):
            self.reset()
            self.ex = FakeOkx(r.choice(["net_mode", "long_short_mode"]))
            self.ex.instr["PEPE-USDT-SWAP"]["ctVal"] = "1000"
            self.ex.last["PEPE-USDT-SWAP"] = 0.00001 * 1000
            self.ex.rest = r.random() < 0.3
            make_db(self.db, [])
            tr = self.trader()
            for w in ("0xt", "0xu", "0xv"):
                self.picked(w)
            self.cross = {w for w in ("0xt", "0xu", "0xv") if r.random() < 0.4}
            tr.okx._t = self.chaos(r, r.choice([0.0, 0.1, 0.3, 0.6]))
            self.hl_orders = self.hl_chaos(r, r.choice([0.0, 0.1, 0.3, 0.6]))
            self.on(r.random() < 0.9)
            held: dict[tuple[str, str], float] = {}
            tags: set[str] = set()
            max_eq = 0.0
            for _step in range(r.randint(4, 14)):
                for _ in range(r.randint(0, 2)):
                    self.act(r, held)
                for inst, (_i, px, _s) in ((v[0], v) for v in self.COINS.values()):
                    base = px if inst != "PEPE-USDT-SWAP" else 0.01
                    self.ex.last[inst] = base * r.uniform(0.98, 1.02)
                if self.ex.rest and self.ex.orders and r.random() < 0.5:
                    o = r.choice(self.ex.orders)
                    if o.get("state") == "live":
                        o.update(state=r.choice(["filled", "canceled", "partially_filled"]),
                                 accFillSz=o["sz"] if r.random() < 0.5 else "0", avgPx=o.get("px", "1"))
                before = len(self.ex.orders)
                try:
                    tr.step()
                except lv.OkxError:
                    pass
                except Exception as e:  # noqa: BLE001 — это и есть нарушение
                    self.fail(f"случай {case}: шаг бросил {type(e).__name__}: {e}")
                max_eq = max(max_eq, tr.equity)
                for o in self.ex.orders[before:]:
                    self.check_order(case, o, tags, tr)
                    kinds[str(o.get("clOrdId", ""))[:4]] = kinds.get(str(o.get("clOrdId", ""))[:4], 0) + 1
                self.check_bounds(case, tr, max_eq)
                self.now += r.choice([5, 30, 60, 300]) * 1000
                tr.last_sync = 0 if r.random() < 0.8 else tr.last_sync
            self.check_files(case)
        # Фаззинг гоняет всю торговлю, а не только отказы: входы, доливы, убавки, выходы.
        for kind, share in (("wtin", 0.5), ("wtex", 0.1), ("wtad", 0.02), ("wtrd", 0.02)):
            self.assertGreaterEqual(kinds.get(kind, 0), CASES * share, f"{kind}: мало случаев — {kinds}")

    def check_order(self, case: int, o: dict[str, Any], tags: set[str], tr: lv.Trader) -> None:
        ctx = f"случай {case}: {o}"
        real = self.ex.instr.get(o.get("instId", "")) or {}
        self.assertTrue(real, ctx)
        # Шаг и минимум — как их видит бот (испорченный каталог биржа отклонит сама);
        # деньги — по настоящему размеру контракта, если бот видит его верно.
        ins = tr.instr.get(o["instId"], real)
        sz = str(o.get("sz"))
        self.assertRegex(sz, NUM_RE, ctx)
        self.assertGreater(Decimal(sz), 0, ctx)
        with localcontext() as dc:
            dc.prec = 200   # шаг из испорченного каталога бывает и «1e-30»
            self.assertEqual(Decimal(sz) % Decimal(str(ins["lotSz"])), 0, f"{ctx}: не кратно шагу")
        self.assertGreaterEqual(Decimal(sz), Decimal(ins["minSz"]), ctx)
        if str(o.get("clOrdId", "")).startswith("wtin") and all(ins.get(k) == real.get(k) for k in lv.CONTRACT_KEYS):
            usd = Decimal(sz) * Decimal(real["ctVal"]) * Decimal(repr(self.ex.last[o["instId"]]))
            cap = Decimal(repr(max(tr.equity, 1.0))) / lv.MAX_OPEN * Decimal("5.25")
            self.assertLessEqual(usd, cap, f"{ctx}: вход больше пяти стойл")
        if "px" in o:
            self.assertRegex(str(o["px"]), NUM_RE, ctx)
            self.assertGreater(Decimal(o["px"]), 0, ctx)
        self.assertIn(o.get("tdMode"), ("isolated", "cross"), ctx)
        self.assertIn(o.get("side"), ("buy", "sell"), ctx)
        cl = str(o.get("clOrdId", ""))
        self.assertRegex(cl, TAG_RE, ctx)
        self.assertLessEqual(len(cl), 32, ctx)
        self.assertNotIn(cl, tags, f"{ctx}: метка повторилась")
        tags.add(cl)
        if cl.startswith(("wtex", "wtrd")):
            self.assertTrue(o.get("reduceOnly") or o.get("posSide"), f"{ctx}: закрытие — только на закрытие")
            if o.get("posSide"):
                self.assertEqual(o["side"], "sell" if o["posSide"] == "long" else "buy", ctx)

    def check_bounds(self, case: int, tr: lv.Trader, max_eq: float) -> None:
        # Объём записи — не больше стойла × 10× (кросс: половина стойла × 10× = 5 стойл), от капитала, что видел бот.
        cap = max(max_eq, 1.0) / lv.MAX_OPEN
        for op in tr.st["opens"]:
            limit = cap * lv.core.COPY_CROSS_SHARE * lv.core.COPY_MAX_LEV * 1.05 + 1.0
            self.assertLessEqual(lv.num(op.get("notional")), limit * 2, f"случай {case}: {op['inst']} больше стойла")

    def check_files(self, case: int) -> None:
        live = os.path.join(self.dir, "live")
        for name in os.listdir(live):
            with open(os.path.join(live, name), encoding="utf-8") as f:
                text = f.read()
            for secret in ("KEY-x", "SECRET-very-private", "PASS-x"):
                self.assertNotIn(secret, text, f"случай {case}: {name}")
            if name.endswith(".json"):
                json.loads(text)
        if not os.path.exists(os.path.join(live, "state.json")):
            return   # шаг ни разу не дошёл до записи (OKX молчал с первого запроса)
        st = self.state()
        again = self.trader()
        self.assertEqual(len(again.st["opens"]), len(st["opens"]), f"случай {case}: записи позиций потерялись при загрузке")


if __name__ == "__main__":
    unittest.main()
