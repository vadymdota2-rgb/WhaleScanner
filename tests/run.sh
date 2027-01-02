#!/usr/bin/env bash
# Проверки бота, которым не нужна сеть: транзакции базы биткоина, кнопки по
# типу чата, оплата Премиума, номер блока по WebSocket (ws_heads), общие
# мелочи бота (utils) и
# автокопирование. Журнал бота во время
# проверки — в файл: на экран он выходит, только если проверка провалилась.
#
#   bash tests/run.sh                  # быстрые проверки
#   SANITIZE=1 bash tests/run.sh       # под ASan + UBSan (так в CI)
#   FULL=1 bash tests/run.sh           # ещё clang-tidy, фаззинг, покрытие 100 %, миллион человек
#   FUZZ_SECONDS=60 FULL=1 …           # фаззинг дольше (по умолчанию 20 с)
set -euo pipefail
cd "$(dirname "$0")/.."
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
CXX="${CXX:-g++}"
FLAGS=(-std=c++20 -O0 -pthread -I. -Wall -Wextra -Werror ${SANITIZE:+-fsanitize=address,undefined -fno-sanitize-recover=all -g})
# Файлы оплаты — строже всего: любое неявное сужение числа, знака или тень
# имени — ошибка сборки, а не предупреждение.
STRICT=(-std=c++20 -Wall -Wextra -Wpedantic -Wconversion -Wsign-conversion -Wshadow -Wold-style-cast -Wuseless-cast
        -Wnull-dereference -Wdouble-promotion -Wformat=2 -Wcast-qual -Wduplicated-cond -Wlogical-op -Werror)

run() {
    local name="$1"
    if ! "$out/$name" >"$out/$name.log" 2>&1; then
        cat "$out/$name.log"
        echo "ПРОВАЛ: $name" >&2
        exit 1
    fi
    tail -n 1 "$out/$name.log"
}

"$CXX" "${FLAGS[@]}" tests/btc_tx_test.cpp btc_etf.cpp -lcurl -lsqlite3 -o "$out/btc_tx_test"
run btc_tx_test
"$CXX" "${FLAGS[@]}" tests/markup_test.cpp -o "$out/markup_test"
run markup_test
"$CXX" "${FLAGS[@]}" tests/hl_budget_test.cpp -o "$out/hl_budget_test"
run hl_budget_test

"$CXX" "${FLAGS[@]}" tests/autobase_dex_test.cpp utils.cpp -lsqlite3 -o "$out/autobase_dex_test"
run autobase_dex_test

g++ "${STRICT[@]}" -I. -fsyntax-only premium.cpp
g++ "${STRICT[@]}" -I. -fsyntax-only safe_http.cpp
g++ "${STRICT[@]}" -I. -fsyntax-only ws_heads.cpp
g++ "${STRICT[@]}" -I. -fsyntax-only utils.cpp
g++ "${STRICT[@]}" -I. -DWS_HEADS_TEST -fsyntax-only ws_heads.cpp
# И clang со всеми предупреждениями сразу (-Weverything), кроме тех, что про
# совместимость с C++98, выравнивание и макросы curl. json.hpp — системным
# заголовком: его предупреждения — не наши. Для этого файлы модуля — в
# отдельный каталог, где json.hpp нет, а сам он — через -isystem.
if command -v clang++ >/dev/null; then
    mkdir -p "$out/every"
    cp premium.cpp premium.h premium_logic.h safe_http.cpp safe_http.h utils.h telegram.h ru.h lifecycle.h \
        ws_heads.cpp ws_heads.h ws_heads_logic.h utils.cpp "$out/every/"
    for f in premium.cpp safe_http.cpp ws_heads.cpp utils.cpp; do
        clang++ -std=c++20 -Weverything -Werror -Wno-c++98-compat -Wno-c++98-compat-pedantic -Wno-padded \
            -Wno-unsafe-buffer-usage -Wno-exit-time-destructors -Wno-global-constructors -Wno-disabled-macro-expansion \
            -isystem . -I"$out/every" -fsyntax-only "$out/every/$f"
    done
fi
echo "premium, ws_heads, utils: строгая сборка — без замечаний"
"$CXX" "${FLAGS[@]}" tests/premium_test.cpp premium.cpp utils.cpp ru.cpp translations.cpp -lsqlite3 -o "$out/premium_test"
run premium_test
"$CXX" "${FLAGS[@]}" tests/ws_heads_test.cpp -o "$out/ws_heads_test"
run ws_heads_test
"$CXX" "${FLAGS[@]}" tests/utils_test.cpp utils.cpp -lsqlite3 -o "$out/utils_test"
run utils_test
python3 tests/ws_heads_policy.py
# Вживую — с узлами-обманщиками; без libcurl с WebSocket — пропуск (в CI —
# Debian 13, как на сервере, и там обязательно).
if ! python3 tests/ws_heads_live_test.py >"$out/ws_live.log" 2>&1; then
    cat "$out/ws_live.log"
    echo "ПРОВАЛ: ws_heads вживую" >&2
    exit 1
fi
tail -n 1 "$out/ws_live.log" | sed 's/^/ws_heads вживую: /'
python3 tests/premium_policy.py
python3 tests/bot_chats_test.py
python3 tests/safe_http_test.py
python3 tests/autotrade_core_test.py
python3 tests/autotrade_live_test.py
python3 tests/autotrade_live_security_test.py
python3 tests/autotrade_live_props_test.py
python3 tests/autotrade_live_edges_test.py
python3 tests/autotrade_policy_test.py
python3 tests/autotrade_fuzz_test.py

[ -n "${FULL:-}" ] || exit 0

clang-tidy --quiet premium.cpp safe_http.cpp ws_heads.cpp utils.cpp -- -std=c++20 -I. >"$out/tidy.log" 2>&1 || {
    cat "$out/tidy.log"
    echo "ПРОВАЛ: clang-tidy" >&2
    exit 1
}
echo "premium, ws_heads, utils: clang-tidy — без замечаний"

mkdir -p "$out/corpus"
cp tests/fuzz/corpus/* "$out/corpus/"
clang++ -std=c++20 -g -O1 -I. -fsanitize=fuzzer,address,undefined -fno-sanitize-recover=all \
    tests/fuzz/premium_fuzz.cpp -o "$out/premium_fuzz"
if ! "$out/premium_fuzz" -max_total_time="${FUZZ_SECONDS:-20}" -artifact_prefix="$out/" "$out/corpus" >"$out/fuzz.log" 2>&1; then
    tail -n 40 "$out/fuzz.log"
    echo "ПРОВАЛ: фаззинг (вход для повтора — crash-* выше)" >&2
    exit 1
fi
grep -E "^Done [0-9]+ runs" "$out/fuzz.log" | sed 's/^/premium: фаззинг — /'

mkdir -p "$out/ws_corpus"
cp tests/fuzz/ws_corpus/* "$out/ws_corpus/"
clang++ -std=c++20 -g -O1 -I. -fsanitize=fuzzer,address,undefined -fno-sanitize-recover=all \
    tests/fuzz/ws_heads_fuzz.cpp -o "$out/ws_heads_fuzz"
if ! "$out/ws_heads_fuzz" -max_total_time="${FUZZ_SECONDS:-20}" -artifact_prefix="$out/" "$out/ws_corpus" >"$out/ws_fuzz.log" 2>&1; then
    tail -n 40 "$out/ws_fuzz.log"
    echo "ПРОВАЛ: фаззинг ws_heads (вход для повтора — crash-* выше)" >&2
    exit 1
fi
grep -E "^Done [0-9]+ runs" "$out/ws_fuzz.log" | sed 's/^/ws_heads: фаззинг — /'

mkdir -p "$out/utils_corpus"
cp tests/fuzz/utils_corpus/* "$out/utils_corpus/"
clang++ -std=c++20 -g -O1 -I. -fsanitize=fuzzer,address,undefined -fno-sanitize-recover=all \
    tests/fuzz/utils_fuzz.cpp utils.cpp -lsqlite3 -o "$out/utils_fuzz"
if ! "$out/utils_fuzz" -max_total_time="${FUZZ_SECONDS:-20}" -artifact_prefix="$out/" "$out/utils_corpus" >"$out/utils_fuzz.log" 2>&1; then
    tail -n 40 "$out/utils_fuzz.log"
    echo "ПРОВАЛ: фаззинг utils (вход для повтора — crash-* выше)" >&2
    exit 1
fi
grep -E "^Done [0-9]+ runs" "$out/utils_fuzz.log" | sed 's/^/utils: фаззинг — /'

bash tools/coverage.sh | tail -n 1

# Миллион человек — сборка как на сервере (-O2, без санитайзеров): время
# каждого действия модуля в пределах (tests/premium_test.cpp, million).
"$CXX" -std=c++20 -O2 -pthread -I. tests/premium_test.cpp premium.cpp utils.cpp ru.cpp translations.cpp -lsqlite3 \
    -o "$out/premium_million"
PREMIUM_MILLION=1 run premium_million

