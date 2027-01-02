#!/usr/bin/env bash
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
# Покрытие тестами: 100 % строк, ветвлений, функций и областей у файлов
# оплаты (premium.cpp, premium_logic.h — tests/premium_test.cpp) и у правил
# узла WebSocket (ws_heads_logic.h — tests/ws_heads_test.cpp) и у общих
# мелочей бота (utils.cpp — tests/utils_test.cpp). clang +
# llvm-cov — ветвления считаются по исходнику, без скрытых веток исключений,
# которые добавляет gcov. Ниже 100 % по любой мере — выход 1 и список
# непокрытого. Соединение ws_heads.cpp — tools/coverage-ws-heads.sh (живая
# проверка, Debian 13).
#
#   bash tools/coverage.sh
set -euo pipefail
cd "$(dirname "$0")/.."
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
# cover <имя> <файлы через запятую> <исходники теста…>
cover() {
    local name="$1" files="$2"
    shift 2
    clang++ -std=c++20 -O0 -fprofile-instr-generate -fcoverage-mapping -pthread -I. "$@" -lsqlite3 -o "$out/$name"
    if ! LLVM_PROFILE_FILE="$out/$name.profraw" "$out/$name" >"$out/$name.log" 2>&1; then
        cat "$out/$name.log"
        echo "ПРОВАЛ: тесты не прошли — покрытие не считаю" >&2
        exit 1
    fi
    llvm-profdata merge -sparse "$out/$name.profraw" -o "$out/$name.profdata"
    IFS=, read -r -a list <<<"$files"
    llvm-cov export "$out/$name" -instr-profile="$out/$name.profdata" -summary-only "${list[@]}" >"$out/$name.json"
    local status=0
    python3 - "$out/$name.json" "$files" <<'PY' || status=$?
import json
import sys

want = sys.argv[2].split(",")
files = json.load(open(sys.argv[1]))["data"][0]["files"]
bad = False
for f in files:
    name = f["filename"].rsplit("/", 1)[-1]
    if name not in want:
        continue
    s = f["summary"]
    parts = []
    for k, title in (("lines", "строк"), ("branches", "ветвлений"), ("functions", "функций"), ("regions", "областей")):
        c, n = s[k]["covered"], s[k]["count"]
        parts.append(f"{title} {c}/{n}")
        bad |= c != n
    print(f"{name}: " + ", ".join(parts))
sys.exit(1 if bad else 0)
PY
    if [ "$status" -ne 0 ]; then
        llvm-cov show "$out/$name" -instr-profile="$out/$name.profdata" "${list[@]}" -show-branches=count \
            -use-color=false | grep -E "^ +[0-9]+\| +0\||Branch \([0-9]+:[0-9]+\): \[(True: 0|.*False: 0\])" | head -40
        echo "ПРОВАЛ: покрытие ниже 100 %" >&2
        exit 1
    fi
}

cover premium premium.cpp,premium_logic.h tests/premium_test.cpp premium.cpp utils.cpp ru.cpp translations.cpp
cover ws_heads ws_heads_logic.h tests/ws_heads_test.cpp
cover utils utils.cpp tests/utils_test.cpp utils.cpp
echo "покрытие: 100 % строк, ветвлений, функций и областей"
