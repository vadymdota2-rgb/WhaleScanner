// Поиск кошельков по торговле на DEX (autobase.cpp): разбор событий обмена,
// отбор, запись в базу, сбои узла и лимит дня. Сеть — поддельная. Запуск: tests/run.sh
#include "../autobase.cpp"
#include <fstream>
#include <functional>

using json = nlohmann::json;
sqlite3* db = nullptr;
std::mutex dbMutex;
extern const std::string SERVICE_CHAT_ID = "service";
std::atomic<bool> running{true};
static uint64_t g_px = 460000000000ULL;
static std::string g_sent;
static std::vector<std::string> g_added, g_methods;
static std::function<json(const std::string&, const json&)> g_node;
static AddWhaleResult g_addResult = AddWhaleResult::OK;
static int g_refreshed = 0;

SendResult sendMsg(const std::string&, const std::string& t, const std::string&) { g_sent = t; return {}; }
std::string hlAutoStatus() { return ""; }
double btcAutoMinBtc() { return 0.2; }
long long btcAutoCount() { return 0; }
ServiceBaseStats serviceBaseStats() { return {}; }
void refreshWatchers() { ++g_refreshed; }
uint64_t nativePriceCachedNanos() { return g_px; }
const ChainContext& chainCtx() {
    static const ChainContext c = [] {
        ChainContext x;
        x.wrappedNative = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c";
        x.stablecoins = {"0x55d398326f99059ff775485246999027b3197955"};
        x.baseAssets = {"0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c"};
        return x;
    }();
    return c;
}
static void addRow(const std::string& a, const std::string& label, long long at) {
    sqlite3_exec(db, ("INSERT INTO user_whales VALUES('service','" + a + "','" + label + "'," + std::to_string(at) + ")").c_str(), nullptr, nullptr, nullptr);
}
AddWhaleResult addUserWhale(const std::string&, const std::string& a, const std::string& label) {
    if (g_addResult != AddWhaleResult::OK) return g_addResult;
    std::lock_guard<std::mutex> l(dbMutex);
    g_added.push_back(a);
    addRow(a, label, time(nullptr));
    return AddWhaleResult::OK;
}
std::string httpsCapped(const std::string&, const std::string& post, int, size_t, std::string* why) {
    const json q = json::parse(post);
    g_methods.push_back(q["method"]);
    const json r = g_node(q["method"], q["params"]);
    if (r.is_null()) *why = "нет связи\n";
    return r.is_null() ? "" : json{{"result", r}}.dump();
}

static int fails = 0;
#define CHECK(c) do { if (!(c)) { std::cerr << "FAIL " #c " line " << __LINE__ << std::endl; ++fails; } } while (0)

static const std::string WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c", USDT = "0x55d398326f99059ff775485246999027b3197955",
                         ZERO = "0x0000000000000000000000000000000000000000", BTCB = "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c";
static std::string word(const std::string& hex) { return std::string(64 - hex.size(), '0') + hex; }
static std::string word(long long v) { std::ostringstream o; o << std::hex << v; return word(o.str()); }
static std::string coin(int i) { std::ostringstream o; o << "0x" << std::hex << std::setw(40) << std::setfill('0') << 0xc000 + i; return o.str(); }
static std::string user(int i) { return coin(0x100000 + i); }
// Обмен в один шаг; суммы — в тысячных целого.
static json swapLog(const std::string& u, const std::string& in, const std::string& out, long long a, long long b, long long bn) {
    std::ostringstream h; h << "0x" << std::hex << bn;
    return {{"address", DEX_ROUTERS[0]}, {"blockNumber", h.str()}, {"topics", {DEX_EVENT, "0x" + word(u.substr(2))}},
            {"data", "0x" + word(a * 1000000000000000LL) + word(b * 1000000000000000LL) + word(0x60) + word(1) + word(0x20) +
                         word(1) + word(in.substr(2)) + word(out.substr(2))}};
}
static long long rows(const char* sql) {
    sqlite3_stmt* s = nullptr; long long n = -1;
    if (sqlite3_prepare_v2(g_dexDb, sql, -1, &s, nullptr) == SQLITE_OK && sqlite3_step(s) == SQLITE_ROW) n = sqlite3_column_int64(s, 0);
    sqlite3_finalize(s); return n;
}
static std::vector<DexPos> coins(size_t n, double got, long long hold) {
    return std::vector<DexPos>(n, DexPos{100, got, 1000, 1000 + hold});
}

int main() {
    char dir[] = "/tmp/dex-XXXXXX";
    if (!mkdtemp(dir)) return 2;
    setenv("WHALE_DEX_DB_FILE", (std::string(dir) + "/d.db").c_str(), 1);
    setenv("WHALE_DEX_AUTO_DAILY", "2", 1);
    sqlite3_open(":memory:", &db);
    sqlite3_exec(db, "CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT); CREATE TABLE user_whales(user_id, address, label, created_at)", nullptr, nullptr, nullptr);
    DexTrade t;

    // 1. Настоящие события сети: покупка и продажа одной монеты через USDT.
    std::ifstream f("tests/fixtures/dex_swaps.json");
    const json real = json::parse(f);
    CHECK(dexParse(real[0], 460, t));
    CHECK(t.buy && t.user == "0xd0a5eff0d988997bbef7aa3f58f5c2d46513b8a6" && t.token == "0xca5200000000000000000040fa6df71f17747777");
    CHECK(t.usd > 180.05 && t.usd < 180.07);
    CHECK(dexParse(real[1], 460, t));
    CHECK(!t.buy && t.token == "0xca5200000000000000000040fa6df71f17747777" && t.usd > 174.7 && t.usd < 174.73);

    // 2. Деньги на деньги, монета на монету, BTCB, чужой контракт, отменённое — мимо.
    CHECK(dexParse(swapLog(user(1), USDT, coin(1), 7000, 5, 9), 460, t) && t.buy && t.usd > 6.99 && t.usd < 7.01 && t.block == 9);
    CHECK(dexParse(swapLog(user(1), ZERO, coin(1), 1000, 5, 9), 460, t) && t.usd > 459 && t.usd < 461);
    CHECK(!dexParse(swapLog(user(1), USDT, WBNB, 1000, 5, 9), 460, t));
    CHECK(!dexParse(swapLog(user(1), coin(1), coin(2), 1000, 5, 9), 460, t));
    CHECK(!dexParse(swapLog(user(1), USDT, BTCB, 1000, 5, 9), 460, t));
    CHECK(!dexParse(swapLog(user(1), USDT, coin(1), 0, 5, 9), 460, t));
    json bad = swapLog(user(1), USDT, coin(1), 1000, 5, 9);
    bad["address"] = coin(5);
    CHECK(!dexParse(bad, 460, t));
    bad["address"] = "0x3508DCA95a64c9378cb07ef6f40553a50905372a";      // второй контракт терминала
    CHECK(dexParse(bad, 460, t) && t.buy && t.token == coin(1));
    bad = swapLog(user(1), USDT, coin(1), 1000, 5, 9);
    bad["removed"] = true;
    CHECK(!dexParse(bad, 460, t));
    bad["removed"] = false;
    bad["topics"][0] = "0x00";
    CHECK(!dexParse(bad, 460, t));
    // Кривые данные любой длины и с любым испорченным словом не роняют разбор.
    for (const json& src : {swapLog(user(1), USDT, coin(1), 1000, 5, 9), real[0]}) {
        const std::string d = src["data"];
        for (size_t n = 0; n < d.size(); n += 7) { bad = src; bad["data"] = d.substr(0, n); dexParse(bad, 460, t); }
        for (size_t w = 0; w * 64 + 66 <= d.size(); w++)
            for (const std::string& v : {word(0), std::string(64, 'f'), word(1), word(0x20), word(0x4000), std::string(64, 'z')}) {
                bad = src; bad["data"] = d.substr(0, 2 + w * 64) + v + d.substr(66 + w * 64); dexParse(bad, 460, t);
            }
    }
    for (const json& j : {json(), json(1), json::array(), json::object(), json{{"address", 5}}}) CHECK(!dexParse(j, 460, t));

    // 3. Отбор: каждое условие в отдельности.
    CHECK(dexScore(coins(10, 150, 100)) > 0.49 && dexScore(coins(10, 150, 100)) < 0.51);
    CHECK(dexScore(coins(9, 150, 100)) == 0);    // мало монет
    CHECK(dexScore(coins(10, 99, 100)) == 0);    // в минусе
    CHECK(dexScore(coins(10, 150, 66)) == 0);    // держит 29,7 с
    CHECK(dexScore(coins(10, 150, 67)) > 0);     // держит 30,2 с; наш лучший — 41 с
    auto v = coins(10, 99, 100);
    v[3].got = 5000;                             // весь плюс — одна монета
    CHECK(dexScore(v) == 0);
    v = coins(10, 300, 100);
    for (int i = 0; i < 5; i++) v[i].got = 0, v[i].sold = 0;
    CHECK(dexScore(v) > 0);                      // половина не продана — потеряна, но плюс есть
    v[5].sold = 0;
    CHECK(dexScore(v) == 0);                     // продал меньше половины

    // 4. Проход по сети: первый запуск — с конца цепочки, дальше подряд, без дыр и повторов.
    CHECK(dexOpen());
    long long head = 1000020, chunk = DEX_CHUNK;
    std::vector<json> chain;
    long long from = 0, to = 0;
    bool down = false;
    g_node = [&](const std::string& m, const json& p) -> json {
        const auto n = [](const json& x) { long long r = 0; return hexToLL(x.get<std::string>(), r) ? r : 0; };
        std::ostringstream o; o << "0x" << std::hex << head;
        if (m == "eth_blockNumber") return o.str();
        if (m == "eth_getCode") return p[0] == user(3) ? "0x60" : p[0] == user(1) ? "0xef0100aa" : "0x";  // 1 — с расширением EIP-7702
        if (down) return json();
        CHECK(p[0]["address"] == json({"0x1de460f363af910f51726def188f9004276bf4bc", "0x3508dca95a64c9378cb07ef6f40553a50905372a"}) && p[0]["topics"][0] == DEX_EVENT);
        from = n(p[0]["fromBlock"]); to = n(p[0]["toBlock"]);
        json r = json::array();
        for (const json& l : chain) if (n(l["blockNumber"]) >= from && n(l["blockNumber"]) <= to) r.push_back(l);
        return r;
    };
    g_px = 0;
    CHECK(dexScan(chunk) == DexStep::FAIL && dexCursor() == 0);  // нет цены BNB — ждём, а не считаем нулём
    g_px = 460000000000ULL;
    CHECK(dexScan(chunk) == DexStep::DONE && from == 1000000 && to == 1000000 && dexCursor() == 1000000);
    CHECK(dexScan(chunk) == DexStep::DONE && from == 1000000);   // нового нет — не спрашиваем
    // Кошельки 1–5 купили по 10 монет на $5 и продали через 200 блоков (половинами): 3 — контракт, 5 — в минус.
    for (int u = 1; u <= 5; u++)
        for (int i = 0; i < 10; i++) {
            const long long got[] = {0, 3500, 4000, 4500, 3000, 1000};
            chain.push_back(swapLog(user(u), USDT, coin(i), 5000, 1000, 1000100 + i));
            chain.push_back(swapLog(user(u), coin(i), USDT, 500, got[u], 1000300 + i));
            chain.push_back(swapLog(user(u), coin(i), USDT, 500, got[u], 1000600 + i));
        }
    chain.push_back(swapLog(user(6), coin(1), USDT, 1, 9000, 1000400));  // продажа без покупки
    chain.push_back(swapLog(user(6), USDT, coin(1), 4900, 1, 1000401));  // мельче $5
    head = 1001520;
    down = true;
    CHECK(dexScan(chunk) == DexStep::FAIL && chunk == 500 && dexCursor() == 1000000);  // сбой: место не сдвинулось, просим меньше
    down = false;
    CHECK(dexScan(chunk) == DexStep::MORE && from == 1000001 && to == 1000500 && chunk == DEX_CHUNK);
    CHECK(rows("SELECT COUNT(*) FROM coins") == 50);
    CHECK(dexScan(chunk) == DexStep::DONE && from == 1000501 && to == 1001500);
    CHECK(rows("SELECT COUNT(*) FROM coins WHERE sold - bought = 200") == 50);  // первая продажа, а не последняя
    // Монеты, которые были раньше: купил при нас 1000, продал 10000 — в счёт десятая часть выручки, и только раз.
    CHECK(dexApply({{user(20), coin(1), true, 10, 1000, 5}, {user(20), coin(1), false, 500, 10000, 9}, {user(20), coin(1), false, 700, 10, 11}}, dexCursor()));
    CHECK(rows("SELECT CAST(got AS INTEGER) FROM coins WHERE spent=10 AND sold=9") == 50);
    // Продал частями — в счёт всё; докупил — снова есть что продавать.
    CHECK(dexApply({{user(20), coin(2), true, 20, 1000, 5}, {user(20), coin(2), false, 30, 600, 9}, {user(20), coin(2), false, 40, 400, 11},
                    {user(20), coin(2), true, 20, 100, 12}, {user(20), coin(2), false, 8, 100, 13}}, dexCursor()));
    CHECK(rows("SELECT CAST(got AS INTEGER) FROM coins WHERE spent=40 AND held=0") == 78);
    dexExec("DELETE FROM coins WHERE spent IN (10, 40)");
    // База не приняла — ни сделок, ни места.
    dexExec("CREATE TRIGGER no BEFORE INSERT ON cur BEGIN SELECT RAISE(ABORT, 'x'); END");
    chain.push_back(swapLog(user(7), USDT, coin(1), 9000, 1, 1001510));
    head = 1001540;
    CHECK(dexScan(chunk) == DexStep::FAIL && dexCursor() == 1001500 && rows("SELECT COUNT(*) FROM coins") == 50);
    dexExec("DROP TRIGGER no");
    CHECK(dexScan(chunk) == DexStep::DONE && rows("SELECT COUNT(*) FROM coins") == 51);

    // 5. Лучшие впереди; контракт и убыточный не берём; не больше лимита в сутки (2).
    const auto found = dexPick();
    CHECK((found == std::vector<std::string>{user(3), user(2), user(1), user(4)}));
    chain.clear();
    std::unordered_set<std::string> seen;
    g_addResult = AddWhaleResult::ERROR;
    CHECK(dexAdd(found, seen) == 0 && !seen.count(user(2)) && g_refreshed == 0);  // сбой базы — попробуем снова
    g_addResult = AddWhaleResult::OK;
    addRow("0xold", "auto-dex", 1000);     // найден давно — не в сегодняшнем лимите
    addRow("0xcex", "auto-bsc", time(nullptr));  // найден по выводу с биржи — лимит свой
    auto more = found;
    more.push_back(user(8));
    CHECK(dexAdd(more, seen) == 2 && (g_added == std::vector<std::string>{user(2), user(1)}) && g_refreshed == 1);
    CHECK(dexCounts().first == 2 && dexCounts().second == 3);
    CHECK(dexAdd({user(9)}, seen) == 0 && g_added.size() == 2);  // лимит выбран

    // 6. /autobase dex on|off: включается отдельно от поиска по выводам с бирж и переживает перезапуск.
    running = false;
    autobaseCommand("1", "dex off");
    CHECK(!g_dexOn && autoEnabled(AutoNet::BSC));
    CHECK(g_sent.find("Торговля на DEX (BSC)</b> — остановлен") != std::string::npos && g_sent.find("сегодня 2/2, в базе 3") != std::string::npos);
    g_dexOn = true;
    initAutobase();
    CHECK(!g_dexOn);
    autobaseCommand("1", "bsc off");
    autobaseCommand("1", "dex on");
    CHECK(g_dexOn && !autoEnabled(AutoNet::BSC));
    autobaseCommand("1", "all off");
    CHECK(!g_dexOn);
    running = true;
    sqlite3_exec(db, "DELETE FROM user_whales", nullptr, nullptr, nullptr);
    CHECK(dexAdd({user(9)}, seen) == 0 && g_added.size() == 2);  // выключен — не добавляет

    // 7. Старше 14 дней — убрать; простой дольше суток не догоняем.
    dexExec("UPDATE cur SET block=" + std::to_string(1000105 + 14 * 192000));
    dexPick();
    CHECK(rows("SELECT MIN(bought) FROM coins") == 1000105);
    head = 90000020;
    CHECK(dexScan(chunk) == DexStep::DONE && from == 90000000);
    // Узел назвал блок из будущего, потом одумался — поиск не застревает.
    head = 900000000000;
    CHECK(dexScan(chunk) == DexStep::DONE);
    head = 90000120;
    CHECK(dexScan(chunk) == DexStep::DONE && from == 90000100 && dexCursor() == 90000100);
    // База не ответила — сбой, а не «первый запуск» с потерей места.
    dexExec("ALTER TABLE cur RENAME TO cur2");
    from = 0;
    CHECK(dexScan(chunk) == DexStep::FAIL && from == 0);  // журнал даже не спрашивали
    dexExec("ALTER TABLE cur2 RENAME TO cur");
    // Состояние для /autobase: молчащий узел видно.
    CHECK(std::string(dexState()) == "остановлен");
    g_dexOn = true;
    CHECK(std::string(dexState()) == "ждёт первого ответа сети");
    g_dexOkAt = time(nullptr) - 800;
    CHECK(std::string(dexState()) == "ищет");
    g_dexOkAt = time(nullptr) - 1000;
    CHECK(std::string(dexState()).find("не отвечает") != std::string::npos);
    // Прежняя база (без количества) заменяется сама, место сохраняется.
    dexExec("CREATE TABLE pos(wallet)");
    sqlite3_close(g_dexDb);
    CHECK(dexOpen() && dexCursor() == 90000100 && rows("SELECT COUNT(*) FROM sqlite_master WHERE name='pos'") == 0);

    // 8. Поиск не трогает переводы: у узла спрашивали только обмены, номер блока и «контракт ли».
    for (const auto& m : g_methods) CHECK(m == "eth_getLogs" || m == "eth_blockNumber" || m == "eth_getCode");

    sqlite3_close(g_dexDb);
    sqlite3_close(db);
    if (fails) return 1;
    std::cout << "autobase: поиск по торговле на DEX — ок" << std::endl;
    return 0;
}
