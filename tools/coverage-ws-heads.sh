#!/usr/bin/env bash
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
# Покрытие соединения ws_heads.cpp живой проверкой (tests/ws_heads_live_test.py,
# настоящий libcurl с WebSocket — Debian 13, как на сервере): 100 % строк и
# функций. Ветвления — тоже все, кроме перечисленных ниже защитных: их
# настоящий libcurl вызвать не даёт (каждое — с причиной). Новая непокрытая
# ветка — провал: либо тест, либо причина в список.
#
#   bash tools/coverage-ws-heads.sh          # нужен clang, llvm и libcurl с WSS
set -euo pipefail
cd "$(dirname "$0")/.."
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
CURL_CONFIG="${CURL_CONFIG:-curl-config}"
FLAGS=(-fprofile-instr-generate -fcoverage-mapping)

CXX=clang++ WS_HEADS_LIVE_REQUIRED=1 WS_HEADS_LIVE_FLAGS="${FLAGS[*]}" WS_HEADS_PROFILE_DIR="$out" \
    python3 tests/ws_heads_live_test.py >"$out/live.log" 2>&1 || { cat "$out/live.log"; echo "ПРОВАЛ: живая проверка" >&2; exit 1; }
llvm-profdata merge -sparse "$out"/live-*.profraw -o "$out/p.profdata"
# Та же сборка, что у проверки (флаги и исходники те же — карта покрытия совпадает).
read -r -a curl_flags <<<"$("$CURL_CONFIG" --cflags) $("$CURL_CONFIG" --libs)"
clang++ -std=c++20 -O0 -pthread -DWS_HEADS_TEST -Wall -Wextra -Werror -I . "${FLAGS[@]}" tests/ws_heads_live.cpp ws_heads.cpp \
    "${curl_flags[@]}" -o "$out/live"
llvm-cov export "$out/live" -instr-profile="$out/p.profdata" -summary-only ws_heads.cpp >"$out/sum.json"
llvm-cov show "$out/live" -instr-profile="$out/p.profdata" ws_heads.cpp -show-branches=count -use-color=false >"$out/show.txt"
python3 - "$out/sum.json" "$out/show.txt" ws_heads.cpp <<'EOF'
import json
import re
import sys

# Защитные ветки: исходная строка (без пробелов по краям) → причина.
ALLOWED = {
    "return curl_ws_send(c, text.data(), text.size(), &sent, 0, CURLWS_TEXT) == CURLE_OK && sent == text.size();":
        "кадр в 60–90 байт libcurl берёт целиком — отказ отправки не вызвать",
    "if (sendText(c, wsheads::ASK_CHAIN) && sendText(c, wsheads::ASK_SUB)) {":
        "то же: запросы при входе уходят всегда",
    "if (rc != CURLE_OK || meta == nullptr || (meta->flags & CURLWS_CLOSE) != 0) return wsheads::Why::Closed;":
        "при ответе OK libcurl всегда даёт описание кадра (meta не пусто)",
    "if (env != nullptr && *env == '\\0') {":
        "без WHALE_WS_URL — узлы по умолчанию в интернете: проверка наружу не ходит",
    "const wsheads::UrlList list = wsheads::parseUrls(env != nullptr ? std::string_view(env) : wsheads::DEFAULT_URLS);":
        "то же",
    'if (!atExit) { say(std::cerr, "[WS] выключено: не принят обработчик выхода (atexit)"); return; }':
        "atexit отказывает, только когда кончилась память под обработчики",
    "monoSec() - g_freshAt.load(std::memory_order_relaxed) <= wsheads::STALE_SEC;":
        "страховка на случай зависшего потока: живой поток снимает g_live раньше",
}
s = json.load(open(sys.argv[1]))["data"][0]["files"][0]["summary"]
src = open(sys.argv[3], encoding="utf-8").read().split("\n")
bad = False
for k, title in (("lines", "строк"), ("functions", "функций")):
    c, n = s[k]["covered"], s[k]["count"]
    print(f"ws_heads.cpp: {title} {c}/{n}")
    bad |= c != n
seen = set()
for ln in open(sys.argv[2], encoding="utf-8"):
    # Счётчики llvm-cov бывают и «2.46M», «1.2k»: ноль — только ровно «0».
    m = re.search(r"Branch \((\d+):\d+\): \[True: ([\d.]+[kMGT]?), False: ([\d.]+[kMGT]?)\]", ln)
    if "Branch (" in ln and not m:
        print(f"НЕ РАЗОБРАНА строка llvm-cov: {ln.strip()}")
        bad = True
        continue
    if not m or (m.group(2) != "0" and m.group(3) != "0"):
        continue
    line = src[int(m.group(1)) - 1].strip()
    if line in ALLOWED:
        seen.add(line)
        continue
    print(f"НЕПОКРЫТА ветка ws_heads.cpp:{m.group(1)}: {line}")
    bad = True
for line in ALLOWED:
    if line not in seen:
        print(f"УСТАРЕЛО в списке (ветка теперь покрыта или строки нет): {line}")
        bad = True
print(f"ws_heads.cpp: ветвления — все, кроме {len(seen)} защитных строк (с причинами)")
sys.exit(1 if bad else 0)
EOF
echo "покрытие ws_heads.cpp: 100 % строк и функций, ветвления — без новых пропусков"
