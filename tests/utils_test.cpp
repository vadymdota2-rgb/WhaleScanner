// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Проверки utils.cpp: примеры на каждой границе и свойства на случайных
// входах. Сборка — tests/run.sh, покрытие 100 % — tools/coverage.sh,
// мутации — tools/mutate-utils.py.
#include <climits>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <random>
#include <sstream>
#include <string>
#include <vector>
#include "../utils.h"

static int g_fail = 0;
#define CHECK(cond) do { if (!(cond)) { ++g_fail; std::cerr << __FILE__ << ":" << __LINE__ << ": " #cond << std::endl; } } while (0)

static void trims() {
    CHECK(trim("").empty());
    CHECK(trim("   ").empty());
    CHECK(trim("a") == "a");
    CHECK(trim(" a ") == "a");
    CHECK(trim("\t\r\n\v\f a b \f\n") == "a b");              // пробелы внутри — остаются
    CHECK(trim("\xC2\xA0x\xC2\xA0") == "x");                   // неразрывный пробел U+00A0
    CHECK(trim("\xC2\xA0\xC2\xA0").empty());
    CHECK(trim("\xD0\xA0") == "\xD0\xA0");                     // «Р»: байт A0 внутри буквы — не пробел
    CHECK(trim("\xD0\xA0 ") == "\xD0\xA0");
    CHECK(trim("a\xC2") == "a\xC2");                           // C2 в конце без пары — не пробел
    CHECK(trim("\xC2x") == "\xC2x");
    CHECK(trim(" \xC2\xA1 ") == "\xC2\xA1");                   // C2 A1 — «¡», не пробел
    CHECK(trim("x\xC2\xA0y") == "x\xC2\xA0y");
}

static void lowers() {
    CHECK(toLower("ABCxyz") == "abcxyz");
    CHECK(toLower("AZ") == "az");
    CHECK(toLower("@[`{") == "@[`{");                          // соседи A, Z, a, z — не буквы
    CHECK(toLower("0xABCDEF") == "0xabcdef");
    CHECK(toLower("ПРИВЕТ") == "ПРИВЕТ");                      // UTF-8 — не трогаем
    CHECK(toLower("").empty());
    std::string all;
    for (int c = 0; c < 256; ++c) all += static_cast<char>(c);
    const std::string low = toLower(all);
    for (int c = 0; c < 256; ++c) {
        const char want = c >= 'A' && c <= 'Z' ? static_cast<char>(c + 32) : static_cast<char>(c);
        CHECK(low[static_cast<size_t>(c)] == want);
    }
}

static void html() {
    CHECK(escapeHtml("") .empty());
    CHECK(escapeHtml("a&b<c>d\"e'f") == "a&amp;b&lt;c&gt;d&quot;e&#39;f");
    CHECK(escapeHtml("&amp;") == "&amp;amp;");                  // уже экранированное — ещё раз: текст, а не разметка
    CHECK(escapeHtml("привет") == "привет");
}

static void cuts() {
    CHECK(truncateUtf8("abc", 5) == "abc");
    CHECK(truncateUtf8("abc", 3) == "abc");                    // ровно — без обрезки
    CHECK(truncateUtf8("abcd", 3) == "abc");
    CHECK(truncateUtf8("abc", 0).empty());
    CHECK(truncateUtf8("яя", 3) == "я");                       // середина 2-байтной буквы — назад
    CHECK(truncateUtf8("яя", 2) == "я");
    CHECK(truncateUtf8("€€", 4) == "€");                       // 3 байта
    CHECK(truncateUtf8("€€", 5) == "€");
    CHECK(truncateUtf8("😀😀", 7) == "😀");                     // 4 байта
    CHECK(truncateUtf8("😀", 3).empty());
    CHECK(truncateUtf8("\x80\x80\x80", 2).empty());            // одни продолжения — ничего
    CHECK(safeString("<b>") == "&lt;b&gt;");
    CHECK(safeString(std::string(70, 'a')) == std::string(64, 'a'));  // по умолчанию — 64 байта
    CHECK(safeString("a<b", 2) == "a&lt;");                     // сначала обрезка, потом экранирование
}

static void thousands() {
    CHECK(formatThousands(0) == "0");
    CHECK(formatThousands(1) == "1");
    CHECK(formatThousands(999) == "999");
    CHECK(formatThousands(1000) == "1,000");
    CHECK(formatThousands(12345) == "12,345");
    CHECK(formatThousands(999999) == "999,999");
    CHECK(formatThousands(1000000) == "1,000,000");
    CHECK(formatThousands(UINT64_MAX) == "18,446,744,073,709,551,615");
}

static void usd() {
    CHECK(formatUsdNanosSigned(0) == "$0");                        // ноль — без знака
    CHECK(formatUsdNanosSigned(0, false) == "$0");
    CHECK(formatUsdNanosSigned(1'000'000'000) == "+$1");
    CHECK(formatUsdNanosSigned(1'000'000'000, false) == "$1");
    CHECK(formatUsdNanosSigned(-1'000'000'000) == "-$1");
    CHECK(formatUsdNanosSigned(-1'000'000'000, false) == "-$1");   // минус — всегда
    CHECK(formatUsdNanosSigned(1'500'000'000) == "+$1.50");
    CHECK(formatUsdNanosSigned(1'050'000'000) == "+$1.05");
    CHECK(formatUsdNanosSigned(1'234'567'890'000LL) == "+$1,234.57");
    CHECK(formatUsdNanosSigned(5'000'000) == "+$0.01");           // полцента — вверх
    CHECK(formatUsdNanosSigned(4'999'999) == "$0");               // меньше полцента — ноль, без знака
    CHECK(formatUsdNanosSigned(-4'999'999) == "$0");              // и убыток в доли цента — не «-$0»
    CHECK(formatUsdNanosSigned(-1) == "$0");
    CHECK(formatUsdNanosSigned(-5'000'000) == "-$0.01");
    CHECK(formatUsdNanosSigned(995'000'000) == "+$1");            // 99,5 цента → перенос в доллар
    CHECK(formatUsdNanosSigned(994'999'999) == "+$0.99");
    CHECK(formatUsdNanosSigned(1'995'000'000) == "+$2");
    CHECK(formatUsdNanosSigned(LLONG_MAX) == "+$9,223,372,036.85");
    CHECK(formatUsdNanosSigned(LLONG_MIN) == "-$9,223,372,036.85");  // без переполнения
}

static void percents() {
    CHECK(formatPercent(std::nan("")) == "n/a");
    CHECK(formatPercent(std::numeric_limits<double>::infinity()) == "n/a");
    CHECK(formatPercent(-std::numeric_limits<double>::infinity()) == "n/a");
    CHECK(formatPercent(0.0) == "0.0%");                           // ноль — без знака
    CHECK(formatPercent(-0.0) == "0.0%");
    CHECK(formatPercent(-0.04) == "0.0%");                         // округлилось до нуля — не «-0.0%»
    CHECK(formatPercent(0.04, false) == "0.0%");
    CHECK(formatPercent(0.5) == "+0.5%");
    CHECK(formatPercent(0.5, false) == "0.5%");
    CHECK(formatPercent(-0.5) == "-0.5%");
    CHECK(formatPercent(0.96) == "+1.0%");
    CHECK(formatPercent(1.0) == "+1.00%");                         // с 1 — два знака
    CHECK(formatPercent(12.5) == "+12.50%");
    CHECK(formatPercent(-12.5) == "-12.50%");
    CHECK(formatPercent(999.99) == "+999.99%");
    CHECK(formatPercent(999.994) == "+999.99%");
    CHECK(formatPercent(999.995) == "+1000%");                     // не «1000.00»
    CHECK(formatPercent(1500.4) == "+1500%");
    CHECK(formatPercent(-1500.6) == "-1501%");
    const std::string huge = formatPercent(1e300);                 // 301 цифра — без обрезки
    CHECK(huge.size() == 1 + 301 + 1 && huge.front() == '+' && huge.back() == '%');
    CHECK(formatPercent(std::numeric_limits<double>::max()).size() == 1 + 309 + 1);
    CHECK(formatPercent(std::numeric_limits<double>::denorm_min()) == "0.0%");
}

static void hex() {
    long long v = 7;
    CHECK(hexToLL("0x1a", v) && v == 26);
    CHECK(hexToLL("0X1A", v) && v == 26);
    CHECK(hexToLL("1a", v) && v == 26);                            // без приставки — тоже
    CHECK(hexToLL("0x0", v) && v == 0);
    CHECK(hexToLL("0", v) && v == 0);
    CHECK(hexToLL("0x7fffffffffffffff", v) && v == LLONG_MAX);
    CHECK(hexToLL("00000000000000000000000000000001", v) && v == 1);  // длинные нули — не переполнение
    CHECK(hexToLL("0a", v) && v == 10);                            // «0» без «x» — цифра, не приставка
    CHECK(hexToLL("00", v) && v == 0);
    v = 7;
    for (const char* bad : {"", "0x", "0X", "x1", "0x-1", "-1", "+1", "0x+1", "0xg", "g", " 1", "1 ", "0x1 ",
                            "0x8000000000000000", "0xffffffffffffffffff", "0x0x1", "1.5", "1x1", "1X1"}) {  // «x» не на втором месте после «0» — не приставка
        CHECK(!hexToLL(bad, v));
        CHECK(v == 7);                                             // при отказе out не тронут
    }
}

static void addresses() {
    const std::string ok = "0x" + std::string(40, 'a');
    CHECK(isValidAddress(ok));
    CHECK(isValidAddress("0X" + std::string(40, 'F')));
    CHECK(isValidAddress("0x0123456789abcdefABCDEF0123456789abcdef01"));
    CHECK(!isValidAddress("0x" + std::string(39, 'a')));
    CHECK(!isValidAddress("0x" + std::string(41, 'a')));
    CHECK(!isValidAddress("1x" + std::string(40, 'a')));
    CHECK(!isValidAddress("0y" + std::string(40, 'a')));
    CHECK(!isValidAddress("0x" + std::string(39, 'a') + "g"));
    CHECK(!isValidAddress("0xg" + std::string(39, 'a')));           // первый знак после «0x» тоже проверяется
    CHECK(!isValidAddress("0x" + std::string(39, 'a') + "/"));     // соседи цифр и букв
    CHECK(!isValidAddress("0x" + std::string(39, 'a') + ":"));
    CHECK(!isValidAddress("0x" + std::string(39, 'a') + "@"));
    CHECK(!isValidAddress("0x" + std::string(39, 'a') + "G"));
    CHECK(!isValidAddress("0x" + std::string(39, 'a') + "`"));
    CHECK(!isValidAddress(""));
}

static void sqlite() {
    sqlite3* db = nullptr;
    CHECK(sqlite3_open(":memory:", &db) == SQLITE_OK);
    sqlite3_stmt* st = nullptr;
    CHECK(prepareOrLog(db, &st, "SELECT NULL, 'abc', CAST(x'610062' AS TEXT), 42, ''"));
    CHECK(st != nullptr);
    CHECK(sqlite3_step(st) == SQLITE_ROW);
    CHECK(safeColumnText(st, 0).empty());                          // NULL — пусто
    CHECK(safeColumnText(st, 1) == "abc");
    CHECK(safeColumnText(st, 2) == std::string("a\0b", 3));        // ноль внутри — не обрывает
    CHECK(safeColumnText(st, 3) == "42");
    CHECK(safeColumnText(st, 4).empty());
    sqlite3_finalize(st);
    // Негодный запрос: false, stmt — nullptr, одна строка в журнал с причиной и запросом.
    std::ostringstream log;
    std::streambuf* old = std::cerr.rdbuf(log.rdbuf());
    st = reinterpret_cast<sqlite3_stmt*>(&log);  // NOLINT: «мусор» — проверить, что его заменят на nullptr
    const bool ok = prepareOrLog(db, &st, "SELEKT 1");
    std::cerr.rdbuf(old);
    CHECK(!ok);
    CHECK(st == nullptr);
    CHECK(log.str().rfind("[DB] prepare failed: ", 0) == 0);
    CHECK(log.str().find("syntax error") != std::string::npos);
    CHECK(log.str().find(" | SQL: SELEKT 1\n") != std::string::npos);
    CHECK(log.str().find('\n') == log.str().size() - 1);           // одна строка
    sqlite3_close(db);
}

// Свойства на случайных входах.
static std::string randomText(std::mt19937_64& rng) {
    static const std::vector<std::string> parts = {"a", "Z", " ", "\t", "\n", "\xC2\xA0", "\xC2", "\xA0", "я", "Р", "€",
                                                   "😀", "&", "<", ">", "\"", "'", "0", "x", "f", "\x80", "\xFF"};
    std::string s;
    for (size_t k = rng() % 24; k > 0; --k) s += parts[rng() % parts.size()];
    return s;
}

static bool isSpaceAt(const std::string& s, size_t i) {
    const auto c = static_cast<unsigned char>(s[i]);
    return c == ' ' || c == '\t' || c == '\r' || c == '\n' || c == '\v' || c == '\f' ||
           (c == 0xC2 && i + 1 < s.size() && static_cast<unsigned char>(s[i + 1]) == 0xA0);
}

static bool endsWithSpace(const std::string& s) {
    if (s.empty()) return false;
    const auto c = static_cast<unsigned char>(s.back());
    if (c == ' ' || c == '\t' || c == '\r' || c == '\n' || c == '\v' || c == '\f') return true;
    return s.size() >= 2 && c == 0xA0 && static_cast<unsigned char>(s[s.size() - 2]) == 0xC2;
}

static void props() {
    std::mt19937_64 rng(11);
    for (int round = 0; round < 20000; ++round) {
        const std::string s = randomText(rng);
        // trim: кусок исходной строки, без пробелов по краям, повтор ничего не меняет.
        const std::string t = trim(s);
        CHECK(s.find(t) != std::string::npos);
        CHECK(t.empty() || (!isSpaceAt(t, 0) && !endsWithSpace(t)));
        CHECK(trim(t) == t);
        // toLower: та же длина, повтор ничего не меняет.
        const std::string l = toLower(s);
        CHECK(l.size() == s.size() && toLower(l) == l);
        // escapeHtml: ни одного голого спецзнака; обратная замена возвращает исходное.
        const std::string e = escapeHtml(s);
        CHECK(e.find_first_of("<>\"'") == std::string::npos);
        std::string back = e;
        for (const auto& [ent, ch] : std::vector<std::pair<std::string, std::string>>{
                 {"&lt;", "<"}, {"&gt;", ">"}, {"&quot;", "\""}, {"&#39;", "'"}, {"&amp;", "&"}}) {
            for (size_t p = back.find(ent); p != std::string::npos; p = back.find(ent, p + ch.size()))
                back.replace(p, ent.size(), ch);
        }
        CHECK(back == s);
        // truncateUtf8: начало строки, не длиннее, после него в исходной — не продолжение буквы.
        const size_t max = rng() % 30;
        const std::string c = truncateUtf8(s, max);
        CHECK(c.size() <= max && s.compare(0, c.size(), c) == 0);
        CHECK(s.size() <= max ? c == s : (static_cast<unsigned char>(s[c.size()]) & 0xC0) != 0x80 || c.empty());
    }
    for (int round = 0; round < 20000; ++round) {
        // hexToLL — как strtoull на годных числах до 2^63.
        const uint64_t x = rng() >> (rng() % 64);
        std::ostringstream o;
        o << (rng() % 2 ? "0x" : "") << std::hex << x;
        long long v = -1;
        const bool got = hexToLL(o.str(), v);
        CHECK(got == (x <= static_cast<uint64_t>(LLONG_MAX)));
        if (got) CHECK(static_cast<uint64_t>(v) == x);
        // formatThousands — без запятых та же запись; группы по три.
        std::string f = formatThousands(x);
        for (size_t p = f.size(); p > 3; p -= 4) CHECK(f[p - 4] == ',');
        std::erase(f, ',');
        CHECK(f == std::to_string(x));
        // formatUsdNanosSigned — те же центы, что и округление половины вверх.
        const auto n = static_cast<long long>(rng());
        const std::string u = formatUsdNanosSigned(n, false);
        const unsigned long long mag = n < 0 ? 0ULL - static_cast<unsigned long long>(n) : static_cast<unsigned long long>(n);
        const unsigned long long cents = (mag + 5'000'000ULL) / 10'000'000ULL;
        std::string digits = u.substr(u.find('$') + 1);
        std::erase(digits, ',');
        const size_t dot = digits.find('.');
        const unsigned long long shown = dot == std::string::npos ? std::stoull(digits) * 100
                                                                  : std::stoull(digits.substr(0, dot)) * 100 + std::stoull(digits.substr(dot + 1));
        CHECK(shown == cents);
        CHECK((u[0] == '-') == (n < 0 && cents != 0));
        // formatPercent — знак и число до округления.
        const double p = (static_cast<double>(rng() % 2000001) - 1000000.0) / 997.0;
        const std::string ps = formatPercent(p);
        CHECK(ps.back() == '%');
        const double val = std::stod(ps.substr(ps[0] == '+' || ps[0] == '-' ? 1 : 0));
        CHECK(std::fabs(val - std::fabs(p)) <= 0.5);
        CHECK(ps[0] == (p < 0 ? '-' : '+') || val == 0.0);
    }
}

int main() {
    trims();
    lowers();
    html();
    cuts();
    thousands();
    usd();
    percents();
    hex();
    addresses();
    sqlite();
    props();
    if (g_fail) {
        std::cerr << "utils: провалов " << g_fail << std::endl;
        return 1;
    }
    std::cout << "utils: все проверки прошли" << std::endl;
    return 0;
}
