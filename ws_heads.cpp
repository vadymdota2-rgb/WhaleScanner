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
#include <exception>
#include <iostream>
#include <memory>
#include <mutex>
#include <span>
#include <stdexcept>  // std::runtime_error — в сборке живой проверки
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
std::atomic<bool> g_live{false};       // сессия идёт, и от узла уже пришёл свежий блок
std::atomic<bool> g_stop{false};

std::mutex g_mu;                       // список узлов, номер нынешнего, последний отказ
std::vector<std::string> g_urls;
size_t g_active = SIZE_MAX;
std::string g_lastFail;                // «узел: причина» — для /stats (пусто — отказов не было)
int64_t g_lastFailAt;                  // mono; пишется вместе с g_lastFail

wsheads::LogGate g_gate;               // только поток модуля

std::mutex g_threadMu;                 // запуск и остановка потока — по одному (и из обработчика выхода)
std::thread g_thread;

// Строка журнала — одной записью: потоков в боте много, и строка, собранная
// из нескольких «<<», могла бы перемешаться с чужой.
void say(std::ostream& out, std::string line) {
    line += '\n';
    out.write(line.data(), static_cast<std::streamsize>(line.size()));
    out.flush();
}

// Настенные секунды UTC — только чтобы сравнить с меткой времени блока.
int64_t wallSec() { return int64_t{time(nullptr)}; }
// Монотонные секунды — для сроков и пауз: перевод часов сервера (NTP,
// перенос машины) их не сдвигает.
int64_t monoSec() {
    return std::chrono::duration_cast<std::chrono::seconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

#ifdef WS_HEADS_TEST
// Только в сборке живой проверки: WS_HEADS_TEST_FAULT=session — первая
// сессия с блоком бросает исключение; =thread — поток «не создаётся»;
// =setopt — libcurl «не принимает» настройку в первой сессии.
// В боте этого кода нет.
bool testFault(std::string_view where) {
    static std::atomic<bool> once{false};
    const char* f = std::getenv("WS_HEADS_TEST_FAULT");  // NOLINT(concurrency-mt-unsafe)
    return f != nullptr && where == f && !once.exchange(true);
}

// Текст сбоя — с переводом строки (в журнал он не должен её внести) и
// длиннее FAULT_MAX кириллицей (обрезка — по границе буквы).
std::string testFaultText() {
    std::string m = "сбой для проверки\nподделка";
    while (m.size() < 800) m += "я";
    return m;
}
#endif

// Пойманное исключение — в журнал: «[WS] <prefix>: <текст> — <tail>». Без
// выделения памяти (в обработчике сбоя её может не быть) и без управляющих
// знаков. Вызывать только внутри catch.
void logFault(const char* prefix, const char* tail) noexcept {
    const char* what = "не std::exception";
    try {
        throw;
    } catch (const std::exception& e) {
        what = e.what();
    } catch (...) {  // NOLINT(bugprone-empty-catch): текст уже задан выше
    }
    // Строка — в буфер на стеке и одной записью (без выделения памяти).
    std::array<char, 512> line{};
    size_t n = 0;
    const auto add = [&](std::string_view part, size_t max) {
        n += wsheads::clip(std::span<char>(line).first(line.size() - 1).subspan(n), part, max);
    };
    add("[WS] ", SIZE_MAX);
    add(prefix, SIZE_MAX);
    add(": ", SIZE_MAX);
    add(what, wsheads::FAULT_MAX);
    add(" — ", SIZE_MAX);
    add(tail, SIZE_MAX);
    line[n++] = '\n';
    std::cerr.write(line.data(), static_cast<std::streamsize>(n));
    std::cerr.flush();
}

// Строка журнала о узле — через g_gate: тот же узел и тот же вид причины
// (kind — только наши слова) — не чаще раза в 10 минут, с числом случаев;
// failure — ещё и последний отказ для /stats. Текст узла в what в ключ не входит: узел,
// отвечающий каждый раз по-новому, иначе писал бы строку при каждой попытке.
void note(std::ostream& out, const std::string& host, const std::string& kind, const std::string& what, bool failure) {
    if (failure) {
        const std::lock_guard<std::mutex> l(g_mu);
        g_lastFail = host + ": " + what;
        g_lastFailAt = monoSec();
    }
    const uint64_t times = g_gate.admit(host + '\n' + kind, monoSec());
    if (times != 0) say(out, wsheads::logLine(host, what, times));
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
// потока сроки (молчание, нет блоков) и остановку. Каждый кусок — в меру
// потока (Session::traffic): поток без меры — другой узел.
wsheads::Why drain(CURL* c, wsheads::Assembler& asm_, wsheads::Session& s) {
    std::array<char, size_t{16} << 10U> buf{};  // 16 КБ за раз
    for (int i = 0; i < wsheads::DRAIN_MAX; ++i) {
        size_t n = 0;
        const curl_ws_frame* meta = nullptr;
        const CURLcode rc = curl_ws_recv(c, buf.data(), buf.size(), &n, &meta);
        if (rc == CURLE_AGAIN) return wsheads::Why::None;
        if (rc != CURLE_OK || meta == nullptr || (meta->flags & CURLWS_CLOSE) != 0) return wsheads::Why::Closed;
        if (const auto why = s.traffic(n, monoSec()); why != wsheads::Why::None) return why;
        // Двоичное и служебное (PING, PONG) сборщик пропускает: text у них ложно.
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

// Свежие блоки сессии — наружу, для main.cpp. Первые блоки сессии — одной
// строкой в журнал: по нему видно, что блоки идут (дальше они не пишутся).
void publish(const wsheads::Session& s, uint64_t& seen, const std::string& host) {
    if (s.blocks() == seen) return;
    const bool first = seen == 0;
    seen = s.blocks();
    const int64_t now = monoSec();
    if (s.top() > g_head.load(std::memory_order_relaxed)) {
        g_head.store(s.top(), std::memory_order_relaxed);
        g_headAt.store(now, std::memory_order_relaxed);
    }
    g_freshAt.store(now, std::memory_order_relaxed);
    g_live.store(true, std::memory_order_relaxed);
    if (first) note(std::cout, host, "блоки идут", "блоки идут, лучший № " + std::to_string(s.top()), false);
}

// Соединение закрывается и «живого узла» нет при любом выходе из сессии —
// и при исключении посреди неё.
using Handle = std::unique_ptr<CURL, decltype(&curl_easy_cleanup)>;
// Уходя с узла (любая причина, и остановка бота), — кадр закрытия с кодом
// 1000, как велит RFC 6455; ответа не ждём, отказ отправки не важен.
class Bye {
public:
    explicit Bye(CURL* h) : c_(h) {}
    Bye(const Bye&) = delete;
    Bye& operator=(const Bye&) = delete;
    Bye(Bye&&) = delete;
    Bye& operator=(Bye&&) = delete;
    ~Bye() {
        size_t sent = 0;
        curl_ws_send(c_, "\x03\xe8", 2, &sent, 0, CURLWS_CLOSE);
    }

private:
    CURL* c_;
};
struct NotLive {
    NotLive() = default;
    NotLive(const NotLive&) = delete;
    NotLive& operator=(const NotLive&) = delete;
    NotLive(NotLive&&) = delete;
    NotLive& operator=(NotLive&&) = delete;
    ~NotLive() { g_live.store(false, std::memory_order_relaxed); }
};

// Одна сессия с узлом; ответ — сколько свежих блоков за неё пришло.
uint64_t session(const std::string& url, size_t idx) {
    const std::string host = wsheads::hostOf(url);
    const Handle h(curl_easy_init(), curl_easy_cleanup);
    CURL* c = h.get();
    // Каждая настройка должна быть принята: без одной из них (libcurl без
    // нужной возможности, нет памяти под соединение — тогда c пусто и всё
    // отвечает «плохой аргумент») соединение было бы другим, чем задумано, —
    // лучше никакого.
    int refused = 0;
    refused += curl_easy_setopt(c, CURLOPT_URL, url.c_str()) != CURLE_OK;
    refused += curl_easy_setopt(c, CURLOPT_CONNECT_ONLY, 2L) != CURLE_OK;      // 2 — WebSocket: рукопожатие делает libcurl
    refused += curl_easy_setopt(c, CURLOPT_PROTOCOLS_STR, "wss") != CURLE_OK;  // только шифрованный WebSocket (перенаправлений libcurl и так не делает)
    // В режиме CONNECT_ONLY предел действует только на curl_easy_perform (TCP,
    // TLS и ответ узла на переход к WebSocket): идущую сессию он не обрывает.
    // Без него узел, принявший TLS и молчащий на переход, держал бы поток вечно.
    refused += curl_easy_setopt(c, CURLOPT_TIMEOUT, HANDSHAKE_SEC) != CURLE_OK;
    refused += curl_easy_setopt(c, CURLOPT_NOSIGNAL, 1L) != CURLE_OK;
    refused += curl_easy_setopt(c, CURLOPT_SSL_VERIFYPEER, 1L) != CURLE_OK;
    refused += curl_easy_setopt(c, CURLOPT_SSL_VERIFYHOST, 2L) != CURLE_OK;
    refused += curl_easy_setopt(c, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) != CURLE_OK;  // не ниже TLS 1.2
    refused += curl_easy_setopt(c, CURLOPT_NOPROGRESS, 0L) != CURLE_OK;
    refused += curl_easy_setopt(c, CURLOPT_XFERINFOFUNCTION, onProgress) != CURLE_OK;
#ifdef WS_HEADS_TEST
    // Только в сборке живой проверки (tests/ws_heads_live_test.py): свой
    // корневой сертификат узла-обманщика на 127.0.0.1. В боте этой строки нет.
    if (const char* ca = std::getenv("WS_HEADS_TEST_CA")) refused += curl_easy_setopt(c, CURLOPT_CAINFO, ca) != CURLE_OK;  // NOLINT(concurrency-mt-unsafe)
    if (testFault("setopt")) ++refused;
#endif
    if (refused != 0) {
        note(std::cerr, host, "настройка не принята", "libcurl не принял настроек соединения: " + std::to_string(refused), true);
        return 0;
    }
    const CURLcode rc = curl_easy_perform(c);
    if (rc != CURLE_OK) {
        // Соединение прервала остановка бота — это не отказ узла.
        if (!g_stop.load(std::memory_order_relaxed)) {
            const std::string what = std::string("нет соединения — ") + curl_easy_strerror(rc);  // текст libcurl, не узла
            note(std::cerr, host, what, what, true);
        }
        return 0;
    }
    const Bye bye(c);
    {
        const std::lock_guard<std::mutex> l(g_mu);
        g_active = idx;
    }
    const NotLive guard;
    wsheads::Session s(monoSec(), g_head.load(std::memory_order_relaxed), g_headAt.load(std::memory_order_relaxed));
    wsheads::Assembler asm_;
    wsheads::Why why = wsheads::Why::Closed;
    uint64_t seen = 0;
    if (sendText(c, wsheads::ASK_CHAIN) && sendText(c, wsheads::ASK_SUB)) {
        note(std::cout, host, "соединено", "соединено, жду сеть и подписку", false);
        why = wsheads::Why::None;
        while (why == wsheads::Why::None && !g_stop.load(std::memory_order_relaxed)) {
            why = drain(c, asm_, s);
            publish(s, seen, host);
#ifdef WS_HEADS_TEST
            if (s.blocks() > 0 && testFault("session")) throw std::runtime_error(testFaultText());
#endif
            if (why == wsheads::Why::None) why = s.onTick(monoSec());
            if (why == wsheads::Why::None) waitData(c, POLL_MS);
        }
    }
    if (why != wsheads::Why::None) {
        const std::string reason = wsheads::whyText(why);
        const char* had = s.blocks() > 0 ? ", блоки были" : ", блоков не было";
        note(std::cerr, host, reason + had, reason + (s.note().empty() ? "" : " — " + s.note()) + had, true);
    }
    return s.blocks();
}

// Поток модуля. Никакой сбой внутри (нехватка памяти, исключение
// библиотеки) не выходит наружу: иначе std::terminate уронил бы весь бот —
// алерты и оплату. Сбой — неудачная сессия: пауза и следующий узел.
void loop() {
    int fails = 0;
    size_t next = 0;
    size_t n = 1;
    while (!g_stop.load(std::memory_order_relaxed)) {
        uint64_t blocks = 0;
        try {
            const auto [url, count] = [&] {
                const std::lock_guard<std::mutex> l(g_mu);
                return std::pair{g_urls[next % g_urls.size()], g_urls.size()};
            }();
            n = count;
            blocks = session(url, next % n);
        } catch (...) {
            logFault("сбой в сессии", "дальше по кругу");
        }
        fails = wsheads::failsAfter(fails, blocks);
        next = next % n + 1;
        const int wait = wsheads::waitSec(fails, n);
        for (int i = 0; i < wait * 1000 / POLL_MS && !g_stop.load(std::memory_order_relaxed); ++i)
            std::this_thread::sleep_for(std::chrono::milliseconds(POLL_MS));
    }
}

void stopThread() {
    const std::lock_guard<std::mutex> one(g_threadMu);
    g_stop.store(true, std::memory_order_relaxed);
    if (g_thread.joinable()) g_thread.join();
}

void startThread() {
    const std::lock_guard<std::mutex> one(g_threadMu);
    if (g_thread.joinable()) return;
    const char* env = std::getenv("WHALE_WS_URL");  // NOLINT(concurrency-mt-unsafe): окружение не меняется
    if (env != nullptr && *env == '\0') {
        say(std::cout, "[WS] выключено (WHALE_WS_URL пуст)");
        return;
    }
    const wsheads::UrlList list = wsheads::parseUrls(env != nullptr ? std::string_view(env) : wsheads::DEFAULT_URLS);
    if (list.dropped > 0) say(std::cerr, "[WS] отброшено адресов: " + std::to_string(list.dropped) + " (только wss://, без повторов, до 8)");
    if (list.ok.empty()) {
        say(std::cerr, "[WS] выключено: в WHALE_WS_URL нет годного адреса");
        return;
    }
    {
        const std::lock_guard<std::mutex> l(g_mu);
        g_urls = list.ok;
        g_active = SIZE_MAX;
    }
    std::string nodes = "[WS] узлов: " + std::to_string(list.ok.size()) + ":";
    for (const auto& u : list.ok) nodes += " " + wsheads::hostOf(u);
    say(std::cout, nodes);
    // std::exit при живом потоке (в боте — не открылась база, нет токена):
    // сначала остановить поток. Иначе он работал бы дальше, пока рушатся
    // глобальные переменные, а разрушение работающего std::thread — это
    // std::terminate, падение вместо кода выхода. Обработчики atexit идут в
    // обратном порядке, а этот ставится после curl_global_init — поток
    // кончает работу до очистки OpenSSL.
    static const bool atExit = std::atexit(stopThread) == 0;
    if (!atExit) { say(std::cerr, "[WS] выключено: не принят обработчик выхода (atexit)"); return; }
    g_stop.store(false, std::memory_order_relaxed);
#ifdef WS_HEADS_TEST
    if (testFault("thread")) throw "проверка";  // и не std::exception: чужой код может бросить что угодно
#endif
    g_thread = std::thread(loop);
}

}  // namespace

// Не запустился поток (нет памяти, предел потоков) — бот живёт дальше и
// берёт номер блока по HTTP.
void startWsBsc() noexcept {
    try {
        startThread();
    } catch (...) {
        logFault("поток не запущен", "номер блока по HTTP");
    }
}

// «Живого узла» после остановки нет: его снимает страж сессии (NotLive).
void stopWsBsc() { stopThread(); }

bool wsHeadsOk() noexcept {
    return g_live.load(std::memory_order_relaxed) &&
           monoSec() - g_freshAt.load(std::memory_order_relaxed) <= wsheads::STALE_SEC;
}

int64_t wsHeadsLatest() noexcept { return g_head.load(std::memory_order_relaxed); }

std::string wsHeadsActiveLabel() {
    const std::lock_guard<std::mutex> l(g_mu);
    return g_active < g_urls.size() ? wsheads::hostOf(g_urls[g_active]) : "—";
}

std::string wsHeadsLastFailure() {
    const std::lock_guard<std::mutex> l(g_mu);
    if (g_lastFail.empty()) return "";
    return g_lastFail + " (" + std::to_string(monoSec() - g_lastFailAt) + " с назад)";
}
