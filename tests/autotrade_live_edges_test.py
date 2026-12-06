#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Автоторговля: защитные ветки, до которых не доходят сценарии торговли, —
сбои сети, диска и биржи, порча ответов, главный цикл службы и входы
бэктеста. Каждая ветка — с проверкой того, что она делает (а не только что
выполнилась): уровень карточки халвинга — покрытие строк и ветвлений
модуля целиком.

    python3 tests/autotrade_live_edges_test.py
"""
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from decimal import Decimal
from typing import Any, ClassVar
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import autotrade_core as core  # noqa: E402
import autotrade_live as lv  # noqa: E402
import autotrade_live_test as base  # noqa: E402 — общие поддельные биржа и Hyperliquid (модулем: их тесты здесь не повторяются)
import autotrade_replay as rp  # noqa: E402
import autotrade_replay_test as rbase  # noqa: E402 — поддельный OKX и база для бэктеста (модулем)

MIN = base.MIN


class Reply(io.BytesIO):
    """Ответ urllib: читается и закрывается как настоящий."""

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *_a: object) -> None:
        self.close()


class NetTest(unittest.TestCase):
    """Сеть: публичный OKX для бэктеста, запрос к OKX и к Hyperliquid."""

    def test_okx_public_data_or_none(self) -> None:
        seen: list[Any] = []
        for answer, want in (({"code": "0", "data": [1]}, [1]), ({"code": "51001", "data": [1]}, None), ([1], None)):
            def urlopen(req: Any, timeout: float, answer: object = answer) -> Reply:
                seen.append((req.full_url, req.get_header("User-agent"), timeout))
                return Reply(json.dumps(answer).encode())
            with mock.patch.object(core.OPENER, "open", urlopen):
                self.assertEqual(core.okx_public("/api/v5/x", {"a": 1}), want)
        self.assertEqual(seen[0], ("https://www.okx.com/api/v5/x?a=1", "Mozilla/5.0 (compatible; backtest)", 20))
        with mock.patch.object(rp.core, "okx_public", return_value=[7]) as pub:
            self.assertEqual(rp.okx_fetch({"okx": "/p", "params": {"q": 1}}), [7])
            self.assertEqual(rp.okx_fetch({"okx": "/p"}), [7])
        self.assertEqual(pub.call_args_list, [mock.call("/p", {"q": 1}), mock.call("/p", {})])

    def test_http_transport_and_hl_info(self) -> None:
        """OKX: ответ — JSON; ошибка HTTP с телом OKX — его тело (там код
        отказа); без JSON — OkxError с кодом HTTP; чужой адрес — не отправляем.
        Hyperliquid — POST JSON, ответ — JSON."""
        url = "https://www.okx.com/api/v5/account/balance"
        with mock.patch.object(lv._OPENER, "open", return_value=Reply(b'{"code":"0"}')) as op:
            self.assertEqual(lv.http_transport("GET", url, {"X": "1"}, None), {"code": "0"})
        req = op.call_args.args[0]
        self.assertEqual((req.get_method(), req.get_header("Accept-encoding"), req.get_header("X")), ("GET", "identity", "1"))

        def http_error(body: bytes) -> urllib.error.HTTPError:
            return urllib.error.HTTPError(url, 401, "no", {}, io.BytesIO(body))  # type: ignore[arg-type]
        with mock.patch.object(lv._OPENER, "open", side_effect=http_error(b'{"code":"50113","msg":"x"}')):
            self.assertEqual(lv.http_transport("GET", url, {}, None)["code"], "50113")
        with mock.patch.object(lv._OPENER, "open", side_effect=http_error(b"<html>")), \
                self.assertRaises(lv.OkxError) as e:
            lv.http_transport("GET", url, {}, None)
        self.assertEqual(e.exception.code, "401")
        with self.assertRaises(lv.OkxError) as e:
            lv.http_transport("GET", "https://evil.example/api", {}, None)
        self.assertEqual(e.exception.code, "host")
        # Сеть (обрыв, тайм-аут, оборванный ответ) — одна ошибка «net»: её ловят
        # все места, что ловят отказы OKX; ордер с ней — «ответа нет», а не отказ.
        for err in (urllib.error.URLError("dns"), TimeoutError("timed out"), ConnectionResetError(104, "reset"),
                    http.client.RemoteDisconnected("closed"), http.client.IncompleteRead(b"x")):
            with mock.patch.object(lv._OPENER, "open", side_effect=err), self.assertRaises(lv.OkxError) as e:
                lv.http_transport("POST", url, {}, b"{}")
            self.assertEqual(e.exception.code, "net", err)
            self.assertFalse(lv.okx_answered(e.exception))
        with mock.patch.object(lv._OPENER, "open", return_value=Reply(b'{"assetPositions":[]}')) as op:
            self.assertEqual(lv.hl_info({"type": "clearinghouseState"}), {"assetPositions": []})
        req = op.call_args.args[0]
        self.assertEqual((req.full_url, req.get_method(), json.loads(req.data)), (lv.HL_INFO, "POST", {"type": "clearinghouseState"}))

    def test_limit_memory(self) -> None:
        """Предел памяти: 0 — без предела; иначе — RLIMIT_AS, не выше жёсткого предела системы."""
        import resource
        with mock.patch.object(resource, "setrlimit") as setr:
            core.limit_memory(0)
            self.assertEqual(setr.call_count, 0)
            for hard, want in ((resource.RLIM_INFINITY, 100 << 20), (50 << 20, 50 << 20)):
                with mock.patch.object(resource, "getrlimit", return_value=(1, hard)):
                    core.limit_memory(100)
                self.assertEqual(setr.call_args.args, (resource.RLIMIT_AS, (want, hard)))


class ParseTest(unittest.TestCase):
    """Числа из ответов: мусор — 0, а не исключение посреди шага."""

    def test_size_and_round_step_garbage(self) -> None:
        for bad in ("abc", "1e999999999999", "--1"):
            self.assertEqual(lv.size_of(bad), Decimal(0), bad)
        self.assertEqual(lv.round_step(Decimal("NaN"), "1", lv.ROUND_DOWN), Decimal(0))
        self.assertEqual(lv.round_step(Decimal("5"), "0", lv.ROUND_DOWN), Decimal(0), "шаг не положительный")
        self.assertEqual(lv.round_step(Decimal("-5"), "1", lv.ROUND_DOWN), Decimal(0))
        self.assertEqual(lv.round_step(Decimal("5.7"), Decimal("1"), lv.ROUND_DOWN), Decimal(5))

    def test_scan_base_bad_numbers(self) -> None:
        got = lv.scan_base({"0xa": {"BTC": "1.5", "ETH": "abc", "SOL": "1e999999999999", "X": "NaN", 5: "1"}, 7: {}})
        self.assertEqual(got, {"0xa": {"BTC": "1.5"}})

    def test_repeated_bad_stamp(self) -> None:
        self.assertFalse(lv.repeated(["2026-13-45 99:99:99 текст"], "текст"), "дата испорчена — не повтор")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        self.assertTrue(lv.repeated([f"{stamp} текст"], "текст"))


class SharedTest(unittest.TestCase):
    def test_memory_does_not_grow(self) -> None:
        """Больше SHARED_MAX ответов — устаревшие (ответы и отказы) вон."""
        t = {"now": 0.0}
        sh = lv.Shared(hl=lambda p: p, clock=lambda: t["now"], hl_ttl=10.0)
        with mock.patch.object(lv, "SHARED_MAX", 2):
            for i in range(3):
                sh.get(f"hl {i}", lambda i=i: i)
            with self.assertRaises(RuntimeError):
                sh.get("hl bad", lambda: (_ for _ in ()).throw(RuntimeError("сбой")))
            t["now"] = 100.0
            sh.get("hl new", lambda: "n")
        self.assertEqual(set(sh._got), {"hl new"})
        self.assertEqual(sh._bad, {})
        self.assertEqual(set(sh._keys), {"hl new"})


class FilesTest(unittest.TestCase):
    """Диск: сбой чтения или удаления — пропуск, а не падение службы."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name

    def test_memory_probes_without_proc(self) -> None:
        with mock.patch("builtins.open", side_effect=OSError("нет /proc")):
            self.assertEqual(lv.cgroup_limit_mb(), float("inf"))
            self.assertEqual(lv.rss_mb(), 0.0)

    def test_prune_and_cache_survive_os_errors(self) -> None:
        self.assertEqual(lv.Janitor.prune(os.path.join(self.dir, "нет"), time.time()), 0)
        os.makedirs(os.path.join(self.dir, "c"))
        for name in ("vanished.json", "replay_funding_A.json", "old_5m.json"):
            with open(os.path.join(self.dir, "c", name), "w") as f:
                f.write("x" * 10)
        real_stat = os.DirEntry.stat

        def stat(e: os.DirEntry[str], **kw: Any) -> os.stat_result:
            if e.name == "vanished.json":
                raise OSError("исчез")
            return real_stat(e, **kw)
        with mock.patch.object(os.DirEntry, "stat", stat):
            self.assertEqual(lv.Janitor.prune(os.path.join(self.dir, "c"), time.time()), 0, "исчез посреди — пропуск")
        with mock.patch.object(lv.os, "remove", side_effect=OSError("занят")):
            self.assertEqual(lv.Janitor.clean_cache(os.path.join(self.dir, "c"), time.time()), 0)
            with mock.patch.object(lv, "CACHE_MAX_BYTES", 0):
                self.assertEqual(lv.Janitor.clean_cache(os.path.join(self.dir, "c"), time.time()), 0)
        self.assertEqual(len(os.listdir(os.path.join(self.dir, "c"))), 3)


class BacktestProcTest(unittest.TestCase):
    """Процесс бэктеста: дольше 6 часов — остановлен; ход — из progress.json."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.bts = lv.Backtests(self.dir, os.path.join(self.dir, "hl.db"), limit_mb=lambda: float("inf"))

    def test_timeout_kills_and_progress(self) -> None:
        proc = mock.Mock()
        proc.poll.return_value = None
        self.bts.proc, self.bts.log = proc, None
        now = time.time()
        self.bts.st["started"] = now - lv.BT_TIMEOUT_SEC - 1
        self.bts.tick(True, now)
        proc.kill.assert_called_once()
        proc.terminate.assert_not_called()
        self.assertIsNone(self.bts.proc)
        self.assertEqual(self.bts.st["error"], "бэктест шёл дольше 6 часов — остановлен")

    def test_progress_garbage_eta_and_unchanged(self) -> None:
        os.makedirs(os.path.join(self.dir, "run"))
        path = os.path.join(self.dir, "run", "progress.json")
        with open(path, "w") as f:
            json.dump([1], f)
        self.bts._progress()
        self.assertEqual(self.bts.st["progress"], "", "не объект — без хода")
        with open(path, "w") as f:
            json.dump({"stage": "повтор", "done": 250, "total": 1000, "trades": 3, "requests": 9}, f)
        self.bts.st["started"] = time.time() - 600
        with mock.patch.object(self.bts, "_write") as w:
            self.bts._progress()
            self.bts._progress()
        self.assertEqual(self.bts.st["progress"],
                         "повтор: 25 % (250 из 1 000 сделок), осталось ≈ 30 мин, сделок 3, запросов к OKX 9")
        self.assertEqual(w.call_count, 1, "тот же ход — не переписываем")
        with open(path, "w") as f:
            json.dump({"stage": "каталог OKX", "total": 0}, f)
        self.bts._progress()
        self.assertEqual(self.bts.st["progress"], "каталог OKX, сделок 0, запросов к OKX 0", "сколько всего — ещё неизвестно")

    def test_stop_polite_then_kill(self) -> None:
        proc = mock.Mock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("bt", 30), 0]
        lv.Backtests._stop(proc, terminate=True)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        proc = mock.Mock()
        lv.Backtests._stop(proc, terminate=True)
        proc.kill.assert_not_called()

    def test_code_updated_restarts_backtest(self) -> None:
        """Код обновился посреди пересчёта: пересчёт остановлен и заказан
        заново; свой счёт — строка в журнал и запись состояния."""
        me = [os.path.join(self.dir, "x.py")]
        with open(me[0], "w") as f:
            f.write("x")
        stamp = lv.mtimes(me)
        self.assertFalse(lv.code_updated(me, stamp, self.bts, None))
        self.bts.proc = mock.Mock()
        tr = mock.Mock()
        self.assertTrue(lv.code_updated(me, [0.0], self.bts, tr))
        self.bts.proc = None
        self.assertTrue(lv.code_updated(me, [0.0], self.bts, None))
        tr.event.assert_called_once_with("код обновился — перезапуск")
        tr.save.assert_called_once()
        with open(os.path.join(self.dir, "run.request"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["why"], "update")
        self.assertEqual(lv.mtimes([os.path.join(self.dir, "нет")]), [0.0])


class TraderEdgeTest(base.Base):
    """Шаг бота: порча записи, сбои OKX и Hyperliquid посреди выхода,
    подстройки и доклада маржи — пропуск или повтор, а не падение."""

    def test_load_drops_spoiled_exit_and_log_write_failure(self) -> None:
        os.makedirs(os.path.join(self.dir, "live"))
        op = {"coin": "BTC", "inst": "BTC-USDT-SWAP", "side": 1, "opened": 1, "px": 100.0, "size": "1", "notional": 100.0,
              "exit": "мусор"}
        with open(os.path.join(self.dir, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump({"opens": [op]}, f)
        os.makedirs(os.path.join(self.dir, "live", "live.log"))   # журнал не записать (каталог вместо файла)
        tr = self.go()
        self.assertEqual([o["inst"] for o in tr.st["opens"]], ["BTC-USDT-SWAP"])
        self.assertNotIn("exit", tr.st["opens"][0], "испорченная запись выхода — снята, решит сверка")
        tr.event("строка")
        self.assertTrue(tr.st["events"][-1].endswith("строка"), "журнал не записан — в состоянии всё равно есть")

    def test_futures_catalog_only_live_xperp(self) -> None:
        self.ex.instr["ETH-USD_UM_XPERP-1"] = {"instId": "ETH-USD_UM_XPERP-1", "instType": "FUTURES", "state": "suspend"}
        self.ex.instr["BTC-USD-261226"] = {"instId": "BTC-USD-261226", "instType": "FUTURES", "state": "live"}
        tr = self.go()
        got = tr.instruments()
        self.assertNotIn("ETH-USD_UM_XPERP-1", got, "не торгуется — не берём")
        self.assertNotIn("BTC-USD-261226", got, "срочный фьючерс — не бессрочный")

    def test_close_without_history_waits_five_minutes(self) -> None:
        """Наш выход исполнен, истории OKX нет: ждём до 5 минут, потом — итог по нашим ордерам."""
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        op["exit"] = {"at": self.now, "tried": 0, "why": "трейдер вышел"}
        self.ex.pos, self.ex.history = [], []
        tr._close_done(op, {"pnl": 5.0})
        self.assertEqual((len(tr.st["opens"]), op["exit"]["filled"]), (1, self.now), "ждём историю")
        self.now += 5 * MIN
        tr._close_done(op, {"pnl": 5.0})
        self.assertEqual((tr.st["opens"], [t["why"] for t in self.trades()]), ([], ["трейдер вышел"]))

    def test_exit_waits_for_resize_and_dust(self) -> None:
        """Выход: лимит подстройки ещё висит — сначала он (иначе исполнился бы
        после выхода); остаток позиции меньше шага лота — ордера нет."""
        tr = self.go()
        self.opened(tr)
        tr.sync()
        tr.positions[0]["pos"] = "0.001"   # на счёте осталось меньше лота 0.01
        op = tr.st["opens"][0]
        op["exit"] = {"at": self.now, "tried": 0, "why": "x"}
        op["copy"]["pending"] = {"cl": "wtrz1", "at": self.now}
        n = len(self.market_orders())
        with mock.patch.object(tr, "_resize_pending", return_value=False) as rz:
            tr._follow_one(op)
        rz.assert_called_once_with(op, force=True)
        op["copy"].pop("pending")
        op["exit"]["tried"] = 0
        tr._follow_one(op)
        self.assertEqual(len(self.market_orders()), n, "ордеров выхода нет")

    def test_margin_add_failure_is_logged_and_retried(self) -> None:
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        tr.sync()
        with mock.patch.object(tr.okx, "add_margin", side_effect=lv.OkxError("51000", "сбой")):
            tr._copy_margin(op, 0.5)
        self.assertTrue(any("доложить маржу не вышло" in e for e in tr.st["events"]))
        self.assertEqual(tr.positions[0]["margin"], self.ex.pos[0]["margin"], "запись маржи не тронута")

    def test_hl_state_skips_junk_and_rejects_absurd_size(self) -> None:
        tr = self.go()
        ok = {"marginSummary": {"accountValue": "100"}, "assetPositions": [5, {"position": {"coin": 1}}, {"x": 1}]}
        tr.hl = lambda _p: ok
        self.assertEqual(tr._hl_state("0xt"), ({}, 100.0), "мусорные строки — мимо")
        huge = {**ok, "assetPositions": [{"position": {"coin": "BTC", "szi": "1e999999999999"}}]}
        tr.hl = lambda _p: huge
        self.assertIsNone(tr._hl_state("0xt"), "абсурдный размер — ответ мусор (без исключения)")

    def test_resize_needs_lot_and_pending_errors(self) -> None:
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        with mock.patch.dict(tr.instruments()["BTC-USDT-SWAP"], {"lotSz": "x"}):
            self.assertEqual(tr._copy_resize(op, 1.0), "wait", "шаг лота — мусор: ждём")
        op["copy"]["pending"] = {"cl": "wtrz1", "at": self.now - 10 * MIN}
        live = {"state": "live", "ordId": "9"}
        for got, why in (([lv.OkxError("50001", "сбой")], "не проверен"),
                         ([live, lv.OkxError("50001", "сбой")], "после снятия не проверен"),
                         ([live, live], "после снятия всё ещё висит")):
            with mock.patch.object(tr.okx, "get_order", side_effect=got), mock.patch.object(tr.okx, "cancel"):
                self.assertFalse(tr._resize_pending(op), why)
        self.assertIn("pending", op["copy"])
        op["copy"]["pending"]["at"] = self.now
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "нет")):
            self.assertFalse(tr._resize_pending(op), "ордера ещё нет (51603) — ждём до 10 минут")

    def test_exit_fills_unexpected_error_raises(self) -> None:
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        op["exit"] = {"ids": ["wtex1"]}
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("50001", "сбой")), \
                self.assertRaises(lv.OkxError):
            tr._exit_fills(op)
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "нет")):
            got = tr._exit_fills(op)
        self.assertEqual(got[0] if got is not None else None, Decimal(0), "ордер до биржи не дошёл — исполнения нет")

    def test_leaders_db_down_but_kept_changed(self) -> None:
        """База не ответила, а список сохранённых изменился — сохранённые в
        трейдерах сразу (с прежним отбором); отбора на сутки ещё не было —
        счётчика сохранённых в нём нет."""
        tr = self.go()
        w = "0x" + "a" * 40
        ban: set[str] = set()
        tr.kept = mock.Mock(get=lambda: {w: {"trades": 4, "wins": 4, "pnl": 9.0}}, banned=lambda: frozenset(ban))
        with mock.patch.object(tr.sig, "leaders", side_effect=lv.sqlite3.OperationalError("занята")):
            tr.refresh_leaders()
        self.assertIn(w, tr.leaders)
        self.assertNotIn("leaders", tr.st)
        self.assertTrue(any("сохранённые трейдеры" in e for e in tr.st["events"]))
        row = [5.0, 5.0, 1.0, 0.0, 0.0, 2.0, 0.0, 1.0, 0.0, 0.0, 100.0, 0.0, 5.0]
        tr._pick = (0, {"0xu": row, "0xv": row}, {"steps": [], "without": []}, 9)
        ban.add("0xu")
        with mock.patch.object(tr.sig, "leaders", side_effect=lv.sqlite3.OperationalError("занята")):
            tr.refresh_leaders()
        self.assertEqual(([r["wallet"] for r in tr.st["leaders"]["top"]], tr.st["leaders"]["banned"]), (["0xv"], 1),
                         "база не ответила, а бан изменился — прежний отбор без забаненного")

    def test_find_own_when_full_and_gone_signal(self) -> None:
        tr = self.go()
        tr.st["opens"] = [{"inst": f"X{i}"} for i in range(lv.OPENS_KEEP)]
        with mock.patch.object(tr.okx, "positions", side_effect=AssertionError("не спрашиваем")):
            tr.find_own()
        tr.st["opens"] = []
        tr.scan_out = [("BTC", 1, "0xz")]   # ушёл трейдер, которого не ждали
        tr.step()
        self.assertNotEqual((tr.st.get("last_skip") or {}).get("code"), "whale_out")


class AccountsEdgeTest(base.Base):
    """Счета друзей: нет ключа хранилища, ключ не расшифровать, OKX отверг
    ключ, работа по удалённому идёт, очистка без каталога, выход без пула."""

    ACC = "0a1b2c3d"
    VAULT = bytes(range(32))

    def setUp(self) -> None:
        super().setUp()
        base.make_db(self.db, [])
        self.home = os.path.join(self.dir, "accounts", self.ACC)
        os.makedirs(self.home)
        with open(os.path.join(self.dir, "accounts.json"), "w", encoding="utf-8") as f:
            json.dump({"accounts": [{"id": self.ACC, "name": "Друг"}]}, f)

    def accounts(self, vault: bytes | None = VAULT) -> lv.Accounts:
        return lv.Accounts(self.dir, lv.Signals(self.db), vault, clock=lambda: self.now, log=self.logs.append,
                           hl=self.hl, transport=self.ex)

    def vault_file(self, raw: bytes) -> None:
        with open(os.path.join(self.home, "key.vault"), "wb") as f:
            f.write(raw)

    def test_key_problems_reach_the_tab(self) -> None:
        self.vault_file(b"x")
        acc = self.accounts(vault=None)
        acc.refresh(0.0)
        self.assertIn(f"нет {lv.VAULT_ENV}", self.logs[-1])
        self.vault_file(lv.seal(self.VAULT, "{не json".encode()))
        acc = self.accounts()
        acc.refresh(0.0)
        self.assertIn("не расшифровать", self.logs[-1])
        self.vault_file(lv.seal(self.VAULT, json.dumps({"key": "k", "secret": "s", "passphrase": "p"}).encode()))
        acc = self.accounts()
        with mock.patch.object(lv.Okx, "config", side_effect=lv.OkxError("50111", "ключ не тот")):
            acc.refresh(0.0)
        self.assertIn("ключ OKX друга не принят", self.logs[-1])
        self.assertNotIn(self.ACC, acc.traders)
        with open(os.path.join(self.home, "live", "state.json"), encoding="utf-8") as f:
            self.assertIn("ключ OKX друга не принят", json.load(f)["error"], "во вкладку друга")

    def test_busy_removed_trader_and_vanished_and_tidy(self) -> None:
        acc = self.accounts()
        tr = mock.Mock(st={})
        acc.traders[self.ACC] = tr
        with open(os.path.join(self.dir, "accounts.json"), "w", encoding="utf-8") as f:
            json.dump({"accounts": []}, f)
        from concurrent.futures import Future
        acc.busy[self.ACC] = Future()   # работа по счёту ещё идёт
        acc.refresh(0.0)
        self.assertIs(acc.traders[self.ACC], tr, "идёт работа — убрать на следующем круге")
        acc.busy.clear()
        seen: list[object] = []
        acc.step(0.0, tidy=seen.append)
        self.assertEqual((seen, tr.step.call_count), ([tr], 1), "очистка — в том же шаге счёта")

        class Vanishing(dict):  # type: ignore[type-arg]
            def get(self, _k: object, _d: object = None) -> None:
                return None
        acc.traders = Vanishing({self.ACC: tr})
        acc.step(0.0)
        self.assertEqual(tr.step.call_count, 1, "счёт убрали, пока шаг ждал, — шага нет")
        acc.pool = None
        acc.close()
        self.assertEqual(acc.busy, {})

    def test_purge_without_accounts_dir(self) -> None:
        acc = self.accounts()
        os.rmdir(self.home)
        os.rmdir(os.path.join(self.dir, "accounts"))
        acc.purge(time.time())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "accounts")))


class OwnerAndMainTest(base.Base):
    """Свой счёт: ключ не принят — ошибка во вкладку; главный цикл: сбои
    очистки, бэктеста, шага и друзей — в журнал, служба живёт дальше."""

    KEYS: ClassVar[dict[str, str]] = {"OKX_API_KEY": "k", "OKX_API_SECRET": "s", "OKX_API_PASSPHRASE": "p"}

    def test_owner_key_refused_and_without_friends(self) -> None:
        sh = lv.Shared(hl=self.hl)
        with mock.patch.dict(os.environ, self.KEYS), \
                mock.patch.object(lv.Okx, "detect", side_effect=lv.OkxError("50111", "ключ не тот")):
            self.assertIsNone(lv.owner_trader(self.dir, lv.Signals(self.db), sh))
        self.assertIn("50111", self.state()["error"])
        with mock.patch.dict(os.environ, self.KEYS), mock.patch.object(lv.Okx, "detect", return_value=lv.OKX_BASES[0]), \
                mock.patch.object(lv.Okx, "config", return_value={"uid": "7", "acctLv": "2"}), \
                mock.patch.object(lv.Okx, "positions", return_value=[]):
            tr = lv.owner_trader(self.dir, lv.Signals(self.db), sh)
        self.assertEqual(tr.st["uid"] if tr is not None else None, "7")
        self.assertIs(getattr(tr, "hot", None), sh.hot, "трейдеры с копиями — общие со счетами друзей")
        self.assertEqual(getattr(tr, "hl_fresh", None), sh.hl_fresh)

    def test_main_loop_survives_every_failure(self) -> None:
        """Главный цикл: своего трейдера нет — повтор через минуту (строки — в
        вывод службы); сбой очистки, бэктеста, шага (пауза своему счёту) и
        друзей — в журнал; очистка сказала «перезапуск» — выход 0, пул
        друзей закрыт."""
        os.makedirs(os.path.join(self.dir, "live", "sub"))   # не файл — права не трогаем
        for d in (self.dir, os.path.join(self.dir, "live")):
            os.chmod(d, 0o755)   # noqa: S103 — как ставила прежняя установка (проверка, что служба закроет)
        tr = mock.Mock(st={})
        tr.step.side_effect = RuntimeError("шаг упал")
        friends = mock.Mock()
        friends.registry.return_value = ["0a1b2c3d"]
        friends.refresh.side_effect = RuntimeError("друзья упали")
        jan = mock.Mock()
        jan.due.return_value = True
        jan.run.side_effect = [RuntimeError("очистка упала"), False, True]
        bts = mock.Mock(proc=None)
        bts.tick.side_effect = RuntimeError("бэктест упал")
        clock = iter(range(0, 10**9, 70))
        out = io.StringIO()
        with mock.patch.object(lv, "owner_trader", side_effect=[None, None, tr]) as own, \
                mock.patch.object(lv, "Accounts", return_value=friends), mock.patch.object(lv, "Janitor", return_value=jan), \
                mock.patch.object(lv, "Backtests", return_value=bts), mock.patch.object(lv, "write_beat"), \
                mock.patch.object(lv, "code_updated", return_value=False), \
                mock.patch.object(lv.time, "time", lambda: float(next(clock))), mock.patch("sys.stdout", out):
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertEqual(own.call_count, 3, "своего нет — повтор, пока ключ не примут")
        text = out.getvalue()
        for s in ("очистка: очистка упала", "бэктест: бэктест упал", "счета друзей: друзья упали"):
            self.assertIn(f"[AUTO-LIVE] {s}", text)
        events = [c.args[0] for c in tr.event.call_args_list]
        self.assertIn("сбой: шаг упал", events)
        self.assertIn(f"служба заняла больше {lv.RSS_MAX_MB} МБ — перезапуск", events)
        self.assertEqual(tr.st["error"], "шаг упал")
        friends.close.assert_called_once()
        with open(os.path.join(self.dir, lv.HL_BUDGET_FILE), encoding="utf-8") as f:
            self.assertGreater(json.load(f)["auto_at"], 0, "признак жизни службы — в общем учёте Hyperliquid")
        for d in (self.dir, os.path.join(self.dir, "live")):
            self.assertEqual(os.stat(d).st_mode & 0o777, 0o700, f"{d}: каталог модуля — только владельцу")
        with open(os.path.join(self.dir, core.OKX_BUDGET_FILE), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"auto_at": mock.ANY, "ep": {}}, "и в учёте OKX — без записи запроса")
        self.assertEqual(core.okx_budget_path, os.path.join(self.dir, core.OKX_BUDGET_FILE))
        core.okx_budget_path = None

    def test_main_loop_restart_without_own_trader(self) -> None:
        """Своего счёта нет (ключ не принят), друзья есть: круг без очистки —
        друзья без неё; очистка сказала «перезапуск» — выход 0."""
        friends = mock.Mock()
        friends.registry.return_value = ["0a1b2c3d"]
        jan = mock.Mock()
        jan.due.side_effect = [False, True]
        jan.run.return_value = True
        with mock.patch.object(lv, "owner_trader", return_value=None), mock.patch.object(lv, "Accounts", return_value=friends), \
                mock.patch.object(lv, "Janitor", return_value=jan), mock.patch.object(lv, "Backtests", return_value=mock.Mock(proc=None)), \
                mock.patch.object(lv, "write_beat"), mock.patch.object(lv, "code_updated", return_value=False), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertEqual(friends.step.call_args_list[0].args[1], None, "круг без очистки — друзья без неё")
        friends.purge.assert_not_called()
        self.assertIn(f"служба заняла больше {lv.RSS_MAX_MB} МБ — перезапуск", out.getvalue())


class ReplayEdgeTest(rbase.ReplayBase):
    """Бэктест: частота запросов, порча кеша и сбой сети, строки базы без
    позиции, долив при полном стойле, серии убытков, длинный график, запуск
    из командной строки."""

    def test_limiter_spaces_requests(self) -> None:
        slept: list[float] = []
        lim = rp.Limiter(0.5)
        with mock.patch.object(rp.time, "sleep", slept.append):
            lim.wait()
            lim.wait()
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 0.4)

    def test_spoiled_cache_and_network_failure(self) -> None:
        """Строки кеша не той формы — мимо; сеть упала — без новых данных,
        сбой в счёт, кеш не переписан."""
        lim = rp.Limiter(0)
        os.makedirs(self.cache, exist_ok=True)
        f = rp.Funding(self.cache, lambda _b: [], lim, True, 0)
        v = rp.Volumes(self.cache, lambda _b: [], lim, True, 0)
        for path in (f._file("BTC-USDT-SWAP"), v._file("BTC-USDT-SWAP")):
            with open(path, "w", encoding="utf-8") as fh:
                json.dump([[1, 0.001], [2], "x", [3, True], [4, "5"]], fh)
        self.assertEqual(f.of("BTC-USDT-SWAP"), [(1, 0.001)])
        self.assertEqual(v.of("BTC-USDT-SWAP"), {1: 0.001})

        def down(_b: object) -> object:
            raise OSError("сеть")
        for cls in (rp.Funding, rp.Volumes):
            obj = cls(self.cache, down, lim, False, 0)
            obj.of("ETH-USDT-SWAP")
            self.assertEqual((obj.errors, os.path.exists(obj._file("ETH-USDT-SWAP"))), (1, False), cls.__name__)

    def test_pages_end_without_reaching_period_not_cached(self) -> None:
        """OKX отдаёт полные страницы, а начала периода всё нет (предел
        страниц): данные — в памяти, кеш не пишем (иначе пропуск остался бы)."""
        lim = rp.Limiter(0)
        page = {"n": 0}

        def endless(body: dict[str, Any]) -> list[Any]:
            page["n"] += 1
            top = 10**15 - page["n"] * 10**9
            if "funding" in body["okx"]:
                return [{"fundingTime": str(top - i), "fundingRate": "0.0001"} for i in range(100)]
            return [[str(top - i), "1", "1", "1", "1", "1", "1", "5", "1"] for i in range(100)]
        for cls, pages in ((rp.Funding, 30), (rp.Volumes, 10)):
            page["n"] = 0
            obj = cls(self.cache, endless, lim, False, 0)
            self.assertEqual(len(obj.of("BTC-USDT-SWAP")), 100 * pages, cls.__name__)
            self.assertEqual(obj.requests, pages)
            self.assertFalse(os.path.exists(obj._file("BTC-USDT-SWAP")), cls.__name__)

    def test_fill_without_position_is_skipped(self) -> None:
        """Строка базы без позиции до сделки (не открытие) — не понять, что
        было: мимо (и не копия)."""
        row = list(self.his("0xt", "BTC", rbase.T, 0, 0.5, "B", 100_000.0))
        row[3], row[12] = 3, None   # закрытие без позиции до него
        r = self.go([*self.picked(), tuple(row)])
        self.assertEqual((r["trades"], r["skips"]), ([], {}))

    def test_add_when_his_slot_is_full_is_nothing(self) -> None:
        """Стойло трейдера занято целиком (две позиции по половине) — его
        долив: доливать некуда, ни объёма, ни комиссии."""
        rows = [*self.picked(), self.his("0xt", "BTC", rbase.T, 0, 1.0, "B", 100_000.0),
                self.his("0xt", "ETH", rbase.T + MIN, 0, 1.0, "B", 100_000.0),
                self.his("0xt", "BTC", rbase.T + 2 * MIN, 1.0, 0.5, "B", 100_000.0),
                self.his("0xt", "BTC", rbase.T + 3 * MIN, 1.5, 1.5, "A", 100_000.0)]
        r = self.go(rows)
        btc = next(t for t in r["trades"] if t.coin == "BTC")
        self.assertEqual(round(btc.notional, 6), 100_000)
        self.assertAlmostEqual(btc.fees, 2 * 100_000 * rbase.TAKER)

    def test_worst_streak_ties_take_the_bigger_loss(self) -> None:
        def tr(pnl: float, t: int) -> rp.Trade:
            return rp.Trade("BTC", 1, t, t + 1, 1.0, 1.0, 1.0, pnl, "трейдер вышел", 0.0, "0xt", 0.0, 0.0, "cross")
        st = rp.stats([tr(-1, 1), tr(-1, 2), tr(3, 3), tr(-5, 4), tr(-5, 5)])
        self.assertEqual((st["worst_streak"], st["worst_streak_usd"]), (2, -10.0))

    def test_long_equity_curve_thinned_to_500(self) -> None:
        rows: list[tuple] = []
        for w in ("0xt", "0xu", "0xv"):   # до 200 закрытий у каждого (больше — бот, не отобран)
            rows += self.picked(w)
            for i in range(175):
                t = rbase.T - 2 * rbase.DAY + i * 2 * MIN
                rows += [self.his(w, "BTC", t, 0, 0.01, "B", 100_000.0), self.his(w, "BTC", t + MIN, 0.01, 0.01, "A", 100_000.0)]
        s = self.go(rows)["summary"]
        self.assertEqual(s["full"]["trades"], 525)
        self.assertLessEqual(len(s["equity"]), 501)
        self.assertEqual(s["equity"][-1][0], max(t[0] for t in s["equity"]), "последняя точка — всегда")

    def test_main_prints_report(self) -> None:
        out = io.StringIO()
        with mock.patch.object(rp, "run", return_value={"text": "отчёт"}) as run, mock.patch.object(rp.os, "nice") as nice, \
                mock.patch.object(rp.core, "limit_memory"), mock.patch("sys.stdout", out), \
                mock.patch.object(rp.core, "okx_budget_path", "было"):
            self.assertEqual(rp.main(["--db", self.db, "--nice", "5", "--max-mem-mb", "0"]), 0)
            self.assertIsNone(rp.core.okx_budget_path, "без --okx-budget — без учёта")
            rp.main(["--db", self.db, "--max-mem-mb", "0", "--okx-budget", "/x/okx_budget.json"])
            self.assertEqual(rp.core.okx_budget_path, "/x/okx_budget.json", "служба дала учёт — бэктест в нём")
        nice.assert_called_once_with(5)
        self.assertEqual(out.getvalue(), "отчётотчёт")
        a = run.call_args_list[0].args[0]
        self.assertTrue(os.path.isdir(a.out), "нет --out — отчёт во временный каталог")
        os.rmdir(a.out)


class HlBudgetTest(unittest.TestCase):
    """Общий бюджет Hyperliquid на сервер (правило владельца 05.12.2026:
    служба — в первую очередь, остаток — боту и API Wallet-Tracker): то же
    правило, что в hl_budget.h и wt_hl_budget.py, — по общим случаям."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, lv.HL_BUDGET_FILE)
        patch = mock.patch.object(lv, "hl_budget_path", None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_shared_cases(self) -> None:
        with open(os.path.join(ROOT, "tests", "hl_budget_cases.json"), encoding="utf-8") as f:
            cases = json.load(f)["cases"]
        self.assertGreaterEqual(len(cases), 15)
        for c in cases:
            out, ok, left = lv.hl_decide(c["led"], c["weight"], c["autotrade"], c["now_ms"])
            self.assertEqual((ok, left, out), (c["ok"], c["left"], c["after"]), c["name"])

    def test_weights(self) -> None:
        self.assertEqual(lv.hl_weight({"type": "clearinghouseState", "user": "0x1"}), 2)
        self.assertEqual(lv.hl_weight({"type": "candleSnapshot"}), 20)
        self.assertEqual(lv.hl_weight({}), 20)

    def test_ledger_file(self) -> None:
        now = 1_800_000_000_000
        self.assertTrue(lv.hl_take(self.path, 2, True, now))
        self.assertTrue(lv.hl_take(self.path, 1000, False, now + 10))
        self.assertFalse(lv.hl_take(self.path, 31, False, now + 20), "остальным — не больше бюджета минус резерв")
        self.assertTrue(lv.hl_take(self.path, 20, True, now + 30), "службе — можно")
        with open(self.path, encoding="utf-8") as f:
            led = json.load(f)
        self.assertEqual(led, {"auto_at": now + 30, "sec": {str(now // 1000): [1022, 22]}})
        self.assertEqual(os.stat(self.path).st_mode & 0o007, 0, "чужим — ни читать, ни писать")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{не json")
        self.assertTrue(lv.hl_take(self.path, 20, False, now), "порча — учёт с нуля")
        self.assertIsNone(lv.hl_take(os.path.join(self.tmp.name, "нет", "x.json"), 2, True, now), "нет каталога — без учёта")
        with mock.patch.object(lv.os, "pwrite", side_effect=OSError(28, "нет места")):
            self.assertIsNone(lv.hl_take(self.path, 2, True, now), "не записать — без учёта")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("x" * ((1 << 20) + 70000))
        self.assertTrue(lv.hl_take(self.path, 2, True, now), "огромный файл — читаем не больше 1 МБ: порча, с нуля")

    def test_hl_info_respects_budget(self) -> None:
        """Бюджет сервера выбран целиком — запроса к Hyperliquid нет (как сбой);
        учёта нет — запрос идёт; есть — вес записан."""
        now = lv.now_ms()
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"auto_at": now, "sec": {str(now // 1000): [lv.HL_SERVER_PER_MINUTE, 0]}}, f)
        with mock.patch.object(lv, "hl_budget_path", self.path), mock.patch.object(lv._OPENER, "open") as op, \
                self.assertRaises(lv.OkxError) as e:
            lv.hl_info({"type": "clearinghouseState", "user": "0x1"})
        self.assertEqual(e.exception.code, "hl_budget")
        op.assert_not_called()
        os.remove(self.path)
        with mock.patch.object(lv, "hl_budget_path", self.path), \
                mock.patch.object(lv._OPENER, "open", return_value=Reply(b"{}")):
            self.assertEqual(lv.hl_info({"type": "clearinghouseState", "user": "0x1"}), {})
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(sum(v[1] for v in json.load(f)["sec"].values()), 2, "вес службы — в учёте")
        bad = os.path.join(self.tmp.name, "нет", lv.HL_BUDGET_FILE)
        with mock.patch.object(lv, "hl_budget_path", bad), mock.patch.object(lv, "_hl_warned", []), \
                mock.patch.object(lv._OPENER, "open", side_effect=lambda *_a, **_k: Reply(b"{}")), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            lv.hl_info({"type": "allMids"})
            lv.hl_info({"type": "allMids"})
        self.assertEqual(out.getvalue().count("общий учёт бюджета Hyperliquid недоступен"), 1, "учёта нет — запрос идёт, строка одна")


class ResilienceTest(base.Base):
    """Жёсткая ревизия 05.12.2026 — отказоустойчивость: сбой по одной позиции
    не держит остальные; сеть и перегрузка OKX — не отказ по бумаге; неясный
    ответ на ордер — сверка по метке; один ответ Hyperliquid «закрыл» — не
    повод закрывать; ручная докупка — не в стоп-кран; Hyperliquid молчит —
    строка во вкладку."""

    def test_answered_codes(self) -> None:
        self.assertTrue(lv.okx_answered(lv.OkxError("51008", "маржа")))
        self.assertTrue(lv.okx_answered(lv.OkxError("50011", "частота")), "частота — ответ: ордера нет")
        for code in ("50004", "50026", "net", "502", "json", "?"):
            self.assertFalse(lv.okx_answered(lv.OkxError(code, "")), code)

    def test_entry_transient_and_network_not_a_block(self) -> None:
        """Частота или занятость OKX на ордере, сеть на плече — бумага не
        исключается, записи «входим» нет, сигнал ждёт: следующий шаг входит."""
        for how in ("50011", "50013", "leverage"):
            self.reset()
            tr = self.go()
            if how == "leverage":
                real = tr.okx.set_leverage
                tr.okx.set_leverage = mock.Mock(side_effect=lv.OkxError("net", "сеть"))  # type: ignore[method-assign]
            else:
                self.ex.reject["BTC-USDT-SWAP"] = how
            self.opened(tr)
            st = self.state()
            self.assertEqual((st["last_skip"]["code"], st.get("blocked", {}), "entering" in st), ("net", {}, False), how)
            self.assertTrue(any("OKX не ответил" in e and "сигнал ждёт" in e for e in st["events"]), how)
            self.ex.reject.clear()
            if how == "leverage":
                tr.okx.set_leverage = real  # type: ignore[method-assign]
            self.step(tr)
            self.assertEqual(len(self.entries()), 1, how)
            self.assertIsNotNone(self.open(), f"{how}: сигнал дождался — вошли")

    def test_entry_ambiguous_answer_is_unconfirmed(self) -> None:
        """50004 (тайм-аут шлюза: ордер мог пройти) — как ответа нет: запись
        «входим» остаётся, сверка по метке; бумага не исключается."""
        tr = self.go()
        self.ex.reject["BTC-USDT-SWAP"] = "50004"
        self.opened(tr)
        st = self.state()
        self.assertEqual((st["last_skip"]["code"], st.get("blocked", {})), ("unconfirmed", {}))
        self.assertEqual(st["entering"]["inst"], "BTC-USDT-SWAP")

    def test_resize_ambiguous_answer_keeps_pending(self) -> None:
        """Долив с неясным ответом (50004) — метка ордера остаётся (итог
        узнаем по ней); ясный отказ — метки нет."""
        for code, kept in (("50004", True), ("51008", False)):
            self.reset()
            tr = self.go()
            self.opened(tr)
            self.ex.reject["BTC-USDT-SWAP"] = code
            self.now += 1_000
            self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
            self.step(tr)
            self.assertEqual("pending" in self.open()["copy"], kept, code)

    def test_instruments_kept_when_catalog_fails(self) -> None:
        tr = self.go()
        self.assertIn("BTC-USDT-SWAP", tr.instruments())
        tr.instr_at = 0
        with mock.patch.object(tr.okx, "instruments", side_effect=lv.OkxError("net", "сеть")):
            self.assertIn("BTC-USDT-SWAP", tr.instruments(), "прежний каталог")
            self.assertAlmostEqual(tr.instr_at, time.time() - lv.INSTR_TTL + 60, delta=5)
            tr.instr = {}
            with self.assertRaises(lv.OkxError):
                tr.instruments()

    def test_one_position_failure_does_not_hold_others(self) -> None:
        """Сверка и сопровождение — по каждой позиции отдельно: сбой OKX по
        одной — строка в журнал, остальные идут (их выходы — вовремя)."""
        tr = self.go()
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN)
        tr.step()
        self.his("0xt", "STX", 0, 10_000.0, "B", 0.5, ago=MIN)
        self.step(tr)
        self.assertEqual(len(self.state()["opens"]), 2)
        real_track, real_follow = tr._track_one, tr._follow_one
        seen: list[str] = []

        def track(op: dict) -> None:
            seen.append(op["inst"])
            if op["inst"] == "BTC-USDT-SWAP":
                raise lv.OkxError("net", "сеть")
            real_track(op)

        def follow(op: dict) -> None:
            if op["inst"] == "BTC-USDT-SWAP":
                raise lv.OkxError("51001", "бумаги нет")
            real_follow(op)
        self.his("0xt", "STX", 10_000.0, 10_000.0, "A", 0.5)   # он закрыл STX — выход по ней не ждёт BTC
        with mock.patch.object(tr, "_track_one", side_effect=track), mock.patch.object(tr, "_follow_one", side_effect=follow):
            self.step(tr)
        self.assertEqual(seen, ["BTC-USDT-SWAP", "STX-USDT-SWAP"])
        self.assertEqual([(m["instId"], m["side"]) for m in self.market_orders()][-1], ("STX-USDT-SWAP", "sell"))
        ev = self.state()["events"]
        self.assertTrue(any("BTC-USDT-SWAP: позиция не сверена — OKX net" in e for e in ev))
        self.assertTrue(any("BTC-USDT-SWAP: сопровождение не удалось — OKX 51001" in e for e in ev))

    def test_entry_network_error_does_not_fail_step(self) -> None:
        """OKX не дал цену на входе — сигнал ждёт, шаг не падает (пауза шага
        задержала бы и выходы)."""
        tr = self.go()
        with mock.patch.object(tr.okx, "quote", side_effect=lv.OkxError("net", "сеть")):
            self.opened(tr)
        st = self.state()
        self.assertEqual(st["last_skip"]["code"], "net")
        self.assertIn("OKX не ответил", st["last_skip"]["why"])
        self.step(tr)
        self.assertIsNotNone(self.open(), "сигнал дождался")

    def test_brake_counts_only_bot_share_of_position(self) -> None:
        """Владелец доложил руками в ту же позицию (net): её убыток — не убыток
        копии; стоп-кран — по доле бота, и закрывает только объём бота."""
        tr = self.go()
        self.cross.add("0xt")
        self.his("0xt", "BTC", 0, 1.0, "B", 100_000.0, ago=MIN, lev=20)   # у нас 100 контрактов, кросс
        tr.step()
        size = self.open()["size"]
        p = self.ex.pos[0]
        p["pos"] = str(2 * float(p["pos"]))   # владелец удвоил позицию руками
        p["upl"] = "-40000"                    # доля бота — −20 000: меньше 22 000
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "ручная половина убытка — не в стоп-кран")
        p["upl"] = "-44002"                    # доля бота — −22 001
        self.step(tr)
        out = self.market_orders()[1:]
        self.assertEqual([(m["side"], float(m["sz"])) for m in out], [("sell", size)], "закрыт только объём бота")
        self.assertEqual(lv.Trader.share({"size": 5}, {"pos": "0"}), 1.0)
        self.assertEqual(lv.Trader.share({"size": 50}, {"pos": "-20"}), 1.0, "не больше всей позиции")

    def seq(self, *answers: object) -> None:
        """Ответы Hyperliquid по порядку (исключение — не ответил); дальше — из сделок сценария."""
        queue = list(answers)

        def hl(payload: dict) -> object:
            if queue:
                a = queue.pop(0)
                if isinstance(a, Exception):
                    raise a
                return a
            return self.book_state(payload)
        self.hl_orders = hl

    def test_one_closed_answer_is_confirmed_before_exit(self) -> None:
        """Hyperliquid ответил «позиции нет» — повторный запрос сразу: позиция
        есть — не выходим (строка в журнал); не ответил — не выходим, проверим
        на следующем опросе; подтвердил — выходим."""
        tr = self.go()
        self.opened(tr)
        empty = self.state_hl()
        self.seq(empty)
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "второй ответ — позиция есть: держим")
        self.assertTrue(any("повторный запрос — позиция есть: не выходим" in e for e in self.state()["events"]))
        self.seq(empty, lv.OkxError("net", "сеть"))
        self.step(tr)
        self.assertEqual(len(self.market_orders()), 1, "не подтвердил — держим")
        self.seq(empty, empty)
        self.step(tr)
        self.assertEqual(self.market_orders()[-1]["side"], "sell", "подтвердил — выходим")
        flipped = self.state_hl(("BTC", "-0.5"))
        self.reset()
        tr = self.go()
        self.opened(tr)
        self.seq(flipped, flipped)
        self.step(tr)
        self.assertTrue(any("развернул BTC (по Hyperliquid) — выходим" in e for e in self.state()["events"]))
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")

    def test_scan_confirms_disappeared_position(self) -> None:
        """Опрос по кругу: позиция пропала — повторный запрос; второй ответ —
        она есть: позиции кошелька не стираются (иначе следующий опрос выдал бы
        старую позицию за новый сигнал); подтвердил — стёрта; не ответил —
        круг дальше, позиции — как были."""
        tr = self.go()
        tr.leaders = {"0xw": [10.0, 10.0, 0.0]}
        tr.scan_pos = {"0xw": {"ETH": Decimal("1")}}
        one = self.state_hl(("ETH", "1"), px="3000")
        empty = self.state_hl()
        for answers, want, calls in (((one, empty), Decimal(1), 2), ((empty, empty, one, empty), Decimal(1), 4),
                                     ((empty, empty, lv.OkxError("net", "сеть")), Decimal(1), 3),
                                     ((empty, empty, empty, empty), None, 4)):
            self.hl_calls.clear()
            self.seq(*answers)
            self.assertEqual(lv.Trader.scan(tr), [], answers)
            self.assertEqual(tr.scan_pos["0xw"].get("ETH"), want, answers)
            self.assertEqual(len(self.hl_calls), calls, "повторный запрос — только когда позиция пропала")
            self.assertEqual(tr.st["scan"]["ok"], calls != 3, answers)

    def test_hyperliquid_outage_said_once_and_recovery(self) -> None:
        tr = self.go()
        self.hl_orders = lv.OkxError("net", "сеть")
        tr._hl_state("0xw")
        self.hl_orders = base.BOOK
        tr._hl_state("0xw")
        self.assertFalse(any("Hyperliquid" in e for e in tr.st.get("events", [])), "короткий сбой — без строк")
        self.hl_orders = lv.OkxError("net", "сеть")
        self.assertIsNone(tr._hl_state("0xw"))
        self.now += lv.HL_DOWN_ALERT_MS - 1
        tr._hl_state("0xw")
        self.assertFalse(any("Hyperliquid не отвечает" in e for e in tr.st.get("events", [])), "меньше 3 минут — молчим")
        self.now += 1
        tr._hl_state("0xw")
        self.now += 60_000
        self.hl_orders = {"bad": 1}   # ответ не похож на состояние счёта — тоже «не ответил»
        tr._hl_state("0xw")
        ev = [e for e in tr.st["events"] if "Hyperliquid" in e]
        self.assertEqual(len(ev), 1)
        self.assertIn("Hyperliquid не отвечает 3 мин — новых сигналов нет", ev[0])
        self.hl_orders = base.BOOK
        self.assertIsNotNone(tr._hl_state("0xw"))
        self.assertIn("Hyperliquid снова отвечает (не отвечал 4 мин)", tr.st["events"][-1])
        self.assertEqual((tr.hl_down_at, tr.hl_down_said), (0, False))
        tr._hl_state("0xw")
        self.assertEqual(sum("снова отвечает" in e for e in tr.st["events"]), 1, "без сбоя — молчим")

    def test_adopt_failure_keeps_position_unverified(self) -> None:
        tr = self.go()
        tr.positions = [{"instId": "BTC-USDT-SWAP", "pos": "1", "posSide": "net"}]
        hist = [{"clOrdId": "wtin1", "state": "filled", "side": "buy", "cTime": str(self.now), "ordId": "9"}]
        with mock.patch.object(tr.okx, "history", return_value=hist), \
                mock.patch.object(tr, "adopt", side_effect=lv.OkxError("net", "сеть")):
            tr.find_own()
        self.assertIn("BTC-USDT-SWAP", tr.unverified, "своя, не принята — новых входов нет")
        self.assertTrue(any("своя позиция не принята — OKX net" in e for e in tr.st["events"]))


class HotPollTest(base.Base):
    """Правило владельца 05.12.2026: трейдер с открытой копией (на любом
    счёте) — не в круге, а каждые COPY_POLL_SEC сразу на обеих площадках;
    тот же ответ — и сигналы, и сопровождение копий."""

    def setUp(self) -> None:
        super().setUp()
        self.tr = self.go()
        self.tr.leaders = {"0xt": [10.0, 10.0, 0.0], "0xu": [10.0, 10.0, 0.0]}
        self.tr.scan_pos = {"0xt": {}, "0xu": {}}
        self.book = {"0xt": {"ETH": [1.0, 3000.0, 10]}}
        self.book_acct = {"0xt": 20_000.0}

    def users(self) -> list[str]:
        got = [c["user"] for c in self.hl_calls]
        self.hl_calls.clear()
        return got

    def test_registry_union_and_expiry(self) -> None:
        h = lv.Hot()
        h.put("a", ["0x1"], 1000)
        h.put("b", {"0x2", "0x1"}, 2000)
        self.assertEqual(h.all(2000), {"0x1", "0x2"})
        h.put("a", [], 3000)
        self.assertEqual(h.all(3000), {"0x1", "0x2"}, "у b — ещё есть")
        self.assertEqual(h.all(2000 + lv.HOT_TTL_MS), frozenset(), "список старше 10 минут — счёта нет")

    def test_hot_trader_out_of_round_every_30_seconds(self) -> None:
        tr = self.tr
        tr.st["opens"] = [{"inst": "ETH-USDT-SWAP", "copy": {"wallet": "0xt"}}]
        got = lv.Trader.scan(tr)
        self.assertEqual(self.users(), ["0xt", "0xt", "0xu", "0xu"], "с копией — сразу, круг — по остальным")
        self.assertEqual([(s["wallet"], s["coin"]) for s in got], [("0xt", "ETH")], "его новая позиция — сигнал")
        self.assertEqual(tr.st["scan"], {"at": self.now, "wallet": "0xu", "wallets": 1, "hot": 1, "ok": True})
        self.assertEqual(tr.hl_seen["0xt"][0], self.now)
        self.now += lv.COPY_POLL_SEC * 1000 - 1
        lv.Trader.scan(tr)
        self.assertEqual(self.users(), ["0xu", "0xu"], "меньше 30 с — его не спрашиваем")
        self.now += 1
        lv.Trader.scan(tr)
        self.assertEqual(self.users(), ["0xt", "0xt", "0xu", "0xu"], "через 30 с — снова")
        # Копия у друга: тот же трейдер — общий список; все отобранные с копиями — круга нет.
        tr.hot.put("friend", ["0xu"], self.now)
        self.now += lv.COPY_POLL_SEC * 1000
        lv.Trader.scan(tr)
        self.assertEqual(sorted(self.users()), ["0xt", "0xt", "0xu", "0xu"])
        self.assertEqual(tr.st["scan"], {"at": self.now, "wallet": "", "wallets": 0, "hot": 2, "ok": True})
        # Копии закрыты везде — снова в круге; ответы для сопровождения — только по трейдерам с копиями.
        tr.st["opens"] = []
        self.now += lv.HOT_TTL_MS
        lv.Trader.scan(tr)
        self.assertEqual(len(self.users()), 2, "круг — один кошелёк за раз")
        self.assertEqual((tr.st["scan"]["wallets"], tr.st["scan"]["hot"], tr.hot_at), (2, 0, {}))
        self.assertEqual(set(tr.hl_seen), {tr.st["scan"]["wallet"]}, "старые ответы трейдеров без копий — вон")
        self.hl_orders = lv.OkxError("net", "сеть")
        lv.Trader.scan(tr)
        self.assertFalse(tr.st["scan"]["ok"], "круг: не ответил — ok false")

    def test_copy_follow_uses_poll_answer(self) -> None:
        """Сопровождение копии берёт ответ опроса трейдеров с копиями (свежее
        30 с): своего запроса нет, один ответ — один раз; ответа нет или он
        старый — свой запрос, как раньше."""
        self.reset()
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        cp = op["copy"]
        cp["hl_at"] = 0
        tr.hl_seen["0xt"] = (self.now, {"BTC": (Decimal("1.0"), 100_000.0, 10.0, 10_000.0, False, 20_000.0)})
        self.hl_calls.clear()
        self.assertEqual(tr._copy_hl(op), "")
        self.assertEqual((self.hl_calls, cp["hl_at"], cp["his_now"]), ([], self.now, 10**9), "долил вдвое — из ответа опроса")
        cp["his_now"] = 1
        self.assertEqual(tr._copy_hl(op), "")
        self.assertEqual(cp["his_now"], 1, "тот же ответ — второй раз не разбираем")
        tr.hl_seen["0xt"] = (self.now - lv.COPY_POLL_SEC * 1000, tr.hl_seen["0xt"][1])
        cp["hl_at"] = 0
        tr._copy_hl(op)
        self.assertEqual([c["user"] for c in self.hl_calls], ["0xt"], "ответ старше 30 с — свой запрос")
        # Позиции нет в ответе опроса — подтверждение мимо общей памяти (hl_fresh).
        self.hl_calls.clear()
        tr.hl_seen["0xt"] = (self.now + 1, {})
        self.now += 1
        fresh = mock.Mock(return_value=self.state_hl())
        tr.hl_fresh = fresh
        why = tr._copy_hl(op)
        self.assertIn("закрыл BTC (по Hyperliquid) — выходим", why)
        self.assertEqual((self.hl_calls, fresh.call_count), ([], 1), "подтверждение — только мимо памяти")

    def test_shared_fresh_bypasses_cache(self) -> None:
        n = [0]

        def hl(_p: dict) -> dict:
            n[0] += 1
            return {"n": n[0]}
        sh = lv.Shared(hl=hl)
        p = {"type": "clearinghouseState", "user": "0xt"}
        self.assertEqual((sh.hl(p), sh.hl(p)), ({"n": 1}, {"n": 1}), "из памяти 10 с")
        self.assertEqual(sh.hl_fresh(p), {"n": 2}, "подтверждение — новый запрос")
        self.assertEqual(sh.hl(p), {"n": 2}, "и свежий ответ — в память другим счетам")

    def test_scan_confirmation_goes_fresh(self) -> None:
        """Пропавшая позиция в опросе — повторный запрос мимо общей памяти."""
        tr = self.tr
        tr.scan_pos = {"0xt": {"ETH": Decimal(1)}, "0xu": {}}
        tr.leaders = {"0xt": [10.0, 10.0, 0.0]}
        self.book = {}
        fresh = mock.Mock(side_effect=lambda p: self.state_hl(("ETH", "1"), px="3000") if not p.get("dex") else self.state_hl())
        tr.hl_fresh = fresh
        lv.Trader.scan(tr)
        self.assertEqual(fresh.call_count, 2, "обе площадки — мимо памяти")
        self.assertEqual(tr.scan_pos["0xt"], {"ETH": Decimal(1)}, "второй ответ — позиция есть")


class LineRevisionTest(base.Base):
    """Построчная ревизия 05.12.2026: объём бота — не больше позиции на
    бирже (частичная ликвидация, ADL); ручная докупка — не в стойло бота;
    история ордеров — дальше первой сотни."""

    def test_shrink_to_exchange_position_after_a_minute(self) -> None:
        tr = self.go()
        self.opened(tr)
        op = self.open()
        self.assertEqual((op["size"], op["notional"]), (50.0, 50_000.0))
        self.ex.pos[0]["pos"] = "30"          # частичная ликвидация: 20 из 50
        self.step(tr, 30_000)
        self.step(tr, 59_999)
        self.assertEqual(self.open()["size"], 50.0, "меньше минуты — задержка биржи, ждём")
        self.step(tr, 1)
        op = self.open()
        self.assertEqual((op["size"], op["notional"], op["copy"]["our_prev"], "short_at" in op), (30.0, 30_000.0, 30.0, False))
        self.assertTrue(any("на бирже позиция меньше записи бота (30 < 50)" in e for e in self.state()["events"]))
        # Вернулась (позиция снова не меньше) — отметка снята; идёт подстройка или выход — не трогаем.
        tr.st["opens"][0]["short_at"] = self.now
        self.ex.pos[0]["pos"] = "30"
        self.step(tr, 1_000)
        self.assertNotIn("short_at", self.open())
        for extra in ({"exit": {"at": 1, "tried": self.now, "why": "x"}}, {"copy": {**op["copy"], "pending": {"cl": "x"}}}):
            o = {**tr.st["opens"][0], **extra, "short_at": self.now - 10 * base.MIN}
            tr._shrink(o, Decimal(10))
            self.assertEqual((o["size"], "short_at" in o), (30.0, False), extra)
        # Подхваченная без трейдера (копии нет) — тоже по бирже.
        o = {k: v for k, v in tr.st["opens"][0].items() if k != "copy"}
        o["short_at"] = self.now - base.MIN
        tr._shrink(o, Decimal(10))
        self.assertEqual((o["size"], o["notional"], "copy" in o), (10.0, 10_000.0, False))

    def test_op_margin_counts_only_bot_share(self) -> None:
        tr = self.go()
        self.opened(tr)
        tr.sync()
        op = tr.st["opens"][0]
        full = tr.op_margin(op)
        p = tr.positions[0]
        p["pos"] = str(2 * float(p["pos"]))
        p["margin"] = str(2 * float(p["margin"]))
        self.assertAlmostEqual(tr.op_margin(op), full, msg="ручная половина — не маржа стойла бота")

    def test_order_history_pages(self) -> None:
        okx = lv.Okx("K", "S", "P", False, self.ex)
        page = lambda n, start: [{"ordId": str(start + i)} for i in range(n)]  # noqa: E731
        with mock.patch.object(okx, "call", side_effect=[page(100, 0), page(100, 100), page(7, 200)]) as call:
            self.assertEqual(len(okx.history("BTC-USDT-SWAP")), 207)
        self.assertEqual([c.args[2].get("after") for c in call.call_args_list], [None, "99", "199"])
        self.assertEqual(call.call_args_list[0].args[2]["limit"], "100")
        with mock.patch.object(okx, "call", side_effect=[page(100, 0)] * 9) as call:
            self.assertEqual(len(okx.history("BTC-USDT-SWAP")), 400, "не больше 4 страниц")
        with mock.patch.object(okx, "call", side_effect=[[{"x": 1}] * 100]) as call:
            okx.history("BTC-USDT-SWAP")
        self.assertEqual(call.call_count, 1, "без номера ордера — дальше не листаем")


class DroppedTraderTest(base.Base):
    """Трейдер ушёл из сохранённых (владелец удалил или забанил), а его копии
    ещё открыты (у своего счёта или друга): бот ведёт их до конца — его
    доливы и частичные закрытия, его выход, стоп-кран; его новых позиций не
    берём (правило владельца 06.12.2026: торгуем только с сохранёнными;
    прежнее «в то же стойло», 05.12, снято)."""

    def test_open_copy_followed_to_the_end(self) -> None:
        tr = self.go()
        self.opened(tr)
        self.assertEqual(self.open()["size"], 50.0)
        tr.refresh_leaders = lambda: None   # type: ignore[method-assign]
        tr.leaders, tr.picked = {}, {}      # удалён из сохранённых
        tr.scan_pos = dict(tr.scan_pos)     # память опроса — как у службы (стёртое — правда стёрто)
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)   # долил вдвое
        self.step(tr)
        self.assertEqual(self.open()["size"], 100.0, "долив — вслед за ним, хоть он и не сохранён")
        self.assertEqual(tr.st["scan"]["hot"], 1, "его копия у счёта — опрос каждые 30 с, хоть он и не сохранён")
        self.his("0xt", "STX", 0, 10_000.0, "B", 0.5)      # новая его позиция — не берём
        self.his("0xt", "BTC", 1.0, 0.5, "A", 100_000.0)   # закрыл половину BTC
        self.step(tr)
        self.step(tr)
        opens = {o["inst"]: o for o in self.state()["opens"]}
        self.assertEqual(opens["BTC-USDT-SWAP"]["size"], 50.0, "частичное закрытие — тоже")
        self.assertNotIn("STX-USDT-SWAP", opens, "не сохранён — новых его позиций не берём, хоть копия и открыта")
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)   # вышел из BTC
        self.step(tr)
        self.assertEqual(self.state()["opens"], [], "вышел — и мы вышли")
        self.assertEqual({t["why"] for t in self.trades()}, {"трейдер вышел"})
        n = len(self.market_orders())
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0)     # копий не осталось — новая позиция не берётся
        self.step(tr)
        self.step(tr)
        self.assertEqual((len(self.market_orders()), self.state()["opens"]), (n, []), "выпал и копий нет — не входим")
        self.assertNotIn("0xt", tr.scan_pos, "и не опрашиваем")

    def test_no_exit_by_time_even_past_the_filter(self) -> None:
        """«Не дольше 14 дней» — только фильтр отбора: трейдер держит дольше (и
        из-за этого выпал из отбора) — сидим с ним до упора, выходим только с ним."""
        tr = self.go()
        self.opened(tr)
        n = len(self.market_orders())
        tr.refresh_leaders = lambda: None   # type: ignore[method-assign]
        tr.leaders, tr.picked = {}, {}      # держит дольше 14 дней — фильтр его больше не пропускает
        for _ in range(20):
            self.step(tr, 86_400_000)       # 20 суток — он держит
        self.assertEqual((len(self.market_orders()), self.open()["size"]), (n, 50.0), "выхода по времени нет")
        self.assertGreater(lv.core.TRADER_MAX_HOLD_MS, 0)
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)   # вышел — и мы
        self.step(tr)
        self.assertIsNone(self.open())
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")

    def test_order_tags_unique_within_one_millisecond(self) -> None:
        tr = self.go()
        a, b = tr.cl_id("ex", self.now), tr.cl_id("ex", self.now)
        self.assertNotEqual(a, b, "два ордера в одну миллисекунду — разные метки")
        self.assertTrue(a.startswith("wtex") and len(a) <= 32 and a.isalnum(), a)
        tr._cl_n = 999
        self.assertTrue(tr.cl_id("in", self.now).endswith("000"), "номер — по кругу, три цифры")


class FuzzFindingsTest(base.Base):
    """Находки фаззинга (autotrade_fuzz_test.py, 05.12.2026) — каждая точным случаем."""

    def test_deep_json_is_not_a_crash(self) -> None:
        # Глубина, на которой разбор падает RecursionError, зависит от стека
        # (Python 3.14 меряет сам стек: на машине CI 100 000 скобок разбираются) —
        # поэтому RecursionError подставлен точно, а настоящий глубокий ответ —
        # только «не роняет»: либо разобран, либо «не JSON».
        deep = b"[" * 100_000 + b"]" * 100_000
        with mock.patch.object(json, "loads", side_effect=RecursionError("too deep")):
            with self.assertRaises(lv.OkxError) as e:
                lv._read_json(Reply(deep), lv.MAX_REPLY)
            self.assertEqual(e.exception.code, "json")
            with mock.patch.object(core.OPENER, "open", return_value=Reply(deep)), mock.patch.object(core, "okx_budget_path", None):
                self.assertIsNone(core.okx_public("/api/v5/public/instruments", {}))
        try:
            got = lv._read_json(Reply(deep), lv.MAX_REPLY)
        except lv.OkxError as err:
            self.assertEqual(err.code, "json")
        else:
            self.assertIsInstance(got, list)
        with mock.patch.object(core.OPENER, "open", return_value=Reply(deep)), mock.patch.object(core, "okx_budget_path", None):
            self.assertIsNone(core.okx_public("/api/v5/public/instruments", {}), "список вместо объекта — не ответ")

    def test_contract_value_must_be_plausible(self) -> None:
        ins = {"ctVal": "10", "ctMult": "1", "lotSz": "1", "minSz": "1"}
        self.assertEqual(lv.contract_usd(ins, 0.5), Decimal("5.0"))
        self.assertEqual(lv.contract_size(ins, 5000.0, 0.5), Decimal(1000))
        for bad in ({**ins, "ctVal": "1e-30"}, {**ins, "ctVal": "1e15"}, {**ins, "ctMult": "x"}):
            self.assertIsNone(lv.contract_usd(bad, 0.5), bad)
            self.assertEqual(lv.contract_size(bad, 5000.0, 0.5), 0, "испорченный каталог — ордера нет")
        self.assertIsNone(lv.contract_usd(ins, float("nan")))
        self.assertEqual(lv.contract_usd({**ins, "ctValCcy": "USD", "ctVal": "100"}, 99.0), Decimal(100), "контракт в долларах")
        self.assertEqual(lv.contract_size({**ins, "maxMktSz": "300"}, 5000.0, 0.5), Decimal(300), "не больше предела рыночного")
        self.assertEqual(lv.contract_size(ins, float("inf"), 0.5), 0)

    def test_bad_contract_skips_entry(self) -> None:
        tr = self.go()
        self.ex.instr["BTC-USDT-SWAP"]["ctVal"] = "1e-30"
        self.opened(tr)
        self.assertEqual((self.market_orders(), self.state()["last_skip"]["code"]), ([], "bad_params"))

    def test_catalog_contract_size_does_not_change(self) -> None:
        tr = self.go()
        self.assertEqual(tr.instruments()["BTC-USDT-SWAP"]["ctVal"], "0.01")
        self.ex.instr["BTC-USDT-SWAP"] = {**self.ex.instr["BTC-USDT-SWAP"], "ctVal": "0.00001", "minSz": "0.1"}
        tr.instr_at = 0
        got = tr.instruments()["BTC-USDT-SWAP"]
        self.assertEqual((got["ctVal"], got["minSz"]), ("0.01", "0.1"), "размер контракта — прежний, остальное — новое")
        self.assertTrue(any("другой размер контракта" in e for e in tr.st["events"]))

    def test_fill_never_more_than_ordered(self) -> None:
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        self.assertTrue(tr._resize_fill(op, {"accFillSz": "1e12", "avgPx": "100000"}, True, Decimal(10)))
        self.assertEqual(op["size"], 60.0, "долив — не больше заказанного")
        self.assertFalse(tr._resize_fill(op, {"accFillSz": "60", "avgPx": "100000"}, False, Decimal(0)),
                         "убавка на весь объём — закрытие запишет сверка, не запись с нулём")
        self.assertTrue(tr._resize_fill(op, {"accFillSz": "1e12", "avgPx": "100000"}, False, Decimal(20)))
        self.assertEqual(op["size"], 40.0, "убавка — не больше заказанного")
        op["exit"] = {"at": self.now, "tried": 0, "why": "x", "ids": ["wtex1"], "sz": {"wtex1": "40"}}
        with mock.patch.object(tr.okx, "get_order", return_value={"state": "filled", "accFillSz": "1e12", "avgPx": "1"}):
            got = tr._exit_fills(op)
        self.assertEqual(got[0] if got else None, Decimal(40), "выход — не больше заказанного")
        op["exit"]["sz"] = "порча"
        with mock.patch.object(tr.okx, "get_order", return_value={"state": "filled", "accFillSz": "7", "avgPx": "1"}):
            got = tr._exit_fills(op)
        self.assertEqual(got[0] if got else None, Decimal(7), "заказ неизвестен — как есть")

    def test_adopt_refuses_garbage_size(self) -> None:
        tr = self.go()
        p = {"instId": "BTC-USDT-SWAP", "pos": 10**20, "posSide": "net", "avgPx": "100000", "markPx": "100000"}
        self.assertFalse(tr.adopt(p, {"ordId": "1"}))
        self.assertIn("BTC-USDT-SWAP", tr.st["own_unknown"])
        self.assertTrue(any("или объём" in e for e in tr.st["events"]))

    def test_sizes_stay_on_the_lot(self) -> None:
        tr = self.go()
        self.opened(tr)
        op = tr.st["opens"][0]
        op["short_at"] = self.now - base.MIN
        tr._shrink(op, Decimal("30.005"))
        self.assertEqual(op["size"], 30.0, "объём с биржи — по шагу бумаги (0,01 — вниз)")
        unknown = {**op, "inst": "NOPE-USDT-SWAP", "short_at": self.now - base.MIN}
        tr._shrink(unknown, Decimal("20.005"))
        self.assertEqual(unknown["size"], 20.005, "бумаги нет в каталоге — шаг неизвестен, как на бирже")
        op["size"] = 12.279999999999998   # запись сошла с шага
        self.ex.bid["BTC-USDT-SWAP"] = self.ex.ask["BTC-USDT-SWAP"] = 100_000.0
        self.assertEqual(tr._copy_resize(op, 36.84), "done")
        add = self.market_orders()[-1]
        self.assertEqual(add["sz"], "24.57", "ордер — кратный шагу: 36,84 − 12,27")


class MakerExitTest(base.Base):
    """Выход вслед за трейдером (правило владельца 06.12.2026): копия в плюсе —
    сначала лимитом мейкера по своей стороне стакана (только на закрытие), не
    дольше MAKER_WAIT_MS, неисполненное — по рынку; в минусе (его стоп,
    ликвидация) и по стоп-крану — сразу по рынку. Вход не менялся."""

    BTC = "BTC-USDT-SWAP"

    def exits(self) -> list[dict]:
        return [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith(("wtex", "wtxm"))]

    def closes(self, tr: lv.Trader, upl: str, ask: float = 100_100.0, bid: float = 99_900.0) -> None:
        """Открыта копия 50 контрактов BTC; итог позиции OKX — upl; трейдер закрыл всё."""
        self.opened(tr)
        self.assertEqual(self.open()["size"], 50.0)
        self.ex.pos[0]["upl"] = upl
        self.ex.ask[self.BTC], self.ex.bid[self.BTC] = ask, bid
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)

    def test_in_profit_exit_by_maker_limit(self) -> None:
        tr = self.go()
        self.closes(tr, "500")
        self.step(tr)
        [x] = self.exits()
        self.assertEqual((x["ordType"], x["side"], x["px"], x["sz"], x.get("reduceOnly"), x["clOrdId"][:4]),
                         ("post_only", "sell", "100100", "50", True, "wtxm"), "продажа — по лучшей цене продавца, только на закрытие")
        self.assertIsNone(self.open(), "исполнился — вышли без рыночного ордера")
        self.assertEqual(self.trades()[-1]["why"], "трейдер вышел")
        self.assertTrue(any("лимитом мейкера (копия в плюсе)" in e for e in self.state()["events"]))

    def test_short_in_profit_buys_at_best_bid(self) -> None:
        tr = self.go()
        self.opened(tr, side="A")
        self.ex.pos[0]["upl"] = "300"
        self.ex.ask[self.BTC], self.ex.bid[self.BTC] = 100_100.0, 99_900.0
        self.his("0xt", "BTC", -0.5, 0.5, "B", 100_000.0)
        self.step(tr)
        [x] = self.exits()
        self.assertEqual((x["ordType"], x["side"], x["px"]), ("post_only", "buy", "99900"), "закрытие шорта — покупка по цене покупателя")
        self.assertIsNone(self.open())

    def test_not_filled_in_20_seconds_rest_by_market(self) -> None:
        tr = self.go()
        self.ex.rest = True
        self.closes(tr, "500")
        self.step(tr)
        [x] = self.exits()
        self.assertEqual(x["state"], "live")
        self.assertTrue(self.open()["exit"]["maker"]["until"] > 0)
        self.step(tr, 10_000)
        self.assertEqual(len(self.exits()), 1, "меньше 20 с — ждём лимит")
        # Исполнилось 20 из 50 — позиция на бирже 30.
        x.update(state="partially_filled", accFillSz="20", avgPx="100100", pnl="20", fee="-0.4")
        self.ex.pos[0]["pos"] = "30.0"
        self.step(tr, 10_000)
        self.assertEqual(x["state"], "canceled", "20 с прошло — лимит снят")
        mkt = [o for o in self.exits() if o["ordType"] == "market"]
        self.assertEqual([(o["sz"], o.get("reduceOnly")) for o in mkt], [("30", True)], "остаток — по рынку, не больше своего")
        self.assertIsNone(self.open())

    def test_loss_or_brake_exit_by_market_at_once(self) -> None:
        tr = self.go()
        self.closes(tr, "-500")
        self.step(tr)
        self.assertEqual([o["ordType"] for o in self.exits()], ["market"], "в минусе (его стоп, ликвидация) — сразу рынок")
        self.assertIsNone(self.open())
        self.assertTrue(any("закрываю позицию бота по рынку" in e for e in self.state()["events"]))

    def test_flat_copy_exit_by_market(self) -> None:
        tr = self.go()
        self.closes(tr, "0")
        self.step(tr)
        self.assertEqual([o["ordType"] for o in self.exits()], ["market"], "в нуле — не в плюсе: рынок")

    def test_brake_exit_by_market_even_in_profit(self) -> None:
        # Стоп-кран — всегда рынок (без лимита), даже если позиция вдруг в плюсе.
        tr = self.go()
        self.opened(tr)
        self.ex.pos[0]["upl"] = "500"
        with mock.patch.object(lv.Trader, "_brake", return_value="стоп-кран: проверка"):
            self.step(tr)
        self.assertEqual([o["ordType"] for o in self.exits()][-1:], ["market"])

    def test_no_book_or_late_goes_to_market(self) -> None:
        tr = self.go()
        self.closes(tr, "500", ask=0.0)
        self.ex.ask[self.BTC] = -1.0   # стакан без цены продавца — лимит не ставим
        self.step(tr)
        self.assertEqual([o["ordType"] for o in self.exits()], ["market"])
        self.assertIsNone(self.open())

    def test_late_maker_goes_to_market(self) -> None:
        # Служба стояла дольше 20 с между записью выхода и лимитом — сразу рынок.
        tr = self.go()
        self.closes(tr, "500")
        with mock.patch.object(lv.Trader, "_exit_maker", return_value=False):
            self.step(tr)
        self.open()  # запись выхода с лимитом — есть
        tr.st["opens"][0]["exit"]["maker"]["until"] = 0
        self.step(tr)
        self.assertEqual([o["ordType"] for o in self.exits()], ["market"])

    def test_exchange_errors_fall_back_to_market(self) -> None:
        # Отказ биржи на лимит — дальше рынок в тот же шаг.
        tr = self.go()
        self.closes(tr, "500")
        real = tr.okx.order

        def refuse(body: dict) -> Any:
            if body["ordType"] == "post_only":
                raise lv.OkxError("51000", "отказ")
            return real(body)
        with mock.patch.object(tr.okx, "order", side_effect=refuse):
            self.step(tr)
        self.assertEqual([o["ordType"] for o in self.exits()], ["market"])
        self.assertIsNone(self.open())
        self.assertTrue(any("биржа не приняла выход лимитом" in e for e in self.state()["events"]))

    def test_maker_not_found_waits_then_market(self) -> None:
        # Лимит не найден (не дошёл): до 20 с ждём, потом рынок; «ордера нет» (51603) — так же.
        tr = self.go()
        real = tr.okx.order
        self.ex.rest = True
        self.closes(tr, "500")
        with mock.patch.object(tr.okx, "order", side_effect=lambda body: real(body) if body["ordType"] != "post_only" else None):
            self.step(tr)
        self.assertEqual(self.exits(), [])
        self.step(tr, 10_000)
        self.assertEqual(self.exits(), [], "не найден, 20 с не прошло — ждём")
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("51603", "нет ордера")):
            self.assertTrue(tr._exit_maker(tr.st["opens"][0], {"cl": "wtxm1", "until": 0}))
        self.step(tr, 15_000)
        self.assertEqual([o["ordType"] for o in self.exits()], ["market"])
        self.assertIsNone(self.open())

    def test_long_short_mode_closes_by_pos_side(self) -> None:
        self.ex = base.FakeOkx("long_short_mode")
        tr = self.go()
        self.closes(tr, "500")
        self.step(tr)
        [x] = self.exits()
        self.assertEqual((x["ordType"], x["side"], x["posSide"], "reduceOnly" in x), ("post_only", "sell", "long", False),
                         "режим лонг/шорт: закрытие — по своей стороне позиции")
        self.assertIsNone(self.open())

    def test_maker_check_failure_retried(self) -> None:
        tr = self.go()
        self.ex.rest = True
        self.closes(tr, "500")
        self.step(tr)
        [x] = self.exits()
        with mock.patch.object(tr.okx, "get_order", side_effect=lv.OkxError("50001", "сбой")):
            self.step(tr, 25_000)
        self.assertTrue(any("выход лимитом — сбой" in e for e in self.state()["events"]))
        self.assertEqual((x["state"], len(self.exits())), ("live", 1), "итог лимита не узнан — рынок не ставим")
        self.step(tr, 1_000)
        self.assertEqual(x["state"], "canceled", "следующий шаг — лимит снят, остаток по рынку")
        self.assertEqual([o["ordType"] for o in self.exits()], ["post_only", "market"])
        self.assertIsNone(self.open())

    def test_maker_order_without_answer_is_checked_next_step(self) -> None:
        # Ответа на лимит нет (обрыв): ордер мог встать — не рынок, а проверка на следующем шаге.
        tr = self.go()
        self.ex.rest = True
        self.closes(tr, "500")
        real = tr.okx.order

        def lost(body: dict) -> Any:
            got = real(body)
            if body["ordType"] == "post_only":
                raise lv.OkxError("net", "обрыв")
            return got
        with mock.patch.object(tr.okx, "order", side_effect=lost):
            self.step(tr)
        [x] = self.exits()
        self.step(tr, 1_000)
        self.assertEqual((x["state"], len(self.exits())), ("live", 1), "висит — ждём, рынок не ставим")
        self.step(tr, 25_000)
        self.assertEqual(x["state"], "canceled", "20 с — снят, хоть ответа на него и не было")
        self.assertEqual([o["ordType"] for o in self.exits()], ["post_only", "market"])
        self.assertIsNone(self.open())

    def test_maker_timeout_handled_without_waiting_for_sync(self) -> None:
        # Сверка счёта — раз в SYNC_SEC, а 20 с лимита — сразу на ближайшем шаге.
        tr = self.go()
        self.ex.rest = True
        self.closes(tr, "500")
        self.step(tr)
        [x] = self.exits()
        self.now += 10_000
        tr.last_sync = time.time()   # сверка только что была
        tr.step()
        self.assertEqual(x["state"], "live", "меньше 20 с — ждём, сверки нет")
        self.now += 11_000
        tr.last_sync = time.time()
        tr.step()
        self.assertEqual(x["state"], "canceled", "20 с — снят сразу, не дожидаясь сверки")
        self.assertIsNone(self.open())

    def test_cancel_not_confirmed_waits(self) -> None:
        tr = self.go()
        self.ex.rest = True
        self.closes(tr, "500")
        self.step(tr)
        [x] = self.exits()
        with mock.patch.object(tr.okx, "cancel"):   # снять не вышло — лимит висит: рынок не ставим
            self.step(tr, 25_000)
        self.assertEqual((x["state"], len(self.exits())), ("live", 1))
        self.step(tr, 1_000)
        self.assertEqual(x["state"], "canceled")
        self.assertIsNone(self.open())

    def test_maker_exit_waits_until_resize_order_is_off(self) -> None:
        # Лимит долива снять не вышло — выход лимитом не ставим (иначе долив исполнился бы под выходом).
        tr = self.go()
        self.ex.rest = True
        self.opened(tr)
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)
        self.step(tr)
        self.ex.pos[0]["upl"] = "500"
        self.his("0xt", "BTC", 1.0, 1.0, "A", 100_000.0)
        with mock.patch.object(lv.Trader, "_resize_pending", return_value=False):
            self.step(tr)
        self.assertEqual(self.exits(), [], "лимит долива не снят — выход после")

    def test_pending_resize_cancelled_before_maker_exit(self) -> None:
        # Лимит долива висит 5 с (меньше 20 с), а трейдер уже вышел: лимит долива
        # снимается сразу (принудительно), и только потом — выход лимитом.
        # Трейдер с копией — на каждом шаге (а не раз в 30 с): его выход виден за 5 с.
        poll = mock.patch.object(lv, "COPY_POLL_SEC", 0)
        poll.start()
        self.addCleanup(poll.stop)
        tr = self.go()
        self.ex.rest = True
        self.opened(tr)
        self.his("0xt", "BTC", 0.5, 0.5, "B", 100_000.0)   # долил — лимит долива висит
        self.step(tr)
        [add] = [o for o in self.ex.orders if str(o.get("clOrdId", "")).startswith("wtad")]
        self.assertEqual(add["state"], "live")
        self.ex.pos[0]["upl"] = "500"
        self.his("0xt", "BTC", 1.0, 1.0, "A", 100_000.0)   # и закрыл всё
        self.step(tr, 5_000)
        self.assertEqual(add["state"], "canceled", "5 с — а снят: выход ждать не должен")
        self.assertEqual([o["ordType"] for o in self.exits()], ["post_only"])


class TraderCardTest(base.Base):
    """Разворот трейдера во вкладке: всё о нём из отбора (trader_card) и снимок
    его счёта с Hyperliquid из обычного опроса (без своих запросов) — только
    у своего счёта."""

    def hl_full(self, tr: lv.Trader) -> None:
        real = tr.hl

        def hl(payload: dict) -> Any:
            got = real(payload)
            if payload.get("dex"):
                got["marginSummary"]["accountValue"] = "0.0"   # у площадки xyz — свой счёт
            for ap in got["assetPositions"]:
                ap["position"].update(unrealizedPnl="12.5", liquidationPx="91000", positionValue="50000")
            return got
        tr.hl = tr.hl_fresh = hl

    def test_card_from_selection(self) -> None:
        tr = self.go()
        tr.step()
        [top] = self.state()["leaders"]["top"]
        first = self.day - 20 * lv.core.DAY_MS - MIN
        self.assertEqual({k: top[k] for k in ("first", "days", "entries", "liq", "plus", "minus", "deps", "acct", "roi")},
                         {"first": first, "days": 10, "entries": 10, "liq": 0, "plus": 50.0, "minus": 0.0, "deps": 0,
                          "acct": 200.0, "roi": 25.0}, "10 заходов по +5 $ при капитале 200 $ — ROI 25 %")
        self.assertEqual(lv.trader_card([1, 1, 5.0, 0, 0, 1, 0, 5.0, 0.0, 0, 0.0, 0, 1])["roi"], 0.0, "капитала нет — 0")

    def test_owner_snapshot_of_picked_trader(self) -> None:
        tr = self.go()
        tr.snap = True
        self.hl_full(tr)
        self.opened(tr)
        snap = self.state()["hl_snap"]["0xt"]
        self.assertEqual((snap["acct"], snap["pos"], snap["at"]),
                         (20_000.0, [["BTC", 0.5, 100_000.0, 10.0, 5000.0, False, 12.5, 91000.0, 50000.0]], self.now),
                         "капитал, позиция: размер, вход, плечо, маржа, кросс ли, итог, ликвидация, стоимость")
        self.assertLessEqual({k[0] for k in tr.hl_more}, set(tr.leaders), "ответы — только по отобранным, не копятся")
        tr.refresh_leaders = lambda: None   # type: ignore[method-assign]
        tr.leaders = {}                     # выпал из отбора — снимка нет (копия его — ведётся дальше)
        self.step(tr)
        self.assertNotIn("0xt", self.state()["hl_snap"])
        tr.hl_more[("0xq", "")] = (1.0, {})  # ответ по кошельку не из отбора — не копится
        self.step(tr)
        self.assertNotIn(("0xq", ""), tr.hl_more)

    def test_friend_has_no_snapshot(self) -> None:
        tr = self.go()
        self.hl_full(tr)
        self.opened(tr)
        self.assertNotIn("hl_snap", self.state(), "счёт друга — без снимков: вкладка показывает отбор своего счёта")
        self.assertEqual(tr.hl_more, {}, "и ответы не хранит")

    def test_snapshot_limits(self) -> None:
        tr = self.go()
        tr.snap = True
        tr.leaders = {f"0x{i:02d}": [1.0] for i in range(lv.SNAP_MAX + 5)}
        for i in range(lv.SNAP_MAX + 5):
            tr.hl_more[(f"0x{i:02d}", "")] = (1.0, {f"C{j}": (0.0, 0.0, float(j)) for j in range(lv.SNAP_POS + 3)})
            tr._snapshot(f"0x{i:02d}", i, {f"C{j}": (Decimal(1), 1.0, 1.0, 1.0, False, 1.0) for j in range(lv.SNAP_POS + 3)})
        snaps = tr.st["hl_snap"]
        self.assertEqual(len(snaps), lv.SNAP_MAX, "не больше SNAP_MAX кошельков — свежие")
        self.assertNotIn("0x00", snaps)
        self.assertEqual([r[0] for r in snaps["0x64"]["pos"]][:2], [f"C{lv.SNAP_POS + 2}", f"C{lv.SNAP_POS + 1}"],
                         "позиции — крупные первыми")
        self.assertEqual(len(snaps["0x64"]["pos"]), lv.SNAP_POS)
        tr.hl_more[("0xz", "")] = (5.0, {"GONE": (0.0, 0.0, 1.0), "FLAT": (0.0, 0.0, 1.0)})
        tr._snapshot("0xz", 999, {"FLAT": (Decimal(0), 1.0, 1.0, 1.0, False, 1.0)})
        self.assertNotIn("0xz", tr.st["hl_snap"], "не отобран — снимка нет")
        tr.leaders["0xz"] = [1.0]
        tr.hl_more[("0xz", "")] = (5.0, {"GONE": (0.0, 0.0, 1.0), "FLAT": (0.0, 0.0, 1.0)})
        tr._snapshot("0xz", 999, {"FLAT": (Decimal(0), 1.0, 1.0, 1.0, False, 1.0)})
        self.assertEqual(tr.st["hl_snap"]["0xz"], {"at": 999, "acct": 5.0, "pos": []}, "без позиции и нулевая — не в снимке")


HL_SAMPLE = {
    "clearinghouseState": {"marginSummary": {"accountValue": "20000.5", "totalNtlPos": "50000", "totalMarginUsed": "5000"},
                           "withdrawable": "15000", "assetPositions": [
                               {"type": "oneWay", "position": {
                                   "coin": "BTC", "szi": "0.5", "entryPx": "100000", "positionValue": "50000",
                                   "unrealizedPnl": "125.5", "returnOnEquity": "0.025", "liquidationPx": "91000",
                                   "leverage": {"type": "isolated", "value": 10, "rawUsd": "-45000"}, "marginUsed": "5000",
                                   "cumFunding": {"allTime": "1", "sinceOpen": "-3.5"}}},
                               {"type": "oneWay", "position": "мусор"}]},
    "xyz": {"marginSummary": {"accountValue": "0"}, "assetPositions": []},
    "spotClearinghouseState": {"balances": [{"coin": "USDC", "hold": "0", "total": "14.6", "entryNtl": "0"},
                                            {"coin": "HYPE", "hold": "1", "total": "10", "entryNtl": "300"},
                                            {"coin": "ZERO", "total": "0"}, "мусор"]},
    "portfolio": [["day", {"accountValueHistory": [[1, "100"], [2, "110"]], "pnlHistory": [[1, "0"], [2, "10"]], "vlm": "5000"}],
                  ["allTime", {"accountValueHistory": [], "pnlHistory": [[1, "900"]], "vlm": "1e6"}],
                  ["не имя!", {}], "мусор"],
    "userFills": [{"coin": "BTC", "px": "100000", "sz": "0.1", "side": "B", "time": 1000, "dir": "Open Long", "closedPnl": "0", "fee": "2"},
                  {"coin": "BTC", "px": "101000", "sz": "0.1", "side": "A", "time": 2000, "dir": "Close Long", "closedPnl": "100", "fee": "2"},
                  {"coin": "ETH", "px": "3000", "sz": "1", "side": "A", "time": 3000, "dir": "Liquidated Isolated Long",
                   "closedPnl": "-50", "fee": "1"}, "мусор"],
    "frontendOpenOrders": [{"coin": "BTC", "side": "A", "sz": "0.5", "limitPx": "90000", "triggerPx": "90500",
                            "orderType": "Stop Market", "reduceOnly": True, "isTrigger": True}],
    "delegatorSummary": {"delegated": "12.5", "undelegated": "0", "totalPendingWithdrawal": "0", "nPendingWithdrawals": 0},
}


def hl_sample(payload: dict) -> Any:
    return HL_SAMPLE["xyz" if payload.get("dex") else payload["type"]]


class ProfileTest(base.Base):
    """Профиль трейдера раз в сутки (правило владельца 06.12.2026): всё, что
    отдаёт Hyperliquid о кошельке, — разбор, мусор, раз в сутки, повторы, файл."""

    def test_profile_from_every_answer(self) -> None:
        got = lv.hl_profile(hl_sample, "0xt", 5)
        self.assertEqual(got["at"], 5)
        self.assertEqual(got["perp"]["main"], {"acct": 20000.5, "ntl": 50000.0, "margin": 5000.0, "withdrawable": 15000.0,
                                               "pos": [["BTC", 0.5, 100000.0, 50000.0, 125.5, 2.5, 91000.0, False, 10.0,
                                                        5000.0, -3.5]]})
        self.assertEqual(got["perp"]["xyz"], {"acct": 0.0, "ntl": 0.0, "margin": 0.0, "withdrawable": 0.0, "pos": []})
        self.assertEqual(got["spot"], [["HYPE", 10.0, 1.0, 300.0], ["USDC", 14.6, 0.0, 0.0]], "ненулевые, крупные первыми")
        self.assertEqual(got["portfolio"], {"day": {"acct": 110.0, "pnl": 10.0, "vlm": 5000.0},
                                            "allTime": {"acct": 0.0, "pnl": 900.0, "vlm": 1000000.0}})
        self.assertEqual(got["fills"], {"n": 3, "from": 1000, "to": 3000, "closes": 2, "wins": 1, "win_pct": 50.0,
                                        "pnl": 50.0, "fees": 5.0, "volume": 23100.0, "liq": 1,
                                        "coins": [["BTC", 2, 100.0], ["ETH", 1, -50.0]]})
        self.assertEqual(got["orders"], [["BTC", "sell", 0.5, 90000.0, 90500.0, "Stop Market", True]])
        self.assertEqual(got["stake"], {"delegated": 12.5, "undelegated": 0.0, "totalPendingWithdrawal": 0.0})
        self.assertEqual(lv.hl_weight({"type": "userFills"}), lv.HL_FILLS_WEIGHT)

    def test_garbage_answers_are_empty_not_errors(self) -> None:
        for junk in (None, "x", 5, [1, "a"], {"marginSummary": 5}, {"balances": "x"}, [["day", "x"]]):
            got = lv.hl_profile(lambda _p, j=junk: j, "0xt", 1)
            self.assertEqual((got["perp"], got["spot"], got["orders"]), ({"main": None, "xyz": None}, [], []), junk)
            zero = dict.fromkeys(("delegated", "undelegated", "totalPendingWithdrawal"), 0.0) if isinstance(junk, dict) else {}
            self.assertEqual((got["fills"]["n"], got["fills"]["win_pct"], got["stake"]), (0, 0.0, zero), junk)
        self.assertEqual(lv.profile_portfolio([["p" + chr(97 + i), {}] for i in range(20)]).__len__(), 12, "периодов — не больше 12")

    def test_daily_one_trader_per_minute_into_file(self) -> None:
        tr = self.go()
        tr.snap = True
        asked: list[str] = []
        real = tr.hl

        def hl(payload: dict) -> Any:
            if payload["type"] != "clearinghouseState":
                asked.append(payload["type"])
                return hl_sample(payload)
            return real(payload)
        tr.hl = tr.hl_fresh = hl
        tr.step()
        path = os.path.join(self.dir, lv.PROFILE_FILE)
        with open(path, encoding="utf-8") as f:
            prof = json.load(f)["traders"]
        self.assertEqual(list(prof), ["0xt"])
        self.assertEqual((prof["0xt"]["at"], prof["0xt"]["fills"]["win_pct"]), (self.now, 50.0))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(sorted(asked), ["delegatorSummary", "frontendOpenOrders", "portfolio", "spotClearinghouseState", "userFills"])
        self.step(tr)
        self.assertEqual(len(asked), 5, "в те же сутки — не снова")
        self.now += lv.core.DAY_MS
        self.step(tr)
        self.assertEqual(len(asked), 10, "новые сутки — снова")
        # Перезапуск в те же сутки: профиль — из файла, не снова.
        tr2 = self.trader()
        tr2.snap, tr2.hl, tr2.leaders = True, hl, {"0xt": [1.0]}
        tr2.profiles_step()
        self.assertEqual(len(asked), 10)

    def test_failure_retried_then_given_up_for_the_day(self) -> None:
        tr = self.go()
        tr.snap = True
        calls = []

        def hl(payload: dict) -> Any:
            calls.append(payload["type"])
            raise lv.OkxError("net", "сеть")
        tr.hl = hl
        tr.leaders = {"0xt": [1.0]}
        tr.profiles_step()
        tr.profiles_step()
        self.assertEqual(len(calls), 1, "чаще раза в минуту — нет")
        self.now += 61_000
        for i in range(lv.PROFILE_TRIES + 1):
            self.now += 61_000 if i else 0
            tr.profiles_step()
        self.assertEqual(len(calls), lv.PROFILE_TRIES, "не ответил — не больше трёх раз за сутки")
        self.assertTrue(any("профиль трейдера 0xt" in x for x in self.logs))
        self.now += lv.core.DAY_MS
        tr.profiles_step()
        self.assertEqual(len(calls), lv.PROFILE_TRIES + 1, "новые сутки — снова")
        self.assertEqual(list(tr._prof_fail), [("0xt", self.now // lv.core.DAY_MS * lv.core.DAY_MS)], "старые сутки — забыты")

    def test_file_garbage_and_keep_limit(self) -> None:
        tr = self.go()
        tr.snap = True
        path = os.path.join(self.dir, lv.PROFILE_FILE)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"traders": {f"0x{i:03d}": {"at": i} for i in range(lv.PROFILE_KEEP + 5)} | {"0xbad": 5}}, f)
        tr.hl, tr.leaders = hl_sample, {"0xt": [1.0]}
        tr.profiles_step()
        with open(path, encoding="utf-8") as f:
            prof = json.load(f)["traders"]
        self.assertEqual(len(prof), lv.PROFILE_KEEP)
        self.assertIn("0xt", prof)
        self.assertNotIn("0x000", prof, "старые — вон")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[испорчен")
        tr2 = self.trader()
        tr2.snap, tr2.hl, tr2.leaders = True, hl_sample, {"0xt": [1.0]}
        tr2.profiles_step()
        with open(path, encoding="utf-8") as f:
            self.assertEqual(list(json.load(f)["traders"]), ["0xt"], "испорченный файл — с нуля")


class SavedTradersTest(base.Base):
    """Торгуем только с сохранёнными (правило владельца 06.12.2026): отобранные
    фильтром — кандидаты; владелец сохраняет лучших (kept_added.json) и удаляет
    (kept_removed.json), других правил нет; забаненных (kept_banned.json) не
    показываем и не опрашиваем — и при смене фильтров."""

    def test_candidates_and_profiles_while_stopped(self) -> None:
        """«Стоп» — кандидаты, бан и профили всё равно обновляются: сохранённых
        владелец отбирает, пока бот не торгует; входов при этом нет."""
        tr = self.go(on=False)
        tr.snap = True
        asked: list[str] = []

        def hl(payload: dict) -> Any:
            if payload["type"] == "userFills":
                asked.append(payload["user"])
            return HL_SAMPLE["xyz" if payload.get("dex") else payload["type"]]
        tr.hl = hl
        self.picked("0xu", save=False)
        tr.leaders_day = -1
        self.step(tr)
        self.assertEqual(sorted(r["wallet"] for r in self.state()["leaders"]["top"]), ["0xt", "0xu"])
        self.assertEqual(asked, ["0xt"], "профиль — и при «Стопе» (сохранённый первым)")
        self.his("0xt", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        self.assertEqual(self.market_orders(), [], "«Стоп» — входов нет")

    def test_wallets_with_closes_only(self) -> None:
        """«Из N трейдеров с закрытиями» — без кошельков с одними открытиями за окно."""
        sig = lv.Signals(self.db)
        row = [0.0] * 13
        with mock.patch.object(sig, "leader_results", return_value={"a": [1.0, *row[1:]], "b": row}):
            self.assertEqual(sig.leaders(0)[2], 1)

    def test_candidates_up_to_top_max_without_saved(self) -> None:
        """Кандидатов во вкладку — до TOP_MAX, не считая сохранённых: те — сверх
        (их карточка — в развороте сохранённого), кандидатов они не вытесняют."""
        tr = self.go()   # 0xt — отобран и сохранён
        self.picked("0xu", save=False)
        tr.leaders_day = -1
        with mock.patch.object(lv, "TOP_MAX", 1):
            self.step(tr)
        top = self.state()["leaders"]["top"]
        self.assertEqual(sorted(r["wallet"] for r in top), ["0xt", "0xu"])
        self.assertEqual(top[0]["wallet"], "0xu", "сначала кандидаты, сохранённые — после")

    def test_banned_candidate_hidden_not_polled_not_profiled(self) -> None:
        tr = self.go()
        tr.snap = True
        asked: list[str] = []

        def hl(payload: dict) -> Any:
            if payload["type"] == "userFills":
                asked.append(payload["user"])
            return HL_SAMPLE["xyz" if payload.get("dex") else payload["type"]]
        tr.hl = hl
        self.picked("0xu", save=False)
        tr.leaders_day = -1
        self.step(tr)
        self.assertEqual(sorted(r["wallet"] for r in self.state()["leaders"]["top"]), ["0xt", "0xu"])
        path = os.path.join(self.dir, "kept_banned.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"0xu": self.now}, f)   # только кандидат: сохранённые не меняются
        self.step(tr)
        self.assertEqual([r["wallet"] for r in self.state()["leaders"]["top"]], ["0xt"], "бан — сразу, в те же сутки")
        self.assertNotIn("0xu", tr.picked)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"0xu": self.now, "0xt": self.now}, f)
        self.step(tr)
        ld = self.state()["leaders"]
        self.assertEqual((ld["top"], ld["count"], ld["banned"], ld["kept"]), ([], 0, 2, 0), "бан — сразу, без нового отбора")
        self.assertEqual((tr.picked, tr.leaders), ({}, {}), "сохранённый, но забаненный позже — не торгуем")
        self.assertTrue(any("в бане владельца: 2" in e for e in self.state()["events"]))
        tr.leaders_day = -1   # новые сутки (или новые фильтры) — забаненные снова не появляются
        self.step(tr)
        self.assertEqual(tr.picked, {})
        asked.clear()
        self.now += 61_000
        tr.profiles_step()
        self.assertEqual(asked, [], "забаненных не опрашиваем: профиль не снимаем")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({}, f)   # разбан
        self.step(tr)
        self.assertEqual(sorted(tr.picked), ["0xt", "0xu"])
        self.assertEqual(self.state()["leaders"]["banned"], 0)

    def test_picked_but_not_saved_is_not_traded(self) -> None:
        tr = self.go()
        self.picked("0xu", save=False)
        tr.leaders_day = -1   # новые сутки — 0xu в отборе
        self.step(tr)
        self.assertIn("0xu", tr.picked)
        self.assertNotIn("0xu", tr.leaders, "отобран, но не сохранён — не торгуем")
        self.his("0xu", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        self.assertEqual(self.market_orders(), [])
        self.save_trader("0xu")
        self.step(tr)
        self.assertIn("0xu", tr.leaders)
        entries = [m["instId"] for m in self.market_orders() if str(m.get("clOrdId", "")).startswith("wtin")]
        self.assertEqual(entries, ["STX-USDT-SWAP"], "сохранён — входим по его позиции")
        self.assertEqual(self.state()["leaders"]["kept"], 2, "сохранённых — двое")

    def test_saved_list_add_remove_and_backtest_without_future(self) -> None:
        with open(os.path.join(self.dir, "kept_added.json"), "w", encoding="utf-8") as f:
            json.dump({"0xa": 100, "0xb": 300, "0xc": 100, "не кошелёк": 100}, f)
        with open(os.path.join(self.dir, "kept_removed.json"), "w", encoding="utf-8") as f:
            json.dump({"0xb": 200, "0xc": 200}, f)
        rows = lv.kept_rows(self.dir)
        self.assertEqual(sorted(rows), ["0xa", "0xb"], "удалён после добавления — нет; добавлен снова — да; мусор — нет")
        self.assertEqual(rows["0xa"], {"wallet": "0xa", "trades": 0, "wins": 0, "pnl": 0.0, "accounts": 0, "since": 100,
                                       "manual": True})
        self.assertEqual(sorted(lv.kept_rows(self.dir, until=250)), ["0xa"], "бэктест: добавлен позже суток — без него")
        self.assertEqual(sorted(lv.kept_rows(self.dir, until=150)), ["0xa", "0xc"],
                         "бэктест: удалён позже суток — в те сутки ещё сохранён (без будущего)")
        self.assertEqual(lv.stamps(os.path.join(self.dir, "нет.json")), {})

    def test_profiles_for_saved_first_and_again_when_rules_change(self) -> None:
        tr = self.go()
        tr.snap = True
        asked: list[str] = []

        def hl(payload: dict) -> Any:
            if payload["type"] == "userFills":
                asked.append(payload["user"])
            return HL_SAMPLE["xyz" if payload.get("dex") else payload["type"]]
        tr.hl = hl
        tr.leaders, tr.picked = {"0xs": [1.0]}, {"0xp": [1.0], "0xs": [1.0]}
        tr.profiles_step()
        self.now += 61_000
        tr.profiles_step()
        self.now += 61_000
        tr.profiles_step()
        self.assertEqual(asked, ["0xs", "0xp"], "сохранённые — первыми, потом отобранные; по разу в сутки")
        with mock.patch.object(lv.core, "TRADER_WINRATE", 90):   # правила отбора изменились — профили снова
            self.now += 61_000
            tr.profiles_step()
        self.assertEqual(asked, ["0xs", "0xp", "0xs"])


class OkxBudgetTest(unittest.TestCase):
    """Публичные запросы OKX с адреса сервера (правило владельца 05.12.2026:
    «в приоритете запросы на OKX для автоторговли»): служба не ждёт и только
    записывает, бэктест и API Wallet-Tracker — в остаток предела пути. Правило
    то же, что wt_okx_budget.decide, — по общим случаям."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, core.OKX_BUDGET_FILE)
        patch = mock.patch.object(core, "okx_budget_path", None)
        patch.start()
        self.addCleanup(patch.stop)

    def read(self) -> Any:
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def test_shared_cases(self) -> None:
        with open(os.path.join(ROOT, "tests", "okx_budget_cases.json"), encoding="utf-8") as f:
            cases = json.load(f)["cases"]
        self.assertGreaterEqual(len(cases), 20)
        for c in cases:
            out, ok, left = core.okx_decide(c["led"], c["ep"], c["trade"], c["now_ms"])
            self.assertEqual((ok, left, out), (c["ok"], c["left"], c["after"]), c["name"])

    def test_ledger_file(self) -> None:
        now, ep = 1_800_000_000_000, "/api/v5/market/ticker"
        self.assertTrue(core.okx_take(self.path, ep, True, now))
        for i in range(9):
            self.assertTrue(core.okx_take(self.path, ep, False, now + i), f"остальным — до половины: {i}")
        self.assertFalse(core.okx_take(self.path, ep, False, now + 10), "половина предела — торговле")
        self.assertTrue(core.okx_take(self.path, ep, True, now + 20), "а торговле можно")
        self.assertEqual(self.read(), {"auto_at": now + 20, "ep": {ep: {str(now // 1000): [11, 2]}}})
        self.assertEqual(os.stat(self.path).st_mode & 0o007, 0, "чужим — ни читать, ни писать")
        self.assertTrue(core.okx_take(self.path, ep, False, now + 2000), "через 2 с окно чистое")
        self.assertIsInstance(core.okx_take(self.path, ep, False), bool, "без момента — сейчас")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{не json")
        self.assertTrue(core.okx_take(self.path, ep, False, now), "порча — учёт с нуля")
        self.assertIsNone(core.okx_take(os.path.join(self.tmp.name, "нет", "x.json"), ep, True, now), "нет каталога — без учёта")
        with mock.patch.object(core.os, "pwrite", side_effect=OSError(28, "нет места")):
            self.assertIsNone(core.okx_take(self.path, ep, True, now), "не записать — без учёта")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("x" * ((1 << 20) + 70000))
        self.assertTrue(core.okx_take(self.path, ep, False, now), "огромный файл — читаем не больше 1 МБ: порча, с нуля")

    def test_backtest_waits_and_yields(self) -> None:
        """Бэктест ждёт места по пути (окно — 2 с); не дождался — запроса нет
        (None — как ошибка OKX: бэктест берёт кеш); учёта нет — запрос идёт."""
        ep = "/api/v5/public/funding-rate-history"
        with mock.patch.object(core.OPENER, "open", side_effect=lambda *_a, **_k: Reply(b'{"code":"0","data":[1]}')) as op:
            self.assertEqual(core.okx_public(ep, {"instId": "BTC-USDT-SWAP"}), [1], "учёта нет — как раньше")
            core.okx_budget_path = self.path
            with mock.patch.object(core, "okx_take", side_effect=[False, False, True]) as take, \
                    mock.patch.object(core.time, "sleep") as sleep:
                self.assertEqual(core.okx_public(ep, {}), [1])
            self.assertEqual(take.call_args_list, [mock.call(self.path, ep, False)] * 3, "запрос бэктеста — не торговли")
            self.assertEqual(sleep.call_args_list, [mock.call(0.25)] * 2)
            self.assertEqual(op.call_count, 2)
            with mock.patch.object(core, "okx_take", return_value=False), mock.patch.object(core.time, "sleep") as sleep:
                self.assertIsNone(core.okx_public(ep, {}), "места нет — запроса нет")
            self.assertEqual(sleep.call_count, 40, "ждёт не дольше 10 с")
            self.assertEqual(op.call_count, 2)
            with mock.patch.object(core, "okx_take", return_value=None):
                self.assertEqual(core.okx_public(ep, {}), [1], "учёт недоступен — запрос идёт")

    def test_service_records_public_requests_only(self) -> None:
        """Служба пишет свои публичные запросы (без ожидания: торговле — в
        первую очередь); подписанные — не пишет: их предел — на ключ."""
        now = 1_800_000_000_000
        ep = "/api/v5/market/ticker"
        with open(self.path, "w", encoding="utf-8") as f:   # предел пути выбран — торговле всё равно можно
            json.dump({"auto_at": 0, "ep": {ep: {str(now // 1000): [50, 0]}}}, f)
        sent: list[str] = []

        def t(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Any:
            sent.append(url)
            return {"code": "0", "data": [{"last": "2", "volCcy24h": "3", "totalEq": "1"}]}
        okx = lv.Okx("K", "S", "P", False, t)
        okx.quote("BTC-USDT-SWAP")
        self.assertEqual(self.read()["auto_at"], 0, "учёта не дали — не пишет")
        core.okx_budget_path = self.path
        with mock.patch.object(core.time, "time", return_value=now / 1000):
            okx.equity()
            self.assertEqual(self.read(), {"auto_at": 0, "ep": {ep: {str(now // 1000): [50, 0]}}}, "подписанный — не в учёте")
            self.assertEqual(okx.quote("BTC-USDT-SWAP"), (2.0, 6.0))
        self.assertEqual(len(sent), 3, "торговля не ждёт")
        self.assertEqual(self.read(), {"auto_at": now, "ep": {ep: {str(now // 1000): [51, 1]}}},
                         "запрос торговли — в учёте (путь без параметров) и признак жизни")

if __name__ == "__main__":
    unittest.main()
