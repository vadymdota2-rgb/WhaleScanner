// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Фаззинг правил узла WebSocket (ws_heads_logic.h, libFuzzer, clang):
// tests/run.sh гоняет его FUZZ_SECONDS секунд (по умолчанию 20), CI — минуту.
//
//   clang++ -std=c++20 -g -O1 -I. -fsanitize=fuzzer,address,undefined \
//       tests/fuzz/ws_heads_fuzz.cpp -o ws_heads_fuzz
//   ./ws_heads_fuzz -max_total_time=60 tests/fuzz/ws_corpus
//
// Вход — байты из чужих рук: сообщения узла, адреса из окружения, куски
// кадров, текст сбоя. На любом входе — ни падения, ни исключения, ни ошибки памяти, и
// каждое правило держит свой инвариант. Нарушение — abort с причиной.
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <span>
#include <string>
#include <string_view>
#include "../../ws_heads_logic.h"

namespace {

void require(bool ok, const char* what) {
    if (!ok) {
        std::fprintf(stderr, "нарушено: %s\n", what);
        std::abort();
    }
}

// Адреса: в списке — только годные, без повторов, не больше MAX_URLS;
// имя узла для журнала — без пути и параметров (там бывает ключ).
void addresses(std::string_view s) {
    const wsheads::UrlList l = wsheads::parseUrls(s);
    require(l.ok.size() <= wsheads::MAX_URLS, "узлов не больше MAX_URLS");
    for (size_t i = 0; i < l.ok.size(); ++i) {
        require(wsheads::urlOk(l.ok[i]), "в списке только годные адреса");
        const std::string h = wsheads::hostOf(l.ok[i]);
        require(!h.empty() && h.find_first_of("/?#@") == std::string::npos, "имя узла — без пути");
        for (size_t k = 0; k < i; ++k) require(l.ok[k] != l.ok[i], "без повторов");
    }
    const auto v = wsheads::hexNum(s);
    require(!v || (*v >= 0 && *v < (int64_t{1} << 60)), "число 0x… — от 0 до 2^60");
}

// Сессия: лучший номер не убывает, блок принят — значит сессия не кончилась,
// пометка для журнала — без управляющих знаков.
void session(std::string_view data) {
    const int64_t t = 1'800'000'000;
    wsheads::Session s(t, 1000, t - 10);
    (void)s.onMessage(R"({"id":1,"result":"0x38"})", t, t);
    (void)s.onMessage(R"({"id":2,"result":"0xs1"})", t, t);
    int64_t top = s.top();
    size_t i = 0;
    while (i < data.size()) {
        const size_t j = std::min(data.find('\n', i), data.size());
        (void)s.traffic(j - i, t + static_cast<int64_t>(i % 3));  // мера потока — без переполнения на любом входе
        const uint64_t before = s.blocks();
        const wsheads::Why w = s.onMessage(data.substr(i, j - i), t + static_cast<int64_t>(i % 30), t + static_cast<int64_t>(i % 30));
        require(s.top() >= top, "лучший номер не убывает");
        require(s.blocks() == before || w == wsheads::Why::None, "принятый блок не кончает сессию");
        for (const char c : s.note()) require(static_cast<unsigned char>(c) >= 0x20U && c != 0x7F, "пометка без управляющих знаков");
        top = s.top();
        if (w != wsheads::Why::None) break;
        i = j + 1;
    }
}

// Кадры: собранное сообщение — не длиннее MAX_MESSAGE.
void frames(const uint8_t* d, size_t n) {
    wsheads::Assembler a;
    size_t i = 0;
    while (i + 2 <= n) {
        const uint8_t flags = d[i];
        const size_t len = std::min<size_t>(d[i + 1], n - i - 2);
        const auto out = a.feed((flags & 1U) != 0, (flags & 2U) != 0, (flags & 4U) != 0 ? 1 : 0,
                                std::string_view(reinterpret_cast<const char*>(d + i + 2), len));
        if (out == wsheads::Assembler::Out::Message) require(a.take().size() <= wsheads::MAX_MESSAGE, "сообщение в пределе");
        i += 2 + len;
    }
}

// Текст сбоя без выделения памяти: то же, что logSafe, и никогда за край
// буфера (за краем — метки, они не тронуты).
void faults(std::string_view s) {
    std::array<char, 80> b{};
    for (size_t room = 0; room <= 64; room += 7) {
        b.fill('#');
        const size_t max = s.empty() ? 0 : static_cast<unsigned char>(s[0]) % 70;
        const size_t n = wsheads::clip(std::span<char>(b).first(room), s, max);
        require(n <= room, "не больше места");
        for (size_t i = n; i < b.size(); ++i) require(b[i] == '#', "дальше написанного — ни байта");
        if (room >= max + 3) require(std::string_view(b.data(), n) == premium::logSafe(s, max), "как logSafe");
    }
}

}  // namespace

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
    const std::string_view s(reinterpret_cast<const char*>(data), size);
    addresses(s);
    session(s);
    frames(data, size);
    faults(s);
    return 0;
}
