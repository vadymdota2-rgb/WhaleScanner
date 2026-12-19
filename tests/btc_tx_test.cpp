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
    //     блок — ~140 страниц): поровну, отдыхающий — последним.
    {
        const long long now = nowSec();
        g_esRest[0] = 0; g_esRest[1] = 0;
        CHECK((esOrder(0, now) == std::vector<size_t>{0, 1}));
        CHECK((esOrder(1, now) == std::vector<size_t>{1, 0}));
        CHECK((esOrder(7, now) == std::vector<size_t>{1, 0}));
        g_esRest[0] = now + 60;
        CHECK((esOrder(0, now) == std::vector<size_t>{1, 0}));
        CHECK((esOrder(1, now) == std::vector<size_t>{1, 0}));
        g_esRest[1] = now + 60;
        CHECK((esOrder(1, now) == std::vector<size_t>{1, 0}));
        CHECK((esOrder(0, now) == std::vector<size_t>{0, 1}));
        g_esRest[0] = 0; g_esRest[1] = 0;
    }
    stopBtc();
    for (const char* suf : {"", "-wal", "-shm"}) std::remove((db + suf).c_str());
    rmdir(dir);
    std::cout << (fails ? "FAILED " : "OK ") << fails << std::endl;
    return fails ? 1 : 0;
}
