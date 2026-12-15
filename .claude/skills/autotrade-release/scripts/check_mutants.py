"""Списки мутаций tools/mutate-autotrade.py — без запуска самих мутаций.

Каждый исходный текст мутации — ровно один раз в своём файле и не равен
замене, имена — без повторов. Печатает «bad 0 n N dup []» — всё в порядке;
иначе — строки BAD с именем мутации. Запуск: python3 -B <этот файл> <корень репозитория>.
Работает и для WhaleScanner (MUTS, CORE_MUTS), и для Wallet-Tracker (TS, PY, HB, API, OKB).
"""
import importlib.util
import os
import sys

root = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())
path = os.path.join(root, "tools", "mutate-autotrade.py")
spec = importlib.util.spec_from_file_location("mutate_autotrade", path)
m = importlib.util.module_from_spec(spec)
sys.argv = [path]
spec.loader.exec_module(m)

# Список мутаций -> файл, который он портит.
targets = {
    "MUTS": getattr(m, "PATH", None),
    "RP_MUTS": getattr(m, "RP_PATH", None),
    "CORE_MUTS": getattr(m, "CORE_PATH", None),
    "TS": os.path.join(root, "src", "lib", "autotrade.ts"),
    "PY": os.path.join(root, "wt_autotrade.py"),
    "HB": os.path.join(root, "wt_hl_budget.py"),
    "API": os.path.join(root, "whale_api.py"),
    "OKB": os.path.join(root, "wt_okx_budget.py"),
}
bad, names = 0, []
for key, target in targets.items():
    muts = getattr(m, key, None)
    if muts is None or target is None:
        continue
    with open(target, encoding="utf-8") as f:
        src = f.read()
    for a, b, name in muts:
        names.append(name)
        if src.count(a) != 1 or a == b:
            bad += 1
            print("BAD", key, src.count(a), name)
dup = sorted({x for x in names if names.count(x) > 1})
print("bad", bad, "n", len(names), "dup", dup)
sys.exit(1 if bad or dup else 0)
