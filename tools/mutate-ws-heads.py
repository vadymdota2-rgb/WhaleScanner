#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Мутационная проверка модуля ws_heads: портим код по одной мелочи и
смотрим, заметят ли тесты. Порчи — те же, что у оплаты (tools/mutate.py):
сравнения, логика, истина/ложь, число на единицу больше.

  ws_heads_logic.h — ловит tests/ws_heads_test.cpp (секунды на мутанта);
  ws_heads.cpp     — ловит живая проверка tests/ws_heads_live_test.py
                     (настоящий libcurl с WebSocket, ~1 минута на мутанта).

    python3 tools/mutate-ws-heads.py --part logic
    python3 tools/mutate-ws-heads.py --part live      # нужен libcurl с WSS (Debian 13)
    python3 tools/mutate-ws-heads.py --list
    MUTATE_SHARD=0/2 …                                 # каждый второй мутант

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

PARTS = {"logic": "ws_heads_logic.h", "live": "ws_heads.cpp"}
CXX = os.environ.get("CXX", "g++")
TESTS = ["tests/ws_heads_test.cpp", "tests/ws_heads_live.cpp", "tests/ws_heads_live_test.py"]

TIMING = "время ожидания: поведение то же, тесты на часах это не различают"
EQUIV: dict[tuple[str, str, str], str] = {
    ("ws_heads.cpp", "constexpr int POLL_MS = 500;           // ожидание данных узла: заодно и шаг проверки часов и остановки", "500→501@24"): TIMING,
    ("ws_heads.cpp", "constexpr long HANDSHAKE_SEC = 10;     // TCP, TLS и переход на WebSocket — не дольше", "10→11@31"): TIMING,
    ("ws_heads.cpp", "std::atomic<int64_t> g_headAt{0};      // когда он пришёл (mono)", "0→1@30"):
        "время лучшего блока нужно правилу скачка только при номере больше нуля, а он тогда уже записан вместе со временем",
    ("ws_heads.cpp", "std::atomic<int64_t> g_freshAt{0};     // когда пришёл последний свежий блок, любой (mono)", "0→1@31"):
        "до первого блока g_live ложно — время свежести не читается",
    ("ws_heads.cpp", "std::atomic<bool> g_live{false};       // сессия идёт, и от узла уже пришёл свежий блок", "false→true@25"):
        "до первого блока g_freshAt = 0, а монотонные часы идут с загрузки системы: wsHeadsOk ложно и по свежести "
        "(в первые 15 с после загрузки — истинно, но номер 0, и main.cpp всё равно спрашивает HTTP)",
    ("ws_heads.cpp", "int fails = 0; ⏎ size_t next = 0; ⏎ size_t n = 1;", "1→2@11"):
        "n до первого списка: список копируется в начале круга — без него (нет памяти) пауза и номер узла считаются от 2, а не от 1; и только до первой удачной копии",
    ("ws_heads.cpp", "Bye& operator=(Bye&&) = delete; ⏎ ~Bye() { ⏎ size_t sent = 0;", "0→1@14"):
        "начальное значение перезаписывает curl_ws_send (и ответ не нужен)",
    ("ws_heads.cpp", 'curl_ws_send(c_, "\\x03\\xe8", 2, &sent, 0, CURLWS_CLOSE);', "0→1@39"):
        "fragsize читается только с CURLWS_OFFSET",
    ("ws_heads.cpp", "std::atomic<bool> g_stop{false};", "false→true@25"):
        "startWsBsc сбрасывает флаг перед запуском потока",
    ("ws_heads.cpp", "return g_stop.load(std::memory_order_relaxed) ? 1 : 0;", "1→2@48"):
        "любое ненулевое — libcurl прерывает соединение одинаково",
    ("ws_heads.cpp", "pollfd p{fd, POLLIN, 0};", "0→1@21"): "revents на входе poll не читает",
    ("ws_heads.cpp", "// (сокет занят, обрыв) — узел не годится, следующий: повторять незачем. ⏎ bool sendText(CURL* c, std::string_view text) { ⏎ size_t sent = 0;", "0→1@14"):
        "начальное значение перезаписывает curl_ws_send",
    ("ws_heads.cpp", "return curl_ws_send(c, text.data(), text.size(), &sent, 0, CURLWS_TEXT) == CURLE_OK && sent == text.size();", "0→1@56"):
        "fragsize читается только с CURLWS_OFFSET",
    ("ws_heads.cpp", "return curl_ws_send(c, text.data(), text.size(), &sent, 0, CURLWS_TEXT) == CURLE_OK && sent == text.size();", " && → || @83"):
        "кадр в 60–90 байт libcurl берёт целиком: ответ OK и «ушло всё» всегда вместе",
    ("ws_heads.cpp", "std::array<char, size_t{16} << 10U> buf{};  // 16 КБ за раз", "16→17@24"):
        "размер куска чтения: сборщик склеивает куски любого размера",
    ("ws_heads.cpp", "std::array<char, size_t{16} << 10U> buf{};  // 16 КБ за раз ⏎ for (int i = 0; i < wsheads::DRAIN_MAX; ++i) { ⏎ size_t n = 0;", "0→1@11"):
        "начальное значение перезаписывает curl_ws_recv",
    ("ws_heads.cpp", "if (rc != CURLE_OK || meta == nullptr || (meta->flags & CURLWS_CLOSE) != 0) return wsheads::Why::Closed;", " || → && @18"):
        "при ответе OK libcurl всегда даёт описание кадра (meta не пусто): левая часть решает одна",
    ("ws_heads.cpp", "if (s.top() > g_head.load(std::memory_order_relaxed)) {", " > → >= @11"):
        "тот же номер — перезаписывается тем же, меняется только время лучшего блока (нужно лишь правилу скачка, +1 с)",
    ("ws_heads.cpp", "for (int i = 0; i < wait * 1000 / POLL_MS && !g_stop.load(std::memory_order_relaxed); ++i)", " < → <= @17"): TIMING,
    ("ws_heads.cpp", "for (int i = 0; i < wait * 1000 / POLL_MS && !g_stop.load(std::memory_order_relaxed); ++i)", "0→1@13"): TIMING,
    ("ws_heads_logic.h", "while (i < s.size()) {", " < → <= @8"):
        "при i = длине строки кусок пуст и пропускается — тот же итог",
    ("ws_heads_logic.h", "dst[i] = c < 0x20U || c == 0x7FU ? ' ' : s[i];", " < → <= @10"):
        "0x20 — сам пробел: замена его пробелом — тот же текст",
    ("ws_heads_logic.h", "if (fails <= 0 || n == 0) return 1;", " <= → < @9"):
        "при fails = 0 ниже выходит 1 << 0 = 1 — тот же ответ",
    ("ws_heads.cpp", "for (int i = 0; i < wait * 1000 / POLL_MS && !g_stop.load(std::memory_order_relaxed); ++i)", "1000→1001@27"): TIMING,
    ("ws_heads.cpp", "for (int i = 0; i < wsheads::DRAIN_MAX; ++i) {", " < → <= @17"):
        "кусков за один разбор на один больше — разбор так же порциями",
    ("ws_heads.cpp", "for (int i = 0; i < wsheads::DRAIN_MAX; ++i) {", "0→1@13"):
        "кусков за один разбор на один меньше — разбор так же порциями",
    ("ws_heads.cpp", "monoSec() - g_freshAt.load(std::memory_order_relaxed) <= wsheads::STALE_SEC;", " <= → < @53"):
        "граница в одну секунду: сессия сама кончается раньше (STALE_SEC без блоков — Stale)",
    ("ws_heads.cpp", 'while (m.size() < 800) m += "я";', " < → <= @15"): "текст сбоя для проверки всё так же длиннее FAULT_MAX",
    ("ws_heads.cpp", 'while (m.size() < 800) m += "я";', "800→801@18"): "текст сбоя для проверки всё так же длиннее FAULT_MAX",
    ("ws_heads.cpp", "std::array<char, 512> line{};", "512→513@17"):
        "строка сбоя не длиннее ~400 байт (FAULT_MAX и свои слова): буфер до края не доходит",
    ("ws_heads.cpp", "n += wsheads::clip(std::span<char>(line).first(line.size() - 1).subspan(n), part, max);", "1→2@61"):
        "то же: запас под перевод строки не нужен больше одного байта, но и край не достигается",
    ("ws_heads.cpp", 'return g_active < g_urls.size() ? wsheads::hostOf(g_urls[g_active]) : "—";', " < → <= @15"):
        "g_active — либо номер узла из списка, либо SIZE_MAX: равным размеру списка он не бывает",
}


def setup(dst: str) -> None:
    os.makedirs(os.path.join(dst, "tests"), exist_ok=True)
    for f in os.listdir(ROOT):
        if f.endswith((".h", ".hpp", ".cpp")):
            shutil.copy(os.path.join(ROOT, f), dst)
    for t in TESTS:
        shutil.copy(os.path.join(ROOT, t), os.path.join(dst, t))


def check(work: str, part: str) -> str:
    """killed / survived / build — для копии исходников в work."""
    if part == "logic":
        exe = os.path.join(work, "t")
        r = subprocess.run([CXX, "-std=c++20", "-O0", "-pthread", "-w", "-I", work, os.path.join(work, "tests/ws_heads_test.cpp"),
                            "-o", exe], capture_output=True, check=False)
        if r.returncode:
            return "build"
        try:
            run = subprocess.run([exe], capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired:
            return "killed"
        return "killed" if run.returncode else "survived"
    r = subprocess.run([CXX, "-std=c++20", "-fsyntax-only", "-w", "-I", work, os.path.join(work, "ws_heads.cpp")],
                       capture_output=True, check=False)
    if r.returncode:
        return "build"
    try:
        run = subprocess.run([sys.executable, os.path.join(work, "tests/ws_heads_live_test.py")], capture_output=True,
                             timeout=600, check=False, env={**os.environ, "WS_HEADS_LIVE_REQUIRED": "1", "SANITIZE": ""})
    except subprocess.TimeoutExpired:
        return "killed"
    return "killed" if run.returncode else "survived"


def run_one(args: tuple[str, int, str, str]) -> str:
    path, n, new, part = args
    with tempfile.TemporaryDirectory() as work:
        setup(work)
        p = os.path.join(work, path)
        with open(p, encoding="utf-8") as f:
            lines = f.read().split("\n")
        lines[n] = new
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        return check(work, part)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=sorted(PARTS), action="append")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("-k", default="")
    ap.add_argument("-j", type=int, default=os.cpu_count() or 2)
    a = ap.parse_args()
    parts = a.part or sorted(PARTS)
    known = {(PARTS[p], src, label) for p in PARTS for _, _, label, src in mutants(PARTS[p], ROOT)}
    stale = [k for k in EQUIV if k not in known]
    for k in stale:
        print("УСТАРЕЛО в EQUIV:", k, file=sys.stderr)
    if stale:
        return 2
    todo = [(PARTS[p], n, new, label, src, p) for p in parts for n, new, label, src in mutants(PARTS[p], ROOT)
            if (PARTS[p], src, label) not in EQUIV and (not a.k or a.k in src)]
    shard = os.environ.get("MUTATE_SHARD", "")
    if shard:
        part_no, parts_of = (int(x) for x in shard.split("/"))
        todo = todo[part_no::parts_of]
    if a.list:
        for path, n, _, label, src, _ in todo:
            print(f"{path}:{n + 1}: {label}  | {src[:90]}")
        print(len(todo), "мутантов")
        return 0
    with tempfile.TemporaryDirectory() as base:
        setup(base)
        for p in parts:
            if check(base, p) != "survived":
                print(f"исходный код не проходит проверку «{p}» — мутировать нечего", file=sys.stderr)
                return 2
    jobs = a.j if "live" not in parts else max(1, min(a.j, 4))  # живая проверка — по 4: сеть и время
    res = {"killed": 0, "survived": 0, "build": 0}
    survivors = []
    with cf.ThreadPoolExecutor(jobs) as ex:
        futs = {ex.submit(run_one, (path, n, new, part)): (path, n, label, src) for path, n, new, label, src, part in todo}
        for i, f in enumerate(cf.as_completed(futs), 1):
            path, n, label, src = futs[f]
            r = f.result()
            res[r] += 1
            if r == "survived":
                survivors.append((path, n, label, src))
                print(f"ВЫЖИЛА  {path}:{n + 1}: {label}  | {src[:100]}", flush=True)
            if i % 20 == 0:
                print(f"… {i}/{len(todo)}", flush=True)
    print(f"убито {res['killed']}, выжило {res['survived']}, не собралось {res['build']} из {len(todo)}")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
