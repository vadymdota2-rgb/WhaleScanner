#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Реальная торговля — инварианты копирования на тысячах случайных случаев
(зерно фиксировано: нарушение воспроизводится по номеру случая).

Свойства (рынок честный, параметры случайные; PROPS случаев):
  1. Вход — тогда и только тогда, когда: модуль включён, ручной позиции
     владельца на этой же бумаге нет, капитал есть, цена OKX сходится с его
     ценой (±10 %) и не хуже его входа больше чем на COPY_CHASE, размер не
     меньше минимума бумаги, граница цены на шаге — не 0.
  2. Размер — ровно contract_size(капитал × плечо копии) по его ликвидации
     (с Hyperliquid) или по его фактическому плечу, не больше капитал × 10 ×
     COPY_MAX_MARGIN; его данных нет — 5 % × 10×; плечо на OKX — 10.
  3. Ордер — IOC с границей «его вход ± COPY_CHASE» на шаге цены внутрь;
     наша ликвидация не ближе к цене, чем его (объём — вниз по шагу).

Фаззинг (биржа и Hyperliquid отвечают мусором; FUZZ случаев по нескольку
шагов, трейдер то доливает, то закрывает):
  4. Шаг трейдера не бросает ничего, кроме OkxError и OSError.
  5. Ни один ордер не уходит с размером или ценой не конечным положительным
     числом; вход — не больше одного за шаг и только когда своей позиции нет
     (развернулся трейдер — после выхода вход в новую сторону); выход и
     убавка — только своей стороны (reduceOnly или posSide).
  6. Секреты не попадают ни в один файл; файлы состояния — JSON.
"""
import json
import os
import random
import re
import sys
import unittest
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import autotrade_live as lv  # noqa: E402
from autotrade_live_test import MIN, Base, FakeOkx, make_db  # noqa: E402

PROPS = int(os.environ.get("AUTOTRADE_PROPS", "1500"))
FUZZ = int(os.environ.get("AUTOTRADE_FUZZ", "1500"))
NUM_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

GARBAGE = ["NaN", "inf", "-1", "0", "", "abc", None, True, [], {}, "1e999", -5, 0, "1e-30", 10**20, "١٢"]


def rnd_garbage(r: random.Random):
    return r.choice(GARBAGE)


class PropsTest(Base):
    def test_entry_size_and_bound_properties(self) -> None:
        r = random.Random(20261128)
        entered = shared = by_liq = 0
        for case in range(PROPS):
            self.reset()
            self.ex = FakeOkx(r.choice(["net_mode", "long_short_mode"]))
            price = 10 ** r.uniform(-4, 5)
            ct_usd = r.random() < 0.3
            ct_val = Decimal(r.choice(["0.0001", "0.001", "0.01", "0.1", "1", "10", "100"]))
            lot = Decimal(r.choice(["1", "0.1", "0.01"]))
            min_sz = lot * r.choice([1, 1, 5, 100])
            tick = Decimal(r.choice(["0.1", "0.01", "0.0001", "0.00000001", "1"]))
            inst = "BTC-USDT-SWAP"
            ins = {"instId": inst, "state": "live", "ctVal": str(ct_val), "ctMult": "1",
                   "ctValCcy": "USD" if ct_usd else "BTC", "lotSz": str(lot), "minSz": str(min_sz), "tickSz": str(tick)}
            self.ex.instr = {inst: ins}
            side = r.choice([1, -1])
            # Его вход: чаще рядом (вход возможен), иногда далеко (ждём, другой актив).
            ref = price * (1 + (r.uniform(-0.003, 0.003) if r.random() < 0.7 else r.uniform(-0.15, 0.15)))
            self.ex.last = {inst: price}
            self.ex.eq = r.choice([0.0, 50.0, 1000.0, 20_000.0, 1e6 * r.random()])
            manual = r.choice([None] * 7 + ["other", "other", "same"])
            if manual:
                self.ex.pos = [{"instId": "ETH-USD_UM_XPERP-310815" if manual == "other" else inst,
                                "instType": "FUTURES", "pos": "1", "posSide": "net", "avgPx": str(price)}]
            on = r.random() < 0.85
            his_sz = 10 ** r.uniform(-2, 3)
            acct = r.choice([0.0, 1000.0, 50_000.0, 10 ** r.uniform(2, 7)])
            # Hyperliquid: нет ответа / его позиция без ликвидации / с ликвидацией (дальше или ближе).
            hl_kind = r.choice(["none", "noliq", "liq", "liq"])
            liq = price * (1 - side * r.uniform(0.02, 0.9)) if hl_kind == "liq" else 0.0
            self.hl_orders = [] if hl_kind == "none" else self.state_hl(
                ("BTC", repr(side * his_sz), *([repr(liq)] if liq else [])))
            make_db(self.db, [])
            tr = self.trader()
            self.picked()
            self.his("0xt", "BTC", 0, his_sz, "B" if side > 0 else "A", ref, ago=MIN, acct=acct)
            self.on(on)
            tr.step()
            iocs = [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtin")]   # входы — по рынку
            n = lv.core.copy_notional(self.ex.eq, price, side, liq, lv.core.his_leverage(int(his_sz * 1e9), ref, int(acct * 1e9)),
                                      lv.LEVERAGE * lv.COPY_MAX_MARGIN) if self.ex.eq > 0 else 0.0
            notional = n or self.ex.eq * lv.MARGIN_FRAC * lv.LEVERAGE
            want_sz = lv.contract_size(ins, notional, price)
            lim = lv.round_step(ref * (1 + side * (lv.COPY_CHASE + lv.PX_EPS)), tick, ROUND_FLOOR if side > 0 else ROUND_CEILING)
            should = (on and manual != "same" and self.ex.eq > 0 and abs(price / ref - 1) <= lv.MATCH_TOL
                      and side * (price / ref - 1) <= lv.COPY_CHASE + lv.PX_EPS and want_sz > 0 and lim > 0)
            ctx = f"случай {case}: side {side} price {price} ref {ref} eq {self.ex.eq} ct {ct_val} usd {ct_usd} " \
                  f"lot {lot} min {min_sz} on {on} ручная {manual} hl {hl_kind} liq {liq} his {his_sz} acct {acct}"
            self.assertEqual(len(iocs), int(should), ctx)
            if not iocs:
                continue
            entered += 1
            shared += manual == "other"
            m = iocs[0]
            self.assertEqual((Decimal(m["sz"]), m["ordType"], m.get("px")), (want_sz, "market", None), ctx)
            self.assertLessEqual(notional, self.ex.eq * lv.LEVERAGE * lv.COPY_MAX_MARGIN * (1 + 1e-9), ctx)
            self.assertTrue(any(c[1] == "/api/v5/account/set-leverage" and c[2]["lever"] == "10" for c in self.ex.calls), ctx)
            self.assertEqual(len(self.state()["opens"]), 1, ctx)   # рыночный — исполнен
            if liq and n and n < self.ex.eq * lv.LEVERAGE * lv.COPY_MAX_MARGIN:
                by_liq += 1
                coins = float(want_sz) * (float(ct_val) / price if ct_usd else float(ct_val))
                ours = lv.core.liq_price(self.ex.eq, price, coins, side)
                self.assertGreaterEqual(side * (price - ours), side * (price - liq) - 1e-8 * price,   # погрешность дробей (1e-9 — мало для цены 0,02)
                                        f"{ctx}: наша ликвидация {ours} ближе его {liq}")
        self.assertGreater(entered, PROPS // 10)
        self.assertGreater(shared, 0, "ни одного входа при ручной позиции — генератор не проверяет правило")
        self.assertGreater(by_liq, 0, "ни одного входа по его ликвидации — генератор не проверяет размер")


class FuzzTest(Base):
    def chaos(self, r: random.Random, rate: float):
        real = self.ex.__call__

        def t(method, url, headers, body):
            if r.random() >= rate:
                return real(method, url, headers, body)
            kind = r.randrange(7)
            if kind == 0:
                raise OSError("сеть упала")
            if kind == 1:
                return r.choice([None, [], "x", 5, {"code": 0}])
            if kind == 2:
                return {"code": "0", "data": rnd_garbage(r)}
            if kind == 3:
                return {"code": str(r.choice([1, 50000, 50124, 51008, 50119])), "msg": "x", "data": [{"sCode": "51008"}]}
            # Копия: портим ответ, а не записи самой биржи (её ордера и позиции).
            got = json.loads(json.dumps(real(method, url, headers, body)))
            data = got.get("data") if isinstance(got, dict) else None
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item:
                        for k in r.sample(list(item), k=min(len(item), r.randint(1, 3))):
                            item[k] = rnd_garbage(r)
                if kind == 6 and data:
                    data.insert(0, rnd_garbage(r))
            return got

        return t

    def test_garbage_from_exchange_never_breaks_rules(self) -> None:
        r = random.Random(1128)
        for case in range(FUZZ):
            self.reset()
            self.ex = FakeOkx(r.choice(["net_mode", "long_short_mode"]))
            side = r.choice(["B", "A"])
            make_db(self.db, [])
            tr = self.trader()
            self.picked()
            self.his("0xt", "BTC", 0, 0.5, side, 100_000.0, ago=MIN)
            tr.okx._t = self.chaos(r, r.choice([0.1, 0.3, 0.7]))
            self.on()
            his = 0.5
            entries: list[tuple[dict, bool]] = []
            for _step in range(r.randint(1, 5)):
                # Hyperliquid — то честный, то мусор; трейдер то доливает, то закрывает.
                if r.random() < 0.5:
                    self.hl_orders = r.choice([rnd_garbage(r), OSError("нет связи"),
                                               self.state_hl(("BTC", rnd_garbage(r), rnd_garbage(r))),
                                               self.state_hl(("BTC", repr(his if side == "B" else -his)))])
                if r.random() < 0.3:
                    d = r.choice([0.1, 0.25, his])
                    self.his("0xt", "BTC", his if side == "B" else -his, d, "A" if side == "B" else "B", 100_000.0, ago=-1)
                    his = round(his - d, 9)
                known = bool(tr.st.get("opens"))
                before = len(self.ex.orders)
                try:
                    tr.step()
                except (lv.OkxError, OSError):
                    pass
                except Exception as e:  # noqa: BLE001 — это и есть нарушение
                    self.fail(f"случай {case}: шаг бросил {type(e).__name__}: {e}")
                new = [o for o in self.ex.orders[before:] if str(o.get("clOrdId", "")).startswith("wtin")]
                self.assertLessEqual(len(new), 1, f"случай {case}: два входа за шаг")
                for o in self.ex.orders[before:]:
                    cl = str(o.get("clOrdId", ""))
                    if cl.startswith("wtin"):
                        entries.append((o, known))
                    elif cl.startswith(("wtex", "wtrd")):
                        entry = next((e for e, _k in entries if e["instId"] == o["instId"]), None)
                        self.assertIsNotNone(entry, f"случай {case}: выход без входа {o}")
                        if entry is not None:
                            self.assertNotEqual(o["side"], entry["side"], f"случай {case}: {o}")
                            self.assertTrue(o.get("reduceOnly") or o.get("posSide"), f"случай {case}: {o}")
                self.now += r.choice([1, 2, 20]) * MIN
                tr.last_sync = 0
            for o in self.ex.orders:
                ctx = f"случай {case}: {o}"
                self.assertRegex(str(o.get("sz")), NUM_RE, ctx)
                self.assertGreater(Decimal(o["sz"]), 0, ctx)
                if o["ordType"] == "ioc":
                    self.assertRegex(str(o.get("px")), NUM_RE, ctx)
                    self.assertGreater(Decimal(o["px"]), 0, ctx)
            for _o, known in entries:
                self.assertFalse(known, f"случай {case}: второй вход при своей открытой позиции")
            for name in os.listdir(os.path.join(self.dir, "live")):
                with open(os.path.join(self.dir, "live", name), encoding="utf-8") as f:
                    text = f.read()
                self.assertNotIn("SECRET-very-private", text)
                self.assertNotIn("PASS-x", text)
                if name.endswith(".json"):
                    json.loads(text)


if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_live_props: {PROPS} случаев свойств и {FUZZ} — фаззинга: инварианты соблюдены")
    sys.exit(0 if r.wasSuccessful() else 1)
