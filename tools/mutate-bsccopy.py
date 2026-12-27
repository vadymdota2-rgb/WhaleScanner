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
    ("правило 5: после закрытия не покупаем", LIVE, "elif self.s.get(\"reentry_after_full_exit\"):", "else:"),
    ("правило 5: настройка полного выхода не действует", LIVE, "elif self.s.get(\"reentry_after_full_exit\"):", "elif False:"),
    ("правило 7: покупаем на запас", LIVE, "< value + self.reserve()", "< value"),
    ("правило 7: догоняем пропущенное", LIVE, 'if d and d["state"] in (BUYING, OPEN, SKIPPED):\n            return\n        why', 'if d and d["state"] in (BUYING, OPEN):\n            return\n        why'),
    ("правило 8: цена не проверяется", LIVE, "if above > cap:", "if False:"),
    ("пробная продажа не нужна", LIVE, "if back is None:", "if False:"),
    ("налог не проверяется", LIVE, 'if side > self.s.get("max_tax_pct"):', "if False:"),
    ("нет предела покупок в день", LIVE, 'if n >= self.s.get("max_buys_day"):', "if False:"),
    ("нет предела потерь", LIVE, 'if self.loss() >= self.s.get("max_loss_usd"):', "if False:"),
    ("потери без открытых монет", LIVE, "SUM(cost_usd-got_usd-mark_usd)", "SUM((cost_usd-got_usd-mark_usd)*(state='CLOSED'))"),
    ("включено само", LIVE, '"enabled": (False,', '"enabled": (True,'),
    ("стоп не действует", LIVE, 'elif not self.s.get("enabled"):', "elif False:"),
    ("старый сигнал покупается", LIVE, "elif not self.fresh(ts):", "elif False:"),
    ("старая монета — новая", LIVE, 'elif e.get("had", 0) * DUST > e["got"]:', "elif False:"),
    ("перевод — продажа", LIVE, 'if (tx["to"] or "").lower() == token:\n        return False', "if False:\n        return False"),
    ("рассылка токенов — покупка", LIVE, 'own = net_moves(receipt, who), tx["from"].lower() == who', "own = net_moves(receipt, who), True"),
    ("неудачная его транзакция — сделка", LIVE, 'if receipt["status"] != "0x1":', "if False:"),
    ("разрешение больше нужного", LIVE, "spender(r), amount), 150000, 0)", "spender(r), 2 * amount), 150000, 0)"),
    ("нет предела проскальзывания покупки", LIVE, "buy_call(r, d[\"token\"], self.me, value, least)", "buy_call(r, d[\"token\"], self.me, value, 0)"),
    ("нет предела проскальзывания продажи", LIVE, "part, int(out * (1 - slip / 100)))", "part, 0)"),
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
