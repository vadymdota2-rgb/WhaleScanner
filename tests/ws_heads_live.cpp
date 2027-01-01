// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Модуль ws_heads целиком — с настоящим libcurl и узлом-обманщиком на
// 127.0.0.1 (tests/ws_heads_live_test.py собирает этот файл с
// -DWS_HEADS_TEST и смотрит, что он печатает).
//
//   ws_heads_live <секунд>  — запустить слежение, каждые 100 мс печатать
//   «@ мс ok номер узел», потом «@fail <последний отказ>», остановить и
//   напечатать «@stop мс ok» и «@files до после» (открытых файлов).
//   ws_heads_live <секунд> exit — то же, но вместо остановки — std::exit(3).
#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <string>
#include <thread>
#include <curl/curl.h>
#include "../ws_heads.h"

// Открытых файлов процесса (соединения — тоже файлы): после остановки —
// столько же, сколько до запуска, сколько бы сессий ни было.
static long openFiles() {
    long n = 0;
    for ([[maybe_unused]] const auto& e : std::filesystem::directory_iterator("/proc/self/fd")) ++n;
    return n;
}

int main(int argc, char** argv) {
    const double secs = argc > 1 ? std::atof(argv[1]) : 3.0;
    if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) return 2;
    const auto t0 = std::chrono::steady_clock::now();
    auto ms = [&] {
        return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - t0).count();
    };
    const long files0 = openFiles();
    startWsBsc();
    startWsBsc();  // второй вызов при живом потоке — ничего
    while (ms() < static_cast<long long>(secs * 1000)) {
        std::cout << "@ " << ms() << " " << (wsHeadsOk() ? 1 : 0) << " " << wsHeadsLatest() << " " << wsHeadsActiveLabel()
                  << std::endl;
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
    if (argc > 2 && std::string(argv[2]) == "exit") {
        // Выход без stopWsBsc при живом потоке — как std::exit в боте, когда
        // после запуска слежения не открылась база.
        std::cout << "@exit" << std::endl;
        std::exit(3);
    }
    std::cout << "@fail " << wsHeadsLastFailure() << std::endl;
    const auto s0 = ms();
    stopWsBsc();
    std::cout << "@stop " << ms() - s0 << " " << (wsHeadsOk() ? 1 : 0) << std::endl;
    stopWsBsc();  // повторная остановка — ничего
    std::cout << "@files " << files0 << " " << openFiles() << std::endl;
    curl_global_cleanup();
    return 0;
}
