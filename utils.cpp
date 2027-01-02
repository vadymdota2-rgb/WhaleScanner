// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Общие мелочи бота — см. utils.h; проверки — tests/utils_test.cpp.
#include "utils.h"

#include <algorithm>
#include <array>
#include <charconv>
#include <cmath>
#include <iostream>
#include <string_view>
#include <system_error>

namespace {

// Знак перед числом: минус, плюс (если просят) или ничего.
const char* signOf(bool neg, bool withPlus) {
    if (neg) return "-";
    return withPlus ? "+" : "";
}

// Лямбда, а не функция: в std::all_of указатель на функцию не встраивается
// (проверка адреса — в 3 раза медленнее).
constexpr auto isHex = [](char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'); };

// Длина пробела в позиции i (0 — не пробел).
size_t whitespaceLenAt(const std::string& s, size_t i) {
    const auto c = static_cast<unsigned char>(s[i]);
    if (c == ' ' || c == '\t' || c == '\r' || c == '\n' || c == '\v' || c == '\f') return 1;
    // Неразрывный пробел U+00A0 в UTF-8 занимает ДВА байта: C2 A0. Проверять
    // байты по отдельности нельзя — 0xA0 встречается внутри кириллицы, и такая
    // проверка резала бы слова посередине.
    if (c == 0xC2U && i + 1 < s.size() && static_cast<unsigned char>(s[i + 1]) == 0xA0U) return 2;
    return 0;
}

}  // namespace

std::string toLower(std::string s) {
    // Только A–Z: std::tolower зависит от локали процесса и в однобайтной
    // локали портил бы байты UTF-8 (кириллицу, эмодзи).
    for (char& c : s)
        if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
    return s;
}

std::string safeColumnText(sqlite3_stmt* stmt, int col) {
    const unsigned char* p = sqlite3_column_text(stmt, col);  // сначала текст, потом длина — так велит SQLite
    if (p == nullptr) return "";
    const int size = sqlite3_column_bytes(stmt, col);
    return {reinterpret_cast<const char*>(p), static_cast<size_t>(size)};  // NOLINT(cppcoreguidelines-pro-type-reinterpret-cast): UTF-8 от SQLite — unsigned char
}

bool prepareOrLog(sqlite3* db, sqlite3_stmt** stmt, const char* sql) {
    if (sqlite3_prepare_v2(db, sql, -1, stmt, nullptr) == SQLITE_OK) return true;
    // Одной записью: строка не перемешается со строками других потоков.
    // *stmt при отказе SQLite сам ставит в nullptr.
    std::string line = "[DB] prepare failed: ";
    line += sqlite3_errmsg(db);
    line += " | SQL: ";
    line += sql;
    line += '\n';
    std::cerr.write(line.data(), static_cast<std::streamsize>(line.size()));
    return false;
}

std::string escapeHtml(const std::string& s) {
    std::string r;
    r.reserve(s.size() + 16);
    for (const char c : s) {
        switch (c) {
            case '&': r += "&amp;"; break;
            case '<': r += "&lt;"; break;
            case '>': r += "&gt;"; break;
            case '"': r += "&quot;"; break;
            case '\'': r += "&#39;"; break;
            default: r += c; break;
        }
    }
    return r;
}

std::string truncateUtf8(const std::string& s, size_t maxLen) {
    if (s.size() <= maxLen) return s;
    // s[end] — первый не вошедший байт; продолжение буквы (10xxxxxx) — назад к её началу.
    size_t end = maxLen;
    while (end > 0 && (static_cast<unsigned char>(s[end]) & 0xC0U) == 0x80U) --end;
    return s.substr(0, end);
}

std::string safeString(const std::string& s, size_t maxLen) { return escapeHtml(truncateUtf8(s, maxLen)); }

bool hexToLL(const std::string& hex, long long& out) {
    std::string_view v(hex);
    if (v.size() >= 2 && v[0] == '0' && (v[1] == 'x' || v[1] == 'X')) v.remove_prefix(2);
    // from_chars принял бы и знак «-»: номер блока отрицательным не бывает.
    if (v.empty() || !std::all_of(v.begin(), v.end(), isHex)) return false;
    long long r = 0;
    // Все знаки уже шестнадцатеричные: from_chars дойдёт до конца, отказать может только переполнение.
    if (std::from_chars(v.data(), v.data() + v.size(), r, 16).ec != std::errc{}) return false;
    out = r;
    return true;
}

std::string trim(const std::string& s) {
    size_t a = 0;
    while (a < s.size()) {
        const size_t w = whitespaceLenAt(s, a);
        if (w == 0) break;
        a += w;
    }
    size_t end = a;
    size_t i = a;
    while (i < s.size()) {
        const size_t w = whitespaceLenAt(s, i);
        if (w != 0) {
            i += w;
        } else {
            ++i;
            end = i;
        }
    }
    return s.substr(a, end - a);
}

bool isValidAddress(const std::string& a) {
    return a.size() == 42 && a[0] == '0' && (a[1] == 'x' || a[1] == 'X') && std::all_of(a.begin() + 2, a.end(), isHex);
}

std::string formatThousands(uint64_t v) {
    const std::string s = std::to_string(v);
    std::string out;
    out.reserve(s.size() + s.size() / 3);
    for (size_t i = 0; i < s.size(); ++i) {
        if (i != 0 && (s.size() - i) % 3 == 0) out += ',';
        out += s[i];
    }
    return out;
}

std::string formatUsdNanosSigned(long long nanos, bool withPlus) {
    const bool neg = nanos < 0;
    // Модуль — через unsigned, а не через -nanos: у LLONG_MIN нет
    // положительного двойника в знаковом типе, и обычное отрицание там —
    // неопределённое поведение.
    const unsigned long long mag = neg ? ~static_cast<unsigned long long>(nanos) + 1ULL : static_cast<unsigned long long>(nanos);
    unsigned long long dollars = mag / 1'000'000'000ULL;
    unsigned long long cents = (mag % 1'000'000'000ULL + 5'000'000ULL) / 10'000'000ULL;  // до цента, половина — вверх
    if (cents == 100) {
        ++dollars;
        cents = 0;
    }
    std::string s = "$" + formatThousands(dollars);
    if (cents != 0) {
        s += '.';
        s += static_cast<char>('0' + cents / 10);
        s += static_cast<char>('0' + cents % 10);
    }
    // Округлилось до нуля — без знака: «-$0» у убытка в доли цента вводил бы в заблуждение.
    if (dollars == 0 && cents == 0) return s;
    return signOf(neg, withPlus) + s;
}

std::string formatPercent(double pct, bool withPlus) {
    if (!std::isfinite(pct)) return "n/a";
    const double a = std::fabs(pct);
    // От 999.995 с двумя знаками вышло бы «1000.00» — там уже без дробной части.
    int decimals = 2;
    if (a < 1.0) decimals = 1;
    else if (a >= 999.995) decimals = 0;
    // Место под любое конечное число: самое большое double — 309 цифр.
    std::array<char, 400> buf{};
    const auto res = std::to_chars(buf.data(), buf.data() + buf.size(), a, std::chars_format::fixed, decimals);
    const std::string num(buf.data(), res.ptr);
    // Округлилось до нуля — без знака: «-0.0%» вводил бы в заблуждение.
    const bool zero = num.find_first_not_of("0.") == std::string::npos;
    if (zero) return num + "%";
    return signOf(pct < 0, withPlus) + num + "%";
}
