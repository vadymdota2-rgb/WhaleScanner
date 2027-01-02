// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Фаззинг общих мелочей бота (utils.cpp, libFuzzer, clang): tests/run.sh
// гоняет его FUZZ_SECONDS секунд (по умолчанию 20), CI — минуту.
//
//   clang++ -std=c++20 -g -O1 -I. -fsanitize=fuzzer,address,undefined \
//       tests/fuzz/utils_fuzz.cpp utils.cpp -lsqlite3 -o utils_fuzz
//   ./utils_fuzz -max_total_time=60
//
// Вход — байты из чужих рук (ответы узлов, имена токенов, текст людей). На
// любом входе — ни падения, ни ошибки памяти, и у каждой функции держится
// свой инвариант. Нарушение — abort с причиной.
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include "../../utils.h"

namespace {

void require(bool ok, const char* what) {
    if (!ok) {
        std::fprintf(stderr, "нарушено: %s\n", what);
        std::abort();
    }
}

bool contByte(char c) { return (static_cast<unsigned char>(c) & 0xC0U) == 0x80U; }

}  // namespace

extern "C" int LLVMFuzzerTestOneInput(const uint8_t* data, size_t size) {
    const std::string s(reinterpret_cast<const char*>(data), size);
    const std::string t = trim(s);
    require(s.find(t) != std::string::npos && trim(t) == t, "trim: кусок исходной, повтор не меняет");
    const std::string l = toLower(s);
    require(l.size() == s.size() && toLower(l) == l, "toLower: та же длина, повтор не меняет");
    const std::string e = escapeHtml(s);
    require(e.find_first_of("<>\"'") == std::string::npos, "escapeHtml: без голых спецзнаков");
    const size_t max = size == 0 ? 0 : data[0] % 40;
    const std::string c = truncateUtf8(s, max);
    require(c.size() <= max && s.compare(0, c.size(), c) == 0, "truncateUtf8: начало, не длиннее");
    require(s.size() <= max || c.empty() || !contByte(s[c.size()]), "truncateUtf8: не посреди буквы");
    require(safeString(s, max) == escapeHtml(c), "safeString = обрезка + экранирование");
    // hexToLL — как strtoull на том же тексте (без знака и пробелов).
    long long v = 0;
    if (hexToLL(s, v)) {
        require(v >= 0, "hexToLL: не отрицательное");
        const char* p = s.c_str();
        char* end = nullptr;
        const unsigned long long ref = std::strtoull(p, &end, 16);
        require(static_cast<unsigned long long>(v) == ref && end == p + s.size(), "hexToLL = strtoull");
    }
    (void)isValidAddress(s);
    // Числа из байтов входа: форматирование не падает и держит вид.
    if (size >= 8) {
        long long n = 0;
        double d = 0;
        std::memcpy(&n, data, 8);
        std::memcpy(&d, data, 8);
        const std::string u = formatUsdNanosSigned(n, (data[0] & 1U) != 0);
        require(u.find('$') != std::string::npos && u.size() < 32, "formatUsdNanosSigned: вид суммы");
        const std::string pc = formatPercent(d, (data[0] & 1U) != 0);
        require(pc == "n/a" ? !std::isfinite(d) : pc.back() == '%', "formatPercent: вид процента");
        uint64_t x = 0;
        std::memcpy(&x, data, 8);
        const std::string th = formatThousands(x);
        require(th.size() <= 26 && th.front() != ',' && th.back() != ',', "formatThousands: вид числа");
    }
    return 0;
}
