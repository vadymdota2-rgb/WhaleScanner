// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
//
// Общий бюджет Hyperliquid (hl_budget.h): правило — по общим случаям
// tests/hl_budget_cases.json (те же гоняют autotrade_live.hl_decide и
// Wallet-Tracker wt_hl_budget.decide), файл учёта — запись, чтение, порча,
// недоступный путь.
#include "hl_budget.h"

#include <cstdio>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>

namespace {

int failures = 0;

void check(bool ok, const std::string& what) {
    if (!ok) {
        ++failures;
        std::cerr << "ПРОВАЛ: " << what << std::endl;
    }
}

std::string slurp(const std::string& path) {
    std::ifstream f(path);
    std::stringstream ss;
    ss << f.rdbuf();
    return ss.str();
}

}  // namespace

int main() {
    const nlohmann::json all = nlohmann::json::parse(slurp("tests/hl_budget_cases.json"));
    int n = 0;
    for (const auto& c : all.at("cases")) {
        nlohmann::json led = c.at("led");
        long long left = -12345;
        const bool ok = hlbudget::decide(led, c.at("weight").get<long long>(), c.at("autotrade").get<bool>(),
                                         c.at("now_ms").get<long long>(), &left);
        const std::string name = c.at("name").get<std::string>();
        check(ok == c.at("ok").get<bool>(), name + ": можно ли");
        check(left == c.at("left").get<long long>(), name + ": остаток " + std::to_string(left));
        check(led == c.at("after"), name + ": запись " + led.dump());
        ++n;
    }
    check(n >= 15, "случаев мало");

    // Файл учёта: запись видят следующие; порча — с нуля; недоступный путь — -1.
    char tmpl[] = "/tmp/hl_budget_testXXXXXX";
    const int fd = mkstemp(tmpl);
    check(fd >= 0, "временный файл");
    close(fd);
    const std::string path = tmpl;
    const long long now = 1800000000000;
    long long left = 0;
    check(hlbudget::take(path, 2, true, now, &left) == 1 && left == 1148, "служба тратит 2");
    check(hlbudget::take(path, 1000, false, now + 10, &left) == 1 && left == 30, "остальные — до бюджета минус резерв 120 (расход службы — внутри резерва)");
    check(hlbudget::take(path, 31, false, now + 20, &left) == 0 && left == 30, "остальным больше нельзя");
    check(hlbudget::take(path, 20, true, now + 30, &left) == 1, "а службе можно");
    const nlohmann::json led = nlohmann::json::parse(slurp(path));
    check(led.at("auto_at").get<long long>() == now + 30, "признак жизни службы");
    check(led.at("sec").at(std::to_string(now / 1000)) == nlohmann::json::array({1022, 22}), "ячейка секунды");
    {
        std::ofstream f(path, std::ios::trunc);
        f << "{не json";
    }
    check(hlbudget::take(path, 20, false, now, &left) == 1 && left == 1130, "порча файла — учёт с нуля (и службы как нет)");
    check(hlbudget::take("/nonexistent-dir/hl_budget.json", 2, false, now) == -1, "нет каталога — учёт недоступен");
    std::remove(path.c_str());

    setenv("WT_AUTOTRADE_DIR", "/srv/at", 1);
    check(hlbudget::ledgerPath() == "/srv/at/hl_budget.json", "каталог модуля из окружения");
    unsetenv("WT_AUTOTRADE_DIR");
    setenv("HOME", "/home/x", 1);
    check(hlbudget::ledgerPath() == "/home/x/WalletTracker/autotrade_data/hl_budget.json", "по умолчанию — как у службы");

    if (failures) return 1;
    std::cout << "hl_budget: " << n << " общих случаев и файл учёта — без замечаний" << std::endl;
    return 0;
}
