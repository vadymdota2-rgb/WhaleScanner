#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Мутационная проверка реальной торговли: python3 tools/mutate-autotrade.py

Портим tools/autotrade_live.py, autotrade_replay.py и autotrade_core.py по
одному месту (правило владельца, граница, знак, защита) и гоняем тесты.
Убитая мутация — тесты заметили порчу; выжившая — дыра в тестах. Файл после каждой мутации возвращается как был.
Эквивалентные мутации (не меняют ничего наблюдаемого) помечены и в счёт не
идут.
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "tools", "autotrade_live.py")
CORE_PATH = os.path.join(ROOT, "tools", "autotrade_core.py")  # отбор трейдеров, размер по ликвидации, база — общие с бэктестом
RP_PATH = os.path.join(ROOT, "tools", "autotrade_replay.py")    # бэктест-повтор по правилам живого бота
TESTS = ["tests/autotrade_live_test.py", "tests/autotrade_live_security_test.py", "tests/autotrade_live_props_test.py",
         "tests/autotrade_replay_test.py", "tests/autotrade_core_test.py"]
ENV = {**os.environ, "AUTOTRADE_PROPS": "400", "AUTOTRADE_FUZZ": "400", "AUTOTRADE_SCALE_ROWS": "20000",
       "PYTHONDONTWRITEBYTECODE": "1"}
# Свеча «по началу» в повторе: все запросы свечи — ровно на её начале
# (решение — открытие свечи), округление ничего не меняет — наблюдаемо то же
# самое (оставлено как защита).
EQUIV: set[str] = {"повтор: свеча — по началу"}

MUTS = [
    # Вход: ордер, граница, размер
    ("MATCH_TOL = 0.10", "MATCH_TOL = 0.02", "другой актив — расхождение цен больше 10 %"),
    # Правила владельца
    ('        st["opens"] = opens[:OPENS_KEEP]', '        st["opens"] = opens[:MAX_OPEN]', "записи позиций — не по MAX_OPEN"),
    ('OPENS_KEEP = 12 ', 'OPENS_KEEP = 13 ', "записей позиций — не больше 12"),
    ("    if bts.proc is not None:\n        bts.restart_for_update()", "    if False:\n        bts.restart_for_update()", "код обновился — пересчёт заново новым кодом"),
    ("    if mtimes(me) == stamp:\n        return False", "    if True:\n        return False", "код обновился — служба перезапускается"),
    ("        self._done(None, \"код обновился — пересчёт начат заново новой версией\")\n        with open(", "        self._done(None, \"код обновился — пересчёт начат заново новой версией\")\n        if False:\n          with open(", "код обновился — пересчёт заказан заново"),
    ("            if 0 < done < total and spent > 60:", "            if False:", "ход пересчёта — сколько осталось"),
    ("max(1, round(spent * (total - done) / done / 60))", "max(1, round(spent * total / done / 60))", "осталось — по оставшимся сделкам"),
    ('        con = self._kept if self.keep and self._kept is not None else core.open_ro(self.db)', '        con = core.open_ro(self.db)', "бэктест — одно соединение с базой"),
    ("        if len(mine) >= MAX_OPEN:", "        if len(mine) > MAX_OPEN:", "больше MAX_OPEN своих — не открываем"),
    ("                    or any(o[\"inst\"] == op[\"inst\"] for o in opens):", "                    or False:", "состояние: повтор бумаги — одна запись"),
    ("        self.st[\"opens\"] = [o for o in self.st[\"opens\"] if (o[\"inst\"], o[\"side\"]) != (op[\"inst\"], op[\"side\"])]\n", "",
     "закрытая — из своих позиций"),
    ('COPY_WAIT_MS = 2 * 3_600_000', 'COPY_WAIT_MS = 3 * 3_600_000', "копия: цену ждём 2 часа (в коде)"),
    ('                self.watch.pop(key, None)   # трейдер вышел', '                pass   # трейдер вышел', "копия: трейдер вышел, пока ждали, — сигнал снят"),
    ("            if key in self.miss_wait:\n                continue", "            if False:\n                continue",
     "ордер входа не исполнился — минута до повтора"),
    ("                self.miss_wait[key] = now + MISS_WAIT_MS", "                self.miss_wait[key] = now",
     "ордер входа не исполнился — именно минута"),
    ("PX_EPS = 1e-9", "PX_EPS = 0.0", "цена ровно на границе — допуск погрешности дроби"),
    ("MARGIN_FRAC = 0.05", "MARGIN_FRAC = 0.10", "размер без его данных — 5 % × 10×"),
    ("        if len(mine) >= MAX_OPEN:\n            return self._skip(\"own_open\"", "        if False:\n            return self._skip(\"own_open\"",
     "своя позиция есть — вторую не открываем"),
    ("        if unknown:\n", "        if False:\n", "своя непринятая позиция — новых входов нет"),
    ('"ordType": "market", "sz": fmt_dec(sz), "clOrdId": cl, **self._ps(s["side"])}', '"ordType": "post_only", "sz": fmt_dec(sz), "clOrdId": cl, **self._ps(s["side"])}', "вход — рыночный ордер"),
    ("{\"posSide\": \"long\" if side > 0 else \"short\"}", "{\"posSide\": \"short\" if side > 0 else \"long\"}", "сторона позиции в long/short"),
    ("\n    sz = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step",
     "\n    sz = (qty / step).to_integral_value(rounding=ROUND_CEILING) * step", "размер — вниз по шагу бумаги"),
    ("    return sz if sz >= min_sz else Decimal(0)", "    return sz", "размер — не меньше минимального ордера"),
    ("in_usd = str(ins.get(\"ctValCcy\", \"\")).upper() in (\"USD\", \"USDC\", \"USDT\")\n    qty",
     "in_usd = False\n    qty", "контракт в долларах"),
    # Ревизия: ни второго рыночного ордера, ни чужой позиции за свою
    ("        if self.st.get(\"entering\"):\n            return self._skip(\"entering\"", "        if False:\n            return self._skip(\"entering\"",
     "вход не подтверждён — новых нет"),
    ("if self.st.get(\"entering\") and not (e.code.isdigit() and len(e.code) == 5):", "if False:",
     "ошибка шлюза на ордер — не отказ, а сверка"),
    ("        if state in (\"canceled\", \"mmp_canceled\") or (not state and", "        if (not state and", "лимит снят без исполнения — входа нет"),
    ("        got = min(size_of(o.get(\"accFillSz\")), ordered) if ordered > 0 else", "        got = size_of(o.get(\"accFillSz\")) if ordered > 0 else", "лимит: не больше заказанного"),
    ('COPY_CHASE = 0.002 ', 'COPY_CHASE = 0.003 ', "копия: вход не хуже 0,2 % (в коде)"),
    ('        if day == self.leaders_day:\n            return', '        if False:\n            return', "трейдеры — раз в сутки"),
    ('        start = day * core.DAY_MS\n        try:', '        start = now\n        try:', "трейдеры — до начала суток (без будущего)"),
    ('start - core.LEADER_DAYS * core.DAY_MS, start)\n        except', '0, start)\n        except', "трейдеры — за 30 дней"),
    ('"wallets": len(res), "funnel": funnel,', '"wallets": len(res),', "отбор по шагам — во вкладке"),
    ('COPY_MIN_STEP = 0.05 ', 'COPY_MIN_STEP = 0.0 ', "копия — мелочь не гоняем"),
    ('if hl is not None and (core.copy_closed(his_hl, max(his_hl, int(cp["his0"]))) or', 'if hl is not None and (his_hl == 0 or', "копия — по Hyperliquid закрыл 90 % до входа — не входим"),
    ('or (hl[0] > 0) != (s["side"] > 0)):\n            return self._skip("whale_out", f"трейдер', '):\n            return self._skip("whale_out", f"трейдер', "копия — по Hyperliquid развернул до входа — не входим"),
    ('            cp["his_now"] = cp["his_prev"] = his_hl\n', '', "копия — его позиция с Hyperliquid при входе"),
    ('            margin, lev = core.copy_size(cap, his_n, num(cp.get("lev")), num(cp.get("acct")) / NANOS, cross=cross)', '            margin, lev = 0.0, LEVERAGE', "копия — без Hyperliquid — по его сделке в базе"),
    ('if hl is not None and hl[1] > 0 and hl[2] > 0 and hl[3] > 0:   # с Hyperliquid — всё сразу', 'if False:', "копия — с Hyperliquid — его маржа, плечо и капитал"),
    ('        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', '        if False:', "копия: цена хуже 0,2 % — ждём"),
    ('        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', '        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE:', "копия: ровно 0,2 % — можно"),
    ('        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', '        if (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', "копия: шорт — цена не ниже его входа × 0,998"),
    ('        if inst in {str(p.get("instId")) for p in self.positions}:', '        if False:', "ручная позиция на бумаге — не входим"),
    ('                or dec(ins.get("minSz")) is None:', '                or False:', "мусор в каталоге — не входим"),
    ('"why": "ликвидация" if str(h.get("type")) in ("3", "4")\n                 else "трейдер вышел" if isinstance(op.get("exit"), dict) else "закрыта",', '"why": "ликвидация" if str(h.get("type")) in ("3", "4")\n                 else "закрыта",', "выход вслед за трейдером — «трейдер вышел»"),
    ('"ликвидация" if str(h.get("type")) in ("3", "4")', '"ликвидация" if False', "ликвидация OKX — «ликвидация» в сделке"),
    ('        if self.clock() - num(op.get("opened")) < 60_000:\n            return  # биржа', '        if False:\n            return  # биржа', "только что открытая — биржа ещё не показала"),
    ('        if not hist and self.clock() - num(op.get("gone_at"), self.clock()) < 300_000:', '        if False:', "истории закрытия нет — ждём 5 минут"),
    ('            why = self._copy_follow(op) if isinstance(op.get("copy"), dict) else ""', '            why = ""', "выход и подстройка — вслед за трейдером"),
    ('                self.watch.pop(key, None)\n                self.last_sync = 0\n                break', '                self.last_sync = 0\n                break', "копия: вошли — этот сигнал снят"),
    ('        self.watch = {k: s for k, s in self.watch.items() if now - s["ts"] <= COPY_WAIT_MS}', '        self.watch = self.watch', "ожидание цены — не дольше 2 часов"),
    ('            if key in seen or now - s["ts"] > COPY_WAIT_MS or s.get("wallet") not in self.leaders:', '            if key in seen or now - s["ts"] > COPY_WAIT_MS:', "сигналы — только отобранных трейдеров"),
    ('        return (s["coin"], s["side"], s.get("wallet", ""))', '        return (s["coin"], s["side"], "")', "ждём за каждым трейдером отдельно"),
    ('        if not isinstance(e, dict) or not e.get("cl") or not num(e.get("last")) > 0 or any(', '        if not isinstance(e, dict) or any(', "запись «входим» без метки или цены — снята"),
    ('tr.st["market_block"] = {k: v for k, v in mb.items() if isinstance(v, dict) and ms - num(v.get("at")) < MARKET_PAUSE_MS}', 'tr.st["market_block"] = {k: v for k, v in mb.items() if isinstance(v, dict)}', "очистка: пауза рынка истекла"),
    ('        if his > 0 and core.copy_closed(int(his), peak):\n            return (f"трейдер', '        if False:\n            return (f"трейдер', "копия — закрыл 90 % — закрываем всё"),
    ('        peak = cp["his_max"] = int(max(num(cp.get("his_max")), num(cp.get("his0")), his))', '        peak = cp["his_max"] = int(max(num(cp.get("his0")), his))', "копия — 90 % от самой большой его позиции"),
    ('            got = self._copy_resize(op, base * his / prev)', '            got = self._copy_resize(op, base)', "копия — в той же пропорции"),
    ('            if got == "done" or (got == "small" and abs(num(op.get("size")) - base) > 1e-12):', '            if True:', "копия — не вышло — повтор"),
    ('            diff = min(diff, contract_size(ins, self.slot_room(op) * num(op.get("lev"), LEVERAGE), px))\n', '', "копия — долив не больше места в стойле"),
    ('        used = sum(max(0.0, num(p.get("margin")) or num(p.get("imr"))) for p in self.positions)', '        used = 0.0', "доступная маржа — без маржи открытых позиций"),
    ('        td = "cross" if cross else "isolated"', '        td = "cross"', "вход — изолированная маржа у изолированного трейдера"),
    ('        td = "cross" if cross else "isolated"', '        td = "isolated"', "вход — кросс у кросс-трейдера"),
    ('"tdMode": td, "side": "buy" if s["side"] > 0 else "sell",', '"tdMode": "isolated", "side": "buy" if s["side"] > 0 else "sell",', "вход — ордер в режиме трейдера"),
    ('                                isinstance(lv_, dict) and lv_.get("type") == "cross")', '                                False)', "его режим маржи — с Hyperliquid"),
    ('    return "isolated" if op.get("td") == "isolated" else "cross"', '    return "cross"', "ордера позиции — в её режиме маржи"),
    ('"lever": str(lever), "mgnMode": mode,', '"lever": str(lever), "mgnMode": "isolated",', "плечо — в режиме маржи позиции"),
    ('            if self.lever_set.get(f"{inst}:{ps}:{td}") != lev:', '            if self.lever_set.get(f"{inst}:{ps}:{td}") is None:', "плечо — заново, если у сигнала другое"),
    ('        if inst in mine:\n            return self._skip("own_same"', '        if False:\n            return self._skip("own_same"', "по одной позиции на бумагу"),
    ('MAX_OPEN = 3 ', 'MAX_OPEN = 4 ', "позиций — до 3"),
    ('self.slot_room(op) * num(op.get("lev"), LEVERAGE)', 'self.available() * num(op.get("lev"), LEVERAGE)', "долив — пока маржа позиции меньше 95 % её стойла"),
    ('inst == waiting or inst in mine or', 'inst == waiting or', "сверка — своя записанная не принимается заново"),
    ('            margin, lev, cross = cap * MARGIN_FRAC, LEVERAGE, False', '            margin, lev, cross = cap, LEVERAGE, False', "копия — данных нет — 5 % стойла"),
    ('        slot, cap = self.free_slot(), self.equity / MAX_OPEN', '        slot, cap = self.free_slot(), self.equity', "стойло — треть капитала"),
    ('        margin = min(margin, avail)\n        frac', '        frac', "копия — не больше доступной маржи счёта"),
    ('        if not wallets or m == self.scan_m:', '        if not wallets:', "опрос отобранных — один кошелёк в минуту"),
    ('        w = wallets[m % len(wallets)]', '        w = wallets[0]', "опрос по часам: в минуту m — номер m mod N"),
    ('    return core.is_perp(coin) and (coin.split(":", 1)[0] if ":" in coin else "") in SCAN_DEXES', '    return core.is_perp(coin)', "опрос видит основную площадку и xyz, не другие HIP-3"),
    ('              "px_dec": ref,', '              "px_dec_": ref,', "сделка: цена OKX на решении — для бэктеста"),
    ('        self.st["scan_pos"] = {w: {c: str(v) for c, v in p.items()} for w, p in self.scan_pos.items()}', '        self.st["scan_pos"] = {}', "опрос: позиции с прошлого опроса — в state.json"),
    ('self.clock() - hb > DOWN_MS:', 'self.clock() - hb > DOWN_MS * 10:', "простой службы — в on_log как «Стоп»"),
    ('            if d is not None and d.is_finite() and abs(d) <= DEC_MAX:', '            if d is not None:', "опрос: порча позиций в state.json — без неё"),
    ('pos.items() if prev is not None else ()', 'pos.items()', "опрос: первый раз — только запомнить позиции"),
    ('            self.watch[self.wkey(s)] = s\n', '            pass\n', "опрос: новая позиция — сигнал"),
    ('                self.scan_out.append(wk)', '                pass', "опрос: вышел, пока ждали цену, — сигнал снят"),
    ('SCAN_DEXES = ("", "xyz")', 'SCAN_DEXES = ("",)', "опрос: и площадка xyz (акции, золото)"),
    ('                                max(0.0, num(pos.get("marginUsed"))),', '                                0.0,', "его маржа — с Hyperliquid"),
    ('        return out, max(0.0, num(got["marginSummary"].get("accountValue")))', '        return out, 0.0', "его капитал — с Hyperliquid"),
    ('max(0.0, num(lv_.get("value"))) if isinstance(lv_, dict) else 0.0,', '0.0,', "его плечо — с Hyperliquid"),
    ('"td": "isolated" if p.get("mgnMode") == "isolated" else "cross",', '"td": "cross",', "подхват — режим маржи позиции"),
    ('        diff = round_step(target, lot, ROUND_DOWN) - cur', '        diff = round_step(target, lot, ROUND_CEILING) - cur', "копия — объём вниз по шагу"),
    ('or abs(diff) < cur * Decimal(repr(COPY_MIN_STEP)):', ':', "копия — мелочь (меньше 5 %) не гоняем"),
    ('        if now - num(cp.get("tried")) < MAKER_WAIT_MS:\n            return "wait"', '        if False:\n            return "wait"', "копия — подстройка не чаще раза в 20 с"),
    ('        cp["pending"] = {"cl": cl, "add": add, "at": now}\n', '', "подстройка: метка ордера — в запись до отправки"),
    ('                if e.code.isdigit() and len(e.code) == 5:\n                    cp.pop("pending", None)', '                if False:\n                    cp.pop("pending", None)', "подстройка: отказ биржи — ордера нет"),
    ('        if isinstance(cp.get("pending"), dict) and not self._resize_pending(op):', '        if False:', "подстройка: сначала — итог прошлого ордера"),
    ('        elif not o.get("state") and self.clock() - num(p.get("at")) < 600_000:\n            return False', '        elif False:\n            return False', "подстройка: ордер не найден — ждём 10 минут"),
    ('            base = num(cp.get("our_prev")) or num(op.get("size"))', '            base = num(op.get("size"))', "подстройка: цель — от объёма при прошлой подстройке"),
    ('            body["reduceOnly"] = True\n', '', "копия — убавить только на закрытие"),
    ('        px = bid if buy else ask', '        px = ask if buy else bid', "подстройка — лимит по своей стороне стакана"),
    ('"ordType": "post_only", "px":', '"ordType": "limit", "px":', "подстройка — лимит мейкера (post_only)"),
    ('            if not force and self.clock() - num(p.get("at")) < MAKER_WAIT_MS:', '            if not force:', "подстройка — висит дольше 20 с — снять"),
    ('and not self._resize_pending(op, force=True):', 'and not self._resize_pending(op):', "выход — сначала снять лимит подстройки"),
    ('MAKER_WAIT_MS = 20_000', 'MAKER_WAIT_MS = 30_000', "лимит подстройки — 20 с (в коде)"),
    ('            op["px"] = (float(cur) * num(op["px"]) + float(q) * px) / size', '            op["px"] = px', "копия — средняя цена после долива"),
    ('        else:\n            cp["realized"] = num(cp.get("realized")) + num(o.get("pnl"))', '        else:\n            cp["realized"] = num(o.get("pnl"))', "копия — итог частичных закрытий копится"),
    ('"realizedPnl": pnl + num(cp.get("realized"))', '"realizedPnl": pnl', "копия — частичные закрытия в итоге сделки"),
    ('        fees = fee + num(cp.get("fees")) + num(op.get("fee_in"))', '        fees = fee', "выход: комиссии входа и подстроек — в итоге сделки"),
    ('        if shared:\n            self._record_close(op, calc)\n            return\n', '', "выход при общей с владельцем позиции — итог по своим ордерам сразу"),
    ('        if self._decided.get(key) == code:\n            return\n', '', "журнал решений: то же решение — один раз"),
    ('        if not self.st["on_log"] or self.st["on_log"][-1][1] is not on:', '        if True:', "«Старт»/«Стоп» — только переключения"),
    ('COPY_POLL_SEC = 30', 'COPY_POLL_SEC = 60', "позиция трейдера — раз в 30 с (в коде)"),
    ('        why = self._copy_hl(op)\n        if why:\n            return why', '        why = ""\n        if why:\n            return why', "позиция трейдера с Hyperliquid — проверяется"),
    ('        if now - num(cp.get("hl_at")) < COPY_POLL_SEC * 1000:\n            return ""', '        if False:\n            return ""', "Hyperliquid — не чаще раза в 30 с"),
    ('        got = self._hl_state(wallet, coin.split(":", 1)[0] if ":" in coin else "")', '        got = self._hl_state(wallet)', "позиция бумаги dex (xyz:) — с dex"),
    ('        if not (isinstance(got, dict) and isinstance(got.get("marginSummary"), dict)\n                and isinstance(got.get("assetPositions"), list)):', '        if not (isinstance(got, dict) and isinstance(got.get("assetPositions"), list)):', "ответ без состояния счёта — не закрываем"),
    ('        p = got[0].get(coin)\n', '        p = next(iter(got[0].values()), None)\n', "позиция — только этой бумаги"),
    ('            if not szi.is_finite() or abs(szi) > DEC_MAX:\n                return None', '            if False:\n                return None', "размер NaN — не закрываем"),
    ('        if szi == 0 or (szi > 0) != (op["side"] > 0):\n            return (f"трейдер', '        if szi == 0:\n            return (f"трейдер', "разворот по Hyperliquid — выходим"),
    ('        cp["his_now"] = int(abs(szi) * core.NANOS)\n', '', "его позиция с Hyperliquid — в пропорцию"),
    ('**({"copy": {**e["copy"], "our_prev": float(got)}} if', '**({"copy": e["copy"]} if', "копия — наш начальный объём"),
    ("        if self._resolve_entry(self.st[\"entering\"]) == \"miss\":", "        if False:", "вход не исполнился — пропуск в том же шаге"),
    ("            if err.code != \"51603\":", "            if True:", "лимит: «ордера нет» (51603) — как не найден"),
    ("and size_of(o.get(\"accFillSz\")) > 0:\n            self._open_from_fill(e, o)", "and size_of(o.get(\"accFillSz\")) >= 0:\n            self._open_from_fill(e, o)", "лимит: позиция — только из исполненного"),
    ("(not state and self.clock() - num(e.get(\"at\")) > 600_000)", "(not state)", "лимит: ордера не найти — снять через 10 минут"),
    ("        if self.unverified:\n", "        if False:\n", "позиции не проверены — входов нет"),
    ("                self.unverified.add(inst)\n", "", "сбой истории — позиция не проверена"),
    ("        live = [p for p in self.positions if p.get(\"instId\") == op[\"inst\"] and self._side_of(p) == op[\"side\"]]\n        if live:",
     "        live = [p for p in self.positions if p.get(\"instId\") == op[\"inst\"]]\n        if live:", "своя позиция — та же сторона (long/short)"),
    ("            if not (isinstance(op, dict) and all(k in op for k in OPEN_KEYS)", "            if False and not (isinstance(op, dict) and all(k in op for k in OPEN_KEYS)",
     "испорченная запись позиции — забыть"),
    # Выход вслед за трейдером
    ("        if now - num(op[\"exit\"].get(\"tried\")) < 60_000:", "        if False:", "повтор закрытия — раз в минуту"),
    ("                body[\"reduceOnly\"] = True  # только закрытие", "                pass  # только закрытие",
     "выход вслед за трейдером — reduceOnly"),
    ("min(size_of(live[0].get(\"pos\")), remaining)", "size_of(live[0].get(\"pos\"))",
     "закрываем только свой объём"),
    ("                    and str(o.get(\"ordId\") or \"\") not in self.st[\"closed_ids\"]]", "]",
     "закрытая сделка — её вход не повод принять позицию"),
    ("            remaining = size_of(op.get(\"size\")) - got[0]", "            remaining = size_of(op.get(\"size\"))",
     "повтор выхода — только остаток своего объёма"),
    ("            op[\"exit\"].setdefault(\"ids\", []).append(cl)\n", "            op[\"exit\"].setdefault(\"ids\", [])\n",
     "метка ордера выхода — в запись до отправки"),
    # Защита
    ("fill_px = avg if avg > 0 and abs(avg / ref - 1) <= FILL_TOL else ref", "fill_px = avg if avg > 0 else ref", "цена исполнения — рядом с рынком"),
    ("        raise OkxError(str(code), f\"перенаправление", "        return None\n        raise OkxError(str(code), f\"перенаправление",
     "перенаправление — отказ"),
    ("    if not url.startswith(tuple(f\"{b}/\" for b in OKX_BASES)):", "    if not url.startswith(\"https://\"):",
     "запросы — только на адреса OKX"),
    ("    return x if math.isfinite(x) else default", "    return x", "NaN и бесконечность — не числа"),
    ("    return d if d.is_finite() and 0 < d <= DEC_MAX else None", "    return d if d.is_finite() else None",
     "параметр бумаги — положительный"),
    ("        return [x for x in self.call_raw(method, path, params, body, private) if isinstance(x, dict)]",
     "        return self.call_raw(method, path, params, body, private)", "в ответе — только объекты"),
    ("abs(px / mark - 1) <= ADOPT_TOL", "True", "подхват — цена входа по рынку"),
    ("BLOCK_CODES = {\"51001\",", "BLOCK_CODES = {\"50000\",", "отказ по бумаге — бумага исключается"),
    ("            if e.code in MARKET_CODES:", "            if False:", "50124 — запрет ключу: рынок на паузе, бумаги не исключаются"),
    ("        if isinstance(mb, dict) and now - num(mb.get(\"at\")) < MARKET_PAUSE_MS:", "        if False:",
     "рынок на паузе — без ордера на каждый сигнал"),
    ("            self.st.pop(\"key_problem\", None)", "            pass", "ордер прошёл — «проблема ключа» снимается"),
    ("MARKET_PAUSE_MS = 30 * 60_000", "MARKET_PAUSE_MS = 300 * 60_000", "пауза рынка — 30 минут"),
    ("        if key in self._skip_seen:\n            return\n", "", "счётчик: сигнал с причиной — раз в час"),
    ("and num(h) > hour - 24 * 3_600_000}", "}", "счётчик: только сутки"),
    ("isinstance(b, dict) and now - num(b.get(\"at\")) < (BLOCK_MS if b.get(\"permanent\") else FAIL_PAUSE_MS)",
     "isinstance(b, dict) and now - num(b.get(\"at\")) < FAIL_PAUSE_MS",
     "исключение бумаги — на неделю"),
    ("                if e.code == \"50119\":\n                    continue\n", "", "ключ ищется на всех адресах"),
    ("    return \"SWAP\" if inst.endswith(\"-SWAP\") else \"FUTURES\"", "    return \"SWAP\"", "европейский бессрочный — FUTURES"),
    ("                        xperp.setdefault(i.split(\"-\", 1)[0], i)\n", "", "европейский бессрочный — первым"),
    ("startswith(f\"{TAG}in\") and o.get(\"state\")", "startswith(\"\") and o.get(\"state\")", "своя позиция — по метке ордера"),
    ("                    and (1 if o.get(\"side\") == \"buy\" else -1) == side", "                    and True", "своя позиция — та же сторона"),
    ("        if self.limit_mb() < BT_NEED_MB:", "        if False:", "бэктест — только при достаточной памяти службы"),
    ('if not (os.path.exists(req) or (on and nightly)):', 'if not (on and (os.path.exists(req) or nightly)):', "пересчёт по кнопке — и при «Стопе»"),
    ('if not (os.path.exists(req) or (on and nightly)):', 'if not (os.path.exists(req) or nightly):', "ночной пересчёт — только при «Старте»"),
    ('            self.st["next"] = next_run(now)   # при «Стопе»', '            pass   # при «Стопе»', "ночной при «Стопе» — пропущен, а не отложен"),
    ('"--live-dir", os.path.join(self.dir, "live")]', ']', "бэктест — бумаги счёта и сверка с ботом"),
    ('                self._save_catalog()\n', '', "бумаги счёта — для бэктеста"),
    ('            self.instruments()   # каталог (и catalog.json для бэктеста) — и когда модуль выключен\n', '            pass\n', "каталог для бэктеста — и при выключенном модуле"),
    ("            proc.terminate()\n", "", "«Стоп» прерывает пересчёт"),
    ("            except subprocess.TimeoutExpired:\n                pass\n        proc.kill()", "            except subprocess.TimeoutExpired:\n                pass\n            return\n        proc.kill()",
     "не вышел по «Стоп» — kill"),
    ("and ms - num(b.get(\"at\")) < (BLOCK_MS", "and ms - num(b.get(\"at\")) < 10**15 + (BLOCK_MS", "очистка: истёкшие запреты бумаг"),
    ("            if os.path.getsize(path) > LOG_MAX_BYTES:", "            if False:", "ротация журнала"),
    ("            if now - mtime > CACHE_MAX_DAYS * 86400:", "            if False:", "кеш старше 30 дней — удаляется"),
]

RP_MUTS = [
    ('BAR = "1m"', 'BAR = "3m"', "повтор: свечи — минутные"),
    ("        \"halves\": halves(trades, since, now),", "", "повтор: итог по половинам — в итоге"),
    ("        for attempt in range(3):", "        for attempt in range(1):", "повтор: свечи — до 3 попыток"),
    ("        return idx.get(t // BAR_MS * BAR_MS)", "        return idx.get(t)", "повтор: свеча — по началу"),
    ("\"fees\": round(sum(t.fees for t in trades), 2),", "\"fees\": round(sum(t.pnl for t in trades), 2),", "повтор: комиссии — в итогах"),
    ("for t in trades if t.entry_t < mid), 0.0), 2),", "for t in trades if t.entry_t <= mid), 0.0), 2),", "повтор: половины — середина во второй"),
    ("for t in trades if t.entry_t >= mid), 0.0), 2)]", "for t in trades if t.entry_t > mid), 0.0), 2)]", "повтор: половины — середина не теряется"),
    ("    mid = since + (now - since) // 2", "    mid = since + (now - since) // 3", "повтор: половины — пополам"),
    ('            start = day * core.DAY_MS\n            got', '            start = (day + 1) * core.DAY_MS\n            got', "повтор: трейдеры — до начала суток (без будущего)"),
    ('start - core.LEADER_DAYS * core.DAY_MS, start), start)', '0, start), start)', "повтор: трейдеры — за 30 дней"),
    ('                    if after == 0 or (was != 0 and (was > 0) == (after > 0)):\n                        continue   # не новая', '                    if after == 0:\n                        continue   # не новая', "повтор копии: только новая позиция"),
    ('                    for cur in [c for c in self.opens if (c["wallet"], c["coin"]) == key]:', '                    for cur in [c for c in self.opens if c["wallet"] == key[0]]:', "повтор копии: только его бумага"),
    ('            i = idx.get(wallet)\n            if i is None:\n                return "not_leader"', '            i = idx.get(wallet, 0)\n            if i is None:\n                return "not_leader"', "повтор копии: только отобранные"),
    ('margin, lev = core.copy_size(cap, abs(sg["after"]) / core.NANOS * sg["lev_px"], sg["lev"],', 'margin, lev = core.copy_size(cap, abs(sg["after"]) / core.NANOS * sg["lev_px"], 0.0,', "повтор копии: плечо — его"),
    ('if side * ((lo if side > 0 else h) - x) <= 0), None)', 'if False), None)', "повтор копии: наша ликвидация"),
    ('if side * ((lo if side > 0 else h) - x) <= 0), None)', 'if ((lo if side > 0 else h) - x) <= 0), None)', "повтор копии: ликвидация шорта — выше"),
    ('((his, "трейдер ликвидирован"), (liq, "ликвидация"))', '((liq, "ликвидация"),)', "повтор: он ликвидирован — выходим"),
    ('        cur["his_liq"] = his_liq(after, px, acct, cur["side"]) / cur["scale"]\n', '', "повтор: его ликвидация — после каждой его сделки"),
    ('        if was is not None and (was == 0 or (was > 0) != (cur["side"] > 0)):', '        if False:', "повтор: его выход не попал в базу — выходим, как увидим"),
    ('and (was == 0 or (was > 0) != (cur["side"] > 0)):', 'and ((was > 0) != (cur["side"] > 0)):', "повтор: пропущенный выход — он был без позиции"),
    ('and (was == 0 or (was > 0) != (cur["side"] > 0)):', 'and (was == 0):', "повтор: пропущенный выход — он был в другую сторону"),
    ('if cur["td"] == "cross" else cur["margin"] - cur["funding"],', 'if cur["td"] == "cross" else self.equity,', "повтор копии: ликвидация — по марже позиции"),
    ('self.cross_buffer(cur, start) if cur["td"] == "cross" else', 'cur["margin"] if cur["td"] == "cross" else', "повтор: кросс держит весь счёт"),
    ('            cross = self.a.margin == "cross"', '            cross = False', "повтор: режима в базе нет — --margin (кросс)"),
    ('            target = min(target, cur["sz"] + lv.contract_size(ins, room * cur["lev"], p_now))', '            target = target', "повтор копии: долив — сколько хватит доступной маржи"),
    ('            room = max(0.0, min(core.COPY_ADD_MAX * cur["slot_cap"] - cur["margin"], self.avail(t)))', '            room = self.avail(t)', "повтор: долив — до 95 % стойла"),
    ('        cap = eq / lv.MAX_OPEN', '        cap = eq', "повтор: стойло — треть капитала"),
    ('            cur["margin"] += q * px / cur["lev"]\n', '', "повтор копии: долив — маржа позиции растёт"),
    ('target = (cur["sz"] * Decimal(his) / Decimal(prev) / lot)', 'target = (cur["sz"] / lot)', "повтор копии: закрыл часть — та же доля"),
    ('        out = after == 0 or (after > 0) != (cur["side"] > 0) or core.copy_closed(after, cur["his_max"])', '        out = after == 0 or core.copy_closed(after, cur["his_max"])', "повтор копии: разворот — выход"),
    ('        out = after == 0 or (after > 0) != (cur["side"] > 0) or core.copy_closed(after, cur["his_max"])', '        out = after == 0 or (after > 0) != (cur["side"] > 0)', "повтор копии: закрыл 90 % — закрываем всё"),
    ('                        elif after == 0 or (after > 0) != (sg["side"] > 0) or core.copy_closed(after, sg["his_max"]):\n                            del pending[key]', '                        elif False:\n                            del pending[key]', "повтор копии: вышел, пока ждали цену, — входа нет"),
    ('                        seen = int(ts) >= sg["t"]', '                        seen = True', "повтор: закрыл до визита — бот её не видел"),
    ('                    got = touch(c, sg["side"], sg["lim"]) if c is not None else None', '                    got = c[1] if c is not None else None', "повтор копии: вход, когда цена не хуже 0,2 % от его входа"),
    ('    if side * ((c[3] if side > 0 else c[2]) - lim) <= 0:\n        return lim', '    if False:\n        return lim', "повтор: цена дошла до границы внутри свечи — вход по границе"),
    ('(c[3] if side > 0 else c[2]) - lim', '(c[3]) - lim', "повтор: касание шорта — по максимуму свечи"),
    ('            marks = list(self.mark.candles(inst, start, until)) if self.mark is not None else []', '            marks = []', "повтор: ликвидация — по маркировочной цене"),
    ('marks or self.px.candles(inst, start, until)', 'marks', "повтор: маркировочных свечей нет — по цене сделок"),
    ('        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"] - cur["funding"]', '        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"]', "повтор: фандинг — в итоге сделки"),
    ('            cur["funding"] += side * rate * cur["coins"]', '            cur["funding"] += rate * cur["coins"]', "повтор: фандинг — лонг платит, шорт получает"),
    ('self.funding.between(inst, start, end) if', 'self.funding.between(inst, start - core.DAY_MS, end) if', "повтор: фандинг — только в часы позиции"),
    ('            if whole:\n', '            if True:\n', "повтор: ставки — в кеш только целым проходом"),
    ('if len(rows) < 100 or not got', 'if not got', "повтор: неполная страница ставок — последняя"),
    (' and abs(x) < 0.1 else None', ' else None', "повтор: абсурдная ставка — не ставка"),
    ('        return base + impact * math.sqrt(share)', '        return base', "повтор: проскальзывание растёт с размером"),
    ('share = min(1.0, notional / vq) if vq > 0', 'share = notional / vq if vq > 0', "повтор: проскальзывание по размеру — не больше --impact"),
    ('                if not self.mark and len(r) > 7:\n                    c.append(float(r[7]))', '                if False:\n                    c.append(float(r[7]))', "повтор: оборот свечи — из ответа OKX"),
    ('        ins = self.venue.get(base) if self.venue is not None else self.instr.get(inst)', '        ins = self.instr.get(inst)', "повтор: бумаги — как у счёта (XPERP)"),
    ('        if inst in self.blocked or ins.get("instId") in self.blocked:\n            skip("blocked")', '        if False:\n            skip("blocked")', "повтор: исключённая OKX бумага — нет"),
    ('if isinstance(v, dict) and v.get("permanent") is True}', 'if isinstance(v, dict)}', "повтор: исключённые — только на неделю"),
    ('            if i in used or R.side != L["side"] or R.wallet != L["wallet"] or core.okx_candidate(R.coin)[0] != base:', '            if i in used or R.wallet != L["wallet"]:', "сверка: та же бумага и сторона"),
    (' or R.wallet != L["wallet"] or core.okx_candidate', ' or core.okx_candidate', "сверка: тот же трейдер"),
    ('            if d <= lv.COPY_WAIT_MS and', '            if True and', "сверка: вход не дальше 2 часов"),
    ('                if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in nums):\n                    continue', '                if False:\n                    continue', "сверка: испорченная строка — нет"),
    (' \\\n                        or not isinstance(r.get("wallet"), str) or not r["wallet"]:', ':', "сверка: только копии трейдера (не прежние стратегии)"),
    ('                if r["opened"] >= since and', '                if', "сверка: сделки бота — только за период"),
    ('min(until, sg["ts"] + lv.COPY_WAIT_MS + 1)', 'min(until, sg["ts"] + 3 * lv.COPY_WAIT_MS + 1)', "повтор копии: цену ждём 2 часа"),
    ('                if t > sg["ts"] + lv.COPY_WAIT_MS:\n                    del pending[key]', '                if False:\n                    del pending[key]', "повтор копии: 2 часа без цены — сигнал снят"),
    ('        "by_wallet": group(lambda t: t.wallet)[:50],', '        "by_wallet": group(lambda t: "")[:50],', "повтор: итог по трейдерам"),
    ('        entry = o * (1 + side * self.slip(sg["inst"], t, n))', '        entry = o', "повтор копии: вход по рынку — с проскальзыванием"),
    ('                if sg["inst"] in held:', '                if False:', "повтор: по одной позиции на бумагу"),
    ('        return max(0.0, self.eq_now(t) - float(sum(c["margin"] for c in self.opens)))', '        return max(0.0, self.eq_now(t))', "повтор: доступная — без маржи открытых"),
    ('        if cur in self.opens:\n            self.opens.remove(cur)\n', '', "повтор: закрытая — не в открытых"),
    ('        cur["his_max"] = max(cur["his_max"], abs(after))\n', '', "повтор копии: 90 % от самой большой его позиции"),
    ('or abs(diff) < cur["sz"] * Decimal(repr(lv.COPY_MIN_STEP)):', ':', "повтор копии: мелочь не гоняем"),
    ('            cur["realized"] += q * side * (px - cur["avg"])', '            cur["realized"] += q * (px - cur["avg"])', "повтор копии: итог части — по стороне"),
    ('            cur["avg"] = (cur["coins"] * cur["avg"] + q * px) / (cur["coins"] + q)', '            cur["avg"] = px', "повтор копии: средняя после долива"),
    ('        cur["fees"] += q * px * self.a.fee_maker / 100\n        if add:', '        if add:', "повтор копии: комиссия подстройки"),
    ('q * px * self.a.fee_maker / 100', 'q * px * self.a.fee_taker / 100', "повтор: подстройка — комиссия мейкера"),
    ('            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100\n        pnl', '        pnl', "повтор копии: комиссия выхода"),
    ('                    te = int(ts) + int(self.a.delay * 1000)', '                    te = int(ts)', "повтор копии: бот видит его сделку с задержкой"),
    ('c[1] + (c[4] - c[1]) * (te - t) / BAR_MS', 'c[1]', "повтор: цена внутри минуты — по доле минуты"),
    ('or core.copy_closed(after, peak):\n            lag', ':\n            lag', "калибровка: выход трейдера — и закрыл 90 %"),
    ('pick("delay", round(median(lags), 1) if len(lags) >= 3 else None', 'pick("delay", None', "калибровка: задержка — по выходам живого бота"),
    ('        if env in ENV_CODES:', '        if False:', "повтор: внешняя причина пропуска у бота — и в бэктесте"),
    ('                    if self.is_off(t):', '                    if False:', "повтор: бот выключен («Стоп») — не входим"),
    ('        if his is not None:\n            margin, lev, cross = eq', '        if False:\n            margin, lev, cross = eq', "повтор: маржа и плечо — как у входа бота"),
    ('            if sig is not None and R.seen_t:', '            if False:', "сверка — по сигналу трейдера"),
    ('            v = m + (i - m) % len(idx)', '            v = m', "повтор: позицию бот видит на своём визите по кругу"),
    ('or was is None or not lv.scanned(str(coin)):', 'or was is None:', "повтор: спот и другие HIP-3 — не сигналы"),
    ('                    if pending and len(self.opens) >= lv.MAX_OPEN and te // BAR_MS * BAR_MS > self.liq_at:', '                    if False:', "повтор: ликвидация освобождает стойло в свою минуту"),
    ('        dec_px = lv.num(L.get("px_dec"))', '        dec_px = 0.0', "калибровка: проскальзывание — против цены на решении"),
    ('            if v * step // core.DAY_MS != day:', '            if False:', "повтор: круг через полночь — по списку новых суток"),
    ('            elif self.is_off(v * step):\n                m = v + 1', '            elif False:\n                m = v + 1', "повтор: бот выключен — визита нет"),
    ('        if not self.seen_before(wallet, ts):\n            self.skip("baseline")', '        if False:\n            self.skip("baseline")', "повтор: первый визит — только запомнить позиции"),
    ('                if not self.is_off(v * step):\n                    return True', '                if True:\n                    return True', "повтор: визит до сделки — только при включённом боте"),
    ('"acct": acct, "lev": lev, "ts": t,', '"acct": acct, "lev": lev, "ts": ts,', "повтор: ждём цену 2 часа с визита, а не с его сделки"),
    ('    pick("impact", 0.0 if src["slippage"] == "живой бот" else None, 0.5)', '    pick("impact", None, 0.5)', "калибровка: проскальзывание бота — уже с влиянием размера"),
    ("        if isinstance(rows, list) and end <= self.now_ms:", "        if end <= self.now_ms:", "повтор: сбой сети не ложится в кеш"),
    ("                            got[int(k)] = [c for c in v if candle_ok(c)]", "                            got[int(k)] = v",
     "повтор: испорченный кеш — без мусора"),
]

CORE_MUTS = [
    ("    if not os.path.isfile(path):\n        raise OSError", "    if False:\n        raise OSError", "нет базы — ошибка шага, не выход"),
    ("    return bool(coin) and not coin.startswith(\"@\") and \"/\" not in coin", "    return bool(coin)", "спот — не сигнал"),
    ("    con.execute(\"PRAGMA query_only=1\")\n", "", "база бота — только чтение"),
    ('LEADER_DAYS = 30', 'LEADER_DAYS = 31', "трейдеры — за 30 дней (в коде)"),
    ('TRADER_MIN_TRADES = 5', 'TRADER_MIN_TRADES = 6', "трейдеры — от 5 закрытий (в коде)"),
    ('TRADER_MAX_TRADES = 200', 'TRADER_MAX_TRADES = 300', "трейдеры — до 200 закрытий (в коде)"),
    ('TRADER_WINRATE = 99', 'TRADER_WINRATE = 98', "трейдеры — винрейт от 99 % (в коде)"),
    ('TRADER_MAX_HOLD_MS = 7 * 24 * 3_600_000', 'TRADER_MAX_HOLD_MS = 8 * 24 * 3_600_000', "трейдеры — позиции до суток (в коде)"),
    ('        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:', '        if pnl != 0 or flat == 1:', "сделка трейдера — и строка закрытия без итога"),
    ('        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:', '        if pnl != 0 or int(code or 0) >= CLOSE_LONG:', "сделка трейдера — и flat"),
    ('            r[1] += pnl > 0', '            r[1] += pnl >= 0', "сделка трейдера — плюсовая, если итог > 0"),
    ('            r[2] += pnl / NANOS', '            r[2] += pnl', "итог трейдера — в $"),
    ('        was = int(start) if start is not None else pos if pos is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None', '        was = int(start) if start is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None', "позиция до сделки без start — по ходу"),
    ('                r[3] = max(r[3], int(ts) - opened)        # закрыта', '                pass        # закрыта', "длительность — до закрытия"),
    ('            opened = int(ts) if after != 0 else None\n', '            opened = None\n', "разворот — новая позиция с этой сделки"),
    ('        elif was == 0 and after != 0:\n            opened = int(ts)', '        elif False:\n            opened = int(ts)', "открытие — начало позиции"),
    ('    if key is not None:\n        hold(out[key[0]], until)\n    for w, d', '    for w, d', "открытая к концу окна — тоже длительность"),
    ('        rows = [r for r in rows if ok(r)]\n', '        rows = [r for r in res.values() if ok(r)]\n', "отбор по шагам — накопительно"),
    ('    good = [r for r in res.values() if all(ok(r) for _, anti, ok in rules if not anti)]', '    good = list(res.values())', "без одного правила — среди прошедших основные"),
    ('for j, (_, ok) in enumerate(anti) if j != i)', 'for j, (_, ok) in enumerate(anti))', "без одного правила — снято только оно"),
    ('    return {w: r for w, r in res.items() if all(ok(r) for _, _, ok in rules)}', '    return {w: r for w, r in res.items() if all(ok(r) for _, _, ok in rules[:3])}', "трейдеры — все правила, и «залётных» тоже"),
    ('            if key is not None:\n                hold(out[key[0]], until)\n            key, pos', '            key, pos', "открытая при смене бумаги — тоже длительность"),
    ('lambda r: TRADER_MIN_TRADES <= r[0] <= TRADER_MAX_TRADES)', 'lambda r: TRADER_MIN_TRADES <= r[0])', "трейдеры — больше 200 закрытий — бот"),
    ('lambda r: TRADER_MIN_TRADES <= r[0] <= TRADER_MAX_TRADES)', 'lambda r: bool(r[0]) and r[0] <= TRADER_MAX_TRADES)', "трейдеры — меньше 5 закрытий — нет"),
    ('100 * r[1] >= TRADER_WINRATE * r[0]', 'round(100.0 * r[1] / r[0]) >= TRADER_WINRATE', "винрейт — точно, без округления"),
    ('    return abs(his) * 100 <= abs(peak) * (100 - COPY_CLOSE_PCT)', '    return abs(his) * 100 < abs(peak) * (100 - COPY_CLOSE_PCT)', "закрыл ровно 90 % — уже всё"),
    ('    return abs(his) * 100 <= abs(peak) * (100 - COPY_CLOSE_PCT)', '    return his * 100 <= peak * (100 - COPY_CLOSE_PCT)', "закрыл 90 % — шорт по модулю"),
    ('COPY_CLOSE_PCT = 90 ', 'COPY_CLOSE_PCT = 95 ', "закрыл 90 % — порог в коде"),
    ('lambda r: r[3] <= TRADER_MAX_HOLD_MS)', 'lambda r: True)', "трейдеры — позиции не дольше суток"),
    ('r[4] <= start - TRADER_MIN_AGE_DAYS * DAY_MS', 'True', "залётные: торгует от 14 дней"),
    ('lambda r: r[5] >= TRADER_MIN_DAYS)', 'lambda r: True)', "залётные: закрытия в 2 разных днях"),
    ('lambda r: r[6] == 0)', 'lambda r: True)', "залётные: ни одной ликвидации"),
    ('lambda r: r[7] >= TRADER_MIN_PF * r[8])', 'lambda r: True)', "залётные: плюсов вдвое больше минусов"),
    ('TRADER_MIN_AGE_DAYS = 14', 'TRADER_MIN_AGE_DAYS = 7', "залётные: стаж — 14 дней (в коде)"),
    ('TRADER_MIN_DAYS = 2\n', 'TRADER_MIN_DAYS = 3\n', "залётные: дней — 2 (в коде)"),
    ('               "ANT": "ANTHROPIC",   # xyz', '               # xyz', "имена OKX: xyz:ANT — ANTHROPIC"),
    ('TRADER_MIN_PF = 2.0', 'TRADER_MIN_PF = 1.0', "залётные: плюсы ≥ 2 × минусы (в коде)"),
    ('            r[7 if pnl > 0 else 8] += abs(pnl) / NANOS\n', '', "итоги кошелька: суммы плюсов и минусов"),
    ('            days.setdefault(str(wallet), set()).add(int(ts) // DAY_MS)\n', '', "итоги кошелька: дни с закрытиями"),
    ('        if int(code or 0) >= LIQ_LONG and pnl < 0:\n            r[6] += 1', '        if False:\n            r[6] += 1', "итоги кошелька: ликвидации"),
    (' and pnl < 0:\n            r[6] += 1', ':\n            r[6] += 1', "итоги кошелька: ADL в плюс — не ликвидация"),
    ('opened = since   # позиция была до окна', 'opened = None   # позиция была до окна', "итоги кошелька: позиция до окна — держится с его начала"),
    ('        r[4] = min(r[4], int(ts))\n', '', "итоги кошелька: первая сделка — по всем бумагам"),
    ('    return int(start) + (n if side == "B" else -n)', '    return int(start) + (n if side == "A" else -n)', "позиция после сделки — по стороне"),
    ('    return (price - side * margin / coins) / (1 - side * COPY_MMR)', '    return (price - side * margin / coins) / (1 - COPY_MMR)', "наша ликвидация — шорт"),
    ('    ours = min(COPY_MAX_LEV, int(lev)) if known else COPY_MAX_LEV', '    ours = int(lev) if known else COPY_MAX_LEV', "размер копии — плечо не выше 10"),
    ('    if cross:\n        e = notional / acct', '    if False:\n        e = notional / acct', "размер копии — кросс: его капитал — наше стойло"),
    ('(avail * min(1.0, e / COPY_MAX_LEV), COPY_MAX_LEV)', '(avail * min(1.0, e / 5), COPY_MAX_LEV)', "размер копии — кросс: не больше 10 стойл"),
    ('    m = margin if math.isfinite(margin) and margin > 0 else notional / (lev if known else COPY_MAX_LEV)', '    m = notional / (lev if known else COPY_MAX_LEV)', "размер копии — его маржа с Hyperliquid — первой"),
    ('notional / (lev if known else COPY_MAX_LEV)', 'notional / COPY_MAX_LEV', "размер копии — маржа по его плечу"),
    ('    known = math.isfinite(lev) and lev >= 1', '    known = lev > 0', "размер копии — плечо от 1"),
    ('COPY_MAX_LEV = 10\n', 'COPY_MAX_LEV = 20\n', "плечо — не выше 10× (в коде)"),
    ('COPY_ADD_MAX = 0.95', 'COPY_ADD_MAX = 1.0', "доливы — до 95 % капитала (в коде)"),
    ('    if not coins > 0:\n        return 0.0', '    if False:\n        return 0.0', "наша ликвидация — позиции нет"),
    ('    return avail * min(1.0, m / acct), ours', '    return avail * m / acct, ours', "размер копии — не больше всей доступной"),
]


def main() -> int:
    # MUTATE_ONLY="часть имени|другая" — только эти (перепроверить выживших).
    only = [x for x in os.environ.get("MUTATE_ONLY", "").split("|") if x]
    pick = lambda ms: [m for m in ms if not only or any(o in m[2] for o in only)]  # noqa: E731
    # Контроль: на чистом коде тесты обязаны проходить — иначе каждая мутация
    # «убита» падением, которое было и без неё.
    for t in TESTS:
        if subprocess.run([sys.executable, t], cwd=ROOT, env=ENV, capture_output=True, timeout=300, check=False).returncode:
            print(f"тесты падают и без мутаций: {t} — проверка недействительна")
            return 2
    alive: list[str] = []
    total = 0
    for path, muts in ((PATH, pick(MUTS)), (CORE_PATH, pick(CORE_MUTS)), (RP_PATH, pick(RP_MUTS))):
        alive += run(path, muts)
        total += len(muts) - len(EQUIV & {m[2] for m in muts})
    print(f"ИТОГ: убито {total - len(alive)} из {total}; выжили: {alive}")
    return 1 if alive else 0


def run(path: str, muts: list[tuple[str, str, str]]) -> list[str]:
    with open(path, encoding="utf-8") as f:
        src = f.read()
    alive: list[str] = []
    try:
        for a, b, name in muts:
            if src.count(a) != 1:
                sys.exit(f"мутация «{name}»: текст найден {src.count(a)} раз — обновите список")
            with open(path, "w", encoding="utf-8") as f:
                f.write(src.replace(a, b))
            killed = False
            for t in TESTS:
                try:
                    r = subprocess.run([sys.executable, t], cwd=ROOT, env=ENV, capture_output=True, timeout=300, check=False)
                except subprocess.TimeoutExpired:
                    killed = True
                    break
                if r.returncode != 0:
                    killed = True
                    break
            tag = "убита   " if killed else ("экв.    " if name in EQUIV else "ВЫЖИЛА  ")
            print(tag + name, flush=True)
            if not killed and name not in EQUIV:
                alive.append(name)
    finally:
        with open(path, "w", encoding="utf-8") as f:
            f.write(src)
    return alive


if __name__ == "__main__":
    sys.exit(main())
