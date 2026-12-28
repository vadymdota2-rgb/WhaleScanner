// Транзакции базы биткоина на настоящей SQLite: сбой записи посреди блока,
// чужой писатель посреди транзакции (так 23 октября встала запись блоков),
// кривой вклад блока при откате цепочки. Запуск: tests/run.sh
#include "../btc_chain.cpp"
#include "../btc_etf_book.h"
std::atomic<bool> running{true};
void autoSeed(AutoNet, int) {}
bool autoRoom(AutoNet) { return false; }
void autoCounted(AutoNet) {}
void autoBanned(AutoNet, int) {}
static int fails = 0;
#define CHECK(c) do { if (!(c)) { std::cerr << "FAIL " #c " line " << __LINE__ << std::endl; ++fails; } } while (0)
static long long count(const char* sql) {
    sqlite3_stmt* s = nullptr; long long n = -1;
    if (sqlite3_prepare_v2(g_btcDb, sql, -1, &s, nullptr) == SQLITE_OK && sqlite3_step(s) == SQLITE_ROW) n = sqlite3_column_int64(s, 0);
    sqlite3_finalize(s); return n;
}
int main() {
    char dir[] = "/tmp/btc-tx-XXXXXX";
    if (!mkdtemp(dir)) return 2;
    const std::string db = std::string(dir) + "/t.db";
    setenv("WHALE_BTC_DB_FILE", db.c_str(), 1);
    CHECK(openDb());
    // 1. Ошибка записи посреди транзакции — откат всего, false, база свободна.
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        bool ok = inTx([] {
            execSql("INSERT INTO btc_state(k, v) VALUES('a', '1')");
            sqlite3_stmt* s = nullptr;
            prep(&s, "INSERT INTO btc_labels(address, ex, how) VALUES(?, NULL, 'x')");  // NOT NULL
            bindText(s, 1, "x");
            stepW(s);
            sqlite3_finalize(s);
        });
        CHECK(!ok);
        CHECK(sqlite3_get_autocommit(g_btcDb));
        CHECK(count("SELECT COUNT(*) FROM btc_state WHERE k='a'") == 0);
        // 2. Следующая транзакция проходит.
        ok = inTx([] { execSql("INSERT INTO btc_state(k, v) VALUES('b', '1')"); });
        CHECK(ok);
        CHECK(count("SELECT COUNT(*) FROM btc_state WHERE k='b'") == 1);
    }
    // 3. Чужой писатель посреди нашей транзакции (как whale_api 23.10) —
    //    ждёт, а не ломает её; COMMIT проходит.
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        sqlite3* other = nullptr;
        sqlite3_open(db.c_str(), &other);
        sqlite3_busy_timeout(other, 200);
        int otherRc = -1;
        bool ok = inTx([&] {
            sqlite3_stmt* r = nullptr;
            prep(&r, "SELECT COUNT(*) FROM btc_labels");
            sqlite3_step(r);
            otherRc = sqlite3_exec(other, "INSERT INTO btc_case(lower, addr) VALUES('q', 'Q')", nullptr, nullptr, nullptr);
            sqlite3_stmt* w = nullptr;
            prep(&w, "INSERT INTO btc_state(k, v) VALUES('c', '1')");
            stepW(w);
            sqlite3_finalize(w);
            sqlite3_finalize(r);
        });
        CHECK(otherRc == SQLITE_BUSY);
        CHECK(ok);
        CHECK(count("SELECT COUNT(*) FROM btc_state WHERE k='c'") == 1);
        sqlite3_close(other);
    }
    // 4. Кривой вклад блока в потоки при откате цепочки не бросает исключение.
    {
        Scanner sc;
        { std::lock_guard<std::mutex> l(g_btcDbMutex); CHECK(sc.init()); }
        {
            std::lock_guard<std::mutex> l(g_btcDbMutex);
            execSql("INSERT INTO btc_blocks(height, hash, ts, flow) VALUES(99, 'old', 1000, '{\"Binance\":[\"x\",1,2,3]}')");
        }
        Block b; b.height = 100; b.prev = std::string(64, 'a');
        bool threw = false;
        try { (void)sc.process(b); } catch (...) { threw = true; }
        CHECK(!threw);
        CHECK(count("SELECT COUNT(*) FROM btc_blocks WHERE height=99") == 0);
    }
    // ── Метки фондов ETF (btc_etf.cpp) ──
    auto exec1 = [](const char* sql) {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        CHECK(sqlite3_exec(g_btcDb, sql, nullptr, nullptr, nullptr) == SQLITE_OK);
    };
    const std::string book0 = BTC_ETF_BOOK[0].first, book1 = BTC_ETF_BOOK[1].first;
    // 5. Список фонда — метки при запуске.
    CHECK(etfFund(book0) == "BITB");
    // 6. Адрес, которого больше нет в списке фонда, снимается; выученная
    //    метка биржи с кошелька фонда — тоже; проверенная вручную — нет.
    exec1("INSERT INTO btc_etf_addr(address, fund, how) VALUES('bc1qstale', 'BITB', 'seed')");
    // 6а. Фонд сменил тикер (ARKB → TBIT): разметка и очередь — под нынешним.
    exec1("INSERT INTO btc_etf_addr(address, fund, how) VALUES('bc1qarkb', 'ARKB', 'import')");
    exec1("INSERT INTO btc_etf_import(address, fund) VALUES('bc1qarkq', 'ARKB')");
    {
        const std::string sql = "INSERT INTO btc_labels(address, ex, how) VALUES('" + book0 + "', 'Coinbase', 'cospend'),"
                                "('" + book1 + "', 'Coinbase', 'seed')";
        exec1(sql.c_str());
    }
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        etfOpen(g_btcDb);
        CHECK(sqlite3_get_autocommit(g_btcDb));
    }
    CHECK(etfFund("bc1qstale").empty());
    CHECK(etfFund("bc1qarkb") == "TBIT");
    CHECK(count("SELECT COUNT(*) FROM btc_etf_addr WHERE fund='ARKB'") == 0);
    CHECK(count("SELECT COUNT(*) FROM btc_etf_import WHERE address='bc1qarkq' AND fund='TBIT'") == 1);
    exec1("DELETE FROM btc_etf_import");
    exec1("DELETE FROM btc_etf_addr WHERE address='bc1qarkb'");
    CHECK(count("SELECT COUNT(*) FROM btc_etf_addr WHERE address='bc1qstale'") == 0);
    CHECK(count(("SELECT COUNT(*) FROM btc_labels WHERE address='" + book0 + "'").c_str()) == 0);
    CHECK(count(("SELECT COUNT(*) FROM btc_labels WHERE address='" + book1 + "'").c_str()) == 1);
    CHECK(count("SELECT COUNT(*) FROM btc_etf_addr WHERE how='seed'") == static_cast<long long>(BTC_ETF_BOOK.size()));
    // 7. /import: повтор адреса — одна разметка; опубликованное фондом — не
    //    тронуто; кошелёк из базы китов — помечен.
    exec1("INSERT INTO btc_watch(address, src) VALUES('bc1qwhale', 'import')");
    {
        EtfImportResult r = btcEtfImport({"bc1qnew", "bc1qnew", book0, "bc1qwhale"}, "IBIT");
        CHECK(!r.failed);
        CHECK(r.queued == 2 && r.seed == 1 && r.inBase == 1 && r.dup == 0);
        CHECK(count("SELECT COUNT(*) FROM btc_etf_import") == 2);
        // Тот же список ещё раз, пока очередь не разобрана, — «уже этого фонда».
        EtfImportResult again = btcEtfImport({"bc1qnew"}, "IBIT");
        CHECK(again.dup == 1 && again.queued == 0);
    }
    // 8. Не тикер фонда — сбой, очередь не тронута.
    {
        EtfImportResult r = btcEtfImport({"bc1qother"}, "<b>x");
        CHECK(r.failed);
        CHECK(count("SELECT COUNT(*) FROM btc_etf_import") == 2);
    }
    // 9. Сбой записи посреди списка — откат всего списка, в отчёте сбой.
    exec1("CREATE TRIGGER boom BEFORE INSERT ON btc_etf_import WHEN NEW.address = 'bc1qboom' "
          "BEGIN SELECT RAISE(ABORT, 'boom'); END");
    {
        EtfImportResult r = btcEtfImport({"bc1qfirst", "bc1qboom"}, "FBTC");
        CHECK(r.failed);
        CHECK(count("SELECT COUNT(*) FROM btc_etf_import WHERE address='bc1qfirst'") == 0);
        CHECK(sqlite3_get_autocommit(g_btcDb));
    }
    exec1("DROP TRIGGER boom");
    // 10. Разметка с блоком: метки встают, выученная метка биржи снимается,
    //     опубликованное фондом не переписывается, очередь — пустая.
    exec1("INSERT INTO btc_labels(address, ex, how) VALUES('bc1qnew', 'Kraken', 'sweep')");
    exec1(("INSERT INTO btc_etf_import(address, fund) VALUES('" + book1 + "', 'IBIT')").c_str());
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        int n = -2;
        EtfLabels got;
        CHECK(inTx([&] { n = etfDrainLabels(g_btcDb, got); }));
        CHECK(n == 2 && got.size() == 2);
        // До etfRemember (после COMMIT блока) карта в памяти — прежняя.
        CHECK(etfFund("bc1qnew").empty());
        etfRemember(got);
    }
    CHECK(etfFund("bc1qnew") == "IBIT" && etfFund("bc1qwhale") == "IBIT");
    CHECK(etfFund(book1) == "BITB");
    CHECK(count("SELECT COUNT(*) FROM btc_labels WHERE address='bc1qnew'") == 0);
    CHECK(count("SELECT COUNT(*) FROM btc_etf_import") == 0);
    // 11. Разметка легла, а блок откатили (сбой другой записи) — карта в
    //     памяти не меняется, очередь остаётся.
    exec1("INSERT INTO btc_etf_import(address, fund) VALUES('bc1qrb', 'HODL')");
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        EtfLabels got;
        CHECK(!inTx([&] {
            CHECK(etfDrainLabels(g_btcDb, got) == 1);
            ++g_txErrs;
        }));
    }
    CHECK(etfFund("bc1qrb").empty());
    CHECK(count("SELECT COUNT(*) FROM btc_etf_import WHERE address='bc1qrb'") == 1);
    exec1("DELETE FROM btc_etf_import");
    // 11б. Сбой записи разметки — -1, карта в памяти не меняется.
    exec1("INSERT INTO btc_etf_import(address, fund) VALUES('bc1qlate', 'TBIT')");
    exec1("CREATE TRIGGER boom2 BEFORE INSERT ON btc_etf_addr BEGIN SELECT RAISE(ABORT, 'boom'); END");
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        int n = 0;
        EtfLabels got;
        CHECK(!inTx([&] {
            n = etfDrainLabels(g_btcDb, got);
            if (n < 0) ++g_txErrs;
        }));
        CHECK(got.empty());
        CHECK(n == -1);
    }
    CHECK(etfFund("bc1qlate").empty());
    CHECK(count("SELECT COUNT(*) FROM btc_etf_import") == 1);
    exec1("DROP TRIGGER boom2");
    // 12. /statsbtc: имя фонда — экранировано.
    exec1("INSERT INTO btc_etf_addr(address, fund, how) VALUES('bc1qodd', '<i>', 'import')");
    {
        std::lock_guard<std::mutex> l(g_btcDbMutex);
        const std::string st = etfStats(g_btcDb);
        CHECK(st.find("&lt;i&gt;") != std::string::npos && st.find("<i>") == std::string::npos);
        CHECK(st.find("В очереди на разметку: 1") != std::string::npos);
    }
    // 13. Блок с обозревателя (Esplora): с 08.12.2026 открытые узлы полный
    //     блок не отдают, и сканер стоял. Суммы — целые сатоши в пределах.
    CHECK(esSats(json(0)) == 0);
    CHECK(esSats(json(21000000LL * SAT)) == 21000000LL * SAT);
    CHECK(esSats(json(21000000LL * SAT + 1)) == -1);
    CHECK(esSats(json(-1)) == -1);
    CHECK(esSats(json(1.5)) == -1);
    CHECK(esSats(json("5")) == -1);
    CHECK(esSats(json(18446744073709551615ULL)) == -1);
    {
        const std::string H(64, 'a'), P(64, 'b'), T1(64, 'c'), T2(64, 'd');
        auto hdr = [&](long long height, long long txs, long long ts, const std::string& prev) {
            return json{{"id", H}, {"height", height}, {"tx_count", txs}, {"timestamp", ts}, {"previousblockhash", prev}};
        };
        const long long now = nowSec();
        Block b; b.hash = H; b.height = 10; long long n = 0;
        CHECK(parseEsHeader(hdr(10, 2, now - 60, P), b, n) && n == 2 && b.ts == now - 60 && b.prev == P);
        CHECK(!parseEsHeader(hdr(11, 2, now, P), b, n));                 // не та высота
        CHECK(!parseEsHeader(hdr(10, 0, now, P), b, n));                 // пустой блок
        CHECK(!parseEsHeader(hdr(10, ES_TX_MAX + 1, now, P), b, n));     // столько не бывает
        CHECK(!parseEsHeader(hdr(10, 2, now + 7201, P), b, n));          // из будущего
        CHECK(!parseEsHeader(hdr(10, 2, now, "x"), b, n));               // нет предыдущего
        json other = hdr(10, 2, now, P); other["id"] = P;
        CHECK(!parseEsHeader(other, b, n));                              // чужой блок
        CHECK(!parseEsHeader(json::array(), b, n));
        // Страница: coinbase (prevout null) и обычная транзакция; выход без
        // адреса (OP_RETURN) — пустой адрес, а не отказ.
        const json cb = {{"txid", T1}, {"vin", json::array({{{"is_coinbase", true}, {"prevout", nullptr}}})},
                         {"vout", json::array({{{"scriptpubkey_address", "bc1qminer"}, {"value", 312500000}}})}};
        const json tx = {{"txid", T2},
                         {"vin", json::array({{{"is_coinbase", false},
                                               {"prevout", {{"scriptpubkey_address", "bc1qfrom"}, {"value", 1713518754}}}}})},
                         {"vout", json::array({{{"scriptpubkey_address", "bc1qto"}, {"value", 1713385359}},
                                               {{"scriptpubkey_type", "op_return"}, {"value", 0}}})}};
        std::vector<BTx> got;
        CHECK(parseEsTxs(json::array({cb, tx}), got) && got.size() == 2);
        if (got.size() == 2) {
            CHECK(got[0].coinbase && got[0].in.empty() && got[0].out.size() == 1 && got[0].out[0].sats == 312500000);
            CHECK(!got[1].coinbase && got[1].txid == T2 && got[1].in.size() == 1 && got[1].in[0].addr == "bc1qfrom" &&
                  got[1].in[0].sats == 1713518754);
            CHECK(got[1].out.size() == 2 && got[1].out[0].addr == "bc1qto" && got[1].out[1].addr.empty());
        }
        auto bad = [&](const std::function<void(json&)>& spoil) {
            json t = tx;
            spoil(t);
            std::vector<BTx> v;
            return !parseEsTxs(json::array({t}), v);
        };
        CHECK(bad([](json& t) { t["txid"] = "zz"; }));
        CHECK(bad([](json& t) { t["vin"][0].erase("prevout"); }));                        // вход без prevout
        CHECK(bad([](json& t) { t["vin"][0]["is_coinbase"] = "true"; t["vin"][0]["prevout"] = nullptr; }));
        CHECK(bad([](json& t) { t["vin"][0]["prevout"]["value"] = 17.13; }));            // биткоины, а не сатоши
        CHECK(bad([](json& t) { t["vout"][0]["value"] = -1; }));
        CHECK(bad([](json& t) { t["vout"][0] = 5; }));
        CHECK(bad([](json& t) { t.erase("vout"); }));
        CHECK(bad([](json& t) { t["vin"] = json::object(); }));
        std::vector<BTx> v;
        CHECK(!parseEsTxs(json::object(), v));
        CHECK(!parseEsTxs(json::array({5}), v));
    }
    // 14. Обозреватели — по кругу (лимит blockstream: 700 запросов в час, а
    //     блок — ~140 страниц): поровну; отдыхающего не спрашиваем вовсе
    //     (28.12.2026: «последним» — и оба отказавших получали каждый запрос).
    {
        const long long now = nowSec();
        g_esRest[0] = 0; g_esRest[1] = 0;
        CHECK((esOrder(0, now) == std::vector<size_t>{0, 1}));
        CHECK((esOrder(1, now) == std::vector<size_t>{1, 0}));
        CHECK((esOrder(7, now) == std::vector<size_t>{1, 0}));
        g_esRest[0] = now + 60;
        CHECK((esOrder(0, now) == std::vector<size_t>{1}));
        CHECK((esOrder(1, now) == std::vector<size_t>{1}));
        g_esRest[1] = now + 60;
        CHECK(esOrder(1, now).empty());
        CHECK(esOrder(0, now).empty());
        g_esRest[0] = now;   // отдых кончился ровно сейчас — снова спрашиваем
        CHECK((esOrder(0, now) == std::vector<size_t>{0}));
        // Все отдыхают — ни одного запроса, сразу «нет».
        g_esRest[0] = now + 60;
        const long long esF = g_bs.esFails.load();
        CHECK(!esGet("/blocks/tip/height", 1, [](const std::string&) { return true; }));
        CHECK(g_bs.esFails.load() == esF && g_esRest[0].load() == now + 60);   // не спрашивали
        g_esRest[0] = 0; g_esRest[1] = 0;
    }
    // 15. Пауза между запросами сервису: blockstream — 700 в час без ключа,
    //     страницы шли через 0,25 с — 429 у обоих и полтора суток простоя.
    {
        CHECK(ES_GAP_MS >= 3600LL * 1000 / 700);       // не чаще лимита blockstream
        CHECK(BCI_GAP_MS >= 10000);                    // blockchain.info — раз в 10 с
        CHECK(gapLeft(0, 5000, 6000) == 0);            // ещё не спрашивали
        CHECK(gapLeft(1000, 1000, 6000) == 6000);
        CHECK(gapLeft(1000, 4000, 6000) == 3000);
        CHECK(gapLeft(1000, 7000, 6000) == 0);         // ровно пауза — можно
        CHECK(gapLeft(1000, 7001, 6000) == 0);
        std::atomic<long long> last{0};
        CHECK(waitGap(last, 6000) && last.load() > 0);  // первый — без ожидания
        const bool was = g_btcRunning.load();
        g_btcRunning = true;                           // сканер работает — ждёт паузу
        const long long t0 = steadyMs();
        CHECK(waitGap(last, 150) && steadyMs() - t0 >= 140);
        g_btcRunning = false;                          // останавливается — не ждёт
        CHECK(!waitGap(last, 60000));
        g_btcRunning = was;
    }
    // 16. Блок с blockchain.info (rawblock): весь блок одним ответом.
    {
        const std::string H(64, 'a'), P(64, 'b'), T1(64, 'c'), T2(64, 'd');
        const long long now = nowSec();
        const json cb = {{"hash", T1},
                         {"inputs", json::array({{{"prev_out", {{"n", 4294967295LL}, {"value", 0}, {"tx_index", 0}}}}})},
                         {"out", json::array({{{"addr", "bc1qminer"}, {"value", 312500000}},
                                              {{"script", "6a24aa21"}, {"value", 0}}})}};
        const json tx = {{"hash", T2},
                         {"inputs", json::array({{{"prev_out", {{"addr", "bc1qfrom"}, {"value", 1713518754}, {"n", 1}}}},
                                                 {{"prev_out", {{"value", 5000}, {"n", 0}}}}})},
                         {"out", json::array({{{"addr", "bc1qto"}, {"value", 1713385359}}})}};
        const json blk = {{"hash", H}, {"height", 10}, {"main_chain", true}, {"n_tx", 2}, {"time", now - 60},
                          {"prev_block", P}, {"tx", json::array({cb, tx})}};
        Block b; b.hash = H; b.height = 10;
        CHECK(parseBciBlock(blk, b));
        CHECK(b.ts == now - 60 && b.prev == P && b.txs.size() == 2);
        if (b.txs.size() == 2) {
            CHECK(b.txs[0].coinbase && b.txs[0].in.empty() && b.txs[0].txid == T1);
            CHECK(b.txs[0].out.size() == 2 && b.txs[0].out[0].sats == 312500000 && b.txs[0].out[1].addr.empty());
            CHECK(!b.txs[1].coinbase && b.txs[1].in.size() == 2 && b.txs[1].in[0].addr == "bc1qfrom" &&
                  b.txs[1].in[0].sats == 1713518754 && b.txs[1].in[1].addr.empty() && b.txs[1].in[1].sats == 5000);
            CHECK(b.txs[1].out.size() == 1 && b.txs[1].out[0].addr == "bc1qto" && b.txs[1].out[0].sats == 1713385359);
        }
        auto bad = [&](const std::function<void(json&)>& spoil) {
            json j = blk;
            spoil(j);
            Block x; x.hash = H; x.height = 10;
            return !parseBciBlock(j, x);
        };
        CHECK(bad([&](json& j) { j["hash"] = P; }));                               // чужой блок
        CHECK(bad([](json& j) { j["height"] = 11; }));                             // не та высота
        CHECK(bad([](json& j) { j["main_chain"] = false; }));                      // не в главной цепочке
        CHECK(bad([](json& j) { j.erase("main_chain"); }));
        CHECK(bad([](json& j) { j["n_tx"] = 3; }));                                // транзакций не все
        CHECK(bad([](json& j) { j["tx"] = json::array(); j["n_tx"] = 0; }));
        CHECK(bad([&](json& j) { j["time"] = now + 7201; }));                      // из будущего
        CHECK(bad([](json& j) { j["prev_block"] = "x"; }));
        CHECK(bad([](json& j) { j["tx"][0]["inputs"][0]["prev_out"]["n"] = 0; }));  // первая — не coinbase
        CHECK(bad([](json& j) { j["tx"][0]["inputs"].push_back(j["tx"][1]["inputs"][0]); }));
        CHECK(bad([](json& j) { std::swap(j["tx"][0], j["tx"][1]); }));           // перепутан порядок
        CHECK(bad([](json& j) { j["tx"][1]["inputs"][0].erase("prev_out"); }));    // вход без prev_out
        CHECK(bad([](json& j) { j["tx"][1]["inputs"][0]["prev_out"]["value"] = 17.13; }));  // биткоины, а не сатоши
        CHECK(bad([](json& j) { j["tx"][1]["inputs"] = json::array(); }));
        CHECK(bad([](json& j) { j["tx"][1]["out"][0]["value"] = -1; }));
        CHECK(bad([](json& j) { j["tx"][1]["out"][0] = 5; }));
        CHECK(bad([](json& j) { j["tx"][1].erase("out"); }));
        CHECK(bad([](json& j) { j["tx"][1]["hash"] = "zz"; }));
        CHECK(bad([](json& j) { j = json::array(); }));
        // Отдыхает — не спрашиваем (сети нет — сразу «нет»).
        g_bciRest = now + 60;
        Block r; r.hash = H; r.height = 10;
        const long long bciF = g_bs.bciFails.load();
        CHECK(!loadFromBci(r) && r.txs.empty());
        CHECK(g_bs.bciFails.load() == bciF && g_bciRest.load() == now + 60);    // не спрашивали
        g_bciRest = 0;
    }
    // 17. Недокачанный с обозревателя блок продолжается с места обрыва, а не
    //     с нуля (одна неудачная страница выбрасывала все ~140).
    {
        const long long now = nowSec();
        const std::string H(64, 'e'), P(64, 'f');
        BTx cbx; cbx.txid = std::string(64, '1'); cbx.coinbase = true;
        BTx tx2; tx2.txid = std::string(64, '2'); tx2.in.push_back({"bc1qa", 5});
        g_esRest[0] = now + 60; g_esRest[1] = now + 60;        // сети нет: только уже скачанное
        g_esPart = EsPartial{H, 2, now - 60, P, {cbx}};
        Block b; b.hash = H; b.height = 20;
        CHECK(!loadFromEsplora(b));                              // второй страницы нет — не готово
        CHECK(g_esPart.hash == H && g_esPart.txs.size() == 1);   // скачанное не пропало
        g_esPart.txs.push_back(tx2);                             // «пришла» последняя страница
        CHECK(loadFromEsplora(b));
        CHECK(b.txs.size() == 2 && b.ts == now - 60 && b.prev == P && b.txs[0].coinbase);
        CHECK(g_esPart.hash.empty() && g_esPart.txs.empty());    // готовый блок не держим
        // Перепутанные страницы (первая — не coinbase) — выбрасываем.
        g_esPart = EsPartial{H, 1, now, P, {tx2}};
        Block c; c.hash = H; c.height = 20;
        CHECK(!loadFromEsplora(c) && g_esPart.hash.empty());
        // Другой хэш (перестройка) — старое не берём: начать надо с заголовка.
        g_esPart = EsPartial{H, 1, now, P, {cbx}};
        Block d; d.hash = P; d.height = 20;
        CHECK(!loadFromEsplora(d) && d.txs.empty());
        g_esPart = EsPartial{};
        g_esRest[0] = 0; g_esRest[1] = 0;
    }
    stopBtc();
    for (const char* suf : {"", "-wal", "-shm"}) std::remove((db + suf).c_str());
    rmdir(dir);
    std::cout << (fails ? "FAILED " : "OK ") << fails << std::endl;
    return fails ? 1 : 0;
}
