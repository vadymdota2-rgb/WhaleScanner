// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <sqlite3.h>

/*
 * Общие мелочи бота: строки для сообщений Telegram (HTML), числа с узлов и
 * для людей, адреса EVM, две обёртки над SQLite. Все — без состояния и без
 * сети. Проверки — tests/utils_test.cpp и tests/fuzz/utils_fuzz.cpp;
 * описание — docs/utils.md.
 */

// Пробелы по краям (ASCII и неразрывный U+00A0) — прочь.
[[nodiscard]] std::string trim(const std::string& s);
// Латиница A–Z → a–z; остальные байты (UTF-8) — как есть, при любой локали.
[[nodiscard]] std::string toLower(std::string s);
// Для HTML Telegram: & < > " ' — сущностями.
[[nodiscard]] std::string escapeHtml(const std::string& s);
// Не длиннее maxLen байт и без обрывка буквы UTF-8 в конце.
[[nodiscard]] std::string truncateUtf8(const std::string& s, size_t maxLen);
// truncateUtf8, затем escapeHtml — чужой текст в сообщение.
[[nodiscard]] std::string safeString(const std::string& s, size_t maxLen = 64);
// 1234567 → «1,234,567».
[[nodiscard]] std::string formatThousands(uint64_t v);
// Сумма в миллиардных долях доллара → «+$1,234.50»; до центов округляется,
// центов 0 — без дробной части; округлилось до нуля — «$0» без знака.
[[nodiscard]] std::string formatUsdNanosSigned(long long nanos, bool withPlus = true);
// Процент → «+12.34%» (меньше 1 — один знак после точки, от 1000 — без дробной
// части); округлилось до нуля — без знака; не число — «n/a».
[[nodiscard]] std::string formatPercent(double pct, bool withPlus = true);
// «0x1a» или «1a» → 26; пусто, не шестнадцатеричное, знак, переполнение — false (out не трогается).
[[nodiscard]] bool hexToLL(const std::string& hex, long long& out);
// «0x» и 40 шестнадцатеричных знаков (контрольная сумма регистра не проверяется).
[[nodiscard]] bool isValidAddress(const std::string& a);
// Текст столбца SQLite; NULL — пусто.
[[nodiscard]] std::string safeColumnText(sqlite3_stmt* stmt, int col);
// sqlite3_prepare_v2; не вышло — причина и запрос в журнал, false (*stmt — nullptr).
[[nodiscard]] bool prepareOrLog(sqlite3* db, sqlite3_stmt** stmt, const char* sql);
