// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
#pragma once

/*
 * Номер свежего блока BSC по WebSocket (подписка newHeads) — правила без
 * сети, потоков и часов: время приходит параметром. Здесь решается, верить
 * ли узлу: та ли сеть, подтверждена ли подписка, не отстал ли узел, не
 * прислал ли он невозможный номер, пора ли переходить на другой узел и
 * сколько ждать. ws_heads.cpp только держит соединение (libcurl) и передаёт
 * сюда то, что пришло.
 *
 * Проверки — tests/ws_heads_test.cpp (примеры и свойства на случайных
 * входах), tests/fuzz/ws_heads_fuzz.cpp (libFuzzer), живой узел-обманщик —
 * tests/ws_heads_live_test.py. Устройство модуля — docs/ws-heads.md.
 */

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>
#include "json.hpp"
#include "premium_logic.h"  // logSafe: строка узла — в журнал без управляющих знаков

namespace wsheads {

// Узлы по умолчанию. Условия обоих разрешают такую работу (проверено
// 31.12.2026): PublicNode — «scripts, bots… for development and production
// purposes», без ключа и без разрешения; BlockMachine — бесплатный тариф для
// «light production use» (одно соединение — лёгкая нагрузка). OnFinality
// убран: его условия запрещают коммерческое использование без письменного
// согласия, а публичный адрес отвечал «Too Many Requests».
inline constexpr std::string_view DEFAULT_URLS = "wss://bsc-rpc.publicnode.com,wss://rpc-bsc.blockmachine.io";

inline constexpr int64_t CHAIN_BSC = 56;      // eth_chainId BNB Smart Chain
inline constexpr int64_t HELLO_SEC = 5;       // сеть и подписка не подтверждены за столько — другой узел
inline constexpr int64_t STALE_SEC = 15;      // нового блока нет дольше — узел замолчал (блок BSC — меньше секунды)
// Блок старше по своей метке времени — узел отстал от сети, другой узел.
// Здоровый узел отстаёт на десятки миллисекунд, блок — 0,45 с; при пределе
// 60 с узел, отстающий на полминуты, считался живым, и алерты шли на
// полминуты позже, чем по HTTP (ревизия 01.01.2027). Часы сервера сбились
// больше чем на LAG_SEC — WebSocket не верит узлам, бот идёт по HTTP.
inline constexpr int64_t LAG_SEC = 10;
inline constexpr int64_t FUTURE_SEC = 120;    // метка блока впереди часов сервера — не верим
inline constexpr int64_t JUMP_BASE = 1000;    // номер впереди лучшего известного больше чем на столько…
// …плюс JUMP_PER_SEC блоков на каждую прошедшую секунду — порча. В сети
// сейчас ~2,2 блока в секунду (блок 0,45 с), и BSC уже ускорялся (3 → 1,5 →
// 0,75 → 0,45 с). Запас — до блоков по 20 мс: при пределе ниже скорости сети
// после долгого перерыва честные блоки отвергались бы навсегда (лучший номер
// больше не обновился бы), а слишком большой номер вреда не делает — блок
// всё равно качается по HTTP (ревизия 01.01.2027).
inline constexpr int64_t JUMP_PER_SEC = 50;
inline constexpr size_t MAX_MESSAGE = size_t{256} * 1024;  // сообщение узла больше — порча (заголовок блока — ~2,4 КБ)
inline constexpr size_t MAX_URLS = 8;
inline constexpr size_t MAX_URL = 512;
inline constexpr size_t MAX_SUB_ID = 128;     // номер подписки длиннее — не номер
inline constexpr int WAIT_MAX_SEC = 30;
inline constexpr int DRAIN_MAX = 256;         // кусков кадров за один разбор: потом — сроки и остановка
// Поток без меры — атака или поломка узла: в сети — 2–3 заголовка в секунду
// (~7 КБ/с). Больше FLOOD_CHUNKS кусков кадров или FLOOD_BYTES байт за одну
// секунду (любых: текст, двоичные, служебные) — другой узел. Иначе узел, что
// шлёт настоящие блоки вперемешку с мусором, держал бы ядро процессора без конца.
inline constexpr int64_t FLOOD_CHUNKS = 500;
inline constexpr int64_t FLOOD_BYTES = int64_t{1} << 20;

// При входе узлу — два запроса сразу: какая сеть и подписка на блоки.
// Ответы приходят в любом порядке: узнаём их по номеру запроса.
inline constexpr int ID_CHAIN = 1;
inline constexpr int ID_SUB = 2;
inline constexpr std::string_view ASK_CHAIN = R"({"jsonrpc":"2.0","id":1,"method":"eth_chainId","params":[]})";
inline constexpr std::string_view ASK_SUB = R"({"jsonrpc":"2.0","id":2,"method":"eth_subscribe","params":["newHeads"]})";

// Число JSON-RPC «0x…»: только с приставкой, до 15 шестнадцатеричных знаков
// (меньше 2^60 — без переполнения и без отрицательных).
[[nodiscard]] inline std::optional<int64_t> hexNum(std::string_view s) {
    if (s.size() < 3 || s.size() > 17 || s[0] != '0' || (s[1] != 'x' && s[1] != 'X')) return std::nullopt;
    int64_t v = 0;
    for (const char c : s.substr(2)) {
        const char l = static_cast<char>(c | 0x20);  // A–F → a–f; цифры не меняются
        if (c >= '0' && c <= '9') v = v * 16 + (c - '0');
        else if (l >= 'a' && l <= 'f') v = v * 16 + (l - 'a' + 10);
        else return std::nullopt;
    }
    return v;
}

// Имя узла для журнала и /stats — только адрес сервера: в пути и параметрах
// у платных узлов бывает ключ, его в журнал не пишем.
[[nodiscard]] inline std::string hostOf(std::string_view url) {
    constexpr std::string_view scheme = "wss://";
    if (url.substr(0, scheme.size()) != scheme) return "?";
    url.remove_prefix(scheme.size());
    const size_t end = url.find_first_of("/?#");
    return std::string(url.substr(0, end));
}

// Адрес узла годится: только wss:// (без шифрования — нельзя), адрес
// сервера — буквы, цифры, точка, дефис и порт; дальше — видимые знаки
// ASCII без пробелов и кавычек.
[[nodiscard]] inline bool urlOk(std::string_view url) {
    const std::string host = hostOf(url);
    if (url.size() > MAX_URL || host == "?" || host.empty() || host.front() == ':' || host.back() == ':') return false;
    bool port = false;
    for (const char c : host) {
        const bool name = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '.' || c == '-';
        const bool digit = c >= '0' && c <= '9';
        if (c == ':' && !port) port = true;
        else if (port ? !digit : !(name || digit)) return false;
    }
    return std::ranges::none_of(url, [](char c) {
        const auto u = static_cast<unsigned char>(c);
        return u <= 0x20U || u >= 0x7FU || c == '"' || c == '\\';
    });
}

struct UrlList {
    std::vector<std::string> ok;
    size_t dropped = 0;  // негодных, повторов и лишних — сколько (в журнал — только число)
};

// Список из WHALE_WS_URL: через запятую, точку с запятой или пробелы.
[[nodiscard]] inline UrlList parseUrls(std::string_view s) {
    UrlList out;
    size_t i = 0;
    while (i < s.size()) {
        const size_t j = std::min(s.find_first_of(",; \t\r\n", i), s.size());
        const std::string_view u = s.substr(i, j - i);
        i = j + 1;
        if (u.empty()) continue;
        const bool fresh = std::find(out.ok.begin(), out.ok.end(), u) == out.ok.end();
        if (urlOk(u) && fresh && out.ok.size() < MAX_URLS) out.ok.emplace_back(u);
        else ++out.dropped;
    }
    return out;
}

// Неудач подряд после сессии: был хоть один свежий блок — счёт с нуля.
[[nodiscard]] inline int failsAfter(int fails, uint64_t blocks) { return blocks > 0 ? 0 : fails + 1; }

// Пауза перед следующей попыткой. fails — неудачных сессий подряд (без
// единого принятого блока), n — узлов. Первый круг по узлам — через
// секунду, дальше 2, 4, 8, 16, 30 с за каждый целый неудачный круг: узел,
// который отвечает «слишком много запросов», не долбим каждую секунду.
[[nodiscard]] inline int waitSec(int fails, size_t n) {
    if (fails <= 0 || n == 0) return 1;
    const size_t rounds = static_cast<size_t>(fails) / n;
    return rounds >= 5 ? WAIT_MAX_SEC : 1 << rounds;
}

// Одна и та же строка журнала (узел и причина) — не чаще раза в
// LOG_EVERY_SEC (mono): при многодневном отказе узла журнал не растёт на
// тысячи одинаковых строк. admit — сколько раз случилось с прошлой записи
// (вместе с этим), если пора писать; 0 — промолчать. Ключей — не больше
// LOG_KEYS (старые забываются: худшее — лишняя строка).
inline constexpr int64_t LOG_EVERY_SEC = 600;
inline constexpr size_t LOG_KEYS = 64;
class LogGate {
public:
    [[nodiscard]] uint64_t admit(std::string_view key, int64_t mono) {
        for (auto& e : items_) {
            if (e.key != key) continue;
            ++e.count;
            if (mono - e.at < LOG_EVERY_SEC) return 0;
            e.at = mono;
            const uint64_t c = e.count;
            e.count = 0;
            return c;
        }
        if (items_.size() >= LOG_KEYS) items_.erase(items_.begin());
        items_.push_back({std::string(key), mono, 0});
        return 1;
    }

private:
    struct Item {
        std::string key;
        int64_t at;
        uint64_t count;  // случаев после последней записи
    };
    std::vector<Item> items_;
};

// Строка журнала о узле: «[WS] узел: что», а если с прошлой записи это
// случилось не один раз — и число случаев.
[[nodiscard]] inline std::string logLine(std::string_view host, std::string_view what, uint64_t times) {
    std::string out = "[WS] " + std::string(host) + ": " + std::string(what);
    if (times > 1) out += " (случаев с прошлой записи: " + std::to_string(times) + ")";
    return out;
}

// Текст сбоя — в журнал так же, как logSafe(s, max) (управляющие знаки —
// пробелом, обрезка по границе знака UTF-8 и «…»), но в готовый буфер и без
// выделения памяти: сбоем может быть и сама нехватка памяти. max урезается,
// чтобы с «…» влезть в dst; вернуть — сколько байт записано.
inline constexpr size_t FAULT_MAX = 300;
[[nodiscard]] inline size_t clip(std::span<char> dst, std::string_view s, size_t max) noexcept {
    constexpr std::string_view MORE = "…";
    if (dst.size() < MORE.size()) return 0;
    max = std::min(max, dst.size() - MORE.size());
    const bool cut = s.size() > max;
    size_t n = cut ? max : s.size();
    while (cut && n > 0 && (static_cast<unsigned char>(s[n]) & 0xC0U) == 0x80U) --n;
    for (size_t i = 0; i < n; ++i) {
        const auto c = static_cast<unsigned char>(s[i]);
        dst[i] = c < 0x20U || c == 0x7FU ? ' ' : s[i];
    }
    if (!cut) return n;
    std::copy(MORE.begin(), MORE.end(), dst.begin() + static_cast<std::ptrdiff_t>(n));
    return n + MORE.size();
}

// Кадр WebSocket → сообщение. libcurl отдаёт кадр кусками: text — вид
// сообщения (он есть в каждом кадре и куске сообщения), cont — после этого
// кадра сообщение продолжится, left — байт этого кадра ещё впереди.
// Сообщение кончилось, когда кадр дочитан и продолжения нет. Двоичных
// сообщений узел newHeads не шлёт — пропускаем целиком.
class Assembler {
public:
    enum class Out : uint8_t { None, Message, TooBig };

    [[nodiscard]] Out feed(bool text, bool cont, uint64_t left, std::string_view part) {
        if (!text) return Out::None;
        if (buf_.size() + part.size() > MAX_MESSAGE) {
            buf_.clear();
            return Out::TooBig;
        }
        buf_.append(part);
        return left == 0 && !cont ? Out::Message : Out::None;
    }
    [[nodiscard]] std::string take() {
        std::string s;
        s.swap(buf_);
        return s;
    }

private:
    std::string buf_;
};

// Почему сессия кончилась (или None — продолжаем).
enum class Why : uint8_t { None, Rejected, WrongChain, Silent, Stale, Lagging, Future, Jump, TooBig, Flood, Closed };

inline constexpr auto WHY_TEXT = std::to_array<const char*>({
    "", "узел отказал", "не та сеть", "не подтвердил сеть и подписку", "нет новых блоков",
    "узел отстал", "блок из будущего", "невозможный номер блока", "слишком большое сообщение", "поток без меры",
    "соединение закрыто"});
[[nodiscard]] inline const char* whyText(Why w) { return WHY_TEXT[static_cast<size_t>(w)]; }

// Одна сессия с узлом. Время — двух видов: mono — монотонные секунды
// (паузы и сроки: перевод часов сервера их не сдвигает), wall — настенные
// секунды UTC (только чтобы сравнить с меткой времени блока). top/topAt —
// лучший известный номер блока и когда (mono) он пришёл, с прошлых сессий:
// невозможный скачок номера считается от него.
class Session {
public:
    Session(int64_t mono, int64_t top, int64_t topAt) : start_(mono), top_(top), topAt_(topAt), aliveAt_(mono), second_(mono) {}

    // Сообщение узла. Разбор — без исключений: мусор пропускается.
    [[nodiscard]] Why onMessage(std::string_view msg, int64_t wall, int64_t mono) {
        const auto j = nlohmann::json::parse(msg, nullptr, false);
        if (!j.is_object()) return Why::None;
        if (const auto e = j.find("error"); e != j.end() && !e->is_null()) {
            const auto m = e->is_object() ? e->find("message") : e->end();
            note_ = m != e->end() && m->is_string() ? premium::logSafe(m->get<std::string>(), 160) : "без текста";
            return Why::Rejected;
        }
        const auto id = j.find("id");
        const auto res = j.find("result");
        if (id != j.end() && id->is_number_integer() && res != j.end()) return answer(id->get<int64_t>(), *res, mono);
        return notice(j, wall, mono);
    }

    // Каждый пришедший кусок кадра (любой): мера потока за текущую секунду (mono).
    [[nodiscard]] Why traffic(size_t bytes, int64_t mono) {
        if (mono != second_) {
            second_ = mono;
            chunks_ = 0;
            bytes_ = 0;
        }
        ++chunks_;
        const auto room = static_cast<size_t>(FLOOD_BYTES - bytes_);  // bytes_ не больше FLOOD_BYTES: прибавляем, только если влезает
        if (chunks_ > FLOOD_CHUNKS || bytes > room) return Why::Flood;
        bytes_ += static_cast<int64_t>(bytes);
        return Why::None;
    }

    // Проверка сроков — между сообщениями (mono).
    [[nodiscard]] Why onTick(int64_t mono) const {
        if (!ready()) return mono - start_ > HELLO_SEC ? Why::Silent : Why::None;
        return mono - aliveAt_ > STALE_SEC ? Why::Stale : Why::None;
    }

    [[nodiscard]] bool ready() const { return chainOk_ && !sub_.empty(); }
    [[nodiscard]] uint64_t blocks() const { return blocks_; }  // свежих блоков за сессию; больше нуля — сессия удалась
    [[nodiscard]] int64_t top() const { return top_; }
    [[nodiscard]] const std::string& note() const { return note_; }

private:
    Why answer(int64_t id, const nlohmann::json& res, int64_t mono) {
        if (id == ID_CHAIN) {
            const auto chain = res.is_string() ? hexNum(res.get<std::string>()) : std::nullopt;
            if (chain != CHAIN_BSC) {
                note_ = chain ? "сеть " + std::to_string(*chain) : "ответ без номера сети";
                return Why::WrongChain;
            }
            chainOk_ = true;
        } else if (id == ID_SUB) {
            const std::string s = res.is_string() ? res.get<std::string>() : "";
            if (s.empty() || s.size() > MAX_SUB_ID) {
                note_ = "ответ без номера подписки";
                return Why::Rejected;
            }
            sub_ = s;
        }
        if (ready() && !readyOnce_) {
            readyOnce_ = true;
            aliveAt_ = mono;  // с подтверждения — STALE_SEC на первый блок
        }
        return Why::None;
    }

    // Уведомление о блоке — только по нашей подписке и после подтверждения сети.
    Why notice(const nlohmann::json& j, int64_t wall, int64_t mono) {
        const auto m = j.find("method");
        const auto p = j.find("params");
        if (!ready() || m == j.end() || *m != "eth_subscription" || p == j.end() || !p->is_object()) return Why::None;
        const auto sub = p->find("subscription");
        const auto head = p->find("result");
        if (sub == p->end() || *sub != sub_ || head == p->end() || !head->is_object()) return Why::None;
        const auto num = field(*head, "number");
        const auto ts = field(*head, "timestamp");
        if (!num || !ts || *num <= 0) return Why::None;
        // На сколько — в журнал: оба узла «отстают» на одно и то же — значит,
        // сбились часы сервера, а не узлы.
        if (*ts > wall + FUTURE_SEC) {
            note_ = "впереди часов сервера на " + std::to_string(*ts - wall) + " с";
            return Why::Future;
        }
        if (wall - *ts > LAG_SEC) {
            note_ = "на " + std::to_string(wall - *ts) + " с";
            return Why::Lagging;
        }
        if (top_ > 0 && *num > top_ + JUMP_BASE + JUMP_PER_SEC * std::max<int64_t>(0, mono - topAt_)) return Why::Jump;
        ++blocks_;
        aliveAt_ = mono;
        if (*num > top_) {
            top_ = *num;
            topAt_ = mono;
        }
        return Why::None;
    }

    static std::optional<int64_t> field(const nlohmann::json& o, const char* k) {
        const auto f = o.find(k);
        return f != o.end() && f->is_string() ? hexNum(f->get<std::string>()) : std::nullopt;
    }

    int64_t start_;
    int64_t top_;
    int64_t topAt_;           // mono
    int64_t aliveAt_;         // mono: подтверждение подписки или последний свежий блок
    bool readyOnce_ = false;
    uint64_t blocks_ = 0;
    int64_t second_;          // секунда (mono), за которую считается поток; с начала сессии
    int64_t chunks_ = 0;
    int64_t bytes_ = 0;
    bool chainOk_ = false;
    std::string sub_;
    std::string note_;
};

}  // namespace wsheads
