#include "autobase.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <sstream>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <sqlite3.h>

#include "telegram.h"
#include "hyperliquid.h"
#include "premium_logic.h"
#include "rpc_client.h"
#include "safe_http.h"
#include "token_prices.h"
#include "tx_analyzer.h"
#include "utils.h"
#include "wallets.h"

extern sqlite3* db;
extern std::mutex dbMutex;
extern const std::string SERVICE_CHAT_ID;

namespace {

constexpr int NETS = 3;
const char* const KEY[NETS] = {"auto_bsc", "auto_hl", "auto_btc"};
const char* const NAME[NETS] = {"BSC", "Hyperliquid", "Bitcoin"};
const char* const ARG[NETS] = {"bsc", "hl", "btc"};

int envInt(const char* key, int def) {
    const char* v = std::getenv(key);
    const int n = (v && *v) ? std::atoi(v) : def;
    return n > 0 ? n : def;
}
double envUsd(const char* key, double def) {
    const char* v = std::getenv(key);
    const double n = (v && *v) ? std::atof(v) : def;
    return n > 0 ? n : def;
}

// Лимиты и пороги — внутри функций, а не глобальными массивами: их читают
// глобальные константы других файлов (HL_AUTO_MIN_NANOS в
// hyperliquid_core.cpp) ещё до main, а порядок инициализации глобальных
// переменных между файлами не определён — массив мог оказаться нулями.
// Статическая переменная функции заполняется при первом вызове.
const int* limits() {
    static const int v[NETS] = {envInt("WHALE_BSC_AUTO_DAILY", 500), envInt("WHALE_HL_AUTO_DAILY", 500),
                                envInt("WHALE_BTC_AUTO_DAILY", 500)};
    return v;
}
const double* minUsd() {
    static const double v[NETS] = {envUsd("WHALE_BSC_AUTO_MIN", 10000.0), envUsd("WHALE_HL_AUTO_MIN", 10000.0), 0};
    return v;
}

std::atomic<bool> g_on[NETS] = {true, true, true};
std::mutex g_mx;

// Счётчик событий «сегодня (UTC) и всего». В state хранится как
// "<день>:<сегодня>:<всего>", поэтому переживает перезапуск.
struct Tally {
    const char* key[NETS];
    long long day[NETS] = {-1, -1, -1};
    long long today[NETS] = {0, 0, 0};
    long long total[NETS] = {0, 0, 0};
};
Tally g_pruned{{"pruned_bsc", "pruned_hl", "pruned_btc"}};  // убраны за бездействие
Tally g_banned{{"banned_bsc", "banned_hl", "banned_btc"}};  // забанены как боты
long long g_day = -1;
int g_today[NETS] = {0, 0, 0};

long long utcDay() { return static_cast<long long>(time(nullptr)) / 86400; }

// Новые сутки — счёт с нуля. Зовётся под g_mx.
void rollDay() {
    const long long d = utcDay();
    if (d != g_day) {
        g_day = d;
        for (int& t : g_today) t = 0;
    }
}

void saveFlag(const char* key, bool on) {
    std::lock_guard<std::mutex> l(dbMutex);
    sqlite3_stmt* s;
    if (prepareOrLog(db, &s, "INSERT OR REPLACE INTO state(key, value) VALUES(?, ?)")) {
        sqlite3_bind_text(s, 1, key, -1, SQLITE_STATIC);
        sqlite3_bind_text(s, 2, on ? "1" : "0", -1, SQLITE_STATIC);
        sqlite3_step(s);
        sqlite3_finalize(s);
    }
}

std::string money(double usd) {
    std::ostringstream o;
    if (usd >= 1e6) o << "$" << std::setprecision(3) << usd / 1e6 << "M";
    else if (usd >= 1e3) o << "$" << std::setprecision(3) << usd / 1e3 << "k";
    else o << "$" << usd;
    return o.str();
}


std::string num(long long n) {
    std::string d = std::to_string(n < 0 ? -n : n), out = n < 0 ? "-" : "";
    for (size_t i = 0; i < d.size(); i++) {
        if (i && (d.size() - i) % 3 == 0) out += ' ';
        out += d[i];
    }
    return out;
}

// Длина в знаках, а не байтах: кириллица в UTF-8 — два байта на букву.
size_t chars(const std::string& s) {
    size_t n = 0;
    for (unsigned char c : s) n += (c & 0xC0) != 0x80;
    return n;
}

// Строка таблицы: подпись слева (9 знаков) и три числа справа (по 8).
std::string row(const std::string& label, const std::string& a, const std::string& b, const std::string& c) {
    std::string out = label;
    out.append(chars(label) < 9 ? 9 - chars(label) : 0, ' ');
    for (const std::string* v : {&a, &b, &c}) {
        out.append(chars(*v) < 8 ? 8 - chars(*v) : 1, ' ');
        out += *v;
    }
    while (!out.empty() && out.back() == ' ') out.pop_back();
    return out;
}

/* ─── Поиск по торговле на DEX (BSC) ─────────────────────────────────────
   Правило владельца 29.12.2026: «этот поиск не касается переводов на биржи,
   а торговли только на декс». Отдельно от поиска по выводам с бирж
   (bscAutoLoop в main.cpp): своя включённость (/autobase dex on|off), свой
   лимит в сутки, своя метка auto-dex.

   Откуда сделки: терминал, через который торгуют мемкоинами, на каждый
   обмен пишет событие — кто, путь обмена, сколько отдал и получил.
   Все обмены сети видны одним запросом журнала раз в полторы минуты, без
   квитанций. Кто торгует мимо терминала, этим поиском не находится.
   Контрактов у него два (второй — ~15 % обменов, сверено с сетью 30.12.2026);
   есть и мелкие, но там сделки не всегда сходятся с переводами монет.

   Кого берём (за 14 дней, по монетам, купленным на наших глазах):
   • купил не меньше DEX_MIN_COINS разных монет (от $5 каждая; BNB,
     стейблкоины и крупные активы — BTCB, ETH и подобные — не в счёт);
   • в плюсе, и без самой удачной монеты тоже: непроданное считаем
     потерянным, поэтому плюс — только настоящие деньги; выручка — только за
     то количество, что куплено на наших глазах: продажа монет, которые были
     у него раньше или пришли переводом, — не прибыль;
   • продал хотя бы половину монет и обычно держит от DEX_MIN_HOLD секунд:
     за более быстрым не успеть.
   Сначала — у кого больше прибыль на вложенный доллар. */
constexpr std::array<const char*, 2> DEX_ROUTERS{"0x1de460f363af910f51726def188f9004276bf4bc",
                                                 "0x3508dca95a64c9378cb07ef6f40553a50905372a"};
constexpr const char* DEX_EVENT = "0x8619026a40d38bedb4002fe511cea4bc4a9b336710efe8f21a61869a7ee0f02a";
constexpr const char* DEX_LABEL = "auto-dex";
constexpr double DEX_BLOCK_SEC = 0.45;
constexpr long long DEX_WINDOW = static_cast<long long>(14 * 86400 / DEX_BLOCK_SEC);
constexpr long long DEX_CONFIRM = 20;        // отставание от конца цепочки: перестройки
constexpr long long DEX_CHUNK = 1000;        // блоков за запрос (~3 МБ)
constexpr long long DEX_CATCHUP = 200000;    // простой дольше суток не догоняем
constexpr long long DEX_SILENT_SEC = 900;    // столько без ответа сети — уже не «ищет»
constexpr size_t DEX_MAX_BYTES = 32u << 20;
constexpr size_t DEX_MIN_COINS = 10;
constexpr double DEX_MIN_BUY_USD = 5;
constexpr double DEX_MIN_HOLD = 30;

std::atomic<bool> g_dexOn{true};
std::atomic<long long> g_dexOkAt{0};  // когда последний раз дочитали журнал — для /autobase

int dexLimit() {
    static const int v = envInt("WHALE_DEX_AUTO_DAILY", 100);
    return v;
}

struct DexTrade {
    std::string user, token;
    bool buy = false;
    double usd = 0, amount = 0;  // доллары и количество монеты
    long long block = 0;
};

// Одна монета одного кошелька за окно.
struct DexPos {
    double spent = 0, got = 0;
    long long bought = 0, sold = 0;  // блоки первой покупки и первой продажи (0 — не продавал)
};

bool dexHex(const std::string& s, size_t from, size_t len) {
    if (from > s.size() || s.size() - from < len) return false;
    return s.find_first_not_of("0123456789abcdefABCDEF", from) >= from + len;
}

// Разобрать событие обмена. false — не покупка и не продажа монеты за BNB
// или стейблкоин, или событие кривое (узлу на слово не верим).
bool dexParse(const nlohmann::json& log, double bnbUsd, DexTrade& out) {
    const auto str = [&](const char* k) {
        return log.is_object() && log.contains(k) && log[k].is_string() ? log[k].get<std::string>() : std::string();
    };
    if (!log.is_object() || (log.contains("removed") && log["removed"] == true)) return false;
    if (std::find(DEX_ROUTERS.begin(), DEX_ROUTERS.end(), toLower(str("address"))) == DEX_ROUTERS.end()) return false;
    if (!hexToLL(str("blockNumber"), out.block) || out.block <= 0) return false;
    if (!log.contains("topics") || !log["topics"].is_array() || log["topics"].size() < 2 ||
        log["topics"][0] != DEX_EVENT || !log["topics"][1].is_string()) return false;
    const std::string who = log["topics"][1].get<std::string>(), data = str("data");
    if (who.size() != 66 || !dexHex(who, 2, 64)) return false;
    const size_t words = data.size() < 2 ? 0 : (data.size() - 2) / 64;
    if (words < 5 || !dexHex(data, 2, words * 64)) return false;
    const auto num = [&](size_t w) {
        long double v = 0;
        for (size_t i = 0; i < 64; i++) v = v * 16 + std::stoi(data.substr(2 + w * 64 + i, 1), nullptr, 16);
        return v;
    };
    const auto addr = [&](size_t w) { return "0x" + toLower(data.substr(2 + w * 64 + 24, 40)); };
    // Слова: отдал, получил, смещение списка шагов; шаг: вид, что отдали, что взяли…
    const auto at = [&](size_t base, size_t w) -> size_t {  // куда указывает смещение; words — мимо
        const long double off = w < words ? num(w) / 32 : static_cast<long double>(words);
        return off < static_cast<long double>(words - base) ? base + static_cast<size_t>(off) : words;
    };
    const size_t list = at(0, 2);
    if (list + 1 >= words) return false;
    const long double steps = num(list);
    if (steps < 1 || steps > 16) return false;
    const size_t first = at(list + 1, list + 1), last = at(list + 1, list + static_cast<size_t>(steps));
    if (first + 2 >= words || last + 2 >= words) return false;
    const std::string in = addr(first + 1), got = addr(last + 2);
    const ChainContext& c = chainCtx();
    const auto price = [&](const std::string& a) {  // деньги: сколько долларов за единицу, 0 — не деньги
        if (c.stablecoins.count(a)) return 1.0;
        return a == c.wrappedNative || a == "0x0000000000000000000000000000000000000000" ||
               a == "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee" ? bnbUsd : 0.0;
    };
    const double pIn = price(in), pOut = price(got);
    if ((pIn > 0) == (pOut > 0)) return false;
    out.buy = pIn > 0;
    out.token = out.buy ? got : in;
    if (c.baseAssets.count(out.token)) return false;  // BTCB, ETH и подобные — не монеты DEX
    out.user = "0x" + toLower(who.substr(26));
    out.usd = static_cast<double>(num(out.buy ? 0 : 1) / 1e18L) * (out.buy ? pIn : pOut);
    out.amount = static_cast<double>(num(out.buy ? 1 : 0));
    return out.usd > 0 && out.amount > 0;
}

// Подходит ли кошелёк: прибыль на вложенный доллар или 0 — не подходит.
double dexScore(const std::vector<DexPos>& v) {
    if (v.size() < DEX_MIN_COINS) return 0;
    double spent = 0, net = 0, best = 0;
    std::vector<double> hold;
    for (const DexPos& p : v) {
        spent += p.spent;
        net += p.got - p.spent;
        best = std::max(best, p.got - p.spent);
        if (p.sold > 0) hold.push_back(static_cast<double>(p.sold - p.bought) * DEX_BLOCK_SEC);
    }
    if (net - best <= 0 || hold.size() * 2 < v.size()) return 0;
    std::nth_element(hold.begin(), hold.begin() + static_cast<long>(hold.size() / 2), hold.end());
    return hold[hold.size() / 2] >= DEX_MIN_HOLD ? net / spent : 0;
}

// База поиска — отдельный файл: миллион строк чужих сделок не должен
// мешать базе бота. Работает с ней только поток поиска.
sqlite3* g_dexDb = nullptr;

bool dexExec(const std::string& sql) {
    char* err = nullptr;
    if (sqlite3_exec(g_dexDb, sql.c_str(), nullptr, nullptr, &err) == SQLITE_OK) return true;
    std::cerr << "[DEX-ПОИСК] база: " << (err ? err : "?") << std::endl;
    sqlite3_free(err);
    return false;
}

bool dexOpen() {
    const char* p = std::getenv("WHALE_DEX_DB_FILE");
    if (sqlite3_open(p && *p ? p : "whale_dex.db", &g_dexDb) != SQLITE_OK) return false;
    sqlite3_busy_timeout(g_dexDb, 8000);
    return dexExec("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;"
                   // pos — прежний счёт, без количества: по нему прибыль завышена.
                   "DROP TABLE IF EXISTS pos;"
                   "CREATE TABLE IF NOT EXISTS coins (wallet TEXT NOT NULL, token TEXT NOT NULL, spent REAL NOT NULL, "
                   "got REAL NOT NULL, held REAL NOT NULL, bought INTEGER NOT NULL, sold INTEGER NOT NULL, "
                   "PRIMARY KEY (wallet, token)) WITHOUT ROWID;"
                   "CREATE TABLE IF NOT EXISTS cur (id INTEGER PRIMARY KEY CHECK (id=1), block INTEGER NOT NULL)");
}

// До какого блока дочитали; 0 — первый запуск, -1 — база не ответила.
long long dexCursor() {
    sqlite3_stmt* s;
    if (!prepareOrLog(g_dexDb, &s, "SELECT block FROM cur")) return -1;
    const int rc = sqlite3_step(s);
    const long long v = rc == SQLITE_ROW ? sqlite3_column_int64(s, 0) : rc == SQLITE_DONE ? 0 : -1;
    sqlite3_finalize(s);
    return v;
}

// Сделки и место, до которого дошли, — одной записью: сбой посередине не
// посчитает сделки дважды и не потеряет.
bool dexApply(const std::vector<DexTrade>& trades, long long cursor) {
    if (!dexExec("BEGIN IMMEDIATE")) return false;
    sqlite3_stmt *b = nullptr, *q = nullptr;
    bool ok = prepareOrLog(g_dexDb, &b, "INSERT INTO coins(wallet, token, spent, got, held, bought, sold) "
                                        "VALUES(?1,?2,?3,0,?5,?4,0) ON CONFLICT(wallet, token) "
                                        "DO UPDATE SET spent=spent+excluded.spent, held=held+excluded.held") &&
              // Продал больше, чем купил при нас, — в счёт только купленная часть.
              prepareOrLog(g_dexDb, &q, "UPDATE coins SET got=got+?3*min(1.0,held/?5), held=max(0.0,held-?5), "
                                        "sold=CASE WHEN sold=0 THEN ?4 ELSE sold END "
                                        "WHERE wallet=?1 AND token=?2");
    for (const DexTrade& t : trades) {
        if (!ok) break;
        if (t.buy && t.usd < DEX_MIN_BUY_USD) continue;
        sqlite3_stmt* s = t.buy ? b : q;
        sqlite3_reset(s);
        sqlite3_bind_text(s, 1, t.user.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_text(s, 2, t.token.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_double(s, 3, t.usd);
        sqlite3_bind_int64(s, 4, t.block);
        sqlite3_bind_double(s, 5, t.amount);
        ok = sqlite3_step(s) == SQLITE_DONE;
    }
    sqlite3_finalize(b);
    sqlite3_finalize(q);
    ok = ok && dexExec("INSERT OR REPLACE INTO cur(id, block) VALUES(1, " + std::to_string(cursor) + ")") &&
         dexExec("COMMIT");
    if (!ok) dexExec("ROLLBACK");
    return ok;
}

nlohmann::json dexRpc(const char* method, const nlohmann::json& params) {
    // Свой узел, а не общий список бота: лимиты сканера не занимаем.
    const char* e = std::getenv("WHALE_DEX_RPC");
    const std::string url = e && *e ? e : "https://nodes.sequence.app/bsc";
    const nlohmann::json body = {{"jsonrpc", "2.0"}, {"id", 1}, {"method", method}, {"params", params}};
    std::string why;
    const std::string text = httpsCapped(url, body.dump(), 40, DEX_MAX_BYTES, &why);
    const auto r = nlohmann::json::parse(text, nullptr, false);
    if (r.is_object() && r.contains("result")) return r["result"];
    std::cerr << "[DEX-ПОИСК] " << method << ": " << premium::logSafe(why.empty() ? text : why) << std::endl;
    return nlohmann::json();
}

enum class DexStep { FAIL, MORE, DONE };  // сбой, есть что догонять, дошли до конца

// Один шаг: следующий кусок журнала — в базу. chunk — сколько блоков просить:
// после сбоя вдвое меньше (узел мог не осилить ответ), после удачи — снова больше.
DexStep dexScan(long long& chunk) {
    const uint64_t px = nativePriceCachedNanos();
    long long head = 0;
    const auto h = dexRpc("eth_blockNumber", nlohmann::json::array());
    if (!px || !h.is_string() || !hexToLL(h.get<std::string>(), head) || head <= DEX_CONFIRM) return DexStep::FAIL;
    head -= DEX_CONFIRM;
    long long cur = dexCursor();
    if (cur < 0) return DexStep::FAIL;
    // Первый запуск, долгий простой — или узел когда-то назвал блок из
    // будущего: без этого поиск ждал бы его вечно.
    if (cur < head - DEX_CATCHUP || cur > head + DEX_CATCHUP) cur = head - 1;
    if (cur >= head) return DexStep::DONE;
    const long long to = std::min(head, cur + chunk);
    const auto hex = [](long long v) { std::ostringstream o; o << "0x" << std::hex << v; return o.str(); };
    const auto logs = dexRpc("eth_getLogs", {{{"address", DEX_ROUTERS}, {"fromBlock", hex(cur + 1)}, {"toBlock", hex(to)},
                                              {"topics", {DEX_EVENT}}}});
    if (!logs.is_array()) {
        chunk = std::max(50LL, chunk / 2);
        return DexStep::FAIL;
    }
    std::vector<DexTrade> trades;
    for (const auto& l : logs) {
        DexTrade t;
        if (dexParse(l, static_cast<double>(px) / 1e9, t) && t.block > cur && t.block <= to) trades.push_back(std::move(t));
    }
    if (!dexApply(trades, to)) return DexStep::FAIL;
    chunk = std::min(DEX_CHUNK, chunk * 2);
    return to < head ? DexStep::MORE : DexStep::DONE;
}

// Подходящие кошельки, лучшие впереди. Заодно убирает монеты старше 14 дней.
std::vector<std::string> dexPick() {
    dexExec("DELETE FROM coins WHERE bought < " + std::to_string(dexCursor() - DEX_WINDOW));
    std::vector<std::pair<double, std::string>> good;
    std::string who;
    std::vector<DexPos> v;
    const auto close = [&] {
        const double k = dexScore(v);
        if (k > 0) good.emplace_back(-k, who);
        v.clear();
    };
    sqlite3_stmt* s;
    if (prepareOrLog(g_dexDb, &s, "SELECT wallet, spent, got, bought, sold FROM coins ORDER BY wallet")) {
        while (sqlite3_step(s) == SQLITE_ROW) {
            std::string w = safeColumnText(s, 0);
            if (w != who) {
                close();
                who = std::move(w);
            }
            v.push_back({sqlite3_column_double(s, 1), sqlite3_column_double(s, 2), sqlite3_column_int64(s, 3),
                         sqlite3_column_int64(s, 4)});
        }
        sqlite3_finalize(s);
        close();
    }
    std::sort(good.begin(), good.end());
    std::vector<std::string> out;
    for (auto& g : good) out.push_back(std::move(g.second));
    return out;
}

// Найдено поиском по DEX: сегодня (UTC) и всего ещё в базе. Не под dbMutex.
std::pair<int, long long> dexCounts() {
    std::pair<int, long long> r{0, 0};
    std::lock_guard<std::mutex> l(dbMutex);
    sqlite3_stmt* s;
    if (prepareOrLog(db, &s, "SELECT SUM(created_at>=?), COUNT(*) FROM user_whales WHERE user_id=? AND label=?")) {
        sqlite3_bind_int64(s, 1, utcDay() * 86400);
        sqlite3_bind_text(s, 2, SERVICE_CHAT_ID.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_text(s, 3, DEX_LABEL, -1, SQLITE_STATIC);
        if (sqlite3_step(s) == SQLITE_ROW) r = {sqlite3_column_int(s, 0), sqlite3_column_int64(s, 1)};
        sqlite3_finalize(s);
    }
    return r;
}

// Добавить найденных в базу сервисного аккаунта, не больше лимита в сутки.
// seen — уже решённые (в базе, контракт, забанен): второй раз не спрашиваем.
int dexAdd(const std::vector<std::string>& found, std::unordered_set<std::string>& seen) {
    int room = dexLimit() - dexCounts().first, added = 0;
    for (const std::string& a : found) {
        if (room <= 0 || !g_dexOn.load() || !running.load()) break;
        if (seen.count(a)) continue;
        const auto code = dexRpc("eth_getCode", {a, "latest"});
        if (!code.is_string() || !running.load()) continue;  // сбой сети — в следующий раз
        // Код 0xef0100… — обычный кошелёк с расширением (EIP-7702), не контракт.
        if (code != "0x" && !code.get<std::string>().starts_with("0xef0100")) {
            seen.insert(a);
            continue;
        }
        const AddWhaleResult r = addUserWhale(SERVICE_CHAT_ID, a, DEX_LABEL);
        if (r == AddWhaleResult::ERROR) continue;
        seen.insert(a);
        if (r != AddWhaleResult::OK) continue;
        --room;
        ++added;
        std::cout << "[DEX-ПОИСК] в базу сервисного аккаунта: " << a << std::endl;
    }
    if (added) refreshWatchers();
    return added;
}

// Молчащий узел не должен выглядеть работающим поиском.
const char* dexState() {
    if (!g_dexOn.load()) return "остановлен";
    const long long ok = g_dexOkAt.load();
    if (!ok) return "ждёт первого ответа сети";
    return static_cast<long long>(time(nullptr)) - ok > DEX_SILENT_SEC ? "⚠️ сеть не отвечает" : "ищет";
}

void dexLoop() {
    if (!dexOpen()) {
        std::cerr << "[DEX-ПОИСК] база не открылась — поиск не работает" << std::endl;
        return;
    }
    long long chunk = DEX_CHUNK;
    std::unordered_set<std::string> seen;
    auto pick = std::chrono::steady_clock::now();
    while (running.load()) {
        int wait = 90;
        try {
            if (g_dexOn.load()) {
                const DexStep r = dexScan(chunk);
                if (r == DexStep::MORE) wait = 5;
                if (r == DexStep::DONE) g_dexOkAt.store(static_cast<long long>(time(nullptr)));
                if (r == DexStep::DONE && std::chrono::steady_clock::now() >= pick) {
                    dexAdd(dexPick(), seen);
                    pick = std::chrono::steady_clock::now() + std::chrono::hours(1);
                }
            }
        } catch (const std::exception& e) {
            std::cerr << "[DEX-ПОИСК] " << e.what() << std::endl;
        }
        for (int i = 0; i < wait * 10 && running.load(); i++) std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
}
}  // namespace

void initAutobase() {
    std::lock_guard<std::mutex> l(dbMutex);
    sqlite3_stmt* s;
    if (prepareOrLog(db, &s, "SELECT 1 FROM state WHERE key='auto_dex' AND value='0'")) {
        g_dexOn.store(sqlite3_step(s) != SQLITE_ROW);
        sqlite3_finalize(s);
    }
    sqlite3_exec(db,
                 "CREATE TABLE IF NOT EXISTS auto_woke (net TEXT NOT NULL, address TEXT NOT NULL, "
                 "at INTEGER NOT NULL, PRIMARY KEY (net, address))",
                 nullptr, nullptr, nullptr);
    for (int i = 0; i < NETS; i++) {
        if (prepareOrLog(db, &s, "SELECT value FROM state WHERE key=?")) {
            sqlite3_bind_text(s, 1, KEY[i], -1, SQLITE_STATIC);
            if (sqlite3_step(s) == SQLITE_ROW) g_on[i].store(safeColumnText(s, 0) != "0");
            sqlite3_finalize(s);
        }
    }
    for (Tally* t : {&g_pruned, &g_banned}) {
        for (int i = 0; i < NETS; i++) {
            if (!prepareOrLog(db, &s, "SELECT value FROM state WHERE key=?")) continue;
            sqlite3_bind_text(s, 1, t->key[i], -1, SQLITE_STATIC);
            long long d = -1, today = 0, all = 0;
            if (sqlite3_step(s) == SQLITE_ROW &&
                std::sscanf(safeColumnText(s, 0).c_str(), "%lld:%lld:%lld", &d, &today, &all) == 3) {
                t->day[i] = d;
                t->today[i] = today;
                t->total[i] = all;
            }
            sqlite3_finalize(s);
        }
    }
    std::lock_guard<std::mutex> m(g_mx);
    rollDay();
    const long long dayStart = g_day * 86400;
    if (prepareOrLog(db, &s, "SELECT SUM(label='auto-bsc'), SUM(label='auto-hl') FROM user_whales "
                             "WHERE user_id=? AND created_at>=?")) {
        sqlite3_bind_text(s, 1, SERVICE_CHAT_ID.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_int64(s, 2, dayStart);
        if (sqlite3_step(s) == SQLITE_ROW) {
            g_today[0] = sqlite3_column_int(s, 0);
            g_today[1] = sqlite3_column_int(s, 1);
        }
        sqlite3_finalize(s);
    }
    std::cout << "[AUTO] поиск китов: BSC " << (g_on[0] ? "вкл" : "выкл") << ", Hyperliquid "
              << (g_on[1] ? "вкл" : "выкл") << ", Bitcoin " << (g_on[2] ? "вкл" : "выкл")
              << ", торговля на DEX " << (g_dexOn ? "вкл" : "выкл") << std::endl;
    // Последним: поток уже видит, включён ли поиск.
    if (chainCtx().coingeckoPlatform == "binance-smart-chain") std::thread(dexLoop).detach();
}

void autoSeed(AutoNet n, int addedToday) {
    std::lock_guard<std::mutex> m(g_mx);
    rollDay();
    g_today[static_cast<int>(n)] = addedToday;
}

bool autoEnabled(AutoNet n) { return g_on[static_cast<int>(n)].load(std::memory_order_relaxed); }

bool autoRoom(AutoNet n) {
    const int i = static_cast<int>(n);
    if (!g_on[i].load(std::memory_order_relaxed)) return false;
    std::lock_guard<std::mutex> m(g_mx);
    rollDay();
    return g_today[i] < limits()[i];
}

void autoCounted(AutoNet n) {
    std::lock_guard<std::mutex> m(g_mx);
    rollDay();
    ++g_today[static_cast<int>(n)];
}

int autoToday(AutoNet n) {
    std::lock_guard<std::mutex> m(g_mx);
    rollDay();
    return g_today[static_cast<int>(n)];
}

namespace {
// Не под dbMutex: пишет в state сама.
void bump(Tally& t, AutoNet n, int count) {
    if (count <= 0) return;
    const int i = static_cast<int>(n);
    std::string v;
    {
        std::lock_guard<std::mutex> m(g_mx);
        const long long d = utcDay();
        if (t.day[i] != d) { t.day[i] = d; t.today[i] = 0; }
        t.today[i] += count;
        t.total[i] += count;
        v = std::to_string(t.day[i]) + ":" + std::to_string(t.today[i]) + ":" + std::to_string(t.total[i]);
    }
    std::lock_guard<std::mutex> l(dbMutex);
    sqlite3_stmt* s;
    if (prepareOrLog(db, &s, "INSERT OR REPLACE INTO state(key, value) VALUES(?, ?)")) {
        sqlite3_bind_text(s, 1, t.key[i], -1, SQLITE_STATIC);
        sqlite3_bind_text(s, 2, v.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_step(s);
        sqlite3_finalize(s);
    }
}

// Сегодня и всего — под g_mx.
std::pair<long long, long long> tallyOf(const Tally& t, int i) {
    return {t.day[i] == utcDay() ? t.today[i] : 0, t.total[i]};
}
}  // namespace

void autoPruned(AutoNet n, int count) { bump(g_pruned, n, count); }

void autoBanned(AutoNet n, int count) { bump(g_banned, n, count); }

void autoWoke(AutoNet n, const std::string& addr) {
    // До пересборки списка (раз в час) проснувшийся на BSC ещё числится
    // спящим, и каждая его сделка зовёт сюда — в базу идём раз в 30 дней.
    constexpr long long COLD_SEC = 30LL * 86400LL;  // как AUTO_IDLE_SEC в main.cpp
    const long long now = static_cast<long long>(time(nullptr));
    static std::mutex mx;
    static std::unordered_map<std::string, long long> seen;
    {
        std::lock_guard<std::mutex> m(mx);
        long long& at = seen[ARG[static_cast<int>(n)] + std::string(":") + addr];
        if (at > now - COLD_SEC) return;
        at = now;
    }
    std::lock_guard<std::mutex> l(dbMutex);
    sqlite3_stmt* s;
    bool cold = false;
    if (prepareOrLog(db, &s, "SELECT 1 FROM user_whales uw JOIN whale_addresses wa ON wa.id=uw.whale_id "
                             "WHERE uw.user_id=? AND wa.address=? AND uw.created_at>0 AND uw.created_at<? LIMIT 1")) {
        sqlite3_bind_text(s, 1, SERVICE_CHAT_ID.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_text(s, 2, addr.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_int64(s, 3, now - COLD_SEC);
        cold = sqlite3_step(s) == SQLITE_ROW;
        sqlite3_finalize(s);
    }
    if (!cold) return;
    if (prepareOrLog(db, &s, "INSERT INTO auto_woke(net, address, at) VALUES(?,?,?) "
                             "ON CONFLICT(net, address) DO UPDATE SET at=excluded.at "
                             "WHERE auto_woke.at < excluded.at - ?")) {
        sqlite3_bind_text(s, 1, ARG[static_cast<int>(n)], -1, SQLITE_STATIC);
        sqlite3_bind_text(s, 2, addr.c_str(), -1, SQLITE_TRANSIENT);
        sqlite3_bind_int64(s, 3, now);
        sqlite3_bind_int64(s, 4, COLD_SEC);
        if (sqlite3_step(s) == SQLITE_DONE && sqlite3_changes(db) > 0)
            std::cout << "[AUTO] спящий кошелёк проснулся (" << NAME[static_cast<int>(n)] << "): " << addr << std::endl;
        sqlite3_finalize(s);
    }
}

int autoLimit(AutoNet n) { return limits()[static_cast<int>(n)]; }

double autoMinUsd(AutoNet n) { return minUsd()[static_cast<int>(n)]; }

void autobaseCommand(const std::string& owner, const std::string& arg) {
    // Сейчас в базе: найденные поиском и ещё не убранные. Всего добавлено =
    // в базе + удалено + забанено (повторно найденный считается дважды).
    long long inBase[NETS] = {0, 0, btcAutoCount()};
    {
        std::lock_guard<std::mutex> l(dbMutex);
        sqlite3_stmt* s;
        if (prepareOrLog(db, &s, "SELECT SUM(label='auto-bsc'), SUM(label='auto-hl') FROM user_whales WHERE user_id=?")) {
            sqlite3_bind_text(s, 1, SERVICE_CHAT_ID.c_str(), -1, SQLITE_TRANSIENT);
            if (sqlite3_step(s) == SQLITE_ROW) {
                inBase[0] = sqlite3_column_int64(s, 0);
                inBase[1] = sqlite3_column_int64(s, 1);
            }
            sqlite3_finalize(s);
        }
    }
    std::istringstream in(arg);
    std::string net, act;
    in >> net >> act;
    if (!net.empty()) {
        const bool on = act == "on", off = act == "off";
        int idx = -2;
        if (net == "all") idx = -1;
        for (int i = 0; i < NETS; i++) if (net == ARG[i]) idx = i;
        if (net == "dex") idx = NETS;
        if (idx == -2 || (!on && !off)) {
            sendMsg(owner, "Использование: <code>/autobase</code> — состояние\n"
                           "<code>/autobase bsc off</code> · <code>/autobase hl on</code> · "
                           "<code>/autobase btc off</code> · <code>/autobase dex off</code> · "
                           "<code>/autobase all on</code>");
            return;
        }
        for (int i = 0; i < NETS; i++) {
            if (idx != -1 && idx != i) continue;
            g_on[i].store(on);
            saveFlag(KEY[i], on);
        }
        if (idx == -1 || idx == NETS) {
            g_dexOn.store(on);
            saveFlag("auto_dex", on);
        }
    }
    // Числа — таблицами в <pre>: моноширинный шрифт держит столбцы ровно.
    // Ширина строки 33 знака — влезает в экран телефона без переноса.
    std::pair<long long, long long> pr[NETS], bn[NETS];
    {
        std::lock_guard<std::mutex> m(g_mx);
        for (int i = 0; i < NETS; i++) {
            pr[i] = tallyOf(g_pruned, i);
            bn[i] = tallyOf(g_banned, i);
        }
    }
    const ServiceBaseStats sb = serviceBaseStats();

    std::ostringstream t;
    t << "🐋 <b>Автопоиск китов</b>\n";
    for (int i = 0; i < NETS; i++) {
        const AutoNet n = static_cast<AutoNet>(i);
        t << "\n" << (g_on[i] ? "🟢 " : "⚪️ ") << "<b>" << NAME[i] << "</b> — " << (g_on[i] ? "ищет" : "остановлен")
          << ", от ";
        if (n == AutoNet::BTC) {
            std::ostringstream b;
            b << btcAutoMinBtc();
            t << b.str() << " BTC";
        } else {
            t << money(minUsd()[i]);
        }
    }
    const auto dex = dexCounts();
    t << "\n" << (g_dexOn ? "🟢 " : "⚪️ ") << "<b>Торговля на DEX (BSC)</b> — " << dexState()
      << "\n     сегодня " << dex.first << "/" << dexLimit() << ", в базе " << num(dex.second);

    auto today = [&](int i) {
        return std::to_string(autoToday(static_cast<AutoNet>(i))) + "/" + std::to_string(limits()[i]);
    };
    t << "\n\n<b>Найдено поиском</b>\n<pre>" << row("", "BSC", "HL", "BTC") << "\n" << row("Сегодня", "", "", "")
      << "\n" << row(" найдено", today(0), today(1), today(2))
      << "\n" << row(" удалено", "—", "—", num(pr[2].first))
      << "\n" << row(" бан", num(bn[0].first), num(bn[1].first), num(bn[2].first))
      << "\n" << row("Всего", "", "", "");
    std::string found[NETS], pruned[NETS], banned[NETS], base[NETS];
    for (int i = 0; i < NETS; i++) {
        found[i] = num(inBase[i] + pr[i].second + bn[i].second);
        // BSC и Hyperliquid за бездействие не удаляют — усыпляют.
        pruned[i] = i == 2 ? num(pr[i].second) : "—";
        banned[i] = num(bn[i].second);
        base[i] = num(inBase[i]);
    }
    t << "\n" << row(" найдено", found[0], found[1], found[2]) << "\n" << row(" удалено", pruned[0], pruned[1], pruned[2])
      << "\n" << row(" бан", banned[0], banned[1], banned[2]) << "\n" << row(" в базе", base[0], base[1], base[2])
      << "</pre>";
    // Сегодняшнее число берётся из базы при запуске: в нём и то, что
    // добавили до лимита (версии без лимита), поэтому бывает больше.
    std::string full;
    for (int i = 0; i < NETS; i++)
        if (autoToday(static_cast<AutoNet>(i)) >= limits()[i]) full += std::string(full.empty() ? "" : ", ") + NAME[i];
    if (dex.first >= dexLimit()) full += std::string(full.empty() ? "" : ", ") + "торговля на DEX";
    if (!full.empty()) t << "\n⛔ Лимит на сегодня выбран: " << full << ". Новые — с 00:00 UTC.";
    if (g_on[1]) t << "\n📈 Hyperliquid: " << hlAutoStatus() << ".";

    t << "\n\n📦 <b>Вся база сервисного аккаунта</b>\n<pre>" << row("", "BSC", "HL", "BTC")
      << "\n" << row("Кошельков", num(sb.evm), num(sb.evm), num(sb.btc))
      << "\n" << row(" импорт", num(sb.evm - sb.evmAuto), num(sb.evm - sb.evmAuto), num(sb.btc - sb.btcAuto))
      << "\n" << row(" поиском", num(sb.evmAuto), num(sb.evmAuto), num(sb.btcAuto))
      << "\n" << row("Спят", num(sb.bscSleep), num(sb.hlSleep), "—")
      << "\n" << row("Проснулись", "", "", "")
      << "\n" << row(" сегодня", num(sb.wokeToday[0]), num(sb.wokeToday[1]), "—")
      << "\n" << row(" всего", num(sb.wokeAll[0]), num(sb.wokeAll[1]), "—") << "</pre>"
      << "\n😴 Спят на обеих сетях: <b>" << num(sb.bothSleep) << "</b> из " << num(sb.evm)
      << "\nИтого кошельков: <b>" << num(sb.evm + sb.btc) << "</b>"
      << "\n<i>Адрес 0x один на BSC и Hyperliquid — в итог входит один раз.</i>";

    t << "\n\nℹ️ <b>Что значат строки</b>"
         "\n• <b>спят</b> — 30 дней без сделок в этой сети. Кошелёк не удаляется и просыпается "
         "на первой же сделке. Спит отдельно в каждой сети: торгует на BSC, но не на Hyperliquid — "
         "спит только на Hyperliquid. Касается и импорта, и найденных поиском."
         "\n• <b>проснулись</b> — спавшие, которые снова торгуют. На BSC будит и крупный вывод "
         "с биржи себе (от $10k): кит готовится покупать."
         "\n• <b>удалено</b> — только Bitcoin: найденный поиском кошелёк месяц без движений и меньше 0,2 BTC. "
         "Без бана — снова крупно выведет с биржи, найдётся снова."
         "\n• <b>бан</b> — навсегда: боты на BSC и Hyperliquid, сервисы и биржи в Bitcoin (1000+ транзакций)."
         "\n• <b>торговля на DEX</b> — трейдеры монет BSC, переводы с бирж здесь ни при чём: за 14 дней "
         "купил от 10 монет, в плюсе и без самой удачной, обычно держит от 30 секунд. В таблицах — в строке «поиском»."
         "\n\n⚙️ <b>Управление</b>"
         "\n<code>/autobase bsc off</code> — остановить (или <code>hl</code>, <code>btc</code>, <code>dex</code>, <code>all</code>)"
         "\n<code>/autobase bsc on</code> — включить";
    sendMsg(owner, t.str());
}
