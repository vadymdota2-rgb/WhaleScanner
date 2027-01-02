// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
// Правила ws_heads_logic.h без сети (tests/run.sh): разбор чисел и адресов,
// сборка сообщений из кадров, сессия с узлом по шагам и часам, паузы между
// попытками — примерами на каждой границе и тысячами случайных входов.
//
// Ошибка здесь стоит дорого в обе стороны: поверили узлу зря — бот
// сканирует несуществующие или устаревшие блоки; не поверили живому — бот
// зря спрашивает номер по HTTP.
#include <array>
#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <random>
#include <string>
#include <vector>
#include "../ws_heads_logic.h"

using namespace wsheads;

static int g_fail = 0;
#define CHECK(cond) do { if (!(cond)) { ++g_fail; std::cerr << __FILE__ << ":" << __LINE__ << ": " #cond << std::endl; } } while (0)

static std::string hex(int64_t v) {
    static const char* d = "0123456789abcdef";
    if (v == 0) return "0x0";
    std::string s;
    for (; v > 0; v /= 16) s.insert(s.begin(), d[v % 16]);
    return "0x" + s;
}

static std::string head(const std::string& sub, int64_t num, int64_t ts) {
    return R"({"jsonrpc":"2.0","method":"eth_subscription","params":{"subscription":")" + sub +
           R"(","result":{"number":")" + hex(num) + R"(","timestamp":")" + hex(ts) + R"(","hash":"0xab"}}})";
}

// Сессия после обоих подтверждений (сеть 56, подписка «0xs1») в момент t.
static Session ready(int64_t t, int64_t top = 0, int64_t topAt = 0) {
    Session s(t, top, topAt);
    CHECK(s.onMessage(R"({"jsonrpc":"2.0","id":2,"result":"0xs1"})", t, t) == Why::None);
    CHECK(!s.ready());
    CHECK(s.onMessage(R"({"jsonrpc":"2.0","id":1,"result":"0x38"})", t, t) == Why::None);
    CHECK(s.ready());
    return s;
}

// Пределы — те, что записаны в docs/ws-heads.md: тесты ниже берут их по
// имени, а здесь сверяются сами числа.
static void limits() {
    CHECK(FAULT_MAX == 300);
    CHECK(CHAIN_BSC == 56);
    CHECK(HELLO_SEC == 5);
    CHECK(STALE_SEC == 15);
    CHECK(LAG_SEC == 10);
    CHECK(FUTURE_SEC == 120);
    CHECK(JUMP_BASE == 1000);
    CHECK(JUMP_PER_SEC == 50);
    CHECK(MAX_MESSAGE == 262144);
    CHECK(MAX_URLS == 8);
    CHECK(MAX_URL == 512);
    CHECK(MAX_SUB_ID == 128);
    CHECK(WAIT_MAX_SEC == 30);
    CHECK(DRAIN_MAX == 256);
    CHECK(FLOOD_CHUNKS == 500);
    CHECK(FLOOD_BYTES == 1048576);
    CHECK(LOG_EVERY_SEC == 600);
    CHECK(LOG_KEYS == 64);
    CHECK(ID_CHAIN == 1 && ID_SUB == 2);
    CHECK(ASK_CHAIN.find(R"("id":1,)") != std::string_view::npos && ASK_SUB.find(R"("id":2,)") != std::string_view::npos);
}

static void numbers() {
    CHECK(hexNum("0x0") == 0);
    CHECK(hexNum("0x38") == 56);
    CHECK(hexNum("0X1f") == 31);
    CHECK(hexNum("0xABCdef") == 0xabcdef);
    CHECK(hexNum("0xF") == 15 && hexNum("0xf") == 15 && hexNum("0x9") == 9 && hexNum("0xA") == 10 && hexNum("0xa") == 10);
    CHECK(hexNum("0x0000000000000a") == 10);
    CHECK(hexNum("0xfffffffffffffff") == (int64_t{1} << 60) - 1);  // 15 знаков — предел
    CHECK(!hexNum("0x1000000000000000"));                            // 16 — уже нет
    for (const char* bad : {"", "0", "0x", "38", "x38", "1x10", "0y10", "00x1", "0x-1", "0x 1", "0x1 ", "0xg", "0xG",
                            "0x/", "0x:", "0x@", "0x`", "0x1.5", "0xG", "0xg", "0x\x10", "0x\x80", "0x\xc6", "0xz"})
        CHECK(!hexNum(bad));
    std::mt19937_64 rng(7);
    for (int i = 0; i < 20000; ++i) {
        const auto v = static_cast<int64_t>(rng() >> 4U);  // меньше 2^60
        CHECK(hexNum(hex(v)) == v);
    }
}

static void urls() {
    CHECK(hostOf("wss://a.b/c?d") == "a.b");
    CHECK(hostOf("wss://h:443/x") == "h:443");
    CHECK(hostOf("wss://h?k=1") == "h");
    CHECK(hostOf("wss://h#f") == "h");
    CHECK(hostOf("wss://h") == "h");
    CHECK(hostOf("wss://") == "");
    CHECK(hostOf("ws://h") == "?");
    CHECK(hostOf("https://h") == "?");
    CHECK(hostOf("wss:/h") == "?");

    for (const char* good : {"wss://az.AZ-09", "wss://bsc-rpc.publicnode.com", "wss://rpc-bsc.blockmachine.io", "wss://H0.example:8443/ws/KEY?x=1&y=%20",
                             "wss://127.0.0.1:9/", "wss://a"})
        CHECK(urlOk(good));
    for (const char* bad : {"", "ws://h", "https://h", "wss://", "wss:///x", "wss://:443", "wss://h:", "wss://h:4a",
                            "wss://h:1:2", "wss://u@h", "wss://h_1", "wss://h~1", "wss://h{", "wss://h`", "wss://h[", "wss://h/ a", "wss://h/\"", "wss://h/\\", "wss://h/\x7f",
                            "wss://h/\x80", "wss://h/\t", "wss://h\n"})
        CHECK(!urlOk(bad));
    const std::string base = "wss://h/";
    CHECK(urlOk(base + std::string(MAX_URL - base.size(), 'a')));
    CHECK(!urlOk(base + std::string(MAX_URL - base.size() + 1, 'a')));

    const UrlList l = parseUrls(" wss://a,wss://b;wss://a\twss://c\nws://d,,  ;wss://e\r");
    CHECK((l.ok == std::vector<std::string>{"wss://a", "wss://b", "wss://c", "wss://e"}));
    CHECK(l.dropped == 2);  // повтор и ws://
    CHECK(parseUrls("").ok.empty() && parseUrls("").dropped == 0);
    CHECK(parseUrls(" , ;").ok.empty() && parseUrls(" , ;").dropped == 0);
    std::string many;
    for (int i = 0; i < 10; ++i) many += "wss://n" + std::to_string(i) + ",";
    const UrlList m = parseUrls(many);
    CHECK(m.ok.size() == MAX_URLS && m.dropped == 2 && m.ok.back() == "wss://n7");
    const UrlList def = parseUrls(DEFAULT_URLS);
    CHECK(def.ok.size() == 2 && def.dropped == 0);
    CHECK(hostOf(def.ok[0]) == "bsc-rpc.publicnode.com" && hostOf(def.ok[1]) == "rpc-bsc.blockmachine.io");
}

static void waits() {
    CHECK(failsAfter(3, 1) == 0);  // хоть один блок — удача
    CHECK(failsAfter(3, 0) == 4);
    CHECK(failsAfter(0, 0) == 1);
    CHECK(failsAfter(0, 7) == 0);
    CHECK(waitSec(0, 2) == 1);   // узел работал и замолчал — снова через секунду
    CHECK(waitSec(-1, 2) == 1);
    CHECK(waitSec(5, 0) == 1);
    CHECK(waitSec(1, 2) == 1);   // первый круг — по секунде
    CHECK(waitSec(2, 2) == 2);   // целый круг неудачный — 2 с
    CHECK(waitSec(3, 2) == 2);
    CHECK(waitSec(4, 2) == 4);
    CHECK(waitSec(6, 2) == 8);
    CHECK(waitSec(9, 2) == 16);
    CHECK(waitSec(10, 2) == WAIT_MAX_SEC);
    CHECK(waitSec(1, 1) == 2);
    CHECK(waitSec(4, 1) == 16);
    CHECK(waitSec(5, 1) == WAIT_MAX_SEC);
    CHECK(waitSec(1 << 30, 1) == WAIT_MAX_SEC);
    for (int f = 0; f < 200; ++f)
        for (size_t n = 1; n < 9; ++n) {
            CHECK(waitSec(f, n) >= 1 && waitSec(f, n) <= WAIT_MAX_SEC);
            CHECK(waitSec(f + 1, n) >= waitSec(f, n) || f == 0);  // с неудачами пауза не короче
        }
}

static void frames() {
    using O = Assembler::Out;
    Assembler a;
    CHECK(a.feed(true, false, 0, "{}") == O::Message && a.take() == "{}");
    CHECK(a.take().empty());
    // Кадр кусками (left > 0), потом сообщение из трёх кадров (cont).
    CHECK(a.feed(true, false, 3, "ab") == O::None);
    CHECK(a.feed(true, false, 0, "cde") == O::Message && a.take() == "abcde");
    CHECK(a.feed(true, true, 0, "1") == O::None);
    CHECK(a.feed(true, true, 0, "2") == O::None);
    CHECK(a.feed(true, false, 0, "3") == O::Message && a.take() == "123");
    // Двоичное сообщение — мимо, и следующее текстовое цело.
    CHECK(a.feed(false, true, 5, "xx") == O::None);
    CHECK(a.feed(false, false, 0, "yy") == O::None);
    CHECK(a.feed(true, false, 0, "ok") == O::Message && a.take() == "ok");
    // Предел: ровно MAX_MESSAGE — можно, на байт больше — порча.
    const std::string half(MAX_MESSAGE / 2, 'x');
    CHECK(a.feed(true, true, 0, half) == O::None);
    CHECK(a.feed(true, false, 0, half) == O::Message && a.take().size() == MAX_MESSAGE);
    CHECK(a.feed(true, true, 0, half) == O::None);
    CHECK(a.feed(true, false, 0, half + "y") == O::TooBig);
    CHECK(a.take().empty());
    CHECK(a.feed(true, false, 0, std::string(MAX_MESSAGE + 1, 'z')) == O::TooBig);
    CHECK(a.feed(true, false, 0, "") == O::Message && a.take().empty());
}

static void texts() {
    CHECK(std::string(whyText(Why::None)).empty());
    const std::vector<Why> all = {Why::Rejected, Why::WrongChain, Why::Silent, Why::Stale, Why::Lagging,
                                  Why::Future, Why::Jump, Why::TooBig, Why::Flood, Why::Closed};
    for (size_t i = 0; i < all.size(); ++i) {
        CHECK(!std::string(whyText(all[i])).empty());
        for (size_t k = 0; k < i; ++k) CHECK(std::string(whyText(all[i])) != whyText(all[k]));
    }
    CHECK(std::string(whyText(Why::Jump)) == "невозможный номер блока");
    CHECK(std::string(whyText(Why::Flood)) == "поток без меры");
    CHECK(std::string(whyText(Why::Closed)) == "соединение закрыто");
    CHECK(WHY_TEXT.size() == all.size() + 1);  // по строке на каждую причину и пустая для None
}

static void hello() {
    // Молчит — через HELLO_SEC другой узел; ровно HELLO_SEC — ещё ждём.
    Session s(100, 0, 0);
    CHECK(s.onTick(100 + HELLO_SEC) == Why::None);
    CHECK(s.onTick(101 + HELLO_SEC) == Why::Silent);
    // Подтвердил только сеть — тоже молчит.
    Session c(100, 0, 0);
    CHECK(c.onMessage(R"({"id":1,"result":"0x38"})", 100, 100) == Why::None);
    CHECK(!c.ready() && c.onTick(106) == Why::Silent);
    // Только подписку — тоже.
    Session u(100, 0, 0);
    CHECK(u.onMessage(R"({"id":2,"result":"0xs"})", 100, 100) == Why::None);
    CHECK(!u.ready() && u.onTick(106) == Why::Silent);
    // Не та сеть.
    Session w(0, 0, 0);
    CHECK(w.onMessage(R"({"id":1,"result":"0x1"})", 0, 0) == Why::WrongChain && w.note() == "сеть 1");
    Session w2(0, 0, 0);
    CHECK(w2.onMessage(R"({"id":1,"result":56})", 0, 0) == Why::WrongChain && w2.note() == "ответ без номера сети");
    Session w3(0, 0, 0);
    CHECK(w3.onMessage(R"({"id":1,"result":"0xzz"})", 0, 0) == Why::WrongChain);
    // Подписка без номера, с номером-объектом, со слишком длинным.
    for (const std::string& r : {std::string(R"("")"), std::string("{}"), std::string("7"),
                                 "\"" + std::string(MAX_SUB_ID + 1, 's') + "\""}) {
        Session x(0, 0, 0);
        CHECK(x.onMessage(R"({"id":2,"result":)" + r + "}", 0, 0) == Why::Rejected && x.note() == "ответ без номера подписки");
    }
    Session y(0, 0, 0);
    CHECK(y.onMessage(R"({"id":2,"result":")" + std::string(MAX_SUB_ID, 's') + "\"}", 0, 0) == Why::None);
    // Чужой номер запроса и номер строкой — мимо.
    Session z(0, 0, 0);
    CHECK(z.onMessage(R"({"id":3,"result":"0x38"})", 0, 0) == Why::None);
    CHECK(z.onMessage(R"({"id":"1","result":"0x38"})", 0, 0) == Why::None);
    CHECK(z.onMessage(R"({"id":1.0,"result":"0x38"})", 0, 0) == Why::None);
    CHECK(z.onMessage(R"({"id":1})", 0, 0) == Why::None);
    CHECK(!z.ready());
}

static void refusals() {
    Session s(0, 0, 0);
    CHECK(s.onMessage(R"({"id":2,"error":{"code":-32029,"message":"Too Many Requests"}})", 0, 0) == Why::Rejected);
    CHECK(s.note() == "Too Many Requests");
    Session t(0, 0, 0);
    CHECK(t.onMessage(R"({"error":"нет"})", 0, 0) == Why::Rejected && t.note() == "без текста");
    Session u(0, 0, 0);
    CHECK(u.onMessage(R"({"error":{"code":1}})", 0, 0) == Why::Rejected && u.note() == "без текста");
    Session v(0, 0, 0);
    CHECK(v.onMessage(R"({"error":{"message":7}})", 0, 0) == Why::Rejected && v.note() == "без текста");
    // Управляющие знаки — пробелом, длина — до 160 байт: в журнал не пролезет чужая строка.
    Session w(0, 0, 0);
    CHECK(w.onMessage(R"({"error":{"message":"a\nb\u001b[31m)" + std::string(300, 'x') + "\"}}", 0, 0) == Why::Rejected);
    CHECK(w.note().rfind("a b [31m", 0) == 0 && w.note().find('\n') == std::string::npos && w.note().size() <= 160 + 3);
    // «error»: null — не отказ (так пишут некоторые узлы в удачном ответе).
    Session n(0, 0, 0);
    CHECK(n.onMessage(R"({"id":1,"error":null,"result":"0x38"})", 0, 0) == Why::None);
    // Мусор — мимо, без исключений.
    for (const char* junk : {"", "x", "[]", "1", "\"s\"", "null", "{", R"({"id":1,"result":)", "\xff\xfe"})
        CHECK(n.onMessage(junk, 0, 0) == Why::None);
}

static void blocks() {
    const int64_t t = 1'800'000'000;
    Session s = ready(t);
    CHECK(s.blocks() == 0 && s.top() == 0);
    CHECK(s.onMessage(head("0xs1", 500, t), t, t) == Why::None);
    CHECK(s.blocks() == 1 && s.top() == 500);
    // Номер ниже лучшего (узел чуть позади, повтор высоты) — живой узел, лучший не падает.
    CHECK(s.onMessage(head("0xs1", 499, t), t + 1, t + 1) == Why::None);
    CHECK(s.blocks() == 2 && s.top() == 500);
    // Чужая подписка, не тот метод, кривые поля — мимо.
    const size_t before = s.blocks();
    for (const std::string& m : {head("0xother", 501, t), head("", 501, t),
                                 std::string(R"({"method":"eth_subscribe","params":{"subscription":"0xs1","result":{"number":"0x1f5","timestamp":"0x1"}}})"),
                                 std::string(R"({"method":7,"params":{"subscription":"0xs1"}})"),
                                 std::string(R"({"method":"eth_subscription","params":[1]})"),
                                 std::string(R"({"method":"eth_subscription"})"),
                                 std::string(R"({"params":{"subscription":"0xs1","result":{}}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"result":{"number":"0x1f5"}}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"subscription":"0xs1"}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"subscription":"0xs1","result":"0x1"}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"subscription":"0xs1","result":{"number":"0x1f5"}}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"subscription":"0xs1","result":{"timestamp":"0x1"}}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"subscription":"0xs1","result":{"number":501,"timestamp":"0x1"}}})"),
                                 std::string(R"({"method":"eth_subscription","params":{"subscription":"0xs1","result":{"number":"0x1f5","timestamp":"1"}}})"),
                                 head("0xs1", 0, t)})
        CHECK(s.onMessage(m, t + 1, t + 1) == Why::None);
    CHECK(s.blocks() == before && s.top() == 500);
    // До подтверждения сети блоки не считаются.
    Session early(t, 0, 0);
    CHECK(early.onMessage(R"({"id":2,"result":"0xs1"})", t, t) == Why::None);
    CHECK(early.onMessage(head("0xs1", 9, t), t, t) == Why::None && early.blocks() == 0);
}

static void clocks() {
    const int64_t t = 1'800'000'000;
    // Метка блока: на FUTURE_SEC впереди — ещё верим, дальше — нет.
    Session f = ready(t);
    CHECK(f.onMessage(head("0xs1", 10, t + FUTURE_SEC), t, t) == Why::None && f.blocks() == 1);
    CHECK(f.onMessage(head("0xs1", 11, t + FUTURE_SEC + 1), t, t) == Why::Future);
    CHECK(f.note() == "впереди часов сервера на 121 с");  // на сколько — в журнал
    // Отставание: LAG_SEC — ещё свежий, дальше — узел отстал.
    Session l = ready(t);
    CHECK(l.onMessage(head("0xs1", 10, t - LAG_SEC), t, t) == Why::None && l.blocks() == 1);
    CHECK(l.onMessage(head("0xs1", 11, t - LAG_SEC - 1), t, t) == Why::Lagging);
    CHECK(l.note() == "на 11 с");
    // Скачок номера от лучшего известного: JUMP_BASE + JUMP_PER_SEC в секунду.
    Session j = ready(t, 1000, t - 10);
    CHECK(j.onMessage(head("0xs1", 1000 + JUMP_BASE + JUMP_PER_SEC * 10, t), t, t) == Why::None);
    Session j2 = ready(t, 1000, t - 10);
    CHECK(j2.onMessage(head("0xs1", 1001 + JUMP_BASE + JUMP_PER_SEC * 10, t), t, t) == Why::Jump && j2.top() == 1000);
    // Часы сервера отошли назад — прошедшее время не отрицательное.
    Session j3 = ready(t, 1000, t + 50);
    CHECK(j3.onMessage(head("0xs1", 1000 + JUMP_BASE, t), t, t) == Why::None);
    Session j4 = ready(t, 1000, t + 50);
    CHECK(j4.onMessage(head("0xs1", 1001 + JUMP_BASE, t), t, t) == Why::Jump);
    // Лучшего ещё нет (запуск) — скачок не проверить, любой номер (и при
    // недавнем времени лучшего).
    Session j6 = ready(t, 0, t);
    CHECK(j6.onMessage(head("0xs1", 90'000'000, t), t, t) == Why::None && j6.top() == 90'000'000);
    // Тот же номер, что лучший, не сдвигает время лучшего: запас на скачок — от первого.
    Session j7 = ready(t, 1000, t - 10);
    CHECK(j7.onMessage(head("0xs1", 1000, t), t, t) == Why::None && j7.top() == 1000);
    CHECK(j7.onMessage(head("0xs1", 1000 + JUMP_BASE + JUMP_PER_SEC * 10, t), t, t) == Why::None);
    // Лучший — 1: проверка уже есть.
    Session j8 = ready(t, 1, t);
    CHECK(j8.onMessage(head("0xs1", 2 + JUMP_BASE, t), t, t) == Why::Jump);
    // Блок номер 1 — настоящий номер.
    Session one = ready(t);
    CHECK(one.onMessage(head("0xs1", 1, t), t, t) == Why::None && one.blocks() == 1 && one.top() == 1);
    Session j5 = ready(t, 0, 0);
    CHECK(j5.onMessage(head("0xs1", 90'000'000, t), t, t) == Why::None && j5.top() == 90'000'000);
    // Сеть быстрее нынешней (10 блоков в секунду) и час без узла: честный
    // номер принимается — иначе лучший номер не обновился бы никогда.
    Session fast = ready(t + 3600, 1000, t);
    CHECK(fast.onMessage(head("0xs1", 1000 + 10 * 3600, t + 3600), t + 3600, t + 3600) == Why::None);
    // После принятого блока скачок считается от него.
    CHECK(j5.onMessage(head("0xs1", 90'000'000 + JUMP_BASE + JUMP_PER_SEC * 2, t), t + 2, t + 2) == Why::None);
    CHECK(j5.onMessage(head("0xs1", 90'000'000 + JUMP_BASE * 2 + JUMP_PER_SEC * 3, t), t + 3, t + 3) == Why::None);
    Session over = ready(t, 0, 0);
    CHECK(over.onMessage(head("0xs1", 90'000'000, t), t, t) == Why::None);
    CHECK(over.onMessage(head("0xs1", 90'000'000 + JUMP_BASE + JUMP_PER_SEC * 2, t), t + 2, t + 2) == Why::None);
    CHECK(over.onMessage(head("0xs1", 90'000'000 + JUMP_BASE * 2 + JUMP_PER_SEC * 3 + 1, t), t + 3, t + 3) == Why::Jump);
}

static void stale() {
    const int64_t t = 1000;
    // Подтвердил в t+3: STALE_SEC на первый блок — от подтверждения.
    Session s(t, 0, 0);
    CHECK(s.onMessage(R"({"id":1,"result":"0x38"})", t, t) == Why::None);
    CHECK(s.onMessage(R"({"id":2,"result":"0xs1"})", t + 3, t + 3) == Why::None);
    CHECK(s.onTick(t + 3 + STALE_SEC) == Why::None);
    CHECK(s.onTick(t + 4 + STALE_SEC) == Why::Stale);
    // Блок продлевает жизнь узла.
    CHECK(s.onMessage(head("0xs1", 7, t + 10), t + 10, t + 10) == Why::None);
    CHECK(s.onTick(t + 10 + STALE_SEC) == Why::None);
    CHECK(s.onTick(t + 11 + STALE_SEC) == Why::Stale);
    // Повторное подтверждение не продлевает: без блоков узел мёртв.
    CHECK(s.onMessage(R"({"id":2,"result":"0xs1"})", t + 20, t + 20) == Why::None);
    CHECK(s.onTick(t + 11 + STALE_SEC) == Why::Stale);
    // Чужие блоки (не та подписка) тоже не продлевают.
    Session u = ready(t);
    CHECK(u.onMessage(head("0xs9", 7, t + 10), t + 10, t + 10) == Why::None);
    CHECK(u.onTick(t + 1 + STALE_SEC) == Why::Stale);
}

// Два вида времени: метку блока сравнивают с настенными часами (wall), сроки
// и скачок номера считают по монотонным (mono). Перевод часов сервера сроки
// не сдвигает.
static void twoClocks() {
    const int64_t wall = 1'800'000'000;
    // mono — секунды с запуска (маленькие): блок со свежей настенной меткой принят.
    Session s(100, 0, 0);
    CHECK(s.onMessage(R"({"id":1,"result":"0x38"})", wall, 100) == Why::None);
    CHECK(s.onMessage(R"({"id":2,"result":"0xs1"})", wall, 100) == Why::None);
    CHECK(s.onMessage(head("0xs1", 50, wall), wall, 101) == Why::None && s.blocks() == 1);
    // Настенные часы ушли на час назад — метка блока «из будущего» по ним…
    CHECK(s.onMessage(head("0xs1", 51, wall), wall - 3600, 102) == Why::Future);
    // …а на час вперёд — блок «отстал»; сроки при этом — только по mono.
    Session l(100, 0, 0);
    CHECK(l.onMessage(R"({"id":1,"result":"0x38"})", wall, 100) == Why::None);
    CHECK(l.onMessage(R"({"id":2,"result":"0xs1"})", wall, 100) == Why::None);
    CHECK(l.onMessage(head("0xs1", 50, wall), wall + 3600, 101) == Why::Lagging);
    // Молчание — по mono: настенные часы в onTick не участвуют вовсе.
    Session q(100, 0, 0);
    CHECK(q.onMessage(R"({"id":1,"result":"0x38"})", wall, 100) == Why::None);
    CHECK(q.onMessage(R"({"id":2,"result":"0xs1"})", wall, 100) == Why::None);
    CHECK(q.onMessage(head("0xs1", 50, wall), wall, 101) == Why::None);
    CHECK(q.onTick(101 + STALE_SEC) == Why::None);
    CHECK(q.onTick(102 + STALE_SEC) == Why::Stale);
    CHECK(q.onTick(100 + HELLO_SEC) == Why::None);
    // Скачок номера — по mono: запас растёт с монотонными секундами.
    Session j(500, 1000, 490);
    CHECK(j.onMessage(R"({"id":1,"result":"0x38"})", wall, 500) == Why::None);
    CHECK(j.onMessage(R"({"id":2,"result":"0xs1"})", wall, 500) == Why::None);
    CHECK(j.onMessage(head("0xs1", 1000 + JUMP_BASE + JUMP_PER_SEC * 10, wall), wall, 500) == Why::None);
    Session j2(500, 1000, 490);
    CHECK(j2.onMessage(R"({"id":1,"result":"0x38"})", wall, 500) == Why::None);
    CHECK(j2.onMessage(R"({"id":2,"result":"0xs1"})", wall, 500) == Why::None);
    // (по настенным часам запас был бы огромным: от 490 «секунд» до 1,8 млрд)
    CHECK(j2.onMessage(head("0xs1", 1001 + JUMP_BASE + JUMP_PER_SEC * 10, wall), wall, 500) == Why::Jump);
}

// Повтор строки журнала: первая — сразу, дальше молчание LOG_EVERY_SEC, потом
// строка с числом случаев; ключи — отдельно; памяти — не больше LOG_KEYS.
static void logGate() {
    LogGate g;
    CHECK(g.admit("a", 100) == 1);
    CHECK(g.admit("a", 101) == 0);
    CHECK(g.admit("b", 101) == 1);                       // другой ключ — сразу
    CHECK(g.admit("a", 100 + LOG_EVERY_SEC - 1) == 0);
    CHECK(g.admit("a", 100 + LOG_EVERY_SEC) == 3);       // три случая с прошлой записи, вместе с этим
    CHECK(g.admit("a", 100 + LOG_EVERY_SEC + 1) == 0);
    CHECK(g.admit("a", 100 + 2 * LOG_EVERY_SEC) == 2);
    CHECK(g.admit("a", 100 + 3 * LOG_EVERY_SEC) == 1);   // без пропусков — снова один
    CHECK(logLine("h:1", "узел отказал", 1) == "[WS] h:1: узел отказал");
    CHECK(logLine("h", "x", 2) == "[WS] h: x (случаев с прошлой записи: 2)");
    CHECK(logLine("h", "x", 0) == "[WS] h: x");
    LogGate m;
    for (size_t i = 0; i < LOG_KEYS; ++i) CHECK(m.admit("k" + std::to_string(i), 5) == 1);
    CHECK(m.admit("k0", 6) == 0);                        // все LOG_KEYS ключей помнятся
    CHECK(m.admit("new", 6) == 1);                       // новый вытесняет самый старый…
    CHECK(m.admit("k0", 7) == 1);                        // …k0 забыт: снова «первый раз»
    CHECK(m.admit("k2", 7) == 0);                        // а k2 ещё помнится
}

// Текст сбоя в буфер без памяти: то же, что logSafe, и ни байта дальше написанного.
static std::string clipped(size_t room, std::string_view s, size_t max) {
    std::vector<char> b(room + 8, '#');
    const size_t n = clip(std::span<char>(b).first(room), s, max);
    CHECK(n <= room);
    for (size_t i = n; i < b.size(); ++i) CHECK(b[i] == '#');  // дальше написанного — ни байта
    return {b.data(), n};
}

static void clips() {
    CHECK(clipped(10, "ab", 5) == "ab");
    CHECK(clipped(10, "a\nb\x7f\x1f ~", 8) == "a b   ~");          // управляющие и DEL — пробелом
    CHECK(clipped(10, "\x80\xff", 8) == "\x80\xff");                 // прочие байты — как есть
    CHECK(clipped(10, "abcde", 5) == "abcde");                      // ровно max — без «…»
    CHECK(clipped(10, "abcdef", 5) == "abcde…");
    CHECK(clipped(10, "яяя", 3) == "я…");                           // середина буквы — назад к её началу
    CHECK(clipped(10, "яяя", 4) == "яя…");
    CHECK(clipped(10, "яяя", 1) == "…");
    CHECK(clipped(10, "", 0).empty());
    CHECK(clipped(10, "a", 0) == "…");
    CHECK(clipped(2, "abc", 100).empty());                          // «…» не влезает — ничего
    CHECK(clipped(3, "abc", 100) == "…");
    CHECK(clipped(3, "ab", 100) == "…");                            // max урезан до места: 0 байт
    CHECK(clipped(5, "abcdefgh", 100) == "ab…");
    CHECK(clipped(5, "ab", 100) == "ab");
    std::mt19937_64 rng(7);
    const std::array<std::string_view, 6> parts = {"a", "я", "€", "😀", "\n", "\x80"};
    for (int round = 0; round < 20000; ++round) {
        std::string s;
        for (size_t k = rng() % 40; k > 0; --k) s += parts[rng() % parts.size()];
        const size_t max = rng() % 50;
        CHECK(clipped(max + 3, s, max) == premium::logSafe(s, max));
        CHECK(clipped(max + 3 + rng() % 5, s, max) == premium::logSafe(s, max));
        (void)clipped(rng() % 8, s, rng() % 50);
    }
}

// Мера потока: куски кадров и байты за одну секунду (mono), любые.
static void flood() {
    Session s(0, 0, 0);
    for (int64_t i = 0; i < FLOOD_CHUNKS; ++i) CHECK(s.traffic(10, 7) == Why::None);
    CHECK(s.traffic(10, 7) == Why::Flood);                     // 501-й кусок за секунду
    CHECK(s.traffic(10, 8) == Why::None);                      // новая секунда — счёт заново
    Session b(0, 0, 0);
    CHECK(b.traffic(FLOOD_BYTES - 1, 3) == Why::None);
    CHECK(b.traffic(1, 3) == Why::None);                       // ровно мегабайт — можно
    CHECK(b.traffic(1, 3) == Why::Flood);                      // байт сверху — нет
    CHECK(b.traffic(FLOOD_BYTES, 2) == Why::None);             // часы «назад» — тоже другая секунда
    Session h(0, 0, 0);
    CHECK(h.traffic(SIZE_MAX, 1) == Why::Flood);               // огромный кусок — без переполнения
    CHECK(h.traffic(0, 2) == Why::None);
    // Счёт идёт с начала сессии: в её первую секунду — та же мера.
    Session z(4, 0, 0);
    for (int64_t i = 0; i < FLOOD_CHUNKS; ++i) CHECK(z.traffic(0, 4) == Why::None);
    CHECK(z.traffic(0, 4) == Why::Flood);
    Session y(9, 0, 0);
    CHECK(y.traffic(FLOOD_BYTES, 9) == Why::None);
    CHECK(y.traffic(1, 9) == Why::Flood);
}

// Случайные сообщения: из настоящих — порча байтов, обрезка, склейка.
// Никаких исключений; лучший номер не убывает; принятый блок — только свежий.
static void props() {
    std::mt19937_64 rng(31);
    const int64_t t = 1'800'000'000;
    const std::vector<std::string> seeds = {head("0xs1", 100, t), R"({"id":1,"result":"0x38"})", R"({"id":2,"result":"0xs1"})",
                                            R"({"id":2,"error":{"message":"x"}})", head("0xs1", 101, t - 5)};
    for (int round = 0; round < 3000; ++round) {
        Session s = ready(t, static_cast<int64_t>(rng() % 200), t - static_cast<int64_t>(rng() % 100));
        int64_t top = s.top();
        for (int k = 0; k < 20; ++k) {
            std::string m = seeds[rng() % seeds.size()];
            switch (rng() % 4) {
                case 0: m[rng() % m.size()] = static_cast<char>(rng() % 256); break;
                case 1: m.resize(rng() % m.size()); break;
                case 2: m += seeds[rng() % seeds.size()]; break;
                default: break;
            }
            const uint64_t before = s.blocks();
            const Why w = s.onMessage(m, t + k, t + k);
            CHECK(s.top() >= top);
            if (s.blocks() > before) CHECK(w == Why::None);
            top = s.top();
            if (w != Why::None) break;
        }
    }
}

int main() {
    limits();
    numbers();
    urls();
    waits();
    frames();
    texts();
    hello();
    refusals();
    blocks();
    clocks();
    stale();
    twoClocks();
    flood();
    logGate();
    clips();
    props();
    if (g_fail) {
        std::cerr << "ws_heads: провалов " << g_fail << std::endl;
        return 1;
    }
    std::cout << "ws_heads: все проверки прошли" << std::endl;
    return 0;
}
