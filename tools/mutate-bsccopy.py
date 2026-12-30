#!/usr/bin/env python3
"""Мутационная проверка копирования спота на BSC: каждая порча кода должна
уронить tests/bsccopy_test.py или tests/bsccopy_hard_test.py. Файлы репозитория не трогаются — порча во
временной копии. Гоняет CI; одна порча: MUTATE_ONLY="часть имени"."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE, CORE = "tools/bsccopy_live.py", "tools/bsccopy_core.py"
MUTANTS: list[tuple[str, str, str, str]] = [
    ("правило 2: не 5 $", LIVE, '"amount_usd": (5.0,', '"amount_usd": (6.0,'),
    ("правило 2: открытая монета второй раз", LIVE, 'if d and d["state"] in (BUYING, OPEN, SKIPPED):\n            return\n        why', 'if d and d["state"] in (BUYING, SKIPPED):\n            return\n        why'),
    ("правило 3: не продаём вслед", LIVE, 'if d and d["state"] in (BUYING, OPEN, SKIPPED):\n                self.exit', 'if d and d["state"] in (BUYING, SKIPPED):\n                self.exit'),
    ("правило 3: продаём половину", LIVE, "part, found = amount, None", "part, found = amount // 2, None\n        amount = part"),
    ("правило 4: закрытая продаётся ещё раз", LIVE, 'if d and d["state"] in (BUYING, OPEN, SKIPPED):\n                self.exit', "if d:\n                self.exit"),
    ("правило 5: после закрытия не покупаем", LIVE, 'elif d is None and e.get("had"', 'elif e.get("had"'),
    ("правило 8: предел не 30 %", LIVE, '"max_above_pct": (30.0,', '"max_above_pct": (40.0,'),
    ("непродаваемая монета не покупается", LIVE, "        if note:\n", "        if back is None:\n            self.skip(d, note)\n            return\n        if note:\n"),
    ("налог не записан", LIVE, "reason=note, ", ""),
    ("правило 7: покупаем на запас", LIVE, "< value + self.reserve()", "< value"),
    ("правило 7: догоняем пропущенное", LIVE, 'if d and d["state"] in (BUYING, OPEN, SKIPPED):\n            return\n        why', 'if d and d["state"] in (BUYING, OPEN):\n            return\n        why'),
    ("правило 8: цена не проверяется", LIVE, "if above > cap:", "if False:"),
    ("включено само", LIVE, '"enabled": (False,', '"enabled": (True,'),
    ("стоп не действует", LIVE, 'why = "" if self.s.get("enabled") else "покупки выключены"', 'why = ""'),
    ("старый сигнал покупается", LIVE, 'or ("" if self.fresh(d["sig_ts"]) else "сигнал устарел")', 'or ""'),
    ("старая монета — новая", LIVE, 'elif d is None and e.get("had", 0) * DUST > e["got"]:', "elif False:"),
    ("перевод — продажа", LIVE, 'if (tx["to"] or "").lower() == token:\n        return False', "if False:\n        return False"),
    ("перевод: продаём в убыток", LIVE, "if found and found[1] >= self.even(d, found[2]):", "if found:"),
    ("перевод: не продаём и в плюсе", LIVE, "if found and found[1] >= self.even(d, found[2]):", "if False:"),
    ("перевод: предел без убытка не в транзакции", LIVE, "part, floor * gross // out)", "part, 0)"),
    ("перевод: цена ушла — всё равно продаём", LIVE, "if out < floor:", "if False:"),
    ("перевод: его продажа не снимает предел", LIVE, 'moved=0, reason="он продал")', 'reason="он продал")'),
    ("плюс сам по себе — выход", LIVE, "WHERE state='OPEN' AND moved=1", "WHERE state='OPEN'"),
    ("рассылка токенов — покупка", LIVE, 'own = net_moves(receipt, who), tx["from"].lower() == who', "own = net_moves(receipt, who), True"),
    ("неудачная его транзакция — сделка", LIVE, 'if receipt["status"] != "0x1":', "if False:"),
    ("разрешение больше нужного", LIVE, "spender(r), amount), 500_000, 0)", "spender(r), 2 * amount), 500_000, 0)"),
    ("нет предела проскальзывания покупки", LIVE, "buy_call(r, d[\"token\"], self.me, value, least)", "buy_call(r, d[\"token\"], self.me, value, 0)"),
    ("продажа раньше 10 секунд — через все узлы", LIVE, 't["kind"] != "sell" or now - t["first"] >= GUARD_SEC', "True"),
    ("продажа никогда не идёт через все узлы", LIVE, 't["kind"] != "sell" or now - t["first"] >= GUARD_SEC', 't["kind"] != "sell"'),
    ("у продажи есть минимальная цена", LIVE, "part, floor * gross // out)", "part, max(floor, out * 9 // 10) * gross // out)"),
    ("отправка раньше записи", LIVE, "        usd, price, now, gas = self.c.bnb_usd(), self.gas_price(), self.clock(), min(gas, GAS_LIMIT)\n", "        usd, price, now, gas = self.c.bnb_usd(), self.gas_price(), self.clock(), min(gas, GAS_LIMIT)\n        self.c.send(core.sign_tx(self.key, nonce=nonce, gas_price=price, gas=gas, to=call['to'], value=int(call['value'], 16), data=call['data'])[0], everywhere=False)\n"),
    ("застрявшая покупка не отменяется", LIVE, 'buy = t["kind"] == "buy"', "buy = False"),
    ("курсор без журнала", LIVE, '        b, hits = self.c.moves(ls, a, far=far)\n', '        self.s.put("cursor", self.c.head())\n        b, hits = self.c.moves(ls, a, far=far)\n'),
    ("остаток не сторожим", LIVE, 'elif d["drops"] >= 3:', "elif False:"),
    ("одна неудача — продажа брошена", LIVE, 'self.later(d, "продажа сейчас не проходит")', 'self.close(d["id"], "")'),
    ("частями не пробуем", LIVE, "else (1, 2, 4):", "else (1,):"),
    ("чужая доля продаётся", LIVE, '(have if total <= int(d["qty"]) else have * int(d["qty"]) // total)', "have"),
    ("одна монета держит остальные", LIVE, "except TROUBLE as e:       # беда", "except KeyboardInterrupt as e:       # беда"),
    ("отставший узел годится", LIVE, "if num(head) < max(block, self.floor):", "if False:"),
    ("s в верхней половине", CORE, "if s > N // 2 else (r, s, odd)", "if False else (r, s, odd)"),
    # Ревизия 27.12.2026.
    ("сломанная монета после покупки держит всё", LIVE, 'have, broken = pre if t["kind"] == "buy" else 0, True', "raise"),
    ("нет контракта — ошибка узла", LIVE, 'if raw == "0x":', "if False:"),
    ("беда покупки держит остальные", LIVE, "                self.trouble(d, e)\n                continue\n", "                raise\n"),
    ("паузы при отказах сети не растут", LIVE, "min(60, 2 ** min(n - 1, 6))", "0"),
    ("отказ сети — отказ монеты", LIVE, "                self.trouble(d, e)\n            else:", "                self.later(d, str(e))\n            else:"),
    ("вечные разрешения вруну", LIVE, "if allowed < part and gave < APPROVES * (1 + d[\"tries\"]):", "if allowed < part:"),
    ("платные отказы без передышки", LIVE, "if fails <= 5 else", "if True else"),
    ("газ сверх предела сети", LIVE, "min(gas, GAS_LIMIT)", "gas"),
    ("беда одного кошелька держит других", LIVE, "except TROUBLE as err:", "except KeyboardInterrupt as err:"),
    ("простой: ждём старый блок вечно", LIVE, "old = self.clock() - t[\"first\"] > HIST_SEC", "old = False"),
    ("простой: сумма наугад сразу", LIVE, "old = self.clock() - t[\"first\"] > HIST_SEC", "old = True"),
    ("простой: остаток до сделки не записан", LIVE, '            self.s.put("pre_bnb", had)\n', ""),
    # Ревизия 27.12.2026.
    ("сдача от обмена — покупка", LIVE, "or v * DUST < biggest(receipt, a)", "or False"),
    ("награда внутри обмена — покупка", LIVE, "(a not in named or v", "(False or v"),
    ("пустой соседний пул не ждёт", LIVE, "if d[\"tries\"] < WAIT_BEST and", "if False and"),
    ("свой путь ждать вечно", LIVE, "if d[\"tries\"] < WAIT_BEST and", "if"),
    ("запасная цепочка кончается не тем пулом", LIVE, "else ((v, fee),) for v, a, b, fee in edges", "else ((\"v2\", 0),) for v, a, b, fee in edges"),
    ("нечитаемая транзакция держит вечно", LIVE, "                    self.unread(r)\n                continue\n            if d is None", "                continue\n            if d is None"),
    ("нет сети — сигнал теряется", LIVE, "                    self.c.head()\n                    self.unread(r)", "                    self.unread(r)"),
    ("застрявший кошелёк заслоняет других", LIVE, "PARTITION BY leader ORDER", "ORDER"),
    ("непредвиденный сбой одной монеты держит всё", LIVE, "TROUBLE = (RpcError, RpcRevert, ArithmeticError, *core.ODD)", "TROUBLE = (RpcError, RpcRevert)"),
    ("продажа за голый BNB — перевод", LIVE, 'e["kind"] = "sell"\n        for e', 'pass\n        for e'),
    ("перевод с комиссией — продажа", LIVE, ' * int(rec["effectiveGasPrice"], 16) > was:', ' * int(rec["effectiveGasPrice"], 16) >= was:'),
    ("комиссия его продажи не учтена", LIVE, 'int(rec["gasUsed"], 16) * int(rec["effectiveGasPrice"], 16) > was', '0 > was'),
    ("газа впритык", LIVE, "GAS_ROOM = 3 ", "GAS_ROOM = 2 "),
    ("покупка без запаса газа", LIVE, "value, least), gas * GAS_ROOM", "value, least), gas"),
    ("продажа без запаса газа", LIVE, "// out), gas * GAS_ROOM, have)", "// out), gas, have)"),
    ("свой кошелёк — трейдер", LIVE, "elif leader in self.s.own():", "elif False:"),
    ("свой кошелёк можно добавить", LIVE, "not in {Z, *s.own()}", "not in {Z}"),
    ("соседних кошельков не видно", LIVE, '"whale-bsccopy*", "bsccopy.db"', '"whale-bsccopy", "bsccopy.db"'),
    ("сорванная продажа ждёт паузу", LIVE, "if paid and fails <= 2:", "if False:"),
    ("сорванные продажи без паузы вообще", LIVE, "if paid and fails <= 2:", "if paid:"),
    ("перевод ждёт очередной сверки цены", LIVE, "                    self._moved = 0.0 ", "                    pass "),
    ("один ключ в двух службах", LIVE, "if other and other.address == key.address:", "if False:"),
    ("второй кошелёк сразу покупает", LIVE, " AND k<>'set:enabled'", ""),
    ("повтор установки стирает настройки", LIVE, 'if s.one("SELECT 1 FROM leaders") is None:', "if True:"),
    # Редкие пары (просьба владельца 27.12.2026).
    ("редкая пара не покупается", LIVE, "        if found is None or (cap", "        if False and (cap"),
    ("пустой прямой пул заслоняет редкую пару", LIVE, "if found is None or (cap and d[\"rate\"]", "if found is None or (False and d[\"rate\"]"),
    ("из двух путей — любой", LIVE, "if other and (found is None or other[1] > found[1]):", "if found is None and other:"),
    ("Settler: сотая доля вместо всего", LIVE, "token, 1_000_000, to, at, 160)", "token, 10_000, to, at, 160)"),
    ("редкая пара: покупка без предела", LIVE, "d = _settle(me, token, least, [", "d = _settle(me, token, 0, ["),
    ("редкая пара: продажа без предела", LIVE, "x = _settle(me, ETH, least, [", "x = _settle(me, ETH, 0, ["),
    ("редкая пара: разрешение не тому", LIVE, '"via": HOLDER}', '"via": SETTLER}'),
    ("пул опустел — другого не ищем", LIVE, "*(chains(token, hops) if hops else [])", "*[]"),
    ("только его пул, обычных не пробуем", LIVE, "    for q in near[:2]:", "    for q in near[:0]:"),
    ("цепочка ходит кругами", LIVE, "if other in seen or len(tail) >= MAX_HOPS:", "if len(tail) >= MAX_HOPS:"),
    ("сотня пулов — сотня запросов", LIVE, "lg[\"topics\"][0] in kinds))[:8]", "lg[\"topics\"][0] in kinds))"),
    ("сделка без подтверждений", LIVE, 'num(rec["blockNumber"]) + CONFIRM', 'num(rec["blockNumber"])'),
    ("нет BNB — комиссия всё выше", LIVE, 'poor = t["kind"] != "buy" and', "poor = False and"),
    ("отставший узел после нашей сделки", LIVE, "            head, got = self.rpc.many_at(url, [(\"eth_blockNumber\", []), (method, [*params, \"latest\"])])\n            if num(head) < self.floor:", "            head, got = self.rpc.many_at(url, [(\"eth_blockNumber\", []), (method, [*params, \"latest\"])])\n            if num(head) < 0:"),
    ("чек любой формы", LIVE, 'if r is not None and not (r["status"]', 'if False and not (r["status"]'),
    ("симуляция любой формы", LIVE, "if len(calls) != len(b) or not", "if False and not"),
    ("сбой шага роняет службу", LIVE, "except Exception as e:  # noqa: BLE001 — всё", "except ZeroDivisionError as e:  # noqa: BLE001 — всё"),
    ("сторож молчит", LIVE, "        notify(env)\n        ring.wait(0.3)", "        ring.wait(0.3)"),
    ("исчезнувшая монета глушит страховку", LIVE, 'isinstance(raw, RpcRevert) or raw == "0x":      #', "isinstance(raw, RpcRevert):      #"),
    ("мусор узла — падение", CORE, "            except ODD as e:\n", "            except ZeroDivisionError as e:\n"),
    ("узел цедит вечно", CORE, " or time.monotonic() > end:", ":"),
    ("вкладка: пускает любого", LIVE, "if uid != self.uid:", "if False:"),
    ("вкладка: меняет любую настройку", LIVE, "a[1] not in PANEL_SETS", "False"),
    ("вкладка: битый запрос роняет", LIVE, "except Exception as e:  # noqa: BLE001 — битый", "except ZeroDivisionError as e:  # noqa: BLE001 — битый"),
    ("вкладка: чужой итог кошельку", LIVE, "WHERE ? IN (leader, '')", "WHERE ?=?1"),
    ("вкладка: имя монеты с разметкой", LIVE, 'if c.isalnum() or c in "$_-.")', "if c)"),
    ("вкладка: имя держит оценку", LIVE, "with contextlib.suppress(RpcError):      # имя", "with contextlib.suppress(ZeroDivisionError):      # имя"),
    ("вкладка: пропущенные среди закрытых", LIVE, """deals("state='CLOSED' AND cost_usd>0 ORDER""", """deals("state IN ('CLOSED','SKIPPED') ORDER"""),
    # Ревизия 28.12.2026, построчно.
    ("старая продажа закрывает новую сделку", LIVE, 'if kind != "buy" and d and self.s.one(', 'if False and self.s.one('),
    ("паузы покупки держат продажу", LIVE, '            self._bad.pop(d["id"], None)        # паузы', '            # паузы'),
    ("странный перевод рвёт звонок", LIVE, 'range(1, min(3, len(lg["topics"])))', "(1, 2)"),
    ("свой кошелёк рвёт установку", LIVE, "with contextlib.suppress(ValueError):      # среди", "with contextlib.suppress(ZeroDivisionError):      # среди"),
    # Просьба владельца 29.12.2026: монеты four.meme.
    ("four.meme: не пробуем", LIVE, '{"k": "portal"}, {"k": "four"}, {"k": "fourx"}', '{"k": "portal"}'),
    ("four.meme: монеты за другую монету — нет", LIVE, ', {"k": "fourx"}]', "]"),
    ("four.meme: разрешение не тому", LIVE, '"fourx": FOUR,', '"fourx": FOUR_HELP,'),
    ("four.meme: сумма не кратна", LIVE, "amount -= amount % 10**9", "amount -= 0"),
    ("four.meme: минимум без комиссии кривой", LIVE, "* gross // out", ""),
    ("four.meme: минимум по чужой записи", LIVE, 'lg["address"].lower() == FOUR and lg["topics"][:1]', 'lg["topics"][:1]'),
    ("four.meme: минимум по чужой продаже", LIVE, ' and "0x" + lg["data"][90:130] == me', ""),
    ("пробная продажа — всё до монеты", LIVE, "part = max(1, got // 2)", "part = got"),
    ("пробная продажа не пересчитана на всё", LIVE, " * got // part", ""),
    ("four.meme: продажа за монету — перевод", LIVE, "(T_SOLD, PORTAL), (T_FOUR, FOUR)", "(T_SOLD, PORTAL)"),
    # Просьба владельца 29.12.2026: цены покупки и продажи.
    ("цена: сорвавшаяся покупка — плата", LIVE, "kind='buy' AND state<>'fail') AS paid", "kind='buy') AS paid"),
    ("цена: знаки монеты не важны", LIVE, 'one, full, left = 10.0 ** int(d["dec"] or -1)', "one, full, left = 1e18"),
    ("цена: мусор вместо знаков", LIVE, "n if n <= 36 else -1", "n"),
    ("цена: у открытой — цена продажи", LIVE, 'if d["state"] == CLOSED else d["mark_usd"] / left * one', ""),
    # Просьба владельца 30.12.2026: цена покупки трейдера.
    ("цена трейдера: курс сорвавшейся покупки", LIVE, "state<>'fail' ORDER BY id DESC LIMIT 1) AS at", "1 ORDER BY id DESC LIMIT 1) AS at"),
    ("цена трейдера: наша вместо его", LIVE, '(d["at"] or 0) / WEI / d["rate"] * one if d["rate"] else 0.0', 'd["paid"] / full * one'),
    ("ключ с правами для всех", LIVE, "    os.replace(tmp, path)\n", "    os.chmod(tmp, 0o644)\n    os.replace(tmp, path)\n"),
]


def killed(m: tuple[str, str, str, str]) -> bool:
    _, path, old, new = m
    with tempfile.TemporaryDirectory() as d:
        for x in ("tools", "tests", "deploy"):
            shutil.copytree(os.path.join(ROOT, x), os.path.join(d, x), ignore=shutil.ignore_patterns("data", "__pycache__"))
        shutil.copy(os.path.join(ROOT, "chains.cpp"), d)
        p = os.path.join(d, path)
        with open(p, encoding="utf-8") as f:
            text = f.read()
        with open(p, "w", encoding="utf-8") as f:
            f.write(text.replace(old, new))
        try:
            return any(subprocess.run([sys.executable, "-W", "ignore", t, "-f"], cwd=d, capture_output=True, timeout=300, check=False,
                                      env={**os.environ, "BSCCOPY_SEEDS": "3"}).returncode
                       for t in ("tests/bsccopy_test.py", "tests/bsccopy_hard_test.py"))
        except subprocess.TimeoutExpired:
            return True


def main() -> int:
    bad = 0
    for name, path, old, _ in MUTANTS:
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            n = f.read().count(old)
        if n != 1:
            print(f"текст порчи встречается {n} раз: {name}")
            bad += 1
    if bad or "--list" in sys.argv:
        return bad
    todo = [m for m in MUTANTS if os.environ.get("MUTATE_ONLY", "") in m[0]]
    with ThreadPoolExecutor(os.cpu_count()) as ex:
        for m, ok in zip(todo, ex.map(killed, todo), strict=True):
            print(("убита   " if ok else "ВЫЖИЛА  ") + m[0], flush=True)
            bad += not ok
    print(f"порч {len(todo)}, выжило {bad}")
    return int(bad > 0)


if __name__ == "__main__":
    sys.exit(main())
