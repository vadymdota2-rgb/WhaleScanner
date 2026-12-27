#!/usr/bin/env python3
"""Мутационная проверка копирования спота на BSC: каждая порча кода должна
уронить tests/bsccopy_test.py. Файлы репозитория не трогаются — порча во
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
    ("перевод: предел без убытка не в транзакции", LIVE, "max(floor, int(out * (1 - slip / 100)))", "int(out * (1 - slip / 100))"),
    ("перевод: цена ушла — всё равно продаём", LIVE, "if out < floor:", "if False:"),
    ("перевод: его продажа не снимает предел", LIVE, 'moved=0, reason="он продал")', 'reason="он продал")'),
    ("плюс сам по себе — выход", LIVE, "WHERE state='OPEN' AND moved=1", "WHERE state='OPEN'"),
    ("рассылка токенов — покупка", LIVE, 'own = net_moves(receipt, who), tx["from"].lower() == who', "own = net_moves(receipt, who), True"),
    ("неудачная его транзакция — сделка", LIVE, 'if receipt["status"] != "0x1":', "if False:"),
    ("разрешение больше нужного", LIVE, "spender(r), amount), 150000, 0)", "spender(r), 2 * amount), 150000, 0)"),
    ("нет предела проскальзывания покупки", LIVE, "buy_call(r, d[\"token\"], self.me, value, least)", "buy_call(r, d[\"token\"], self.me, value, 0)"),
    ("нет предела проскальзывания продажи", LIVE, "part, max(floor, int(out * (1 - slip / 100))))", "part, floor)"),
    ("отправка раньше записи", LIVE, "        usd, price, now = self.c.bnb_usd(), self.gas_price(), self.clock()\n", "        usd, price, now = self.c.bnb_usd(), self.gas_price(), self.clock()\n        self.c.send(core.sign_tx(self.key, nonce=nonce, gas_price=price, gas=gas, to=call['to'], value=int(call['value'], 16), data=call['data'])[0], everywhere=False)\n"),
    ("застрявшая покупка не отменяется", LIVE, 'buy = t["kind"] == "buy"', "buy = False"),
    ("курсор без журнала", LIVE, '        b, hits = self.c.moves(ls, a, far=far)\n', '        self.s.put("cursor", self.c.head())\n        b, hits = self.c.moves(ls, a, far=far)\n'),
    ("остаток не сторожим", LIVE, 'elif d["drops"] >= 3:', "elif False:"),
    ("одна неудача — продажа брошена", LIVE, 'self.later(d, "продажа сейчас не проходит")', 'self.close(d["id"], "")'),
    ("частями не пробуем", LIVE, "else (1, 2, 4):", "else (1,):"),
    ("чужая доля продаётся", LIVE, '(have if total <= int(d["qty"]) else have * int(d["qty"]) // total)', "have"),
    ("одна монета держит остальные", LIVE, "except (RpcError, RpcRevert) as e:       # беда", "except ZeroDivisionError as e:       # беда"),
    ("отставший узел годится", LIVE, "if num(head) < block:", "if False:"),
    ("s в верхней половине", CORE, "if s > N // 2 else (r, s, odd)", "if False else (r, s, odd)"),
    ("вкладка: пускает любого", LIVE, "if uid != self.uid:", "if False:"),
    ("вкладка: меняет любую настройку", LIVE, "a[1] not in PANEL_SETS", "False"),
    ("вкладка: битый запрос роняет", LIVE, "except Exception as e:  # noqa: BLE001 — битый", "except ZeroDivisionError as e:  # noqa: BLE001 — битый"),
    ("вкладка: свой кошелёк можно копировать", LIVE, ' and x.lower() not in (Z, s.meta("me"))', ""),
    ("вкладка: чужой итог кошельку", LIVE, "WHERE ? IN (leader, '')", "WHERE ?=?1"),
    ("вкладка: имя монеты с разметкой", LIVE, 'if c.isalnum() or c in "$_-.")', "if c)"),
    ("вкладка: имя держит оценку", LIVE, "with contextlib.suppress(RpcError):      # имя", "with contextlib.suppress(ZeroDivisionError):      # имя"),
    ("вкладка: пропущенные среди закрытых", LIVE, """deals("state='CLOSED' AND cost_usd>0 ORDER""", """deals("state IN ('CLOSED','SKIPPED') ORDER"""),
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
            r = subprocess.run([sys.executable, "-W", "ignore", "tests/bsccopy_test.py", "-f"], cwd=d, capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired:
            return True
        return r.returncode != 0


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
