#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Мутационная проверка общих мелочей бота (utils.cpp): портим код по одной
мелочи и смотрим, заметит ли tests/utils_test.cpp. Порчи — те же, что у
оплаты (tools/mutate.py): сравнения, логика, истина/ложь, число на единицу
больше. Секунды на мутанта.

    python3 tools/mutate-utils.py
    python3 tools/mutate-utils.py --list
    python3 tools/mutate-utils.py -k "<текст из строки>"

Исходники не трогаются: мутант собирается из копии во временном каталоге.
Заведомо равносильные замены перечислены в EQUIV с причиной; запись,
которой больше нет в коде, — ошибка (её надо пересмотреть).
"""
import argparse
import concurrent.futures as cf
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("mutate", os.path.join(ROOT, "tools", "mutate.py"))
if _spec is None or _spec.loader is None:
    sys.exit("нет tools/mutate.py")
_m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_m)
mutants = _m.mutants

SRC = "utils.cpp"
CXX = os.environ.get("CXX", "g++")

END = "s[size()] — нулевой знак строки: не пробел, не 0xA0 и не продолжение буквы — тот же итог"
RESERVE = "запас места заранее: на результат не влияет"
EQUIV: dict[tuple[str, str], str] = {
    ("if (c == 0xC2U && i + 1 < s.size() && static_cast<unsigned char>(s[i + 1]) == 0xA0U) return 2;", " < → <= @23"): END,
    ("if (s.size() <= maxLen) return s;", " <= → < @12"): END + " (длина ровно maxLen — вся строка)",
    ("while (a < s.size()) {", " < → <= @8"): END,
    ("r.reserve(s.size() + 16);", "16→17@21"): RESERVE,
    ("out.reserve(s.size() + s.size() / 3);", "3→4@34"): RESERVE,
    ("std::array<char, 400> buf{};", "400→401@17"): "буфер и так больше самого длинного числа (309 цифр)",
    ("if (v.size() >= 2 && v[0] == '0' && (v[1] == 'x' || v[1] == 'X')) v.remove_prefix(2);", " >= → > @12"):
        "«0x» без цифр: без снятия приставки остаётся «0x» — «x» не цифра, тот же отказ",
    ("if (v.size() >= 2 && v[0] == '0' && (v[1] == 'x' || v[1] == 'X')) v.remove_prefix(2);", "2→3@16"):
        "то же: «0x» без цифр — отказ и со снятой приставкой, и без",
    ("// from_chars принял бы и знак «-»: номер блока отрицательным не бывает. ⏎ if (v.empty() || !std::all_of(v.begin(), v.end(), isHex)) return false; ⏎ long long r = 0;", "0→1@14"):
        "начальное значение перезаписывает from_chars, а при отказе r не читается",
    ("const bool neg = nanos < 0;", " < → <= @22"): "ноль — «$0» без знака по ветке нуля, знак не читается",
    ("const bool neg = nanos < 0;", "0→1@25"): "то же: nanos < 1 отличается от nanos < 0 только нулём",
    ("return signOf(pct < 0, withPlus) + num + \"%\";", " < → <= @17"):
        "сюда ноль не доходит (ветка нуля выше): pct < 0 и pct <= 0 совпадают",
}


def build_and_run(work: str) -> str:
    """killed / survived / build — для копии исходников в work."""
    exe = os.path.join(work, "t")
    r = subprocess.run([CXX, "-std=c++20", "-O0", "-w", "-I", work, os.path.join(work, "tests", "utils_test.cpp"),
                        os.path.join(work, SRC), "-lsqlite3", "-o", exe], capture_output=True, check=False)
    if r.returncode:
        return "build"
    try:
        run = subprocess.run([exe], capture_output=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        return "killed"
    return "killed" if run.returncode else "survived"


def setup(dst: str) -> None:
    os.makedirs(os.path.join(dst, "tests"), exist_ok=True)
    for f in ("utils.cpp", "utils.h"):
        shutil.copy(os.path.join(ROOT, f), dst)
    shutil.copy(os.path.join(ROOT, "tests", "utils_test.cpp"), os.path.join(dst, "tests", "utils_test.cpp"))


def run_one(args: tuple[int, str]) -> str:
    n, new = args
    with tempfile.TemporaryDirectory() as work:
        setup(work)
        p = os.path.join(work, SRC)
        with open(p, encoding="utf-8") as f:
            lines = f.read().split("\n")
        lines[n] = new
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return build_and_run(work)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("-k", default="")
    ap.add_argument("-j", type=int, default=os.cpu_count() or 2)
    a = ap.parse_args()
    all_mutants = mutants(SRC, ROOT)
    known = {(src, label) for _, _, label, src in all_mutants}
    stale = [k for k in EQUIV if k not in known]
    for k in stale:
        print("УСТАРЕЛО в EQUIV:", k, file=sys.stderr)
    if stale:
        return 2
    todo = [(n, new, label, src) for n, new, label, src in all_mutants
            if (src, label) not in EQUIV and (not a.k or a.k in src)]
    if a.list:
        for n, _, label, src in todo:
            print(f"{SRC}:{n + 1}: {label}  | {src[:90]}")
        print(len(todo), "мутантов")
        return 0
    with tempfile.TemporaryDirectory() as base:
        setup(base)
        if build_and_run(base) != "survived":
            print("исходный код не проходит проверку — мутировать нечего", file=sys.stderr)
            return 2
    res = {"killed": 0, "survived": 0, "build": 0}
    survivors = 0
    with cf.ThreadPoolExecutor(a.j) as ex:
        futs = {ex.submit(run_one, (n, new)): (n, label, src) for n, new, label, src in todo}
        for i, f in enumerate(cf.as_completed(futs), 1):
            n, label, src = futs[f]
            r = f.result()
            res[r] += 1
            if r == "survived":
                survivors += 1
                print(f"ВЫЖИЛА  {SRC}:{n + 1}: {label}  | {src[:100]}", flush=True)
            if i % 20 == 0:
                print(f"… {i}/{len(todo)}", flush=True)
    print(f"убито {res['killed']}, выжило {res['survived']}, не собралось {res['build']} из {len(todo)}")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
