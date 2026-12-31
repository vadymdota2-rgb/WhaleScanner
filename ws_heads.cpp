// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Номер свежего блока BSC по WebSocket — соединение и поток. Правила
// (верить ли узлу, когда переходить на другой, сколько ждать) — в
// ws_heads_logic.h; устройство модуля — docs/ws-heads.md.
#include "ws_heads.h"

#include <poll.h>

#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <ctime>
#include <iostream>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include <curl/curl.h>
#include "ws_heads_logic.h"

namespace {

constexpr int POLL_MS = 500;           // ожидание данных узла: заодно и шаг проверки часов и остановки
constexpr long HANDSHAKE_SEC = 10;     // TCP, TLS и переход на WebSocket — не дольше

std::atomic<int64_t> g_head{0};        // лучший принятый номер блока
std::atomic<int64_t> g_headAt{0};      // когда он пришёл (mono)
std::atomic<int64_t> g_freshAt{0};     // когда пришёл последний свежий блок, любой (mono)
std::atomic<bool> g_live{false};       // сессия с узлом идёт и узел подтверждён
std::atomic<bool> g_stop{false};
std::thread g_thread;

std::mutex g_mu;                       // список узлов и номер нынешнего
std::vector<std::string> g_urls;
size_t g_active = SIZE_MAX;

// Настенные секунды UTC — только чтобы сравнить с меткой времени блока.
int64_t wallSec() { return int64_t{time(nullptr)}; }
// Монотонные секунды — для сроков и пауз: перевод часов сервера (NTP,
// перенос машины) их не сдвигает.
int64_t monoSec() {
    return std::chrono::duration_cast<std::chrono::seconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

// Пока идёт соединение (до HANDSHAKE_SEC), остановка бота его прерывает.
int onProgress(void* /*user*/, curl_off_t /*dlTotal*/, curl_off_t /*dlNow*/, curl_off_t /*ulTotal*/, curl_off_t /*ulNow*/) {
    return g_stop.load(std::memory_order_relaxed) ? 1 : 0;
}

// Ждать данных узла до ms. Сокета нет (getinfo не ответил) — poll с
// отрицательным номером просто ждёт ms (POSIX): выходит обычная пауза.
void waitData(CURL* c, int ms) {
    curl_socket_t fd = CURL_SOCKET_BAD;
    curl_easy_getinfo(c, CURLINFO_ACTIVESOCKET, &fd);
    pollfd p{fd, POLLIN, 0};
    poll(&p, 1, ms);
}

// Запрос узлу — один кадр в 60–90 байт: libcurl берёт его целиком. Не взял
// (сокет занят, обрыв) — узел не годится, следующий: повторять незачем.
bool sendText(CURL* c, std::string_view text) {
    size_t sent = 0;
    return curl_ws_send(c, text.data(), text.size(), &sent, 0, CURLWS_TEXT) == CURLE_OK && sent == text.size();
}

// То, что узел уже прислал, — в правила. PING libcurl отвечает сам. Не
// больше DRAIN_MAX кусков за раз: узел, который шлёт без пауз, не отнимет у
// потока сроки (молчание, нет блоков) и остановку.
wsheads::Why drain(CURL* c, wsheads::Assembler& asm_, wsheads::Session& s) {
    std::array<char, size_t{16} << 10U> buf{};  // 16 КБ за раз
    for (int i = 0; i < wsheads::DRAIN_MAX; ++i) {
        size_t n = 0;
        const curl_ws_frame* meta = nullptr;
        const CURLcode rc = curl_ws_recv(c, buf.data(), buf.size(), &n, &meta);
        if (rc == CURLE_AGAIN) return wsheads::Why::None;
        if (rc != CURLE_OK || meta == nullptr || (meta->flags & CURLWS_CLOSE) != 0) return wsheads::Why::Closed;
        // Двоичное и служебное (PONG) сборщик пропускает: text у них ложно.
        const bool text = (meta->flags & CURLWS_TEXT) != 0;
        const bool cont = (meta->flags & CURLWS_CONT) != 0;
        const auto out = asm_.feed(text, cont, static_cast<uint64_t>(meta->bytesleft), std::string_view(buf.data(), n));
        if (out == wsheads::Assembler::Out::TooBig) return wsheads::Why::TooBig;
        if (out == wsheads::Assembler::Out::Message) {
            const auto why = s.onMessage(asm_.take(), wallSec(), monoSec());
            if (why != wsheads::Why::None) return why;
        }
    }
    return wsheads::Why::None;
}

// Свежие блоки сессии — наружу, для main.cpp.
void publish(const wsheads::Session& s, uint64_t& seen) {
    if (s.blocks() == seen) return;
    seen = s.blocks();
    const int64_t now = monoSec();
    if (s.top() > g_head.load(std::memory_order_relaxed)) {
        g_head.store(s.top(), std::memory_order_relaxed);
        g_headAt.store(now, std::memory_order_relaxed);
    }
    g_freshAt.store(now, std::memory_order_relaxed);
    g_live.store(true, std::memory_order_relaxed);
}

// Одна сессия с узлом; ответ — сколько свежих блоков за неё пришло.
uint64_t session(const std::string& url, size_t idx) {
    const std::string host = wsheads::hostOf(url);
    // curl_easy_init мог не выделить память — тогда все вызовы ниже с nullptr
    // отвечают «плохой аргумент», и сессия кончается как «нет соединения».
    CURL* c = curl_easy_init();
    curl_easy_setopt(c, CURLOPT_URL, url.c_str());
    curl_easy_setopt(c, CURLOPT_CONNECT_ONLY, 2L);       // 2 — WebSocket: рукопожатие делает libcurl
    curl_easy_setopt(c, CURLOPT_PROTOCOLS_STR, "wss");   // только шифрованный WebSocket, без перенаправлений
    // В режиме CONNECT_ONLY предел действует только на curl_easy_perform (TCP,
    // TLS и ответ узла на переход к WebSocket): идущую сессию он не обрывает.
    // Без него узел, принявший TLS и молчащий на переход, держал бы поток вечно.
    curl_easy_setopt(c, CURLOPT_TIMEOUT, HANDSHAKE_SEC);
    curl_easy_setopt(c, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(c, CURLOPT_SSL_VERIFYPEER, 1L);
    curl_easy_setopt(c, CURLOPT_SSL_VERIFYHOST, 2L);
    curl_easy_setopt(c, CURLOPT_NOPROGRESS, 0L);
    curl_easy_setopt(c, CURLOPT_XFERINFOFUNCTION, onProgress);
#ifdef WS_HEADS_TEST
    // Только в сборке живой проверки (tests/ws_heads_live_test.py): свой
    // корневой сертификат узла-обманщика на 127.0.0.1. В боте этой строки нет.
    if (const char* ca = std::getenv("WS_HEADS_TEST_CA")) curl_easy_setopt(c, CURLOPT_CAINFO, ca);  // NOLINT(concurrency-mt-unsafe)
#endif
    const CURLcode rc = curl_easy_perform(c);
    if (rc != CURLE_OK) {
        std::cerr << "[WS] " << host << ": нет соединения — " << curl_easy_strerror(rc) << std::endl;
        curl_easy_cleanup(c);
        return 0;
    }
    {
        const std::lock_guard<std::mutex> l(g_mu);
        g_active = idx;
    }
    wsheads::Session s(monoSec(), g_head.load(std::memory_order_relaxed), g_headAt.load(std::memory_order_relaxed));
    wsheads::Assembler asm_;
    wsheads::Why why = wsheads::Why::Closed;
    uint64_t seen = 0;
    if (sendText(c, wsheads::ASK_CHAIN) && sendText(c, wsheads::ASK_SUB)) {
        std::cout << "[WS] " << host << ": соединено, жду сеть и подписку" << std::endl;
        why = wsheads::Why::None;
        while (why == wsheads::Why::None && !g_stop.load(std::memory_order_relaxed)) {
            why = drain(c, asm_, s);
            publish(s, seen);
            if (why == wsheads::Why::None) why = s.onTick(monoSec());
            if (why == wsheads::Why::None) waitData(c, POLL_MS);
        }
    }
    g_live.store(false, std::memory_order_relaxed);
    curl_easy_cleanup(c);
    if (why != wsheads::Why::None) {
        std::cerr << "[WS] " << host << ": " << wsheads::whyText(why)
                  << (s.note().empty() ? "" : " — " + s.note()) << ", блоков за сессию " << s.blocks() << std::endl;
    }
    return s.blocks();
}

void loop() {
    int fails = 0;
    size_t next = 0;
    while (!g_stop.load(std::memory_order_relaxed)) {
        const auto [url, n] = [&] {
            const std::lock_guard<std::mutex> l(g_mu);
            return std::pair{g_urls[next % g_urls.size()], g_urls.size()};
        }();
        const size_t idx = next % n;
        fails = wsheads::failsAfter(fails, session(url, idx));
        next = idx + 1;
        const int wait = wsheads::waitSec(fails, n);
        for (int i = 0; i < wait * 1000 / POLL_MS && !g_stop.load(std::memory_order_relaxed); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(POLL_MS));
    }
}

}  // namespace

void startWsBsc() {
    if (g_thread.joinable()) return;
    const char* env = std::getenv("WHALE_WS_URL");  // NOLINT(concurrency-mt-unsafe): окружение не меняется
    if (env != nullptr && *env == '\0') {
        std::cout << "[WS] выключено (WHALE_WS_URL пуст)" << std::endl;
        return;
    }
    const wsheads::UrlList list = wsheads::parseUrls(env != nullptr ? std::string_view(env) : wsheads::DEFAULT_URLS);
    if (list.dropped > 0) std::cerr << "[WS] отброшено адресов: " << list.dropped << " (только wss://, без повторов, до 8)" << std::endl;
    if (list.ok.empty()) {
        std::cerr << "[WS] выключено: в WHALE_WS_URL нет годного адреса" << std::endl;
        return;
    }
    {
        const std::lock_guard<std::mutex> l(g_mu);
        g_urls = list.ok;
        g_active = SIZE_MAX;
    }
    std::cout << "[WS] узлов: " << list.ok.size() << ":";
    for (const auto& u : list.ok) std::cout << " " << wsheads::hostOf(u);
    std::cout << std::endl;
    g_stop.store(false, std::memory_order_relaxed);
    g_thread = std::thread(loop);
}

void stopWsBsc() {
    g_stop.store(true, std::memory_order_relaxed);
    if (g_thread.joinable()) g_thread.join();
    g_live.store(false, std::memory_order_relaxed);
}

bool wsHeadsOk() {
    return g_live.load(std::memory_order_relaxed) &&
           monoSec() - g_freshAt.load(std::memory_order_relaxed) <= wsheads::STALE_SEC;
}

int64_t wsHeadsLatest() { return g_head.load(std::memory_order_relaxed); }

std::string wsHeadsActiveLabel() {
    const std::lock_guard<std::mutex> l(g_mu);
    return g_active < g_urls.size() ? wsheads::hostOf(g_urls[g_active]) : "—";
}
