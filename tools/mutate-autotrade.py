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
    ('            if uid and (uid == self.owner_uid or uid in {u for a, u in self.uids.items() if a != acc}):', '            if uid and uid in {u for a, u in self.uids.items() if a != acc}:', "друзья: счёт владельца — не второй раз"),
    ('            if uid and (uid == self.owner_uid or uid in {u for a, u in self.uids.items() if a != acc}):', '            if uid and uid == self.owner_uid:', "друзья: счёт другого друга — не второй раз"),
    ('        if prev and uid and prev != uid and tr.st["opens"]:', '        if False:', "друзья: ключ другого счёта при позициях — нет"),
    ('                self.uids.pop(acc, None)\n                self.key_error.pop(acc, None)', '                self.key_error.pop(acc, None)', "друзья: удалён — его счёт OKX свободен"),
    ('        if not str(cfg.get("ip") or "").strip():', '        if False:', "друзья: ключ без привязки к IP — предупреждение"),
    ('            self._fail(acc, f"счёт не запущен: {e}"[:300])', '            raise', "друзья: сбой приёма — во вкладку друга"),
    ('            if uid and uid in friends.uids.values():', '            if False:', "свой счёт: уже подключён как счёт друга — нет"),
    ('            friends.owner_uid = uid', '            pass', "свой счёт: его uid — для проверки друзей"),
    ('                      json.dumps({"at": now_ms(), "vault": friends.vault is not None}).encode())', '                      json.dumps({"at": now_ms(), "vault": True}).encode())', "служба: сигнал жизни — есть ли ключ хранилища"),
    ('    return isinstance(got, dict) and got.get("on") is True\n\n\ndef main(', '    return isinstance(got, dict)\n\n\ndef main(', "свой «Старт» — из switch.json"),
    ('        if tr is not None:\n            self.tidy(tr, now)', '        self.tidy(tr, now)  # type: ignore[arg-type]', "очистка — и без своего счёта"),
    ('        if "withdraw" in perm:', '        if False:', "друзья: ключ с правом вывода — не берём"),
    ('                      seal(self.vault, json.dumps({k: got[k] for k in fields}).encode()))', '                      json.dumps({k: got[k] for k in fields}).encode())', "друзья: ключ — в хранилище зашифрованным"),
    ('                os.remove(inbox)', '                pass', "друзья: входящий ключ стирается"),
    ('                if self._take_inbox(acc, inbox):\n', '                if False:\n', "друзья: ключ из входящего — на проверку"),
    ('                    or now < self.retry_at.get(acc, -math.inf):', '                    or False:', "друзья: повтор ключа — не чаще 5 минут"),
    ('            todo = [a for a in self.traders if now >= self.paused.get(a, 0.0)]', '            todo = list(self.traders)', "друзья: сбой — пауза счёту"),
    ('        ttl = self._ttl(key)\n        if ttl <= 0:', '        ttl = 0.0\n        if ttl <= 0:', "общие ответы: свежий — из памяти"),
    ('                    return hit[1]\n                bad = self._bad.get(key)', '                    pass\n                bad = self._bad.get(key)', "общие ответы: одновременные — один запрос"),
    ('                if bad is not None and self.clock() - bad[0] < min(ttl, SHARED_ERR_SEC):', '                if False:', "общие ответы: отказ помнится (ждавшие не повторяют)"),
    ('                if bad is not None and self.clock() - bad[0] < min(ttl, SHARED_ERR_SEC):', '                if bad is not None and self.clock() - bad[0] < SHARED_ERR_SEC:', "общие ответы: отказ — не дольше срока ответа"),
    ('+ (" demo" if self.simulated else "")', '+ ""', "общие ответы: демо-счёт — свои"),
    ('    if not isinstance(st, dict):\n        st = {"opens": []}\n    ev', '    st = {"opens": []}\n    ev', "ошибка ключа — записи позиций не стираются"),
    ('                    if has:\n                        os.remove(nxt)', '                    if False:\n                        os.remove(nxt)', "друзья: новый ключ не принят — прежний на месте"),
    ('            if isinstance(e, OSError) or not e.code.startswith("501"):', '            if False:', "друзья: сбой сети — ключ не стирается"),
    ('                self.retry_at[acc] = now + ACCOUNT_NET_RETRY_SEC', '                self.retry_at[acc] = now + ACCOUNT_RETRY_SEC', "друзья: сбой сети — повтор через минуту"),
    ('            if self._free(acc):\n                self._submit(acc, one)', '            if True:\n                self._submit(acc, one)', "друзья: идёт шаг — второй не ставим"),
    ('            if has:\n                self.key_error[acc]', '            if False:\n                self.key_error[acc]', "друзья: новый ключ не принят — ошибка у работающего"),
    ('                tr.st["error"] = err\n', '                tr.st["error"] = ""\n', "друзья: ошибка нового ключа — во вкладку"),
    ('        friends.close()', '        pass', "служба: выход — пул друзей закрыт"),
    ('functools.partial(jan.tidy, now=now) if tidy else None', 'None', "служба: очистка и счетов друзей"),
    ('        return self.paths.get(path, 0.0)', '        return 600.0', "общие ответы: OKX — только каталог и цена"),
    ('            return self.hl_ttl\n', '            return 0.0\n', "общие ответы: Hyperliquid — из памяти"),
    ('        self.hl = shared.hl if shared is not None else hl   # позиции трейдеров — одни на все счета', '        self.hl = hl', "друзья: позиции трейдеров — общие"),
    ('            self.retry_at[acc] = now + ACCOUNT_RETRY_SEC\n            self._submit(acc, lambda a: self._build(a, now))\n\n', '            self.retry_at[acc] = now + ACCOUNT_RETRY_SEC\n\n', "друзья: ключи принимаются"),
    ('                self.paused[acc] = now + ACCOUNT_FAIL_PAUSE_SEC', '                self.paused[acc] = now', "друзья: пауза — минута"),
    ('and ACCOUNT_ID.fullmatch(r["id"]) \\', 'and True \\', "друзья: id — 8 hex-знаков (не путь)"),
    ('                    and len(out) < ACCOUNTS_MAX:', '                    and True:', "друзья: не больше 10 счетов"),
    ('            gone = [a for a in self.traders if a not in reg]', '            gone = []', "друзья: удалённый — не ведём"),
    ('    if not hmac.compare_digest(sig, hmac.new(mk, nonce + ct, hashlib.sha256).digest()):', '    if False:', "хранилище: подпись проверяется"),
    ('    return key if len(key) >= 32 else None', '    return key if len(key) >= 0 else None', "хранилище: ключ — от 32 байт"),
    ('        if self._leaders is not None and self._leaders[0] == (since, until) \\', '        if self._leaders is not None \\', "отбор: из памяти — только тот же отрезок"),
    ('                and time.monotonic() - self._leaders[1] < LEADER_CACHE_SEC:', '                and True:', "отбор: из памяти — не дольше 10 минут"),
    ('and got[k].isascii() and got[k].strip() == got[k] for k in fields)):', 'and got[k].isascii() for k in fields)):', "друзья: ключ без пробелов по краям"),
    ('all(isinstance(got.get(k), str) and 0 < len(got[k]) <= 128', 'all(isinstance(got.get(k), str) and 0 < len(got[k])', "друзья: ключ не длиннее 128"),
    ('    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)', '    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)', "хранилище: файл — только владельцу (600)"),
    ('        if td_of(op) == "isolated" and not hl[4] and hl[2] > 0', '        if not hl[4] and hl[2] > 0', "маржа вслед за ним — только изолированная"),
    ('            self._copy_margin(op, hl[2] / (float(abs(szi)) * hl[5]))', '            pass', "маржа вслед за ним — докладываем"),
    ('                margin = max(0.0, num(lv_.get("rawUsd")) + float(szi) * entry)', '                margin = max(0.0, num(pos.get("marginUsed")))', "его маржа — внесённая (rawUsd), без итога позиции"),
    ('        add = min(his_ratio * ours - have, self.slot_room(op))', '        add = his_ratio * ours - have', "маржа вслед за ним — до 95 % стойла"),
    ('        if not (add >= MARGIN_ADD_MIN_USD and add >= have * COPY_MIN_STEP):', '        if not add >= MARGIN_ADD_MIN_USD:', "маржа вслед за ним — мелочь не гоняем"),
    ('        return max(0.0, min(core.copy_add_max(op.get("td") == "cross") * cap - used, self.available()))', '        return max(0.0, min(core.copy_add_max(False) * cap - used, self.available()))', "кросс — доливы до половины стойла"),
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
    ('COPY_CHASE = 0.005 ', 'COPY_CHASE = 0.006 ', "копия: вход не хуже 0,5 % (в коде)"),
    ('        if day == self.leaders_day:\n            return', '        if False:\n            return', "трейдеры — раз в сутки"),
    ('        start = day * core.DAY_MS\n        try:', '        start = now\n        try:', "трейдеры — до начала суток (без будущего)"),
    ('        res = self.leader_results(start - core.LEADER_DAYS * core.DAY_MS, start)', '        res = self.leader_results(0, start)', "трейдеры — за 30 дней"),
    ('"wallets": wallets, "funnel": funnel,', '"wallets": wallets,', "отбор по шагам — во вкладке"),
    ('            if self._picked is None or self._picked[0] is not res or self._picked[1] != start:', '            if True:', "отбор: отобранные — один раз на все счета"),
    ('                   + "; ".join(name for name, _, _ in core.trader_rules(start)) + ")")', '                   + ")")', "отбор: в журнале — все правила"),
    ('COPY_MIN_STEP = 0.05 ', 'COPY_MIN_STEP = 0.0 ', "копия — мелочь не гоняем"),
    ('if hl is not None and (core.copy_closed(his_hl, max(his_hl, int(cp["his0"]))) or', 'if hl is not None and (his_hl == 0 or', "копия — по Hyperliquid закрыл 90 % до входа — не входим"),
    ('or (hl[0] > 0) != (s["side"] > 0)):\n            return self._skip("whale_out", f"трейдер', '):\n            return self._skip("whale_out", f"трейдер', "копия — по Hyperliquid развернул до входа — не входим"),
    ('            cp["his_now"] = cp["his_prev"] = his_hl\n', '', "копия — его позиция с Hyperliquid при входе"),
    ('            margin, lev = core.copy_size(cap, his_n, num(cp.get("lev")), num(cp.get("acct")) / NANOS, cross=cross)', '            margin, lev = 0.0, LEVERAGE', "копия — без Hyperliquid — по его сделке в базе"),
    ('if hl is not None and hl[1] > 0 and hl[2] > 0 and hl[3] > 0:   # с Hyperliquid — всё сразу', 'if False:', "копия — с Hyperliquid — его маржа, плечо и капитал"),
    ('        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', '        if False:', "копия: цена хуже 0,5 % — ждём"),
    ('        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', '        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE:', "копия: ровно 0,5 % — можно"),
    ('        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', '        if (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:', "копия: шорт — цена не ниже его входа × 0,995"),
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
    ('                                margin, isinstance(lv_, dict) and lv_.get("type") == "cross")', '                                margin, False)', "его режим маржи — с Hyperliquid"),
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
    ('        self.st["scan_pos"] = {w: {c: str(v) for c, v in p.items()} for w, p in self.scan_pos.items()}', '        self.st["scan_pos"] = {}', "опрос: позиции с прошлого опроса — в state.json"),
    ('            if d is not None and d.is_finite() and abs(d) <= DEC_MAX:', '            if d is not None:', "опрос: порча позиций в state.json — без неё"),
    ('pos.items() if prev is not None else ()', 'pos.items()', "опрос: первый раз — только запомнить позиции"),
    ('            self.watch[self.wkey(s)] = s\n', '            pass\n', "опрос: новая позиция — сигнал"),
    ('                self.scan_out.append(wk)', '                pass', "опрос: вышел, пока ждали цену, — сигнал снят"),
    ('SCAN_DEXES = ("", "xyz")', 'SCAN_DEXES = ("",)', "опрос: и площадка xyz (акции, золото)"),
    ('            margin = max(0.0, num(pos.get("marginUsed")))', '            margin = 0.0', "его маржа — с Hyperliquid"),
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
    ('"--live-dir", os.path.join(self.dir, "live"),\n', '\n', "бэктест — комиссии счёта"),
    ('            self.instruments()   # каталог (XPERP европейского счёта) — до комиссий: их вид рынка от него\n', '            pass\n', "каталог — до комиссий (вид рынка XPERP)"),
    ("            proc.terminate()\n", "", "«Стоп» прерывает пересчёт"),
    ("            except subprocess.TimeoutExpired:\n                pass\n        proc.kill()", "            except subprocess.TimeoutExpired:\n                pass\n            return\n        proc.kill()",
     "не вышел по «Стоп» — kill"),
    ("and ms - num(b.get(\"at\")) < (BLOCK_MS", "and ms - num(b.get(\"at\")) < 10**15 + (BLOCK_MS", "очистка: истёкшие запреты бумаг"),
    ("            if os.path.getsize(path) > LOG_MAX_BYTES:", "            if False:", "ротация журнала"),
    ("            if now - mtime > CACHE_MAX_DAYS * 86400:", "            if False:", "кеш старше 30 дней — удаляется"),
]

RP_MUTS = [
    ('    if a.nice > 0:\n        os.nice(a.nice)', '    if False:\n        os.nice(a.nice)', "повтор: низкий приоритет — сам (--nice)"),
    ('        "halves": halves(trades, since, now),', '', 'повтор: итог по половинам — в итоге'),
    ('"fees": round(sum(t.fees for t in trades), 2),', '"fees": round(sum(t.pnl for t in trades), 2),', 'повтор: комиссии — в итогах'),
    ('for t in trades if t.entry_t < mid), 0.0), 2),', 'for t in trades if t.entry_t <= mid), 0.0), 2),', 'повтор: половины — середина во второй'),
    ('for t in trades if t.entry_t >= mid), 0.0), 2)]', 'for t in trades if t.entry_t > mid), 0.0), 2)]', 'повтор: половины — середина не теряется'),
    ('    mid = since + (now - since) // 2', '    mid = since + (now - since) // 3', 'повтор: половины — пополам'),
    ('start - core.LEADER_DAYS * core.DAY_MS, start), start)', '0, start), start)', 'повтор: трейдеры — за 30 дней'),
    ('        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"] - cur["funding"]', '        pnl = cur["realized"] + cur["coins"] * side * (px - cur["avg"]) - cur["fees"]', 'повтор: фандинг — в итоге сделки'),
    ('            if whole:\n', '            if True:\n', 'повтор: ставки — в кеш только целым проходом'),
    ('if len(rows) < 100 or not got', 'if not got', 'повтор: неполная страница ставок — последняя'),
    (' and abs(x) < 0.1 else None', ' else None', 'повтор: абсурдная ставка — не ставка'),
    ('        "by_wallet": group(lambda t: t.wallet)[:50],', '        "by_wallet": group(lambda t: "")[:50],', 'повтор: итог по трейдерам'),
    ('        cur["his_max"] = max(cur["his_max"], abs(after))\n', '', 'повтор копии: 90 % от самой большой его позиции'),
    ('            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100\n        pnl', '        pnl', 'повтор копии: комиссия выхода'),
    ('        if wallet not in self.leaders:\n            return', '        if False:\n            return', 'повтор: только отобранные'),
    ('        start = now // core.DAY_MS * core.DAY_MS\n        self.leaders', '        start = now\n        self.leaders', 'повтор: трейдеры — как у бота: до начала текущих суток'),
    ('        self.pick(until)\n', '        self.pick(until - core.DAY_MS)\n', 'повтор: трейдеры — как у бота сегодня'),
    ('cap = self.equity / lv.MAX_OPEN if slot is None else', 'cap = float(self.a.deposit) / lv.MAX_OPEN if slot is None else', 'повтор: стойло — от капитала по закрытым'),
    ('        cross = self.a.margin == "cross"\n        margin, our_lev', '        cross = False\n        margin, our_lev', 'повтор: кросс — его капитал — стойло'),
    ('            margin, our_lev, cross = cap * lv.MARGIN_FRAC, lv.LEVERAGE, False', '            margin, our_lev, cross = cap, lv.LEVERAGE, False', 'повтор: данных нет — 5 % стойла'),
    ('            margin, our_lev, cross = cap * lv.MARGIN_FRAC, lv.LEVERAGE, False', '            margin, our_lev, cross = cap * lv.MARGIN_FRAC, lv.LEVERAGE, cross', 'повтор: данных нет — изолированная'),
    ('        if after == 0 or (after > 0) != (side > 0) or core.copy_closed(after, cur["his_max"]):', '        if after == 0 or core.copy_closed(after, cur["his_max"]):', 'повтор: разворот — выход'),
    ('        if after == 0 or (after > 0) != (side > 0) or core.copy_closed(after, cur["his_max"]):', '        if after == 0 or (after > 0) != (side > 0):', 'повтор: закрыл 90 % — закрываем всё'),
    ('"трейдер ликвидирован" if code >= core.LIQ_LONG else "трейдер вышел"', '"трейдер вышел"', 'повтор: его ликвидация — «трейдер ликвидирован»'),
    ('            room = max(0.0, core.copy_add_max(cur["td"] == "cross") * cur["slot_cap"] - cur["margin"])', '            room = max(0.0, cur["slot_cap"] * 10 - cur["margin"])', 'повтор: долив — до 95 % стойла'),
    ('core.copy_add_max(cur["td"] == "cross") * cur["slot_cap"]', 'core.copy_add_max(False) * cur["slot_cap"]', 'повтор: кросс — доливы до половины стойла'),
    ('        cur["notional"] = max(cur["notional"], cur["coins"] * cur["avg"])', '        cur["notional"] = cur["notional"]', 'повтор: номинал — самая большая позиция'),
    ('        if why != "открыта":\n            self.equity += pnl', '        if True:\n            self.equity += pnl', 'повтор: открытая — не в капитал'),
    ('    if isinstance(fr, dict) and all(abs(lv.num(fr.get(k), 99.0)) < 1 for k in ("taker", "maker")):', '    if isinstance(fr, dict):', 'повтор: комиссии счёта — только числа меньше 1 %'),
    ('    a.fee_taker = a.fee_taker if a.fee_taker is not None else fee[0] if fee else 0.05', '    a.fee_taker = a.fee_taker if a.fee_taker is not None else 0.05', 'повтор: комиссии — как у счёта OKX'),
    ('cap = self.equity / lv.MAX_OPEN if slot is None else slot["cap"]', 'cap = self.equity / lv.MAX_OPEN', 'повтор: стойло — одно на трейдера'),
    ('                    if not lv.scanned(name) or not price > 0:', '                    if not price > 0:', 'повтор: спот и другие HIP-3 — не сигналы'),
    ('                    self.hl[name] = price   # цена Hyperliquid — по сделке любого кошелька', '                    self.hl.setdefault(name, price)', 'повтор: цена Hyperliquid — последняя'),
    ('                    for w in self.by_coin.get(name, ()):', '                    for w in ():', 'повтор: сделки бумаги — цена наших копий'),
    ('                    if cur is not None:\n                        self.copy_event(', '                    if False:\n                        self.copy_event(', 'повтор: его сделки по бумаге копии — в нашу'),
    ('if after != 0 and (was == 0 or (was > 0) != (after > 0)) and key not in self.opens:', 'if after != 0 and was == 0 and key not in self.opens:', 'повтор: разворот — новая позиция'),
    ('if after != 0 and (was == 0 or (was > 0) != (after > 0)) and key not in self.opens:', 'if after != 0 and key not in self.opens:', 'повтор: долив в старую позицию — не сигнал'),
    ('        if was == 0 or (was > 0) != (side > 0):', '        if was == 0:', 'повтор: пропущенный выход — он был в другую сторону'),
    ('        if was == 0 or (was > 0) != (side > 0):', '        if (was > 0) != (side > 0):', 'повтор: пропущенный выход — он был без позиции'),
    ('            self.copy_close(cur, ts, px, "трейдер вышел")\n            self.skips["missed_exit"]', '            self.copy_close(cur, ts, None, "трейдер вышел")\n            self.skips["missed_exit"]', 'повтор: пропущенный выход — по его цене, тейкер'),
    ('"coins": coins, "avg": px, "entry_px": px,', '"coins": coins, "avg": px * 1.01, "entry_px": px,', 'повтор: вход — по его цене'),
    ('"fees": coins * px * self.a.fee_taker / 100,', '"fees": 0.0,', 'повтор: комиссия входа'),
    ('        cur["fees"] += q * px * self.a.fee_taker / 100', '        cur["fees"] += 0.0', 'повтор: подстройка — тейкер'),
    ('            cur["avg"] = (cur["coins"] * cur["avg"] + q * px) / (cur["coins"] + q)', '            cur["avg"] = px', 'повтор: долив — средняя цена'),
    ('            cur["realized"] += q * side * (px - cur["avg"])', '            cur["realized"] += 0.0', 'повтор: частичное закрытие — итог части'),
    ('            cur["margin"] *= target / cur["coins"]', '            pass', 'повтор: частичное закрытие — маржа'),
    ('            px = self.hl[coin]', '            px = cur["avg"]', 'повтор: открытая — по последней цене Hyperliquid'),
    ('        self.opens.pop((wallet, coin), None)', '        pass', 'повтор: закрытая копия — снята'),
    ('        self.by_coin[coin].discard(wallet)', '        pass', 'повтор: закрытая копия — не в ценах бумаги'),
    ('        if not slot["coins"]:\n            del self.slots[wallet]', '        if not slot["coins"]:\n            pass', 'повтор: стойло — свободно после его последней позиции'),
    ('        slot["coins"].discard(coin)', '        pass', 'повтор: стойло — без закрытой бумаги'),
    ('                cur["funding"] += cur["side"] * rate * cur["coins"] * px', '                cur["funding"] += rate * cur["coins"] * px', 'повтор: фандинг — лонг платит, шорт получает'),
    ('"inst": inst if inst in self.instr else ""', '"inst": inst', 'повтор: фандинг — только бумаги OKX'),
    ('        cur["last_t"] = until', '        pass', 'повтор: фандинг — с прошлой отметки'),
    ('        cur["mae"] = max(cur["mae"], cur["coins"] * cur["side"] * (cur["avg"] - px))', '        cur["mae"] = max(cur["mae"], 0.0)', 'повтор: худший ход внутри сделки'),
    ('        if not margin > 0:', '        if margin < 0:', 'повтор: капитала нет — не входим'),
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
    ('    ours = min(COPY_MAX_LEV, int(lev)) if known else COPY_MAX_LEV', '    ours = int(lev) if known else COPY_MAX_LEV', "размер копии — плечо не выше 10"),
    ('    if cross:\n        e = notional / acct', '    if False:\n        e = notional / acct', "размер копии — кросс: его капитал — наше стойло"),
    ('(avail * COPY_CROSS_SHARE * min(1.0, e / COPY_MAX_LEV), COPY_MAX_LEV)', '(avail * COPY_CROSS_SHARE * min(1.0, e / 5), COPY_MAX_LEV)', "размер копии — кросс: не больше 10 половин стойла"),
    ('(avail * COPY_CROSS_SHARE * min(1.0, e / COPY_MAX_LEV), COPY_MAX_LEV)', '(avail * min(1.0, e / COPY_MAX_LEV), COPY_MAX_LEV)', "размер копии — кросс: его капитал — половина стойла"),
    ('    return COPY_CROSS_SHARE if cross else COPY_ADD_MAX', '    return COPY_ADD_MAX', "доливы кросса — до половины стойла"),
    ('COPY_CROSS_SHARE = 0.5', 'COPY_CROSS_SHARE = 1.0', "кросс — половина стойла (в коде)"),
    ('lambda r: r[9] <= TRADER_MAX_DEPOSITS)', 'lambda r: True)', "отбор: пополнял счёт в убытке не больше 2 раз"),
    ('lambda r: r[9] <= TRADER_MAX_DEPOSITS)', 'lambda r: r[9] < TRADER_MAX_DEPOSITS)', "отбор: 2 пополнения — ещё можно"),
    ('lambda r: r[10] <= TRADER_MAX_LOSS_ADDS)', 'lambda r: True)', "отбор: доливов в убыток не больше 3 в позиции"),
    ('lambda r: r[10] <= TRADER_MAX_LOSS_ADDS)', 'lambda r: r[10] < TRADER_MAX_LOSS_ADDS)', "отбор: 3 долива в убыток — ещё можно"),
    ('        losing = was != 0 and avg > 0 and px > 0 and was * (px - avg) < 0', '        losing = was != 0 and avg > 0 and px > 0 and was * (px - avg) > 0', "пополнение и долив — только когда позиция в убытке"),
    ('        if losing and not dep and acct0 > 0', '        if losing and acct0 > 0', "пополнение в убытке — позиция один раз"),
    ('            avg, acct0, dep, adds, last_add = px, acct, False, 0, -LOSS_ADD_GAP_MS   # новая позиция', '            avg, acct0, dep, adds, last_add = px, acct0, False, 0, -LOSS_ADD_GAP_MS   # новая позиция', "пополнение в убытке — от капитала при открытии"),
    ('                r[10] = max(r[10], adds)                  # долил в убыток', '                pass', "доливы в убыток — считаются"),
    ('            if losing and int(ts) - last_add >= LOSS_ADD_GAP_MS:', '            if losing:', "доливы в убыток — сделки одного долива — один"),
    ('            r[9] += 1   # позиция в убытке, а капитал вырос — пополнял', '            pass', "пополнение в убытке — считается"),
    ('and acct * 100 >= acct0 * (100 + TRADER_DEPOSIT_PCT)', 'and acct * 100 > acct0 * (100 + TRADER_DEPOSIT_PCT)', "пополнение в убытке — от 25 % включительно"),
    ('            avg = (abs(was) * avg + (abs(after) - abs(was)) * px) / abs(after)   # долил — средняя', '            avg = px', "пополнение в убытке — от его средней цены"),
    ('    m = margin if math.isfinite(margin) and margin > 0 else notional / (lev if known else COPY_MAX_LEV)', '    m = notional / (lev if known else COPY_MAX_LEV)', "размер копии — его маржа с Hyperliquid — первой"),
    ('notional / (lev if known else COPY_MAX_LEV)', 'notional / COPY_MAX_LEV', "размер копии — маржа по его плечу"),
    ('    known = math.isfinite(lev) and lev >= 1', '    known = lev > 0', "размер копии — плечо от 1"),
    ('COPY_MAX_LEV = 10\n', 'COPY_MAX_LEV = 20\n', "плечо — не выше 10× (в коде)"),
    ('COPY_ADD_MAX = 0.95', 'COPY_ADD_MAX = 1.0', "доливы — до 95 % капитала (в коде)"),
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
