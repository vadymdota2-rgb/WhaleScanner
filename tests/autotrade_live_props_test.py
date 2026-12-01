#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Реальная торговля — инварианты копирования на тысячах случайных случаев
(зерно фиксировано: нарушение воспроизводится по номеру случая).

Свойства (рынок честный, параметры случайные; PROPS случаев):
  1. Вход — тогда и только тогда, когда: модуль включён, ручной позиции
     владельца на этой же бумаге нет, доступная маржа есть, цена OKX
     сходится с его ценой (±10 %) и не хуже его входа больше чем на
     COPY_CHASE, размер не меньше минимума бумаги.
  2. Размер — ровно contract_size(маржа × плечо) по core.copy_size: его
     доля капитала от стойла — трети нашего капитала (с Hyperliquid — нет
     ответа, нет и сигнала), плечо — его, не выше 10×; его данных нет — 5 %
     стойла × 10×; маржа не больше стойла и доступной; плечо выставлено на
     OKX для изолированной маржи.
  3. Ордер — рыночный (без цены), изолированная маржа; объём — вниз по шагу.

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
from decimal import Decimal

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
        """Вход: изолированная маржа — его доля капитала от стойла (трети
        нашего капитала; core.copy_size: с Hyperliquid — его маржа, плечо и
        капитал; нет — из его сделки в базе; ничего — 5 % × 10×), плечо — его,
        не выше 10×; объём — на шаге бумаги; маржа не больше доступной."""
        r = random.Random(20261128)
        entered = shared = by_hl = capped = 0
        for case in range(PROPS):
            self.reset()
            self.ex = FakeOkx(r.choice(["net_mode", "long_short_mode"]))
            price = 10 ** r.uniform(-4, 5)
            ct_usd = r.random() < 0.3
            ct_val = Decimal(r.choice(["0.0001", "0.001", "0.01", "0.1", "1", "10", "100"]))
            lot = Decimal(r.choice(["1", "0.1", "0.01"]))
            min_sz = lot * r.choice([1, 1, 5, 100])
            inst = "BTC-USDT-SWAP"
            ins = {"instId": inst, "state": "live", "ctVal": str(ct_val), "ctMult": "1",
                   "ctValCcy": "USD" if ct_usd else "BTC", "lotSz": str(lot), "minSz": str(min_sz)}
            self.ex.instr = {inst: ins}
            side = r.choice([1, -1])
            # Его вход: чаще рядом (вход возможен), иногда далеко (ждём, другой актив).
            ref = price * (1 + (r.uniform(-0.003, 0.003) if r.random() < 0.7 else r.uniform(-0.15, 0.15)))
            self.ex.last = {inst: price}
            self.ex.eq = r.choice([0.0, 50.0, 1000.0, 20_000.0, 1e6 * r.random()])
            manual = r.choice([None] * 7 + ["other", "other", "same"])
            used = 0.0
            if manual:
                used = r.choice([0.0, self.ex.eq * r.random()])   # ручная изолированная — её маржа не наша
                self.ex.pos = [{"instId": "ETH-USD_UM_XPERP-310815" if manual == "other" else inst,
                                "instType": "FUTURES", "pos": "1", "posSide": "net", "avgPx": str(price),
                                **({"margin": repr(used)} if used else {})}]
            on = r.random() < 0.85
            his_sz = 10 ** r.uniform(-2, 3)
            acct = r.choice([0.0, 1000.0, 50_000.0, 10 ** r.uniform(2, 7)])
            lev_db = r.choice([0, 1, 3, 10, 20, 50])
            # Hyperliquid (единственный источник входов): нет ответа — нет сигнала;
            # его позиция без плеча и маржи / с ними.
            hl_kind = r.choice(["none", "pos", "full", "full"])
            hl_lev, hl_margin, hl_acct = r.choice([1, 5, 10, 25, 40]), his_sz * ref / 10 * r.uniform(0.5, 2), 10 ** r.uniform(2, 7)
            self.hl_orders = [] if hl_kind == "none" else self.state_hl(
                ("BTC", repr(side * his_sz), "0", *([str(hl_lev), repr(hl_margin)] if hl_kind == "full" else [])),
                acct=repr(hl_acct), px=repr(ref))
            make_db(self.db, [])
            tr = self.trader()
            self.picked()
            self.his("0xt", "BTC", 0, his_sz, "B" if side > 0 else "A", ref, ago=MIN, acct=acct, lev=lev_db)
            self.on(on)
            tr.step()
            ins_ = [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtin")]   # входы — по рынку
            avail = max(0.0, self.ex.eq - used)
            cap = self.ex.eq / lv.MAX_OPEN   # стойло — треть капитала
            if hl_kind == "full":
                margin, lev = lv.core.copy_size(cap, int(his_sz * 1e9) / 1e9 * ref, hl_lev, hl_acct, hl_margin)
            else:
                margin, lev = lv.core.copy_size(cap, int(his_sz * 1e9) / 1e9 * ref, 0, hl_acct)   # плечо неизвестно
            if margin <= 0:
                margin, lev = cap * lv.MARGIN_FRAC, lv.LEVERAGE
            margin = min(margin, avail)
            notional = margin * lev
            want_sz = lv.contract_size(ins, notional, price)
            should = (on and hl_kind != "none" and manual != "same" and avail > 0 and abs(price / ref - 1) <= lv.MATCH_TOL
                      and side * (price / ref - 1) <= lv.COPY_CHASE + lv.PX_EPS and want_sz > 0)
            ctx = f"случай {case}: side {side} price {price} ref {ref} eq {self.ex.eq} used {used} ct {ct_val} usd {ct_usd} " \
                  f"lot {lot} min {min_sz} on {on} ручная {manual} hl {hl_kind} {hl_lev} {hl_margin} {hl_acct} his {his_sz} " \
                  f"acct {acct} lev {lev_db}"
            self.assertEqual(len(ins_), int(should), ctx)
            if not ins_:
                continue
            entered += 1
            shared += manual == "other"
            by_hl += hl_kind == "full"
            capped += (hl_lev if hl_kind == "full" else lev_db) > lv.core.COPY_MAX_LEV
            m = ins_[0]
            self.assertEqual((Decimal(m["sz"]), m["ordType"], m.get("px"), m["tdMode"]), (want_sz, "market", None, "isolated"), ctx)
            self.assertLessEqual(margin, min(avail, cap) * (1 + 1e-9), ctx)
            self.assertLessEqual(lev, lv.core.COPY_MAX_LEV, ctx)
            self.assertTrue(any(c[1] == "/api/v5/account/set-leverage" and c[2]["lever"] == str(lev)
                                and c[2]["mgnMode"] == "isolated" for c in self.ex.calls), ctx)
            self.assertEqual(len(self.state()["opens"]), 1, ctx)   # рыночный — исполнен
        self.assertGreater(entered, PROPS // 10)
        self.assertGreater(shared, 0, "ни одного входа при ручной позиции — генератор не проверяет правило")
        self.assertGreater(by_hl, 0, "ни одного входа по данным Hyperliquid — генератор не проверяет размер")
        self.assertGreater(capped, 0, "ни одного входа при его плече выше 10 — генератор не проверяет предел")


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
                                               self.state_hl(("BTC", repr(his if side == "B" else -his)), acct="20000")])
                if r.random() < 0.3:
                    d = r.choice([0.1, 0.25, his])
                    self.his("0xt", "BTC", his if side == "B" else -his, d, "A" if side == "B" else "B", 100_000.0, ago=-1)
                    his = round(his - d, 9)
                # Своя позиция до шага: запись есть и на бирже позиция есть (выход
                # прошлого шага исполнился — запись снимет сверка этого шага, и вход
                # после разворота трейдера — законный); вышли за шаг (wtex) — уже нет.
                known = bool(tr.st.get("opens")) and bool(self.ex.pos)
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
                        known = True
                    elif cl.startswith(("wtex", "wtrd")):
                        known = known and not cl.startswith("wtex")
                        # Последний вход по бумаге: трейдер мог развернуться — новый вход в другую сторону.
                        entry = next((e for e, _k in reversed(entries) if e["instId"] == o["instId"]), None)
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
                if "px" in o:   # лимит мейкера (доливы и убавки)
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
