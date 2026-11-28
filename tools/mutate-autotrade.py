#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Мутационная проверка реальной торговли: python3 tools/mutate-autotrade.py

Портим tools/autotrade_live.py по одному месту (правило владельца, граница,
знак, защита) и гоняем его тесты. Убитая мутация — тесты заметили порчу;
выжившая — дыра в тестах. Файл после каждой мутации возвращается как был.
Эквивалентные мутации (не меняют ничего наблюдаемого) помечены и в счёт не
идут.
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "tools", "autotrade_live.py")
CORE_PATH = os.path.join(ROOT, "tools", "autotrade_core.py")  # окно китов и база — общие с бэктестом-повтором
RP_PATH = os.path.join(ROOT, "tools", "autotrade_replay.py")    # бэктест-повтор по правилам живого бота
TESTS = ["tests/autotrade_live_test.py", "tests/autotrade_live_security_test.py", "tests/autotrade_live_props_test.py",
         "tests/autotrade_replay_test.py", "tests/autotrade_core_test.py"]
ENV = {**os.environ, "AUTOTRADE_PROPS": "400", "AUTOTRADE_FUZZ": "400", "AUTOTRADE_SCALE_ROWS": "20000",
       "PYTHONDONTWRITEBYTECODE": "1"}
# Выброс встречного окна в опросе — для снимка в сигнале; решение всё равно
# перепроверяет перевес на окнах за 2 часа до «сейчас» (balance) — наблюдаемо
# то же самое.
# Проверка «тейк в записи есть» перед поиском в ожидающих — защита от ответа
# OKX без ordId; у настоящей OKX ordId есть всегда — наблюдаемо то же самое.
# Рейтинг повтора — только по сделкам, закрытым к моменту решения: пока сделка
# открыта, позиция занята и вход всё равно «own_open» — наблюдаемо то же самое
# (проверка — защита от взгляда в будущее).
# Свеча «по началу» в повторе: после честного бэктеста (28.11.2026) все
# запросы свечи — ровно на её начале (решение — открытие свечи после сделки
# кита, MA30 — закрытия по началу 5-минуток), округление ничего не меняет —
# наблюдаемо то же самое (оставлено как защита).
EQUIV: set[str] = {"киты против — те же 2 часа", "тейка нет в записи — его надо поставить", "повтор: свеча — по началу"}

MUTS = [
    # Стратегия владельца 28.11.2026, вечер — «1 кит, сильная сторона».
    ('TP = 0.0 ', 'TP = 0.01 ', "тейк +2 % от входа"),
    ("SIGNAL_MS = 10 * 60_000", "SIGNAL_MS = 15 * 60_000", "сигнал — кит за 10 минут"),
    ("CHASE = 0.008", "CHASE = 0.005", "полоса входа — до +0,8 % от кита"),
    ("\nMA_REQUIRED = True", "\nMA_REQUIRED = False", "MA30 — главное условие"),
    ("        if ok is True or (ok is None and not MA_REQUIRED):", "        if ok is not False:", "MA30 нет или цена на ней — не входим"),
    ('        if FILTERS and against >= usd and not prio:', '        if FILTERS and against >= usd:', "приоритетный кит — и со слабой стороны"),
    ('            if gap < -PX_EPS:\n                return self._skip("whale_loss"', '            if False:\n                return self._skip("whale_loss"', "цена хуже входа кита — не входим"),
    ("        if gap > CHASE + PX_EPS:", "        if gap > CHASE + 1:", "дальше +0,5 % от кита — не входим"),
    ('        if FILTERS and against >= usd and not prio:\n            # Сильная', '        if FILTERS and against > usd and not prio:\n            # Сильная', "поровну — сильной стороны нет"),
    ('        if FILTERS and against >= usd and not prio:\n            # Сильная', '        if False:\n            # Сильная', "с китом слабой стороны не входим"),
    ('        if FILTERS and against >= usd and not prio:\n            # Сильная', '        if against >= usd and not prio:\n            # Сильная', "без фильтров: сильная сторона не проверяется"),
    ("            if n < self.limit or u <= 0 or ts < top:", "            if u <= 0 or ts < top:", "кит — от 1000 $ за 10 минут"),
    ("            mine[:] = [x for x in mine if x[0] >= top - SIGNAL_MS]", "            pass", "вход кита — сделки за 10 минут"),
    ("        s = {**s, \"stop\": core.fixed_stop(ref, s[\"side\"])}", "        s = {**s, \"stop\": core.fixed_stop(last, s[\"side\"])}",
     "стоп — от входа кита"),
    ("{\"instId\": inst, \"bar\": bar, \"limit\"", "{\"instId\": inst, \"bar\": \"15m\", \"limit\"", "MA30 — свечи своего графика"),
    ("        for bar in (core.MA_BAR, core.MA2_BAR):", "        for bar in (core.MA_BAR,):", "MA30 15м — тоже проверяется"),
    ("        for bar in (core.MA_BAR, core.MA2_BAR):", "        for bar in (core.MA2_BAR,):", "MA30 3м — тоже проверяется"),
    ("                continue\n            if ok is None:", "                return \"\"\n            if ok is None:", "MA30: 3м пробита — 15м всё равно проверяется"),
    ("                ma = self.okx.ma30(inst, last, bar)\n            except (OkxError, OSError", "                ma = self.okx.ma30(inst, last, bar)\n            except (OkxError",
     "MA30: обрыв сети — пропуск, не падение"),
    ("        why = self.ma_check(inst, last, s[\"side\"])\n", "        why = \"\"\n", "MA30 проверяется перед входом"),
    ("or (op.get(\"exit\") or {}).get(\"kind\") == \"stall\":", "or False:", "выход по замедлению прежней версии — снят"),
    ('"wallets": info.get("wallets") if isinstance(info.get("wallets"), dict) else {},\n              **({"wallet"', '"wallets": {},\n              **({"wallet"', "принятая позиция помнит китов"),
    ("        usd, against, _count = self.sig.balance(s[\"coin\"], s[\"side\"], now)\n        s = {**s,",
     "        usd, against, _count = s[\"usd\"], s[\"usd_against\"], 0\n        s = {**s,", "сильная сторона — на момент решения"),
    ("        if self._rated(trade):", "        if True:", "рейтинг — только сделки того же вида"),
    ("\"wallets\": sorted(w for w in op.get(\"wallets\") or {} if isinstance(w, str)),", "\"wallets\": [],",
     "сделка — с китами сигнала (для рейтинга)"),
    ('{"stop": "стоп", "stall": "замедление", "whale": "кит вышел"}', '{"stall": "замедление", "whale": "кит вышел"}', "сделка: причина «стоп»"),
    ('{"stop": "стоп", "stall": "замедление", "whale": "кит вышел"}', '{"stop": "стоп", "whale": "кит вышел"}', "сделка: причина «замедление»"),
    ('{"stop": "стоп", "stall": "замедление", "whale": "кит вышел"}', '{"stop": "стоп", "stall": "замедление"}', "сделка: причина «кит вышел»"),
    ("and self.clock() >= num(e.get(\"until\")):", ":", "ордер входа: время вышло — снять остаток"),
    ("MATCH_TOL = 0.10", "MATCH_TOL = 0.02", "другой актив — расхождение цен больше 10 %"),
    # Правила владельца
    ('MAX_OPEN = 1   #', 'MAX_OPEN = 2   #', "своих позиций — до 3"),
    ('        st["opens"] = opens[:OPENS_KEEP]', '        st["opens"] = opens[:MAX_OPEN]', "записи позиций — не по MAX_OPEN"),
    ('OPENS_KEEP = 3 ', 'OPENS_KEEP = 4 ', "записей позиций — не больше 3"),
    ("    if bts.proc is not None:\n        bts.restart_for_update()", "    if False:\n        bts.restart_for_update()", "код обновился — пересчёт заново новым кодом"),
    ("    if mtimes(me) == stamp:\n        return False", "    if True:\n        return False", "код обновился — служба перезапускается"),
    ("        self._done(None, \"код обновился — пересчёт начат заново новой версией\")\n        with open(", "        self._done(None, \"код обновился — пересчёт начат заново новой версией\")\n        if False:\n          with open(", "код обновился — пересчёт заказан заново"),
    ("            if 0 < done < total and spent > 60:", "            if False:", "ход пересчёта — сколько осталось"),
    ("max(1, round(spent * (total - done) / done / 60))", "max(1, round(spent * total / done / 60))", "осталось — по оставшимся сделкам"),
    ('        if self.keep:\n            if self._kept is None:\n                self._kept = self._con()\n            return self._kept.execute(sql, args)', '        if False:\n            if self._kept is None:\n                self._kept = self._con()\n            return self._kept.execute(sql, args)', "бэктест — одно соединение с базой"),
    ("        if len(mine) >= MAX_OPEN:", "        if len(mine) > MAX_OPEN:", "больше 3 своих — не открываем"),
    ("        if inst in mine:\n            return self._skip(\"own_same\"", "        if False:\n            return self._skip(\"own_same\"",
     "своя на бумаге — вторую не открываем"),
    ("                continue   # вошли — следующие", "                break   # вошли — следующие", "вошли — и в следующие сигналы опроса"),
    ("            if not inst or inst in mine or inst == waiting or time.time()", "            if not inst or inst == waiting or time.time()", "сверка: свои записанные — не принимать заново"),
    ("waiting = str(e.get(\"inst\")) if isinstance(e, dict) and e.get(\"limit\") else \"\"", "waiting = \"\"", "сверка: висящий лимит входа — его позицию не принимать"),
    ("                    or any(o[\"inst\"] == op[\"inst\"] for o in opens):", "                    or False:", "состояние: повтор бумаги — одна запись"),
    ("else [got_open] if got_open is not None else []", "else []", "состояние прежней версии (open) — подхватывается"),
    ("        self.st[\"opens\"] = [o for o in self.st[\"opens\"] if (o[\"inst\"], o[\"side\"]) != (op[\"inst\"], op[\"side\"])]\n", "",
     "закрытая — из своих позиций"),
    ("        self.st[\"open\"] = self.st[\"opens\"][0] if self.st[\"opens\"] else None\n        self.st.update(", "        self.st.update(",
     "open — первая позиция для прежней вкладки"),
    ("MIN_WHALE_USD = 1000 ", "MIN_WHALE_USD = 500 ", "кит — от 1000 $"),
    ("MIN_WHALE_USD = 1000 ", "MIN_WHALE_USD = 1001 ", "кит — от 1000 $ включительно"),
    ("        if mark > 0 and op[\"side\"] * (mark - stop) > 0:", "        if mark > 0 and op[\"side\"] * (mark - stop) >= 0:",
     "стоп — дошла до уровня стопа включительно"),
    ("        if last <= 0 or op[\"side\"] * (last - stop) > 0:",
     "        if mark <= 0 and (last <= 0 or op[\"side\"] * (last - stop) > 0):", "стоп — цену позиции подтверждает тикер"),
    ("        if last <= 0 or op[\"side\"] * (last - stop) > 0:", "        if last <= 0 or op[\"side\"] * (last - stop) >= 0:",
     "стоп — тикер на стопе включительно"),
    ("        self.watch = {k: s for k, s in self.watch.items() if now - s[\"ts\"] <= FRESH_MS}", "        pass",
     "ожидание цены — не дольше 15 минут"),
    ("                self.watch.pop(key, None)\n", "", "ожидание: вошли — сигнал снят"),
    ("            if key in self.miss_wait:\n                continue", "            if False:\n                continue",
     "IOC не исполнился — минута до повтора"),
    ("                self.miss_wait[key] = now + MISS_WAIT_MS", "                self.miss_wait[key] = now",
     "IOC не исполнился — именно минута"),
    ("        st.pop(\"rules\", None)", "        pass", "старый блок правил — убран"),
    ("abs(out_px / op[\"tp\"] - 1) < 0.0005", "abs(out_px / op[\"tp\"] - 1) < 0.002", "сделка: «тейк» — только по цене тейка"),
    ("        if not live or stop <= 0:", "        if not live:", "стопа нет — уровней на входе не было"),
    ("\"stop\": s.get(\"stop\", 0.0), \"limit\": fmt_dec(lim)", "\"limit\": fmt_dec(lim)", "стоп — и в записи «входим» (сбой между ордером и записью)"),
    ("        mark = mark if mark > 0 else last\n", "", "стоп — нет цены позиции — по тикеру"),
    ('            why, kind = self._stop_hit(op), "stop"', '            why, kind = "", "stop"', "стоп проверяется на сверке"),
    ('                why, kind = (self._copy_follow(op) if isinstance(op.get("copy"), dict) else self._whale_exit(op)), "whale"', '                why, kind = (self._whale_exit(op) if isinstance(op.get("copy"), dict) else self._whale_exit(op)), "whale"', "выход вместе с китом проверяется на сверке"),
    ('                why, kind = (self._copy_follow(op) if isinstance(op.get("copy"), dict) else self._whale_exit(op)), "whale"', '                why, kind = (self._copy_follow(op) if isinstance(op.get("copy"), dict) else ""), "whale"', "выход вслед за китом (не копия) проверяется на сверке"),
    ("WINDOW_MS = 2 * 3_600_000", "WINDOW_MS = 4 * 3_600_000", "окно китов — 2 часа"),
    ("PX_EPS = 1e-9", "PX_EPS = 0.0", "допуск на погрешность средней цены китов"),
    ("MARGIN_FRAC = 0.05", "MARGIN_FRAC = 0.10", "маржа — всегда 5 % капитала"),
    ("LEVERAGE = 10\n", "LEVERAGE = 20\n", "плечо 10×"),
    ("COIN_PAUSE_MS = 3 * 3_600_000", "COIN_PAUSE_MS = 3_600_000", "в бумагу — раз в 3 часа"),
    ("        if len(mine) >= MAX_OPEN:\n            return self._skip(\"own_open\"", "        if False:\n            return self._skip(\"own_open\"",
     "своих позиций — не больше 3"),
    ("        if inst in foreign:", "        if False:", "на бумагу с ручной позицией — не входим"),
    ("        if unknown:\n", "        if False:\n", "своя непринятая позиция — новых входов нет"),
    ("min(size_of(p.get(\"pos\")), size_of(op.get(\"size\")))", "size_of(p.get(\"pos\"))", "тейк заново — только на объём бота"),
    ("\"ordType\": \"ioc\", \"px\": fmt_dec(lim)", "\"ordType\": \"market\", \"px\": fmt_dec(lim)", "вход — IOC с границей, не голый рынок"),
    ("\"ordType\": \"limit\", \"px\": op[\"tp_s\"]", "\"ordType\": \"market\", \"px\": op[\"tp_s\"]", "выход — лимитный"),
    ('            body["reduceOnly"] = True\n        op["tp_id"]', '        op["tp_id"]', "тейк в режиме net — только на закрытие"),
    ("{\"posSide\": \"long\" if side > 0 else \"short\"}", "{\"posSide\": \"short\" if side > 0 else \"long\"}", "сторона позиции в long/short"),
    ("\n    sz = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step",
     "\n    sz = (qty / step).to_integral_value(rounding=ROUND_CEILING) * step", "размер — вниз, не больше 5 %×10"),
    ("    return sz if sz >= min_sz else Decimal(0)", "    return sz", "размер — не меньше минимального ордера"),
    ('        tp = round_step(fill_px * (1 + side * TP), ins.get("tickSz", "0.0001"),\n                        ROUND_CEILING if side > 0 else ROUND_FLOOR)', '        tp = round_step(fill_px * (1 + side * TP), ins.get("tickSz", "0.0001"),\n                        ROUND_FLOOR if side > 0 else ROUND_CEILING)', "тейк на шаге — не ближе +1 %"),
    ("in_usd = str(ins.get(\"ctValCcy\", \"\")).upper() in (\"USD\", \"USDC\", \"USDT\")\n    qty",
     "in_usd = False\n    qty", "контракт в долларах"),
    # Ревизия: ни второго рыночного ордера, ни чужой позиции за свою
    ("        if self.st.get(\"entering\"):\n            return self._skip(\"entering\"", "        if False:\n            return self._skip(\"entering\"",
     "вход не подтверждён — новых нет"),
    ("if self.st.get(\"entering\") and not (e.code.isdigit() and len(e.code) == 5):", "if False:",
     "ошибка шлюза на ордер — не отказ, а сверка"),
    ("        if state in (\"canceled\", \"mmp_canceled\") or (not state and", "        if (not state and", "лимит снят без исполнения — входа нет"),
    ("        got = min(size_of(o.get(\"accFillSz\")), ordered) if ordered > 0 else", "        got = size_of(o.get(\"accFillSz\")) if ordered > 0 else", "лимит: не больше заказанного"),
    ("\"until\": now + ENTRY_WAIT_MS,", "\"until\": now + 10 * ENTRY_WAIT_MS,", "ордер входа ждёт минуту"),
    ('else last * (1 + s["side"] * MAX_SLIP)), tick, ROUND_FLOOR if s["side"] > 0 else ROUND_CEILING)', 'else last * (1 + s["side"] * MAX_SLIP)), tick, ROUND_CEILING if s["side"] > 0 else ROUND_FLOOR)', "граница входа — на шаге внутрь"),
    ('s["ref_px"] / scale * (1 + s["side"] * (CHASE + PX_EPS)) if FILTERS', 'last * (1 + s["side"] * (CHASE + PX_EPS)) if FILTERS', "граница входа — от средней китов, не от рынка"),
    ('s["ref_px"] / scale * (1 + s["side"] * (CHASE + PX_EPS)) if FILTERS', 's["ref_px"] / scale * (1 - s["side"] * (CHASE + PX_EPS)) if FILTERS', "граница входа — в сторону сделки"),
    ('else last * (1 + s["side"] * MAX_SLIP))', 'else last * (1 - s["side"] * MAX_SLIP))', "без фильтров: граница IOC — в сторону сделки"),
    ('LEADERS_ONLY = True', 'LEADERS_ONLY = False', "лучшие киты — включено"),
    ('\nFILTERS = False', '\nFILTERS = True', "фильтры прежней стратегии — выключены"),
    ('WHALE_EXIT = True', 'WHALE_EXIT = False', "выход вместе с китом — включён"),
    ('MAX_SLIP = 0.005', 'MAX_SLIP = 0.01', "без фильтров: IOC — до 0,5 % от цены"),
    ('            out = [s for s in out if s.get("wallet") in self.leaders]\n', '', "только лучшие киты"),
    ('        if day == self.leaders_day:\n            return', '        if False:\n            return', "лучшие — раз в сутки"),
    ('        start = day * core.DAY_MS\n        try:', '        start = now\n        try:', "лучшие — до начала суток (без будущего)"),
    ('start - core.LEADER_DAYS * core.DAY_MS, start)\n        except', '0, start)\n        except', "лучшие — за 30 дней"),
    ('        if LEADERS_ONLY:\n            self.refresh_leaders()', '        if False:\n            self.refresh_leaders()', "список лучших — на шаге"),
    ('            if gone:\n                return self._skip("whale_out"', '            if False:\n                return self._skip("whale_out"', "кит уже вышел — не входим"),
    ('        a, b, c = core.CLOSES_FOR[side]', '        a, b, c = core.CLOSES_FOR[-side]', "выход — по закрытию той же стороны"),
    ('        if FILTERS:\n            if gap < -PX_EPS:', '        if True:\n            if gap < -PX_EPS:', "без фильтров: полоса и MA30 не проверяются"),
    ('        if FILTERS and now - num(self.st["entered"]', '        if now - num(self.st["entered"]', "без фильтров: паузы бумаги нет"),
    ('    if not FILTERS:\n        return f"не дальше', '    if False:\n        return f"не дальше', "правило входа в сообщениях — без фильтров"),
    ('        if TP <= 0:\n            return   # своего тейка нет', '        if False:\n            return   # своего тейка нет', "тейк не ставится, когда его нет"),
    ('(num(op["tp"]) > 0 or TP <= 0)', 'num(op["tp"]) > 0', "позиция без тейка — не испорченная запись"),
    ('                        ROUND_CEILING if side > 0 else ROUND_FLOOR) if TP > 0 else Decimal(0)\n        in_usd = str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT")\n        ct = num(ins.get("ctVal")) * num(ins.get("ctMult"), 1.0)\n        now', '                        ROUND_CEILING if side > 0 else ROUND_FLOOR)\n        in_usd = str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT")\n        ct = num(ins.get("ctVal")) * num(ins.get("ctMult"), 1.0)\n        now', "без тейка — тейк 0"),
    ('              **({"wallet": info["wallet"]} if isinstance(info.get("wallet"), str) and info["wallet"] else {})}', '              }', "принятая позиция помнит кита сигнала"),
    ('"тейк" if out_px > 0 and op["tp"] > 0 and abs(', '"тейк" if out_px > 0 and abs(', "без тейка — не «тейк» (и без деления на 0)"),
    ('COPY = True', 'COPY = False', "копирование — включено"),
    ('COPY_MAX_MARGIN = 0.9 ', 'COPY_MAX_MARGIN = 2.0 ', "копия — не больше 90 % капитала в марже"),
    ('COPY_MIN_STEP = 0.05 ', 'COPY_MIN_STEP = 0.0 ', "копия — мелочь не гоняем"),
    ('            if was is None or after is None or after == 0 or (was != 0 and (was > 0) == (after > 0)):', '            if was is None or after is None or after == 0:', "сигнал копии — только новая позиция"),
    ('            frac = n / (self.equity * LEVERAGE) if n > 0 else MARGIN_FRAC', '            frac = MARGIN_FRAC', "копия — доля маржи не больше предела"),
    ('                                   core.his_leverage(int(cp["his0"]), num(cp.get("px")), int(num(cp.get("acct")))),', '                                   None,', "копия — его доля маржи"),
    ('or (hl[0] > 0) != (s["side"] > 0)):\n                return self._skip("whale_out"', '):\n                return self._skip("whale_out"', "копия — по Hyperliquid развернул до входа — не входим"),
    ('if hl is not None and (core.copy_closed(his_hl, max(his_hl, int(cp["his0"]))) or', 'if hl is not None and (his_hl == 0 or', "копия — по Hyperliquid закрыл 90 % до входа — не входим"),
    ('                cp["his_now"] = cp["his_prev"] = his_hl\n', '', "копия — его позиция с Hyperliquid при входе"),
    ('        if his > 0 and core.copy_closed(int(his), peak):\n            return (f"трейдер', '        if False:\n            return (f"трейдер', "копия — закрыл 90 % — закрываем всё"),
    ('        peak = cp["his_max"] = int(max(num(cp.get("his_max")), num(cp.get("his0")), his))', '        peak = cp["his_max"] = int(max(num(cp.get("his0")), his))', "копия — 90 % от самой большой его позиции"),
    ('            if self.lever_set.get(inst) != lev:', '            if inst not in self.lever_set:', "плечо — своё на каждую копию"),
    ('        new = self.sig.copy_poll(self.clock()) if COPY else', '        new = self.sig.poll(self.clock()) if COPY else', "копирование — сигналы из сделок трейдеров"),
    ('                gone = (self._copy_gone(s["copy"], s["coin"], s["side"]) if isinstance(s.get("copy"), dict)', '                gone = (0 if isinstance(s.get("copy"), dict)', "копия — трейдер уже вышел — не входим"),
    ('            if after == 0 or (after > 0) != (op["side"] > 0):\n                return (f"трейдер', '            if after == 0:\n                return (f"трейдер', "копия — разворот — выходим"),
    ('            cp["his_now"], cp["his_liq"] = abs(after), 0.0   # из базы — его ликвидации не знаем\n', '', "копия — его позиция сейчас"),
    ('cp["his_now"], cp["his_liq"] = abs(after), 0.0', 'cp["his_now"] = abs(after)', "копия — из базы по старой ликвидации не доливаем"),
    ('            target, by_liq = cur * his / prev, False', '            target, by_liq = cur, False', "копия — в той же пропорции"),
    ('            liq_sz = self._copy_liq_size(op) if his > prev else 0.0', '            liq_sz = 0.0', "копия — доливка по его ликвидации"),
    ('                target, by_liq = max(cur, liq_sz), True', '                target, by_liq = liq_sz, True', "копия — по ликвидации только доливаем"),
    ('            if got == "done" or (by_liq and got == "small"):', '            if got == "done":', "копия — ликвидация дальше нашей — долив учтён"),
    ('            if got == "done" or (by_liq and got == "small"):', '            if True:', "копия — не вышло — повтор"),
    ('                target = max(cur, min(target, cur * self.equity * LEVERAGE * COPY_MAX_MARGIN / num(op["notional"])))', '                target = max(cur, target)', "копия — в пропорции не больше предела маржи"),
    ('        diff = round_step(target, lot, ROUND_DOWN) - cur', '        diff = round_step(target, lot, ROUND_CEILING) - cur', "копия — объём вниз по шагу"),
    ('or abs(diff) < cur * Decimal(repr(COPY_MIN_STEP)):', ':', "копия — мелочь (меньше 5 %) не гоняем"),
    ('        if now - num(cp.get("tried")) < 60_000:\n            return "wait"', '        if False:\n            return "wait"', "копия — повтор не чаще раза в минуту"),
    ('                    body["reduceOnly"] = True\n', '', "копия — убавить только на закрытие"),
    ('            op["px"] = (float(cur) * num(op["px"]) + float(q) * px) / size', '            op["px"] = px', "копия — средняя цена после долива"),
    ('        else:\n            cp["realized"] = num(cp.get("realized")) + num(o.get("pnl"))', '        else:\n            cp["realized"] = num(o.get("pnl"))', "копия — итог частичных закрытий копится"),
    ('"realizedPnl": pnl + num(cp.get("realized"))', '"realizedPnl": pnl', "копия — частичные закрытия в итоге сделки"),
    ('COPY_POLL_SEC = 30', 'COPY_POLL_SEC = 60', "позиция трейдера — раз в 30 с (в коде)"),
    ('        why = self._copy_hl(op)\n        if why:\n            return why', '        why = ""\n        if why:\n            return why', "позиция трейдера с Hyperliquid — проверяется"),
    ('        if now - num(cp.get("hl_at")) < COPY_POLL_SEC * 1000:\n            return ""', '        if False:\n            return ""', "Hyperliquid — не чаще раза в 30 с"),
    ('**({"dex": coin.split(":", 1)[0]} if ":" in coin else {})})', '})', "позиция бумаги dex (xyz:) — с dex"),
    ('        if not (isinstance(got, dict) and isinstance(got.get("marginSummary"), dict)\n                and isinstance(got.get("assetPositions"), list)):', '        if not (isinstance(got, dict) and isinstance(got.get("assetPositions"), list)):', "ответ без состояния счёта — не закрываем"),
    ('            if isinstance(pos, dict) and pos.get("coin") == coin:', '            if isinstance(pos, dict):', "позиция — только этой бумаги"),
    ('                if not szi.is_finite():\n                    return None', '                if False:\n                    return None', "размер NaN — не закрываем"),
    ('                liq = max(0.0, num(pos.get("liquidationPx")))', '                liq = 0.0', "его ликвидация — с Hyperliquid"),
    ('        szi, cp["his_liq"] = hl\n', '        szi = hl[0]\n', "его ликвидация — при каждом опросе"),
    ('        if szi == 0 or (szi > 0) != (op["side"] > 0):\n            return (f"трейдер', '        if szi == 0:\n            return (f"трейдер', "разворот по Hyperliquid — выходим"),
    ('        cp["his_now"] = int(abs(szi) * core.NANOS)\n', '', "его позиция с Hyperliquid — в пропорцию"),
    ('        cp["hl_ts"] = now\n', '', "снимок с Hyperliquid — запомнить время"),
    ('            if int(ts) <= num(cp.get("hl_ts")):\n                continue', '            if False:\n                continue', "сделка из базы раньше снимка — не второй раз"),
    ('**({"dex": coin.split(":", 1)[0]} if ":" in coin else {})}', '}', "тейки и стопы — бумаги dex (xyz:)"),
    ('**({"copy": {**e["copy"], "our0": float(got)}} if isinstance(e.get("copy"), dict) else {}),', '**({"copy": e["copy"]} if isinstance(e.get("copy"), dict) else {}),', "копия — наш начальный объём"),
    ("        if self._resolve_entry(self.st[\"entering\"]) == \"miss\":", "        if False:", "вход не исполнился — пропуск в том же шаге"),
    ("            if err.code != \"51603\":", "            if True:", "лимит: «ордера нет» (51603) — как не найден"),
    ("and size_of(o.get(\"accFillSz\")) > 0:\n            self._open_from_fill(e, o)", "and size_of(o.get(\"accFillSz\")) >= 0:\n            self._open_from_fill(e, o)", "лимит: позиция — только из исполненного"),
    ("(not state and self.clock() - num(e.get(\"at\")) > 600_000)", "(not state)", "лимит: ордера не найти — снять через 10 минут"),
    ("or self.clock() - num(e.get(\"at\")) > 600_000:", ":", "неподтверждённый вход снимается через 10 минут"),
    ("        if self.unverified:\n", "        if False:\n", "позиции не проверены — входов нет"),
    ("                self.unverified.add(inst)\n", "", "сбой истории — позиция не проверена"),
    ("        live = [p for p in self.positions if p.get(\"instId\") == op[\"inst\"] and self._side_of(p) == op[\"side\"]]\n        if live:",
     "        live = [p for p in self.positions if p.get(\"instId\") == op[\"inst\"]]\n        if live:", "своя позиция — та же сторона (long/short)"),
    ("            if tp.get(\"state\") == \"filled\":", "            if False:", "тейк исполнен — сделка закрыта"),
    ("            if not (isinstance(op, dict) and all(k in op for k in OPEN_KEYS)", "            if False and not (isinstance(op, dict) and all(k in op for k in OPEN_KEYS)",
     "испорченная запись позиции — забыть"),
    # Выход вслед за китом в убытке
    ("        self.follow_whales()\n", "\n", "сверка следит за китами"),
    ("            if op.get(\"exit\"):\n                return  # выходим", "            if False:\n                return  # выходим",
     "выходим — тейк заново не ставится"),
    ("        if now - num(op[\"exit\"].get(\"tried\")) < 60_000:", "        if False:", "повтор закрытия — раз в минуту"),
    ("                body[\"reduceOnly\"] = True  # только закрытие", "                pass  # только закрытие",
     "закрытие вслед за китом — reduceOnly"),
    ("min(size_of(live[0].get(\"pos\")), remaining)", "size_of(live[0].get(\"pos\"))",
     "закрываем только свой объём"),
    ("                    and str(o.get(\"ordId\") or \"\") not in self.st[\"closed_ids\"]]", "]",
     "закрытая сделка — её вход не повод принять позицию"),
    # Входим с крупными
    ("                opp.expire(newest - WINDOW_MS)", "                pass", "киты против — те же 2 часа"),
    ("            if w is not None:\n                w.expire(now - WINDOW_MS)", "            if False:\n                w.expire(now - WINDOW_MS)",
     "решение — по китам за 2 часа до «сейчас»"),
    # Ревизия 2
    ("            remaining = size_of(op.get(\"size\")) - got[0]", "            remaining = size_of(op.get(\"size\"))",
     "повтор выхода — только остаток своего объёма"),
    ("            op[\"exit\"].setdefault(\"ids\", []).append(cl)\n", "            op[\"exit\"].setdefault(\"ids\", [])\n",
     "метка ордера выхода — в запись до отправки"),
    # Тейк после сбоя
    ("            if op.get(\"tp_id\") and any(o.get(\"ordId\") == op[\"tp_id\"]", "            if any(o.get(\"ordId\") == op.get(\"tp_id\")",
     "тейка нет в записи — его надо поставить"),
    # Уровни часового графика (24 ч): лонг — у поддержки, шорт — у сопротивления
    # MA30 15-минутного графика: лонг — цена выше MA30, шорт — ниже
    ("self.ma_check(inst, last, s[\"side\"])", "self.ma_check(inst, last, -s[\"side\"])", "MA30 — по стороне сделки"),
    ("        return (sum(closes[1:core.MA_BARS]) + last) / core.MA_BARS", "        return sum(closes[:core.MA_BARS]) / core.MA_BARS",
     "MA30: идущая свеча — по цене"),
    ("        if len(closes) < core.MA_BARS or not all(", "        if not all(", "MA30: свечей меньше 30 — нет MA"),
    ("or not all(math.isfinite(c) and c > 0 for c in closes) or last <= 0:", "or last <= 0:", "MA30: мусор в свечах — нет MA"),
    ("— повтор на следующем опросе\")\n", "— повтор на следующем опросе\") and \"\"\n", "MA30: сбой свечей — не входим"),
    ("        ok = core.ma_ok(ma, last, side)", "        ok = core.ma_ok(ma, last, -side)", "MA30: цена по ту же сторону, что сделка"),
    # Рейтинг китов: выше наш винрейт — раньше; > 90 % (от 5) — приоритетный
    ("        out.sort(key=lambda s: -self.rating.best(s.get(\"wallets\")))\n", "", "кандидаты — по нашему винрейту с китами"),
    ("                        self.rating.add(t.get(\"wallets\"), num(t.get(\"pnl\")) > 0)",
     "                        self.rating.add(t.get(\"wallets\"), num(t.get(\"pnl\")) >= 0)", "рейтинг: плюсовая — pnl > 0"),
    # Защита
    ("fill_px = avg if avg > 0 and abs(avg / ref - 1) <= FILL_TOL else ref", "fill_px = avg if avg > 0 else ref", "цена исполнения — рядом с рынком"),
    ("        ref = num(e.get(\"last\")) or num(e.get(\"limit\"))", "        ref = num(e.get(\"limit\"))", "мусорная цена исполнения — заменяется ценой рынка"),
    ("        if sz <= 0 or not (op.get(\"px\", 0) > 0 and op.get(\"tp\", 0) > 0\n                           and op[\"side\"] * (op[\"tp\"] / op[\"px\"] - 1) >= TP * 0.999):",
     "        if sz <= 0:", "тейк — только по ту сторону, не ближе +1 %"),
    ('        if lim <= 0 or (TP > 0 and (tp_try <= 0 or not TP * 0.999 <=', '        if lim <= 0 or (TP > 0 and (False and not TP * 0.999 <=', "шаг цены слишком крупный — не входим"),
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
    ("            \"WHERE dir_code IN (1, 2) AND ts >= ? AND ts <= ? ORDER BY ts, tid\", (since, now))", "            \"WHERE dir_code IN (1, 2) AND ts >= ? ORDER BY ts, tid\", (since,))", "сделки китов — только до «сейчас»"),
    ("            w.expire(newest - WINDOW_MS)\n", "", "окно — без старше 2 часов"),
    ("        if self.limit_mb() < BT_NEED_MB:", "        if False:", "бэктест — только при достаточной памяти службы"),
    ("            proc.terminate()\n", "", "«Стоп» прерывает пересчёт"),
    ("            except subprocess.TimeoutExpired:\n                pass\n        proc.kill()", "            except subprocess.TimeoutExpired:\n                pass\n            return\n        proc.kill()",
     "не вышел по «Стоп» — kill"),
    ("        cut = int(now * 1000) - COIN_PAUSE_MS", "        cut = int(now * 1000)", "очистка входов — только старше 3 часов"),
    ("and ms - num(b.get(\"at\")) < (BLOCK_MS", "and ms - num(b.get(\"at\")) < 10**15 + (BLOCK_MS", "очистка: истёкшие запреты бумаг"),
    ("            if os.path.getsize(path) > LOG_MAX_BYTES:", "            if False:", "ротация журнала"),
    ("            if now - mtime > CACHE_MAX_DAYS * 86400:", "            if False:", "кеш старше 30 дней — удаляется"),
    ("        if now < pause:", "        if False:", "2 стопа подряд — пауза входов"),
    ("\"stop\": num(e.get(\"stop\")) or core.fixed_stop(fill_px, side),", "\"stop\": core.fixed_stop(fill_px, side),",
     "стоп — от цены решения"),
    ("\"stop\": num(info.get(\"stop\")) or core.fixed_stop(px, side),", "\"stop\": num(info.get(\"stop\")),",
     "подхват — со стопом от цены входа"),
    ("        stop = num(op.get(\"stop\")) or core.fixed_stop(num(op.get(\"px\")), op[\"side\"])",
     "        stop = num(op.get(\"stop\"))", "запись без стопа — стоп по правилу"),
    ("            if num(op.get(\"stop\")) <= 0:", "            if False:", "старая запись без стопа — стоп при загрузке"),
    ("LOSS_STREAK = 2", "LOSS_STREAK = 3", "пауза — после 2 стопов, не 3"),
    ("LOSS_PAUSE_MS = 2 * 3_600_000", "LOSS_PAUSE_MS = 3_600_000", "пауза — 2 часа"),
    ("            if why in (\"тейк\", \"замедление\"):", "            if why == \"тейк\":", "замедление тоже сбрасывает счёт стопов"),
]

RP_MUTS = [
    ("        side = s[\"side\"]   # вместе с китом", "        side = -s[\"side\"]   # вместе с китом", "повтор: вместе с китом"),
    ('        if lv.FILTERS and against >= usd and not prio:\n            return "bigger_against"', '        if False:\n            return "bigger_against"', "повтор: с китом слабой стороны не входим"),
    ('        if lv.FILTERS and against >= usd and not prio:\n            return "bigger_against"', '        if against >= usd and not prio:\n            return "bigger_against"', "повтор без фильтров: сильная сторона не проверяется"),
    ("        bound = ref * (1 + side * lv.CHASE)", "        bound = ref * (1 - side * lv.CHASE)", "повтор: граница входа — в сторону сделки"),
    ("        if side * (entry - bound) > 0:\n            entry = bound   # IOC", "        if False:\n            entry = bound   # IOC",
     "повтор: по рынку — не хуже границы IOC"),
    ('        elif -lv.PX_EPS <= gap <= lv.CHASE + lv.PX_EPS:', '        elif gap <= lv.CHASE + lv.PX_EPS:', "повтор: хуже входа кита — не по открытию"),
    ("            if side * ((h if side > 0 else lo) - ref) < 0:\n                return \"whale_loss\"",
     "            if True:\n                return \"whale_loss\"", "повтор: касание входа кита внутри свечи"),
    ("            last, entry, touch = ref, ref * (1 + side * slip), True", "            last, entry, touch = ref, ref, True",
     "повтор: касание снизу — с проскальзыванием"),
    ("core.fixed_stop(ref, side), now, side, touch)", "0.0, now, side, touch)", "повтор: стоп входа"),
    ("core.fixed_stop(ref, side), now, side, touch)", "core.fixed_stop(entry, side), now, side, touch)", "повтор: стоп — от входа кита"),
    ("        if ma is False or (ma is None and lv.MA_REQUIRED):", "        if False:", "повтор: MA30"),
    ("        if ma is False or (ma is None and lv.MA_REQUIRED):", "        if ma is False:", "повтор: MA30 — главное условие"),
    ("            c = self.px.candle(inst, cur - k * bar_ms + bar_ms - BAR_MS)", "            c = self.px.candle(inst, cur - (k - 1) * bar_ms + bar_ms - BAR_MS)",
     "повтор: MA30 — закрытия закрытых свечей (без будущего)"),
    ("BAR = \"3m\"", "BAR = \"5m\"", "повтор: свечи — запросом 3m"),
    ("        if len(self.busy) >= lv.MAX_OPEN:\n            return", "        if False:\n            return", "повтор: позиций не больше 3"),
    ("        if len(self.busy) >= lv.MAX_OPEN:", "        if len(self.busy) > lv.MAX_OPEN:", "повтор: позиций до 3"),
    ('        if lv.FILTERS and now - self.entered.get(s["coin"], -10**15) < lv.COIN_PAUSE_MS:', '        if False:', "повтор: в бумагу — раз в 3 часа"),
    ("        self.settle(10**17)   # закрытые", "        pass   # закрытые", "повтор: в конце — закрытые в капитал"),
    ('        elif -lv.PX_EPS <= gap <= lv.CHASE + lv.PX_EPS:\n            last, entry, touch = o, o * (1 + side * slip), False', '        elif -lv.PX_EPS <= gap <= lv.CHASE + lv.PX_EPS:\n            last, entry, touch = o, o, False', "повтор: по рынку — проскальзывание"),
    ("        fees = qty * entry * a.fee_taker / 100", "        fees = qty * entry * a.fee_maker / 100", "повтор: по рынку — тейкер"),
    ("<= lv.CHASE + lv.PX_EPS:\n            last, entry, touch = o,", "<= 1e9:\n            last, entry, touch = o,", "повтор: не догоняем"),
    ("<= lv.CHASE + lv.PX_EPS:\n            last, entry, touch = o,", "<= lv.CHASE:\n            last, entry, touch = o,",
     "повтор: не хуже китов — с допуском на погрешность дроби"),
    ("            if side * ((lo if side > 0 else h) - bound) > 0:", "            if True:", "повтор: касание внутри свечи — вход по границе"),
    ("            last, entry, touch = bound, bound, True", "            last, entry, touch = bound, bound, False",
     "повтор: вход внутри свечи — в ней только стоп"),
    ("                if stop > 0 and side * (worst - stop) <= 0:", "                if False:", "повтор: в свече входа — стоп"),
    ("            if tt - w[\"s\"][\"ts\"] > lv.FRESH_MS:", "            if tt - w[\"s\"][\"ts\"] > 2 * lv.FRESH_MS:",
     "повтор: сигнал ждёт не дольше 15 минут"),
    ("        heapq.heappush(self.wheap, (-(-t0 // BAR_MS) * BAR_MS, self.wseq, key, v))",
     "        heapq.heappush(self.wheap, (t0 // BAR_MS * BAR_MS, self.wseq, key, v))", "повтор: без взгляда назад — свеча после сигнала"),
    ("        \"halves\": halves(trades, since, now),", "", "повтор: итог по половинам — в итоге"),
    ("        for attempt in range(3):", "        for attempt in range(1):", "повтор: свечи — до 3 попыток"),
    ("        return idx.get(t // BAR_MS * BAR_MS)", "        return idx.get(t)", "повтор: свеча — по началу"),
    ("        while self.closing and self.closing[0][0] <= now:", "        while self.closing:",
     "повтор: капитал и рейтинг — только закрытые к моменту решения"),
    ("            heapq.heappush(self.closing, (t_out, len(self.trades)))\n", "", "повтор: закрытая — в капитал и рейтинг"),
    ("        self.busy = [b for b in self.busy if b[0] > now]\n", "", "повтор: закрытая освобождает место"),
    ("        if any(b[1] == inst for b in self.busy):\n            return \"own_same\"", "        if False:\n            return \"own_same\"",
     "повтор: своя на бумаге — вторую не открываем"),
    ("if isinstance(w, str))), fees))", "if isinstance(w, str)))))", "повтор: комиссии — в сделке"),
    ("\"fees\": round(sum(t.fees for t in trades), 2),", "\"fees\": round(sum(t.pnl for t in trades), 2),", "повтор: комиссии — в итогах"),
    ("for t in trades if t.entry_t < mid), 0.0), 2),", "for t in trades if t.entry_t <= mid), 0.0), 2),", "повтор: половины — середина во второй"),
    ("for t in trades if t.entry_t >= mid), 0.0), 2)]", "for t in trades if t.entry_t > mid), 0.0), 2)]", "повтор: половины — середина не теряется"),
    ("    mid = since + (now - since) // 2", "    mid = since + (now - since) // 3", "повтор: половины — пополам"),
    ('self.equity * lv.MARGIN_FRAC * lv.LEVERAGE, last)', 'self.equity * 0.1 * lv.LEVERAGE, last)', "повтор: маржа 5 %"),
    ('            if tp > 0 and side * (best - tp) >= 0:', '            if False:', "повтор: тейк"),
    ('        if lv.LEADERS_ONLY and s.get("wallet") not in self.leaders_at(now):\n            return "not_leader"', '        if False:\n            return "not_leader"', "повтор: только лучшие киты"),
    ('            start = day * core.DAY_MS\n            self.leaders', '            start = now\n            self.leaders', "повтор: лучшие — до начала суток (без будущего)"),
    ('start - core.LEADER_DAYS * core.DAY_MS, start))', '0, start))', "повтор: лучшие — за 30 дней"),
    ('        if day != self.leaders_day:\n            start', '        if True:\n            start', "повтор: лучшие — раз в сутки"),
    ('            return "whale_out"', '            pass', "повтор: кит уже вышел — не входим"),
    ('        if not lv.FILTERS:\n            # Без фильтров', '        if False:\n            # Без фильтров', "повтор без фильтров: по рынку на открытии"),
    ('            bound = o * (1 + side * lv.MAX_SLIP)\n            last, entry, touch = o, o * (1 + side * slip), False', '            bound = o * (1 + side * lv.MAX_SLIP)\n            last, entry, touch = o, o, False', "повтор без фильтров: проскальзывание входа"),
    ('(core.MA_BAR_MS, core.MA2_BAR_MS) if lv.FILTERS else ():', '(core.MA_BAR_MS, core.MA2_BAR_MS):', "повтор без фильтров: MA30 не проверяется"),
    ('rnd)) if lv.TP > 0 else 0.0', 'rnd))', "повтор: без тейка — тейк 0"),
    ('            if t >= exit_at:', '            if t > exit_at:', "повтор: выход с китом — на открытии свечи после"),
    ('        exit_at = -(-(gone + a.delay * 1000) // BAR_MS) * BAR_MS if gone else 10**18', '        exit_at = gone if gone else 10**18', "повтор: выход с китом — после задержки опроса"),
    ('                why, t_out, px_out = "кит вышел", t, o * (1 - side * slip)', '                why, t_out, px_out = "кит вышел", t, o', "повтор: выход с китом — с проскальзыванием"),
    ('if lv.WHALE_EXIT and s.get("wallet") else 0\n', 'if False else 0\n', "повтор: выход вместе с китом"),
    ('        if lv.COPY:\n            rp.run_copy(since, now)', '        if False:\n            rp.run_copy(since, now)', "повтор: копирование"),
    ('                    if after == 0 or (was != 0 and (was > 0) == (after > 0)):\n                        continue   # не новая', '                    if after == 0:\n                        continue   # не новая', "повтор копии: только новая позиция"),
    ('                        if (wallet, coin) == (cur["wallet"], cur["coin"]):', '                        if wallet == cur["wallet"]:', "повтор копии: только его бумага"),
    ('        if wallet not in self.leaders_at(t):\n            skip("not_leader")', '        if False:\n            skip("not_leader")', "повтор копии: только отобранные"),
    ('                               lv.LEVERAGE * lv.COPY_MAX_MARGIN)\n        sz = ', '                               1000.0)\n        sz = ', "повтор копии: плечо не выше 10"),
    ('n = core.copy_notional(self.equity, entry, side, 0.0, core.his_leverage(after, px, acct),', 'n = core.copy_notional(self.equity, entry, side, 0.0, None,', "повтор копии: маржа не больше предела"),
    ('            if liq > 0 and side * (worst - liq) <= 0:', '            if False:', "повтор копии: наша ликвидация"),
    ('            if liq > 0 and side * (worst - liq) <= 0:', '            if liq > 0 and (worst - liq) <= 0:', "повтор копии: ликвидация шорта — выше"),
    ('liq = core.liq_price(self.equity + cur["realized"] - cur["fees"], cur["avg"]', 'liq = core.liq_price(self.equity, cur["avg"]', "повтор копии: ликвидация — от капитала с итогом"),
    ('                target, by_lev = max(cur["sz"], lv.contract_size(ins, n, c[1])), True', '                target, by_lev = cur["sz"], True', "повтор копии: долив до его плеча"),
    ('            eq = self.equity + cur["realized"] - cur["fees"] + cur["coins"] * side * (c[1] - cur["avg"])', '            eq = self.equity', "повтор копии: долив — от капитала сейчас"),
    ('target = (cur["sz"] * Decimal(his) / Decimal(prev) / lot)', 'target = (cur["sz"] / lot)', "повтор копии: закрыл часть — та же доля"),
    ('        if after == 0 or (after > 0) != (cur["side"] > 0) or core.copy_closed(after, cur["his_max"]):\n            self.copy_close', '        if after == 0 or core.copy_closed(after, cur["his_max"]):\n            self.copy_close', "повтор копии: разворот — выход"),
    ('        if after == 0 or (after > 0) != (cur["side"] > 0) or core.copy_closed(after, cur["his_max"]):\n            self.copy_close', '        if after == 0 or (after > 0) != (cur["side"] > 0):\n            self.copy_close', "повтор копии: закрыл 90 % — закрываем всё"),
    ('        cur["his_max"] = max(cur["his_max"], abs(after))\n', '', "повтор копии: 90 % от самой большой его позиции"),
    ('or abs(diff) < cur["sz"] * Decimal(repr(lv.COPY_MIN_STEP)):', ':', "повтор копии: мелочь не гоняем"),
    ('            cur["realized"] += q * side * (px - cur["avg"])', '            cur["realized"] += q * (px - cur["avg"])', "повтор копии: итог части — по стороне"),
    ('            cur["avg"] = (cur["coins"] * cur["avg"] + q * px) / (cur["coins"] + q)', '            cur["avg"] = px', "повтор копии: средняя после долива"),
    ('        cur["fees"] += q * px * self.a.fee_taker / 100\n        if add:', '        if add:', "повтор копии: комиссия подстройки"),
    ('            cur["fees"] += cur["coins"] * px * self.a.fee_taker / 100\n        pnl', '        pnl', "повтор копии: комиссия выхода"),
    ('                    t_ev = -(-(int(ts) + self.a.delay * 1000) // BAR_MS) * BAR_MS', '                    t_ev = int(ts) // BAR_MS * BAR_MS', "повтор копии: без взгляда назад — свеча после его сделки"),
    ("\n            if stop > 0 and side * (worst - stop) <= 0:", "\n            if False:", "повтор: стоп"),
    ("                px_out = (o if side * (o - stop) <= 0 else stop) * (1 - side * slip)",
     "                px_out = stop * (1 - side * slip)", "повтор: стоп — свеча открылась за ним — по ней"),
    ("        return (sum(closes) + last) / core.MA_BARS", "        return (sum(closes) + closes[0]) / core.MA_BARS",
     "повтор: MA30 — идущая свеча по цене"),
    ("        if isinstance(rows, list) and end <= self.now_ms:", "        if end <= self.now_ms:", "повтор: сбой сети не ложится в кеш"),
    ("                            got[int(k)] = [c for c in v if candle_ok(c)]", "                            got[int(k)] = v",
     "повтор: испорченный кеш — без мусора"),
    ("        if now < self.pause_until:", "        if False:", "повтор: 2 стопа подряд — пауза входов"),
]

CORE_MUTS = [
    ('STOP_PCT = 0.0', 'STOP_PCT = 0.01', "стоп — 1 % от входа кита"),
    ("PRIORITY_WINRATE = 0.75", "PRIORITY_WINRATE = 0.9", "приоритетный кит — от 75 %"),
    (">= PRIORITY_WINRATE}", "> PRIORITY_WINRATE}", "приоритетный кит — ровно 75 % тоже"),
    ("MA_BAR = \"3m\"", "MA_BAR = \"15m\"", "MA — 3-минутный график"),
    ("MA_BAR_MS = 3 * 60_000", "MA_BAR_MS = 15 * 60_000", "MA — 3-минутные свечи"),
    ("MA2_BAR = \"15m\"", "MA2_BAR = \"1H\"", "MA второго графика — 15 минут"),
    ("MA2_BAR_MS = 15 * 60_000", "MA2_BAR_MS = 3 * 60_000", "MA второго графика — 15-минутные свечи"),
    ("            self.orders.insert(i, item)", "            self.orders.append(item)", "опоздавшая сделка — на своё место"),
    ("    if not os.path.isfile(path):\n        raise OSError", "    if False:\n        raise OSError", "нет базы — ошибка шага, не выход"),
    ("        was, now = k0 > 0 and n0 >= self.limit, k1 > 0 and n1 >= self.limit", "        was, now = k0 > 0 and n0 > self.limit, k1 > 0 and n1 > self.limit", "кит — от порога включительно"),
    ("        self.whale_n += (n1 if now else 0) - (n0 if was else 0)", "        self.whale_n += (n1 if now else 0)", "объём китов окна — по ходу (вышел — вычесть)"),
    ("    return bool(coin) and not coin.startswith(\"@\") and \"/\" not in coin", "    return bool(coin)", "спот — не сигнал"),
    ("    con.execute(\"PRAGMA query_only=1\")\n", "", "база бота — только чтение"),
    ('    return px * (1 - side * pct)', '    return px * (1 + side * pct)', "стоп — против сделки"),
    ('    if not math.isfinite(px) or px <= 0 or pct <= 0:\n        return 0.0   # стопа нет (STOP_PCT 0) или цена — мусор\n    return px * (1', '    return px * (1', "стоп: цена — мусор — нет стопа"),
    ('or px <= 0 or pct <= 0:', 'or px <= 0:', "стоп 0 — стопа нет"),
    ('LEADER_DAYS = 30', 'LEADER_DAYS = 31', "лучшие — за 30 дней (в коде)"),
    ('TRADER_MIN_TRADES = 5', 'TRADER_MIN_TRADES = 6', "трейдеры — от 5 закрытий (в коде)"),
    ('TRADER_MAX_TRADES = 200', 'TRADER_MAX_TRADES = 300', "трейдеры — до 200 закрытий (в коде)"),
    ('TRADER_WINRATE = 100', 'TRADER_WINRATE = 90', "трейдеры — винрейт 100 % (в коде)"),
    ('TRADER_MAX_HOLD_MS = 24 * 3_600_000', 'TRADER_MAX_HOLD_MS = 48 * 3_600_000', "трейдеры — позиции до суток (в коде)"),
    ('        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:', '        if pnl != 0 or flat == 1:', "сделка трейдера — и строка закрытия без итога"),
    ('        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:', '        if pnl != 0 or int(code or 0) >= CLOSE_LONG:', "сделка трейдера — и flat"),
    ('            r[1] += pnl > 0', '            r[1] += pnl >= 0', "сделка трейдера — плюсовая, если итог > 0"),
    ('            r[2] += pnl / NANOS', '            r[2] += pnl', "итог трейдера — в $"),
    ('        was = int(start) if start is not None else pos if pos is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None', '        was = int(start) if start is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None', "позиция до сделки без start — по ходу"),
    ('                r[3] = max(r[3], int(ts) - opened)        # закрыта', '                pass        # закрыта', "длительность — до закрытия"),
    ('            opened = int(ts) if after != 0 else None\n', '            opened = None\n', "разворот — новая позиция с этой сделки"),
    ('        elif was == 0 and after != 0:\n            opened = int(ts)', '        elif False:\n            opened = int(ts)', "открытие — начало позиции"),
    ('    if key is not None:\n        hold(out[key[0]], until)\n    return out', '    return out', "открытая к концу окна — тоже длительность"),
    ('            if key is not None:\n                hold(out[key[0]], until)\n            key, pos', '            key, pos', "открытая при смене бумаги — тоже длительность"),
    ('if TRADER_MIN_TRADES <= r[0] <= TRADER_MAX_TRADES and', 'if TRADER_MIN_TRADES <= r[0] and', "трейдеры — больше 200 закрытий — бот"),
    ('if TRADER_MIN_TRADES <= r[0] <= TRADER_MAX_TRADES and', 'if r[0] <= TRADER_MAX_TRADES and r[0] and', "трейдеры — меньше 5 закрытий — нет"),
    ('100 * r[1] >= TRADER_WINRATE * r[0]', 'round(100.0 * r[1] / r[0]) >= TRADER_WINRATE', "винрейт — точно, без округления"),
    ('    return abs(his) * 100 <= abs(peak) * (100 - COPY_CLOSE_PCT)', '    return abs(his) * 100 < abs(peak) * (100 - COPY_CLOSE_PCT)', "закрыл ровно 90 % — уже всё"),
    ('    return abs(his) * 100 <= abs(peak) * (100 - COPY_CLOSE_PCT)', '    return his * 100 <= peak * (100 - COPY_CLOSE_PCT)', "закрыл 90 % — шорт по модулю"),
    ('COPY_CLOSE_PCT = 90 ', 'COPY_CLOSE_PCT = 95 ', "закрыл 90 % — порог в коде"),
    ('            and r[3] <= TRADER_MAX_HOLD_MS}', '            and True}', "трейдеры — позиции не дольше суток"),
    ('    return int(start) + (n if side == "B" else -n)', '    return int(start) + (n if side == "A" else -n)', "позиция после сделки — по стороне"),
    ('    if acct_nanos <= 0 or not (math.isfinite(px) and px > 0):\n        return None', '    if not (math.isfinite(px) and px > 0):\n        return None', "доля маржи — без плеча нет"),
    ('    return abs(pos) / NANOS * px / (acct_nanos / NANOS)', '    return pos / NANOS * px / (acct_nanos / NANOS)', "доля маржи — с плечом"),
    ('    return (price - side * equity / coins) / (1 - side * COPY_MMR)', '    return (price - side * equity / coins) / (1 - COPY_MMR)', "наша ликвидация — шорт"),
    ('    if not coins > 0:\n        return 0.0', '    if False:\n        return 0.0', "наша ликвидация — позиции нет"),
    ('        d = side * (price - liq * (1 - side * COPY_MMR))', '        d = side * (price - liq)', "размер копии — с поддерживающей маржой"),
    ('    if n <= 0 and his_lev is not None and math.isfinite(his_lev) and his_lev > 0:', '    if n <= 0 and his_lev is not None and his_lev > 0:', "размер копии — плечо бесконечно — нет"),
    ('    return min(n, equity * cap_lev) if n > 0 else 0.0', '    return n if n > 0 else 0.0', "размер копии — не больше предела"),
    ('            r[1] += pnl > 0', '            r[1] += pnl >= 0', "сделка кита — плюсовая, если итог > 0"),
    ('            r[2] += pnl / NANOS', '            r[2] += pnl', "итог кита — в $"),
    ("MA_BARS = 30", "MA_BARS = 20", "MA — 30 свечей"),
    ("RATING_MIN_TRADES = 5", "RATING_MIN_TRADES = 4", "рейтинг — от 5 сделок"),
    ("        return max(rates, default=-1.0)", "        return min(rates, default=-1.0)", "рейтинг сигнала — лучший кит"),
    ("                v[0] += int(win)", "                v[0] += 1", "рейтинг — только плюсовые в числитель"),
    ("    return px > ma if side > 0 else px < ma", "    return px < ma if side > 0 else px > ma", "MA: лонг — цена выше"),
    ("or ma <= 0 or px <= 0 or abs(px / ma - 1) < 1e-9:", "or ma <= 0 or px <= 0:", "MA: цена на MA — как без неё"),
    ("or ma <= 0 or px <= 0 or abs(px / ma - 1) < 1e-9:", "or ma <= 0 or px <= 0 or abs(px / ma - 1) < 1e-4:", "MA: на MA — только до округления"),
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
