// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
//
// Общий бюджет запросов к Hyperliquid на весь сервер (правило владельца
// 05.12.2026: «бюджет HL в первую очередь идёт на обслуживание
// автотрейдинга, а остаток — на остальные нужды»).
//
// Лимит Hyperliquid — 1200 единиц веса в минуту на адрес, и его делят три
// процесса сервера: этот бот, API Wallet-Tracker и служба автоторговли.
// Каждый запрос каждого из них записывается в один файл учёта
// (hl_budget.json в каталоге модуля автоторговли) под блокировкой flock:
//
//   {"auto_at": мс — последний признак жизни службы автоторговли (0 — не было),
//    "sec": {"<секунда UTC>": [вес всех запросов, из них автоторговли]}}
//
// за последние 60 секунд. Правило (decide) — одно и то же здесь, в
// WhaleScanner tools/autotrade_live.py (hl_decide) и в Wallet-Tracker
// wt_hl_budget.py; тесты — общие случаи в каждом:
//   - автоторговля тратит до SERVER_PER_MINUTE (всего бюджета сервера);
//   - остальные вместе — до SERVER_PER_MINUTE минус резерв автоторговли:
//     её расход за минуту × 2, от RESERVE_MIN до RESERVE_MAX; служба не
//     подавала признак жизни дольше ALIVE_MS — резерва нет;
//   - что автоторговля не взяла — достаётся остальным сразу.
// Файл недоступен (нет каталога, нет прав, порча записи) — take() отвечает
// -1, и вызывающий живёт по своему прежнему местному пределу.
#pragma once

#include "json.hpp"

#include <fcntl.h>
#include <sys/file.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstdlib>
#include <string>

namespace hlbudget {

constexpr long long SERVER_PER_MINUTE = 1150;  // все процессы сервера (лимит адреса 1200, запас 50)
constexpr long long RESERVE_MIN = 120;         // резерв автоторговли, пока служба жива, — не меньше
constexpr long long RESERVE_MAX = 600;         // и не больше: остальным — не меньше 550 в минуту
constexpr long long ALIVE_MS = 120000;         // признак жизни службы старше — службы нет
constexpr long long CELL_MAX = 100000;         // вес в ячейке больше — порча записи

// Остаток для остальных (не автоторговли) по уже прочищенной записи.
inline long long otherRoom(long long total, long long autoUsed, bool alive) {
    long long reserve = alive ? std::clamp(2 * autoUsed, RESERVE_MIN, RESERVE_MAX) : 0;
    // И не больше остатка всего бюджета: служба могла взять больше своего резерва.
    return std::min(SERVER_PER_MINUTE - reserve - (total - autoUsed), SERVER_PER_MINUTE - total);
}

// Правило: прочистить запись (старше 60 с и порча — вон), решить, можно ли
// потратить weight, и если можно — записать. autotrade — запрос службы
// автоторговли (заодно её признак жизни). Возвращает «можно».
inline bool decide(nlohmann::json& led, long long weight, bool autotrade, long long nowMs, long long* left = nullptr) {
    if (!led.is_object()) led = nlohmann::json::object();
    const long long nowS = nowMs / 1000;
    nlohmann::json keep = nlohmann::json::object();
    long long total = 0, autoUsed = 0;
    auto sec = led.find("sec");
    if (sec != led.end() && sec->is_object()) {
        for (auto it = sec->begin(); it != sec->end(); ++it) {
            const std::string& k = it.key();
            if (k.empty() || k.size() > 12 || k.find_first_not_of("0123456789") != std::string::npos) continue;
            const long long s = std::strtoll(k.c_str(), nullptr, 10);
            const nlohmann::json& v = it.value();
            if (s <= nowS - 60 || s > nowS || !v.is_array() || v.size() != 2 || !v[0].is_number_integer()
                || !v[1].is_number_integer()) continue;
            const long long t = v[0].get<long long>(), a = v[1].get<long long>();
            if (t < 0 || a < 0 || a > t || t > CELL_MAX) continue;
            total += t;
            autoUsed += a;
            keep[k] = v;
        }
    }
    long long at = 0;
    auto atIt = led.find("auto_at");
    if (atIt != led.end() && atIt->is_number_integer()) at = atIt->get<long long>();
    const bool alive = at <= nowMs && nowMs - at < ALIVE_MS;
    const bool ok = weight >= 0 && (autotrade ? total + weight <= SERVER_PER_MINUTE
                                              : weight <= otherRoom(total, autoUsed, alive));
    if (ok && weight > 0) {
        const std::string k = std::to_string(nowS);
        nlohmann::json cell = keep.contains(k) ? keep[k] : nlohmann::json::array({0, 0});
        cell[0] = cell[0].get<long long>() + weight;
        if (autotrade) cell[1] = cell[1].get<long long>() + weight;
        keep[k] = cell;
        total += weight;
        if (autotrade) autoUsed += weight;
    }
    led = nlohmann::json{{"auto_at", autotrade ? nowMs : at}, {"sec", keep}};
    if (left) *left = autotrade ? SERVER_PER_MINUTE - total : otherRoom(total, autoUsed, alive);
    return ok;
}

// Путь файла учёта: каталог модуля автоторговли (WT_AUTOTRADE_DIR, как у
// службы и API; нет — ~/WalletTracker/autotrade_data).
inline std::string ledgerPath() {
    const char* dir = std::getenv("WT_AUTOTRADE_DIR");
    if (dir && *dir) return std::string(dir) + "/hl_budget.json";
    const char* home = std::getenv("HOME");
    return std::string(home && *home ? home : ".") + "/WalletTracker/autotrade_data/hl_budget.json";
}

// Потратить weight через общий учёт: 1 — можно (записано), 0 — нельзя,
// -1 — учёт недоступен. left — сколько ещё можно этому процессу.
inline int take(const std::string& path, long long weight, bool autotrade, long long nowMs, long long* left = nullptr) {
    const int fd = ::open(path.c_str(), O_RDWR | O_CREAT | O_CLOEXEC, 0660);
    if (fd < 0) return -1;
    if (::flock(fd, LOCK_EX) != 0) {
        ::close(fd);
        return -1;
    }
    std::string text;
    char buf[4096];
    for (;;) {
        const ssize_t n = ::read(fd, buf, sizeof buf);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0 || text.size() > (1u << 20)) break;
        text.append(buf, static_cast<size_t>(n));
    }
    nlohmann::json led = nlohmann::json::parse(text, nullptr, false);
    const bool ok = decide(led, weight, autotrade, nowMs, left);
    const std::string out = led.dump();
    const bool written = ::ftruncate(fd, 0) == 0
        && ::pwrite(fd, out.data(), out.size(), 0) == static_cast<ssize_t>(out.size());
    ::flock(fd, LOCK_UN);
    ::close(fd);
    if (!written) return -1;
    return ok ? 1 : 0;
}

}  // namespace hlbudget
