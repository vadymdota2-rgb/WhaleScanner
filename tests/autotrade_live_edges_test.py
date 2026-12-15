#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Автоторговля: защитные ветки, до которых не доходят сценарии торговли, —
сбои сети, диска и биржи, порча ответов, главный цикл службы. Каждая ветка — с проверкой того, что она делает (а не только что
выполнилась): уровень карточки халвинга — покрытие строк и ветвлений
модуля целиком.

    python3 tests/autotrade_live_edges_test.py
"""
import base64
import http.client
import io
import json
import os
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

MIN = base.MIN


def _no_ws() -> object:
    raise OSError("WebSocket в тестах — без сети")


_NO_NET = mock.patch.object(lv, "hl_ws_open", _no_ws)


def setUpModule() -> None:   # служба в тестах в сеть не ходит: дверь WebSocket — отказ (наблюдатель — по опросу)
    _NO_NET.start()


def tearDownModule() -> None:
    _NO_NET.stop()


class Reply(io.BytesIO):
    """Ответ urllib: читается и закрывается как настоящий."""

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *_a: object) -> None:
        self.close()


class NetTest(unittest.TestCase):
    """Сеть: запрос к OKX и к Hyperliquid."""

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

class ParseTest(unittest.TestCase):
    """Числа из ответов: мусор — 0, а не исключение посреди шага."""

    def test_scanned_main_and_xyz_perps_only(self) -> None:
        """Сигналы — только с бессрочных основной площадки и xyz: другой HIP-3
        или спот в ответе (порча, новая площадка) — не копируем."""
        for coin, want in (("BTC", True), ("kPEPE", True), ("xyz:TSLA", True), ("abc:TSLA", False),
                           ("@107", False), ("PURR/USDC", False), ("", False)):
            self.assertEqual(lv.scanned(coin), want, coin)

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
            self.assertEqual(lv.rss_mb(), 0.0)

    def test_unit_memory_above_restart_threshold(self) -> None:
        """Предел памяти службы (systemd) — выше её собственного порога
        перезапуска RSS_MAX_MB с запасом: служба выходит сама, а не убивается
        посреди ордера. Бэктеста нет — 1,75 ГБ ему больше не нужны."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "deploy", "whale-autotrade.service"), encoding="utf-8") as f:
            unit = f.read()
        mem = int(next(ln for ln in unit.splitlines() if ln.startswith("MemoryMax=")).split("=")[1].rstrip("M"))
        self.assertGreaterEqual(mem, lv.RSS_MAX_MB + 128)
        self.assertLessEqual(mem, 1024)

    def test_prune_survives_os_errors(self) -> None:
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
        self.assertEqual(len(os.listdir(os.path.join(self.dir, "c"))), 3)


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
        row = [5.0, 5.0, 1.0, 0.0, 0.0, 2.0, 0.0, 1.0, 0.0, 0.0, 100.0, 0.0, 5.0, 0.0, 0.0, 0.05, 5.0, 0.0, 0.0, 0.1, 0.4, 0.9, 0.01]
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
    очистки, шага и друзей — в журнал, служба живёт дальше."""

    KEYS: ClassVar[dict[str, str]] = {"OKX_API_KEY": "k", "OKX_API_SECRET": "s", "OKX_API_PASSPHRASE": "p"}

    def test_owner_key_refused_and_without_friends(self) -> None:
        sh = lv.Shared(hl=self.hl)
        sh.ws = lv.HlWatch(mock.Mock())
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
        self.assertIs(getattr(tr, "ws", None), sh.ws, "звонок WebSocket — один на все счета")
        self.assertEqual(getattr(tr, "hl_after", None), sh.hl_after)

    def test_main_loop_survives_every_failure(self) -> None:
        """Главный цикл: своего трейдера нет — повтор через минуту (строки — в
        вывод службы); сбой очистки, шага (пауза своему счёту) и
        друзей — в журнал; очистка сказала «перезапуск» — выход 0, пул
        друзей закрыт."""
        os.makedirs(os.path.join(self.dir, "live", "sub"))   # не файл — права не трогаем
        for d in (self.dir, os.path.join(self.dir, "live")):
            os.chmod(d, 0o755)   # noqa: S103 — как ставила прежняя установка (проверка, что служба закроет)
        switches = [os.path.join(self.dir, "switch.json"), os.path.join(self.dir, "accounts", "0a1b2c3d", "switch.json")]
        os.makedirs(os.path.join(self.dir, "accounts", "0a1b2c3d"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "accounts", "не-счёт"), exist_ok=True)
        for sw in switches:
            with open(sw, "w", encoding="utf-8") as f:
                f.write('{"on": false}')
            os.chmod(sw, 0o644)   # как писала прежняя версия
        tr = mock.Mock(st={})
        tr.step.side_effect = RuntimeError("шаг упал")
        friends = mock.Mock()
        friends.registry.return_value = ["0a1b2c3d"]
        friends.refresh.side_effect = RuntimeError("друзья упали")
        jan = mock.Mock()
        jan.due.return_value = True
        jan.run.side_effect = [RuntimeError("очистка упала"), False, True]
        clock = iter(range(0, 10**9, 70))
        out = io.StringIO()
        with mock.patch.object(lv.LastTrade, "load") as load_last, mock.patch.object(lv.LastTrade, "save") as save_last, \
                mock.patch.object(lv, "owner_trader", side_effect=[None, None, tr]) as own, \
                mock.patch.object(lv, "Accounts", return_value=friends), mock.patch.object(lv, "Janitor", return_value=jan), \
                mock.patch.object(lv, "write_beat"), \
                mock.patch.object(lv, "code_updated", return_value=False), \
                mock.patch.object(lv.time, "time", lambda: float(next(clock))), mock.patch("sys.stdout", out):
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertEqual(own.call_count, 3, "своего нет — повтор, пока ключ не примут")
        last = os.path.join(self.dir, lv.LAST_FILE)
        load_last.assert_called_once_with(last)   # последние сделки трейдеров — с прошлого запуска
        self.assertEqual({c.args for c in save_last.call_args_list}, {(last,)}, "и в файл — на каждом круге")
        text = out.getvalue()
        for s in ("очистка: очистка упала", "счета друзей: друзья упали"):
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
        for sw in switches:
            self.assertEqual(os.stat(sw).st_mode & 0o777, 0o600, f"{sw}: «Старт»/«Стоп» — только владельцу")
        self.assertEqual(lv.glob_switches(os.path.join(self.dir, "нет")), [], "счетов друзей нет — нечего")
        with open(os.path.join(self.dir, core.OKX_BUDGET_FILE), encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"auto_at": mock.ANY, "ep": {}}, "и в учёте OKX — без записи запроса")
        self.assertEqual(core.okx_budget_path, os.path.join(self.dir, core.OKX_BUDGET_FILE))
        core.okx_budget_path = None

    def test_code_updated(self) -> None:
        """Код обновился (автодеплой) — выйти: systemd поднимет с новым; свой
        счёт — строка в журнал и состояние записано."""
        me = [os.path.join(self.dir, "x.py")]
        with open(me[0], "w", encoding="utf-8") as f:
            f.write("#")
        stamp = lv.mtimes(me)
        tr = self.go()
        self.assertFalse(lv.code_updated(me, stamp, tr))
        self.assertTrue(lv.code_updated(me, [0.0], tr))
        self.assertIn("код обновился — перезапуск", self.state()["events"][-1])
        self.assertTrue(lv.code_updated(me, [0.0], None))
        self.assertEqual(lv.mtimes([os.path.join(self.dir, "нет")]), [0.0])

    def test_main_loop_restart_without_own_trader(self) -> None:
        """Своего счёта нет (ключ не принят), друзья есть: круг без очистки —
        друзья без неё; очистка сказала «перезапуск» — выход 0."""
        friends = mock.Mock()
        friends.registry.return_value = ["0a1b2c3d"]
        jan = mock.Mock()
        jan.due.side_effect = [False, True]
        jan.run.return_value = True
        with mock.patch.object(lv, "owner_trader", return_value=None), mock.patch.object(lv, "Accounts", return_value=friends), \
                mock.patch.object(lv, "Janitor", return_value=jan), \
                mock.patch.object(lv, "write_beat"), mock.patch.object(lv, "code_updated", return_value=False), \
                mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertEqual(friends.step.call_args_list[0].args[1], None, "круг без очистки — друзья без неё")
        friends.purge.assert_not_called()
        self.assertIn(f"служба заняла больше {lv.RSS_MAX_MB} МБ — перезапуск", out.getvalue())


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
        mine = [c for c in cases if c["autotrade"]]   # сторона службы; остальных — бот и API (у них свои тесты)
        self.assertGreaterEqual(len(mine), 5)
        for c in mine:
            out, ok = lv.hl_decide(c["led"], c["weight"], c["now_ms"])
            self.assertEqual((ok, out), (c["ok"], c["after"]), c["name"])

    def test_weights(self) -> None:
        self.assertEqual(lv.hl_weight({"type": "clearinghouseState", "user": "0x1"}), 2)
        self.assertEqual(lv.hl_weight({"type": "candleSnapshot"}), 20)
        self.assertEqual(lv.hl_weight({}), 20)

    def test_ledger_file(self) -> None:
        now = 1_800_000_000_000
        self.assertTrue(lv.hl_take(self.path, 0, now))   # учёт создаёт сама служба
        self.assertEqual(os.stat(self.path).st_mode & 0o007, 0, "чужим — ни читать, ни писать")
        with open(self.path, "w", encoding="utf-8") as f:   # чужие записи (бот, API)
            json.dump({"auto_at": 1, "sec": {str(now // 1000): [1000, 0], str(now // 1000 - 61): [50, 0]}}, f)
        self.assertTrue(lv.hl_take(self.path, 2, now), "чужие 1000 + 2 — в бюджете; старше минуты — вон")
        self.assertTrue(lv.hl_take(self.path, 148, now + 10), "ровно весь бюджет — можно")
        self.assertFalse(lv.hl_take(self.path, 1, now + 20), "сверх бюджета сервера — нельзя и службе")
        self.assertTrue(lv.hl_take(self.path, 0, now + 30), "вес 0 — только признак жизни")
        with open(self.path, encoding="utf-8") as f:
            led = json.load(f)
        self.assertEqual(led, {"auto_at": now + 30, "sec": {str(now // 1000): [1150, 150]}})
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{не json")
        self.assertTrue(lv.hl_take(self.path, 20, now), "порча — учёт с нуля")
        self.assertIsNone(lv.hl_take(os.path.join(self.tmp.name, "нет", "x.json"), 2, now), "нет каталога — без учёта")
        with mock.patch.object(lv.os, "pwrite", side_effect=OSError(28, "нет места")):
            self.assertIsNone(lv.hl_take(self.path, 2, now), "не записать — без учёта")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("x" * ((1 << 20) + 70000))
        self.assertTrue(lv.hl_take(self.path, 2, now), "огромный файл — читаем не больше 1 МБ: порча, с нуля")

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
        self.assertIn("0xt", tr.copy_wallets())
        sig = {"coin": "STX", "side": 1, "ts": tr.clock(), "wallet": "0xt", "ref_px": 0.5}
        self.assertEqual(tr.candidates([sig]), [], "сигнал не сохранённого с открытой копией — не кандидат")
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

    def test_remove_and_add_back_does_not_touch_open_copy(self) -> None:
        """Владелец удаляет и снова добавляет трейдера, пока копия открыта
        (правило владельца 13.12.2026: «я могу удалять туда-сюда — это не
        должно нарушать сделки»): копия та же (стойло, размер, запись), второго
        входа в ту же бумагу нет, его выход — наш выход."""
        tr = self.go()
        self.opened(tr)
        def deal(o: dict) -> dict:   # копия без отметок опроса (цена, итог, когда сверяли с Hyperliquid)
            return {**{k: v for k, v in o.items() if k not in ("mark", "upl")},
                    "copy": {k: v for k, v in o["copy"].items() if k != "hl_at"}}
        before = deal(self.open())
        n = len(self.market_orders())
        tr.refresh_leaders = lambda: None   # type: ignore[method-assign]
        back = dict(tr.leaders)
        for leaders in ({}, back, {}, back):   # удалил — добавил — удалил — добавил
            tr.leaders = leaders
            self.step(tr)
            self.step(tr)
        self.assertEqual(len(self.market_orders()), n, "ни второго входа, ни выхода — он держит")
        self.assertEqual(deal(self.open()), before, "копия та же: стойло, размер, запись")
        self.his("0xt", "BTC", 0.5, 0.5, "A", 100_000.0)   # вышел
        self.step(tr)
        self.assertEqual(self.state()["opens"], [], "вышел — и мы вышли")
        self.assertEqual({t["why"] for t in self.trades()}, {"трейдер вышел"})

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
        try:
            got = lv._read_json(Reply(deep), lv.MAX_REPLY)
        except lv.OkxError as err:
            self.assertEqual(err.code, "json")
        else:
            self.assertIsInstance(got, list)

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
            if payload.get("type") == "candleSnapshot":   # свечи BTC для сверки — как есть
                return got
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
        day = lv.core.DAY_MS
        first = self.day - 150 * day + 29 * MIN - 2 * 3_600_000
        self.assertEqual({k: top[k] for k in ("first", "last", "days", "entries", "liq", "plus", "minus", "deps", "acct", "roi",
                                              "short", "edge", "worst", "down", "turn")},
                         {"first": first, "last": self.day - 5 * day, "days": 30, "entries": 30, "liq": 0, "plus": 180.0,
                          "minus": 0.0, "deps": 0, "acct": 200.0, "roi": 90.0, "short": 0.0, "edge": 1.0, "worst": 0.0,
                          "down": 0, "turn": 0.2},
                         "30 заходов по +5–7 $ при капитале 200 $ — ROI 90 %; ход 2000 → 2020 — +1 %; оборот 6030 $ "
                         "за 180 дней — 0,2 капитала в сутки")
        self.assertGreater(top["sr"], 0)
        self.assertGreaterEqual(top["dsr"], 50)
        row = [1, 1, 5.0, 0, 0, 1, 0, 5.0, 0.0, 0, 0.0, 0, 0, 0, 0, 0.0, 0, 0.0, 0, 0.0, 0.0, -1.0, 0.0]
        self.assertEqual({k: lv.trader_card(row)[k] for k in ("roi", "short", "edge", "turn", "dsr")},
                         {"roi": 0.0, "short": 0.0, "edge": 0.0, "turn": 0.0, "dsr": None},
                         "капитала, позиций и умения нет — нули, а умения — «нет»")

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


HL_SAMPLE: dict[str, Any] = {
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
                  ["perpAllTime", {"pnlHistory": [[600, "0"], [700, "-0.5"], [800, "3"]],
                                   "accountValueHistory": [[600, "0"], [700, "50"], [800, "70"]]}],
                  ["не имя!", {}], "мусор"],
    "userFills": [{"coin": "BTC", "px": "100000", "sz": "0.1", "side": "B", "time": 1000, "dir": "Open Long", "closedPnl": "0", "fee": "2"},
                  {"coin": "BTC", "px": "101000", "sz": "0.1", "side": "A", "time": 2000, "dir": "Close Long", "closedPnl": "100", "fee": "2"},
                  {"coin": "ETH", "px": "3000", "sz": "1", "side": "A", "time": 3000, "dir": "Liquidated Isolated Long",
                   "closedPnl": "-50", "fee": "1"},
                  {"coin": "@107", "px": "40", "sz": "10", "side": "A", "time": 500, "dir": "Sell", "closedPnl": "70", "fee": "1"},
                  {"coin": "PURR/USDC", "px": "1", "sz": "10", "side": "A", "time": 4000, "dir": "Sell", "closedPnl": "-9", "fee": "1"},
                  "мусор"],
    "userFillsByTime": [],
    "userNonFundingLedgerUpdates": [],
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
        self.assertEqual(got["portfolio"], {"day": {"acct": 110.0, "pnl": 10.0, "avg": 105.0, "vlm": 5000.0},
                                            "allTime": {"acct": 0.0, "pnl": 900.0, "avg": 0.0, "vlm": 1000000.0},
                                            "perpAllTime": {"acct": 70.0, "pnl": 3.0, "avg": 60.0, "vlm": 0.0,
                                                            "hist": [[600, 0.0], [700, 50.0], [800, 70.0]]}},
                         "средний капитал — по точкам с деньгами (для ROI за всё время); история капитала фьючерсов — "
                         "для капитала карточки на начало окна")
        with mock.patch.object(lv, "PROFILE_HIST", 2):
            self.assertEqual(lv.hl_profile(hl_sample, "0xt", 5)["portfolio"]["perpAllTime"]["hist"], [[700, 50.0], [800, 70.0]],
                             "не больше PROFILE_HIST последних точек")
        self.assertEqual(got["first"], 700, "первая фьючерсная — где итог фьючерсов впервые не ноль, раньше сделок")
        self.assertEqual(got["fills"], {"n": 3, "from": 1000, "to": 3000, "closes": 2, "wins": 1, "win_pct": 50.0,
                                        "pnl": 50.0, "plus": 100.0, "minus": 50.0, "fees": 5.0, "volume": 23100.0, "liq": 1,
                                        "coins": [["BTC", 2, 100.0], ["ETH", 1, -50.0]]},
                         "только фьючерсные сделки (спот @107 и PURR/USDC — не в счёт, правило владельца 06.12.2026)")
        self.assertEqual(got["v"], lv.PROFILE_V)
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
        self.assertEqual(got["first"], 0, "мусор — первой сделки нет")

    def test_first_perp_trade(self) -> None:
        """Первая фьючерсная сделка (правило владельца 06.12.2026: «сколько дней
        счёту от первой фьючерсной сделки») — раньшее из истории perpAllTime
        и последних сделок; спот и мусор — не в счёт."""
        fills = [{"coin": "@107", "time": 100}, {"coin": "PURR/USDC", "time": 150}, {"coin": "xyz:TSLA", "time": 500},
                 {"coin": "BTC", "time": 900}, {"coin": "ETH", "time": 0}, {"coin": 5, "time": 50}, "мусор"]
        self.assertEqual(lv.profile_first(None, fills), 500, "спот (@…, …/…) — не фьючерсы; xyz — фьючерсы")
        hist = lambda h: [["perpAllTime", {"pnlHistory": h}], ["allTime", {"pnlHistory": [[10, "5"]]}]]  # noqa: E731
        self.assertEqual(lv.profile_first(hist([[300, "0"], [400, "1"], [450, "2"]]), fills), 400, "история раньше сделок")
        self.assertEqual(lv.profile_first(hist([[300, "0"], [800, "1"]]), fills), 500, "сделки раньше истории")
        self.assertEqual(lv.profile_first(hist([[0, "1"], [1, "x"], "мусор", [2]]), []), 0, "мусор в истории — не в счёт")
        self.assertEqual(lv.profile_first(hist("мусор"), []), 0)
        self.assertEqual(lv.profile_first([["perpAllTime", "мусор"], "x"], []), 0)

    def test_daily_one_trader_per_minute_into_file(self) -> None:
        tr = self.go()
        tr.snap = True
        asked: list[str] = []
        real = tr.hl

        def hl(payload: dict) -> Any:
            if payload["type"] not in ("clearinghouseState", "userFillsByTime", "userNonFundingLedgerUpdates"):   # история и карточки — своими тестами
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
        # Профиль прежнего вида (PROFILE_V) — снова, а не через сутки.
        with open(path, encoding="utf-8") as f:
            got = json.load(f)
        got["traders"]["0xt"]["v"] = lv.PROFILE_V - 1
        with open(path, "w", encoding="utf-8") as f:
            json.dump(got, f)
        tr3 = self.trader()
        tr3.snap, tr3.hl, tr3.leaders = True, hl, {"0xt": [1.0]}
        tr3.profiles_step()
        self.assertEqual(len(asked), 15, "профиль прежнего вида — снова")

    def test_banned_and_dropped_profiles_removed(self) -> None:
        """Профили — только сохранённых и кандидатов: забаненных и выбывших из
        отбора служба стирает из файла (о забаненных с Hyperliquid не берём и не
        храним — правило владельца 06.12.2026), даже когда снимать некого;
        отбор ещё не известен (база не ответила при старте) — ничего не стирает."""
        tr = self.go()
        tr.snap = True
        day = self.now // lv.core.DAY_MS * lv.core.DAY_MS
        rules = "; ".join(name for name, _, _ in lv.core.trader_rules(day))
        fresh = {"at": self.now, "rules": rules, "v": lv.PROFILE_V}
        path = os.path.join(self.dir, lv.PROFILE_FILE)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"traders": {"0xs": fresh, "0xc": fresh, "0xban": {"at": 1}, "0xgone": {"at": 1}}}, f)
        tr.hl = lambda _p: self.fail("снимать некого — запросов нет")
        tr.leaders, tr.picked, tr._pick = {"0xs": [1.0]}, {"0xc": [1.0]}, None
        tr.profiles_step()
        with open(path, encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)["traders"]), ["0xban", "0xc", "0xgone", "0xs"], "отбор не известен — не стираем")
        tr._pick = (day, {"0xc": [1.0], "0xban": [1.0]}, {"steps": [], "without": []}, 2)
        self.now += 61_000
        tr.profiles_step()
        with open(path, encoding="utf-8") as f:
            self.assertEqual(sorted(json.load(f)["traders"]), ["0xc", "0xs"], "забаненный и выбывший — вон")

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

    def test_last_trade_seen_by_poll(self) -> None:
        """Последняя сделка трейдера (06.12.2026): его позиция изменилась с
        прошлого опроса — время этого опроса; первый опрос (было неизвестно) и
        опрос без изменений — нет."""
        tr = self.go()
        self.step(tr)
        self.assertEqual(tr.last_trade.get("0xt"), 0, "первый опрос — только запомнить позиции")
        self.his("0xt", "STX", 0, 1000.0, "B", 0.5)
        self.step(tr)
        seen = self.now
        self.assertEqual(tr.last_trade.get("0xt"), seen, "новая позиция — сделка")
        self.step(tr)
        self.assertEqual(tr.last_trade.get("0xt"), seen, "без изменений — прежнее время")
        self.his("0xt", "STX", 1000.0, 400.0, "A", 0.5)   # закрыл часть
        self.step(tr)
        self.assertEqual(tr.last_trade.get("0xt"), self.now, "частичное закрытие — тоже сделка")

    def test_last_trade_file(self) -> None:
        """last_trades.json: пишется только при изменениях, свежие — первыми до
        LAST_KEEP; прежний файл — при старте; порча и чужие ключи — мимо;
        не записалось — повтор на следующем круге."""
        path = os.path.join(self.dir, lv.LAST_FILE)
        w1, w2 = "0x" + "1" * 40, "0x" + "2" * 40
        with open(path, "w", encoding="utf-8") as f:
            json.dump({w1: 100, "../x": 5, w2: "мусор"}, f)
        last = lv.LastTrade()
        last.load(path)
        self.assertEqual((last.get(w1), last.get(w2), last.get("../x")), (100, 0, 0), "только кошельки и числа")
        mtime = os.stat(path).st_mtime_ns
        last.save(path)
        self.assertEqual(os.stat(path).st_mtime_ns, mtime, "без изменений — файл не переписан")
        last.put(w1, 50)
        self.assertEqual(last.get(w1), 100, "время не идёт назад")
        last.put(w2, 200)
        with mock.patch.object(lv, "write_private", side_effect=OSError(28, "нет места")):
            last.save(path)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)[w2], "мусор", "не записалось — файл прежний")
        with mock.patch.object(lv, "LAST_KEEP", 1):
            last.save(path)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {w2: 200}, "повтор — записалось; свежие первыми")
        with mock.patch.object(lv, "write_private") as write:
            last.save(path)
        write.assert_not_called()   # записалось — без новых сделок не переписываем
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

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
            if payload["type"] in ("userFills", "userFillsByTime"):
                asked.append(payload["user"])
            return HL_SAMPLE["xyz" if payload.get("dex") else payload["type"]]
        tr.hl = hl
        self.picked("0xu", save=False)
        tr.leaders_day = -1
        self.step(tr)
        self.assertEqual(sorted(r["wallet"] for r in self.state()["leaders"]["top"]), ["0xt", "0xu"])
        self.assertEqual(asked, ["0xt", "0xt", "0xt"], "на шаге — профиль, история и карточка сохранённого")
        tr._cards, tr.cards_step = {}, lambda: None   # здесь — о бане: перепроверку по Hyperliquid не смотрим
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
        self.now += lv.core.DAY_MS   # новые сутки: профиль и история — снова, но не забаненным
        tr.profiles_step()
        tr.history_step()
        self.assertEqual(asked, [], "забаненных не опрашиваем: ни профиля, ни истории с Hyperliquid")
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

    def test_saved_list_add_remove(self) -> None:
        with open(os.path.join(self.dir, "kept_added.json"), "w", encoding="utf-8") as f:
            json.dump({"0xa": 100, "0xb": 300, "0xc": 100, "не кошелёк": 100}, f)
        with open(os.path.join(self.dir, "kept_removed.json"), "w", encoding="utf-8") as f:
            json.dump({"0xb": 200, "0xc": 200}, f)
        rows = lv.kept_rows(self.dir)
        self.assertEqual(sorted(rows), ["0xa", "0xb"], "удалён после добавления — нет; добавлен снова — да; мусор — нет")
        self.assertEqual(rows["0xa"], {"wallet": "0xa", "trades": 0, "wins": 0, "pnl": 0.0, "accounts": 0, "since": 100})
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
        with mock.patch.object(lv.core, "TRADER_MIN_PF", 1.6):   # фильтр изменился
            tr.picked["0xn"] = [1.0]   # появился из-за нового фильтра
            for _ in range(4):
                self.now += 61_000
                tr.profiles_step()
        self.assertEqual(asked, ["0xs", "0xp", "0xs", "0xn"],
                         "фильтр изменился — снова у сохранённых и у новых; у прежнего кандидата — раз в сутки, не снова")
        self.now += lv.core.DAY_MS
        for _ in range(4):
            self.now += 61_000
            tr.profiles_step()
        self.assertEqual(asked[4:], ["0xs", "0xn", "0xp"], "новые сутки — у всех")


class PerpHistoryTest(base.Base):
    """История фьючерсов сохранённых за весь период (правило владельца
    06.12.2026: «рейтинг за весь период его торгов»): страницы userFillsByTime
    вперёд от самой ранней сделки, без повторов на стыке, без спота; одна
    страница в минуту; догнали — раз в сутки; только сохранённые."""

    @staticmethod
    def fill(t: int, tid: int, pnl: float = 0.0, coin: str = "BTC") -> dict[str, Any]:
        return {"coin": coin, "time": t, "tid": tid, "closedPnl": str(pnl)}

    def test_page_by_page_without_repeats(self) -> None:
        with mock.patch.object(lv, "HIST_PAGE", 4):
            h = lv.hist_page(None, [self.fill(0, 9, 9.0), self.fill(10, 1), self.fill(20, 2, 5.0), self.fill(30, 3, -2.0),
                                    self.fill(30, 4, 1.0)], 99)   # без времени (0) — мимо, и с самого начала истории
            self.assertEqual(h, {"next": 30, "edge": ["3", "4"], "closes": 3, "wins": 2, "plus": 6.0, "minus": 2.0,
                                 "from": 10, "at": 0, "done": False}, "полная страница — дальше со следующей")
            # Следующая — с 30: сделки 3 и 4 уже учтены, 5 на той же миллисекунде — нет.
            h = lv.hist_page(h, [self.fill(30, 3, -2.0), self.fill(30, 4, 1.0), self.fill(30, 5, 4.0),
                                 self.fill(40, 6, 3.0, "@107"), self.fill(5, 7, 9.0), self.fill(0, 8, 9.0)], 99)
            self.assertEqual(h, {"next": 40, "edge": ["6"], "closes": 4, "wins": 3, "plus": 10.0, "minus": 2.0,
                                 "from": 10, "at": 0, "done": False},
                             "на стыке — без повторов; спот (@107) — не в счёт, но время двигает; раньше начала и без времени — мимо")
            h = lv.hist_page(h, [self.fill(40, 6, 3.0, "@107"), self.fill(50, 9, -1.0, "xyz:TSLA")], 777)
            self.assertEqual((h["closes"], h["minus"], h["next"], h["done"], h["at"]), (5, 3.0, 50, True, 777),
                             "неполная страница — догнали сегодняшний день; xyz — фьючерсы")
            stuck = lv.hist_page({"next": 7, "edge": ["x"]}, [self.fill(7, i) for i in range(4)], 1)
            self.assertEqual((stuck["next"], stuck["edge"], stuck["done"]), (8, [], False), "вся страница в одну мс — дальше с +1")
        junk = lv.hist_page({"next": "x", "edge": "x", "closes": None}, "мусор", 5)
        self.assertEqual(junk, {"next": 0, "edge": [], "closes": 0, "wins": 0, "plus": 0.0, "minus": 0.0, "from": 0,
                                "at": 5, "done": True})
        self.assertEqual(lv.hist_page({"edge": [1, None, "2"]}, [], 5)["edge"], ["1", "2"], "новых нет — стык прежний; мусор (None) — мимо")
        h = lv.hist_page(None, [self.fill(30, 1, 1.0), self.fill(20, 2, 1.0)], 5)
        self.assertEqual((h["closes"], h["next"], h["edge"], h["from"]), (2, 30, ["1"], 20), "не по порядку — тоже учтена; стык — по последней")
        self.assertEqual(lv.hl_weight({"type": "userFillsByTime"}), lv.HL_FILLS_WEIGHT, "вес — как у сделок кошелька")

    def test_saved_only_one_page_a_minute_then_daily(self) -> None:
        tr = self.go()
        tr.snap = True
        tr.leaders = {"0xs": [1.0]}
        asked: list[tuple[str, int]] = []
        pages = [[self.fill(10, 1, 5.0), self.fill(20, 2, -1.0)], [self.fill(20, 2, -1.0), self.fill(30, 3, 2.0)], []]

        def hl(payload: dict) -> Any:
            asked.append((payload["user"], payload["startTime"]))
            return pages[min(len(asked) - 1, len(pages) - 1)]
        tr.hl = hl
        path = os.path.join(self.dir, lv.HIST_FILE)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"traders": {"0xgone": {"done": False}, "0xbad": 5}}, f)
        with mock.patch.object(lv, "HIST_PAGE", 2):
            tr.history_step()
            tr.history_step()
            self.assertEqual(asked, [("0xs", 0)], "одна страница в минуту")
            self.now += 61_000
            tr.history_step()
            self.now += 61_000
            tr.history_step()
            self.assertEqual(asked, [("0xs", 0), ("0xs", 20), ("0xs", 30)], "страницы — вперёд, с последней миллисекунды")
            self.now += 61_000
            tr.history_step()
            self.assertEqual(len(asked), 3, "догнали — до новых суток не снова")
        with open(path, encoding="utf-8") as f:
            got = json.load(f)["traders"]
        self.assertEqual(list(got), ["0xs"], "только сохранённые: удалённого — вон")
        self.assertEqual((got["0xs"]["closes"], got["0xs"]["wins"], got["0xs"]["plus"], got["0xs"]["minus"], got["0xs"]["done"]),
                         (3, 2, 7.0, 1.0, True))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.now += lv.core.DAY_MS
        tr.history_step()
        self.assertEqual(asked[-1], ("0xs", 30), "новые сутки — только новые сделки")
        # Перезапуск: история — из файла, не с нуля.
        tr2 = self.trader()
        tr2.snap, tr2.hl, tr2.leaders = True, hl, {"0xs": [1.0]}
        tr2.history_step()
        self.assertEqual(len(asked), 4, "в те же сутки после перезапуска — не снова")
        tr2.leaders = {}   # владелец удалил, история уже свежая — из файла сразу, без новой страницы
        tr2.history_step()
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["traders"], {}, "удалённого — вон сразу (проверка на сервере 13.12.2026)")
        self.assertEqual(len(asked), 4)

    def test_failure_retried_then_given_up_for_the_day(self) -> None:
        tr = self.go()
        tr.leaders = {"0xs": [1.0]}
        calls: list[str] = []

        def hl(payload: dict) -> Any:
            calls.append(payload["user"])
            raise lv.OkxError("net", "сеть")
        tr.hl = hl
        for _ in range(lv.PROFILE_TRIES + 2):
            tr.history_step()
            self.now += 61_000
        self.assertEqual(len(calls), lv.PROFILE_TRIES, "не ответил — не больше трёх раз за сутки")
        self.assertTrue(any("история трейдера 0xs" in x for x in self.logs))
        self.now += lv.core.DAY_MS
        tr.history_step()
        self.assertEqual(len(calls), lv.PROFILE_TRIES + 1, "новые сутки — снова")
        self.assertEqual(list(tr._hist_fail), [("0xs", self.now // lv.core.DAY_MS * lv.core.DAY_MS)], "старые сутки — забыты")


class OkxBudgetTest(unittest.TestCase):
    """Публичные запросы OKX с адреса сервера (правило владельца 05.12.2026:
    «в приоритете запросы на OKX для автоторговли»): служба не ждёт и только
    записывает, API Wallet-Tracker — в остаток предела пути. Правило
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
        mine = [c for c in cases if c["trade"]]   # сторона службы; остальных — API (у него свои тесты)
        self.assertGreaterEqual(len(mine), 4)
        for c in mine:
            out, ok = core.okx_decide(c["led"], c["ep"], c["now_ms"])
            self.assertEqual((ok, out), (c["ok"], c["after"]), c["name"])

    def test_ledger_file(self) -> None:
        now, ep = 1_800_000_000_000, "/api/v5/market/ticker"
        self.assertFalse(core.okx_take(self.path, "", now))   # учёт создаёт сама служба
        self.assertEqual(os.stat(self.path).st_mode & 0o007, 0, "чужим — ни читать, ни писать")
        with open(self.path, "w", encoding="utf-8") as f:   # чужие записи (API)
            json.dump({"auto_at": 1, "ep": {ep: {str(now // 1000): [30, 0], str(now // 1000 - 3): [5, 0]}}}, f)
        self.assertTrue(core.okx_take(self.path, ep, now), "торговля не ждёт: сверх предела — всё равно запись")
        self.assertFalse(core.okx_take(self.path, "", now + 20), "пустой путь — только признак жизни")
        self.assertEqual(self.read(), {"auto_at": now + 20, "ep": {ep: {str(now // 1000): [31, 1]}}}, "старше окна — вон")
        self.assertIsInstance(core.okx_take(self.path, ep), bool, "без момента — сейчас")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{не json")
        self.assertTrue(core.okx_take(self.path, ep, now), "порча — учёт с нуля")
        self.assertIsNone(core.okx_take(os.path.join(self.tmp.name, "нет", "x.json"), ep, now), "нет каталога — без учёта")
        with mock.patch.object(core.os, "pwrite", side_effect=OSError(28, "нет места")):
            self.assertIsNone(core.okx_take(self.path, ep, now), "не записать — без учёта")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("x" * ((1 << 20) + 70000))
        self.assertTrue(core.okx_take(self.path, ep, now), "огромный файл — читаем не больше 1 МБ: порча, с нуля")

    def test_spoiled_record_is_cleaned(self) -> None:
        """Чужие записи с порчей (путь не OKX, ячейки не те, остальных больше
        «из них торговли») — вон; годные — как есть."""
        now, ep = 1_800_000_000_000, "/api/v5/market/ticker"
        sec = str(now // 1000)
        led = {"ep": {"../x": {sec: [1, 0]}, "/api/v5/public/instruments": "мусор",
                      ep: {sec: [3, 1], "x": [1, 0], str(now // 1000 + 5): [1, 0], "1": [1, 0]},
                      "/api/v5/market/books": {sec: [2, 5], str(now // 1000 - 1): [True, 0], "9" * 13: [1, 0]}}}
        out, ok = core.okx_decide(led, ep, now)
        self.assertTrue(ok)
        self.assertEqual(out, {"auto_at": now, "ep": {ep: {sec: [4, 2]}}})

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


class FakeBitget:
    """Поддельный Bitget v2: ответы по пути запроса (без адреса и параметров);
    запросы — в asked: (метод, путь с параметрами, заголовки, тело)."""

    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.asked: list[tuple[str, str, dict[str, str], Any]] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Any:
        path = url.removeprefix(lv.BITGET_API)
        self.asked.append((method, path, headers, json.loads(body) if body else None))
        got = self.replies.get(path.split("?", 1)[0])
        if isinstance(got, list) and got and isinstance(got[0], dict) and "_seq" in got[0]:
            got = got.pop(0)["_seq"]   # ответы по очереди
        if isinstance(got, Exception):
            raise got
        return got if isinstance(got, dict) and "code" in got else {"code": "00000", "msg": "success", "data": got}


CONTRACTS = [{"symbol": "BTCUSDT", "baseCoin": "BTC", "symbolType": "perpetual", "symbolStatus": "normal", "priceEndStep": "1",
              "pricePlace": "1", "sizeMultiplier": "0.001", "minTradeNum": "0.0005", "maxMarketOrderQty": "500"},
             {"symbol": "ETHUSDT", "baseCoin": "ETH", "symbolType": "perpetual", "symbolStatus": "maintain", "priceEndStep": "1",
              "pricePlace": "2", "sizeMultiplier": "0.01", "minTradeNum": "0.02"},
             {"symbol": "XUSDT", "baseCoin": "X", "symbolType": "delivery", "symbolStatus": "normal", "priceEndStep": "1",
              "pricePlace": "1", "sizeMultiplier": "1"},
             {"symbol": "BADUSDT", "baseCoin": "BAD", "symbolType": "perpetual", "symbolStatus": "normal", "priceEndStep": "x",
              "pricePlace": "1", "sizeMultiplier": "1"},
             {"symbol": "", "baseCoin": "Z", "symbolType": "perpetual"}, "мусор"]


class BitgetTest(base.Base):
    """Bitget (правила владельца 14–15.12.2026: параллельно с OKX, только
    портфель элитного трейдера): подпись, отказы — в коды OKX, по которым
    решает служба, транспорт, главный цикл."""

    def bg(self, replies: dict[str, Any]) -> tuple[lv.Bitget, FakeBitget]:
        fake = FakeBitget(replies)
        return lv.Bitget("KEY", "SECRET", "PASS", transport=fake, clock=lambda: 1_700_000_000.123), fake

    def test_signature_and_errors(self) -> None:
        bg, fake = self.bg({"/api/v3/market/tickers": [{"lastPrice": "5"}]})
        self.assertEqual(bg.quote("BTC-USDT-SWAP"), (5.0, 0.0))
        self.assertEqual(fake.asked[0][2].get("ACCESS-KEY"), None, "публичный запрос — без подписи")
        bg, fake = self.bg({"/api/v3/position/history-position": {"list": []}})
        bg.closed("BTC-USDT-SWAP")
        method, path, h, body = fake.asked[0]
        self.assertEqual((method, path, body), ("GET", "/api/v3/position/history-position?category=USDT-FUTURES&limit=100&symbol=BTCUSDT", None))
        import base64 as b64
        import hashlib
        import hmac
        want = b64.b64encode(hmac.new(b"SECRET", ("1700000000123GET" + path).encode(), hashlib.sha256).digest()).decode()
        self.assertEqual((h["ACCESS-KEY"], h["ACCESS-SIGN"], h["ACCESS-TIMESTAMP"], h["ACCESS-PASSPHRASE"], "paptrading" in h),
                         ("KEY", want, "1700000000123", "PASS", False), "подпись: время + метод + путь с параметрами + тело")
        bg, fake = self.bg({"/api/v3/trade/cancel-order": {}})
        bg.cancel("BTC-USDT-SWAP", "9")
        _m, path, h, _b = fake.asked[0]
        raw = '{"category":"USDT-FUTURES","orderId":"9"}'
        want = b64.b64encode(hmac.new(b"SECRET", ("1700000000123POST" + path + raw).encode(), hashlib.sha256).digest()).decode()
        self.assertEqual(h["ACCESS-SIGN"], want, "подпись POST — с телом")
        bg, fake = self.bg({"/api/v3/account/assets": {"code": "40037", "msg": "Apikey does not exist"}})
        with self.assertRaises(lv.OkxError) as ctx:
            bg.equity()
        self.assertEqual(ctx.exception.code, "51001")
        self.assertIn("Bitget 51001: Apikey does not exist [40037 GET /api/v3/account/assets]", str(ctx.exception))
        bad = lv.Bitget("K", "S", "P", transport=lambda *_a: ["список"])
        with self.assertRaises(lv.OkxError) as ctx:
            bad.equity()
        self.assertEqual(ctx.exception.code, "?")
        cases = [("429", "", 0, "50011"), ("1", "Too many requests", 0, "50011"), ("40000", "request too frequent", 0, "50011"),
                 ("1", "", 429, "50011"), ("40000", "x", 502, "50026"), ("40109", "The order does not exist", 0, "51603"),
                 ("40034", "Parameter symbol does not exist", 0, "40034"), ("40000", "symbol not found", 0, "51001"),
                 ("1", "Order cannot be found", 0, "51603"), ("43012", "Insufficient balance", 0, "51008"),
                 ("1", "not enough margin", 0, "51008"), ("40014", "Incorrect permissions", 0, "50120"),
                 ("1", "no authority", 0, "50120"), ("1", "not in ip whitelist", 0, "50110"), ("1", "your ip is blocked", 0, "50110"),
                 ("40012", "apikey/password is incorrect passphrase", 0, "50105"), ("40009", "sign signature error", 0, "50113"),
                 ("1", "apikey wrong", 0, "50111"), ("1", "invalid API key", 0, "50111"), ("1", "ACCESS_KEY empty", 0, "50111"),
                 ("45110", "less than the minimum order quantity", 0, "45110"), ("x", "?", 0, "51000"), ("1234", "?", 0, "51000")]
        self.assertEqual([lv.bitget_code(c, m, st) for c, m, st, _ in cases], [w for *_x, w in cases])
        with self.assertRaises(lv.OkxError) as ctx:
            lv.bitget_transport("GET", "https://www.okx.com/api", {}, None)
        self.assertEqual((ctx.exception.code, str(ctx.exception).startswith("Bitget host")), ("host", True))
        self.assertNotIn("—", str(lv.OkxError("51008", "x", "Bitget")), "подсказки OKX — не для Bitget")

    def test_transport_http_errors(self) -> None:
        class Opener:
            def __init__(self, err: BaseException) -> None:
                self.err = err

            def open(self, _req: Any, timeout: float = 0) -> Any:
                raise self.err
        body = io.BytesIO(b'{"code":"40014","msg":"Incorrect permissions"}')
        err = urllib.error.HTTPError(lv.BITGET_API + "/x", 403, "Forbidden", {}, body)  # type: ignore[arg-type]
        with mock.patch.object(lv, "_OPENER", Opener(err)):
            self.assertEqual(lv.bitget_transport("GET", lv.BITGET_API + "/x", {}, None),
                             {"_http": 403, "code": "40014", "msg": "Incorrect permissions"})
        err = urllib.error.HTTPError(lv.BITGET_API + "/x", 502, "Bad", {}, io.BytesIO(b"<html>"))  # type: ignore[arg-type]
        with mock.patch.object(lv, "_OPENER", Opener(err)), self.assertRaises(lv.OkxError) as ctx:
            lv.bitget_transport("GET", lv.BITGET_API + "/x", {}, None)
        self.assertEqual(ctx.exception.code, "502")
        err = urllib.error.HTTPError(lv.BITGET_API + "/x", 500, "Bad", {}, io.BytesIO(b"[1]"))  # type: ignore[arg-type]
        with mock.patch.object(lv, "_OPENER", Opener(err)), self.assertRaises(lv.OkxError) as ctx:
            lv.bitget_transport("GET", lv.BITGET_API + "/x", {}, None)
        self.assertEqual(ctx.exception.code, "500", "ответ — не объект: код HTTP")
        with mock.patch.object(lv, "_OPENER", Opener(OSError("обрыв"))), self.assertRaises(lv.OkxError) as ctx:
            lv.bitget_transport("POST", lv.BITGET_API + "/x", {}, b"{}")
        self.assertEqual(ctx.exception.code, "net")

        class Ok:
            def open(self, _req: Any, timeout: float = 0) -> Any:
                return io.BytesIO(b'{"code":"00000","data":[]}')
        with mock.patch.object(lv, "_OPENER", Ok()):
            self.assertEqual(lv.bitget_transport("GET", lv.BITGET_API + "/x", {}, None), {"code": "00000", "data": []})
        bg, fake = self.bg({"/api/v3/account/assets": {"_http": 429, "code": "429", "msg": "Too Many Requests"}})
        with self.assertRaises(lv.OkxError) as ctx:
            bg.equity()
        self.assertEqual(ctx.exception.code, "50011", "частота — повтор")
        fake.replies["/api/v3/account/assets"] = {"_http": "x", "code": "40000", "message": "boom"}
        with self.assertRaises(lv.OkxError) as ctx:
            bg.equity()
        self.assertIn("boom", str(ctx.exception), "текст отказа — и из message")

    def test_main_loop_with_bitget(self) -> None:
        """Свой Bitget — в главном цикле рядом со своим OKX: ключа не было —
        повтор раз в минуту; шаг; сбой — в его журнал и пауза ему одному."""
        bt = mock.Mock(st={})
        bt.step.side_effect = [None, RuntimeError("bitget упал"), None]
        friends = mock.Mock()
        friends.registry.return_value = []
        jan = mock.Mock()
        jan.due.side_effect = [True, False, True, False, True, True, True]
        jan.run.side_effect = [False, False, False, False, True]
        bt.step.side_effect = [None, RuntimeError("bitget упал"), None, None, None, None, None]
        clock = iter(range(0, 10**9, 400))
        own = mock.Mock(st={})
        with mock.patch.object(lv, "owner_trader", return_value=own), mock.patch.object(lv, "bitget_trader", side_effect=[None, bt]) as mk, \
                mock.patch.object(lv, "Accounts", return_value=friends), mock.patch.object(lv, "Janitor", return_value=jan), \
                mock.patch.object(lv, "write_beat"), mock.patch.object(lv, "code_updated", return_value=False), \
                mock.patch.object(lv.time, "time", lambda: float(next(clock))), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertEqual(mk.call_count, 2, "ключа не было — повтор")
        self.assertGreaterEqual(bt.step.call_count, 2)
        self.assertIn("сбой: bitget упал", [c.args[0] for c in bt.event.call_args_list])
        self.assertTrue(any(c.args[0] is bt for c in jan.tidy.call_args_list), "журнал Bitget — тоже в очистку")
        bt.save.assert_called()
        core.okx_budget_path = None

    def test_bitget_failure_pauses_only_bitget(self) -> None:
        """Сбой шага Bitget — пауза ему одному (5 с × 2^сбоев): свой OKX идёт дальше."""
        bt, own = mock.Mock(st={}), mock.Mock(st={})
        bt.step.side_effect = RuntimeError("bitget упал")
        jan = mock.Mock()
        jan.due.side_effect = [False] * 12 + [True]
        jan.run.return_value = True
        clock = iter(range(0, 10**9, 1))
        with mock.patch.object(lv, "owner_trader", return_value=own), mock.patch.object(lv, "bitget_trader", return_value=bt), \
                mock.patch.object(lv, "Accounts", return_value=mock.Mock(**{"registry.return_value": []})), \
                mock.patch.object(lv, "Janitor", return_value=jan), mock.patch.object(lv, "write_beat"), \
                mock.patch.object(lv, "code_updated", return_value=False), \
                mock.patch.object(lv.time, "time", lambda: float(next(clock))), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(lv.main(["--db", self.db, "--dir", self.dir]), 0)
        self.assertEqual(own.step.call_count, 12, "свой OKX — каждый круг (последний — выход на очистке)")
        self.assertLess(bt.step.call_count, 6, "Bitget после сбоя — на паузе")
        core.okx_budget_path = None


class BitgetPortfolioTest(base.Base):
    """Портфель элитного трейдера Bitget (правило владельца 15.12.2026): API
    v3, только кросс, двусторонний режим, только элитные бумаги — вызовы и
    ответы в форме OKX, как у Bitget."""

    def el(self, replies: dict[str, Any]) -> tuple[lv.Bitget, FakeBitget]:
        fake = FakeBitget(replies)
        return lv.Bitget("KEY", "SECRET", "PASS", transport=fake, clock=lambda: 1_700_000_000.123), fake

    def test_catalog_only_elite_pairs(self) -> None:
        el, fake = self.el({
            "/api/v3/copy/futures/trading-pairs": [{"symbol": "BTCUSDT", "leverage": "20"}, {"symbol": "ETHUSDT", "leverage": "x"},
                                                   {"symbol": "XUSDT"}, {"symbol": "BADUSDT"}, {"symbol": "NOBUSDT"}, {"leverage": "5"}, "мусор"],
            "/api/v3/market/instruments": [
                {"symbol": "BTCUSDT", "baseCoin": "BTC", "type": "perpetual", "status": "online", "priceMultiplier": "0.1",
                 "quantityMultiplier": "0.0001", "minOrderQty": "0.0002", "maxMarketOrderQty": "220"},
                {"symbol": "ETHUSDT", "baseCoin": "ETH", "type": "perpetual", "status": "limit_open", "priceMultiplier": "0.01",
                 "quantityMultiplier": "0.01", "minOrderQty": "0.001", "maxMarketOrderQty": "0"},
                {"symbol": "SOLUSDT", "baseCoin": "SOL", "type": "perpetual", "status": "online", "priceMultiplier": "0.001",
                 "quantityMultiplier": "0.1"},
                {"symbol": "XUSDT", "baseCoin": "X", "type": "delivery", "status": "online", "priceMultiplier": "1", "quantityMultiplier": "1"},
                {"symbol": "BADUSDT", "baseCoin": "BAD", "type": "perpetual", "status": "online", "priceMultiplier": "x",
                 "quantityMultiplier": "1"},
                {"symbol": "NOBUSDT", "baseCoin": "", "type": "perpetual", "status": "online", "priceMultiplier": "1",
                 "quantityMultiplier": "1"}, "мусор"]})
        self.assertEqual(el.instruments("FUTURES"), [])
        self.assertEqual(fake.asked, [], "срочных нет — и не спрашиваем")
        self.assertEqual(el.instruments(), [
            {"instId": "BTC-USDT-SWAP", "state": "live", "ctVal": "1", "ctMult": "1", "lotSz": "0.0001", "minSz": "0.0002", "tickSz": "0.1",
             "ctValCcy": "BTC", "maxMktSz": "220"},
            {"instId": "ETH-USDT-SWAP", "state": "suspend", "ctVal": "1", "ctMult": "1", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01",
             "ctValCcy": "ETH"}], "только элитные бумаги; минимум — не меньше шага; не online — не live")
        self.assertEqual((el.symbol("BTC-USDT-SWAP"), el._lever), ("BTCUSDT", {"BTCUSDT": 20, "ETHUSDT": 0}))
        pairs, cat = fake.asked
        self.assertEqual((pairs[1], "ACCESS-KEY" in pairs[2]), ("/api/v3/copy/futures/trading-pairs", True), "элитные бумаги — ключом")
        self.assertEqual((cat[1], "ACCESS-KEY" in cat[2]), ("/api/v3/market/instruments?category=USDT-FUTURES", False))
        self.assertEqual((el.simulated, el.product, el.cross_only, lv.Okx.cross_only, el.name),
                         (False, "USDT-FUTURES", True, False, "Bitget"))
        with self.assertRaises(lv.OkxError):
            self.el({"/api/v3/copy/futures/trading-pairs": {"code": "40014", "msg": "Incorrect permissions"}})[0].instruments()

    def test_quotes_config_equity(self) -> None:
        el, fake = self.el({"/api/v3/market/tickers": [{"lastPrice": "45658.7", "turnover24h": "2.6e9", "bid1Price": "45658.6",
                                                         "ask1Price": "45658.8"}],
                            "/api/v3/account/info": {"userId": "77", "ips": "1.2.3.4", "permissions": ["uta_trade", "copy_futures_order"],
                                                     "traderType": "trader"},
                            "/api/v3/account/assets": {"usdtEquity": "1234.5", "accountEquity": "999"}})
        self.assertEqual((el.quote("BTC-USDT-SWAP"), el.ticker("BTC-USDT-SWAP"), el.book("BTC-USDT-SWAP")),
                         ((45658.7, 2.6e9), 45658.7, (45658.6, 45658.8)), "цена, оборот в $, стакан")
        self.assertEqual(fake.asked[0][1], "/api/v3/market/tickers?category=USDT-FUTURES&symbol=BTCUSDT")
        self.assertEqual(el.config(), {"posMode": "long_short_mode", "acctLv": "2", "uid": "77", "ip": "1.2.3.4",
                                       "perm": "uta_trade,copy_futures_order", "trader": True})
        self.assertEqual((el.equity(), el.detect()), (1234.5, lv.BITGET_API), "капитал — usdtEquity")
        fake.replies.update({"/api/v3/market/tickers": [], "/api/v3/account/info": "x", "/api/v3/account/assets": "x"})
        self.assertEqual((el.quote("BTC-USDT-SWAP"), el.book("BTC-USDT-SWAP"), el.equity()), ((0.0, 0.0), (0.0, 0.0), 0.0))
        self.assertEqual(el.config(), {"posMode": "long_short_mode", "acctLv": "2", "uid": "", "ip": "", "perm": "", "trader": False})
        fake.replies.update({"/api/v3/account/assets": {"code": "40014", "msg": "Incorrect permissions"},
                             "/api/v3/copy/futures/max-transferable": {"maxTransferable": "90", "available": "100"},
                             "/api/v3/copy/futures/position-summary": [{"margin": "10", "unrealizedPnl": "-2.5"},
                                                                       {"margin": "5", "unrealizedPnl": "1"}, "мусор"]})
        self.assertEqual(el.equity(), 113.5, "права на счёт нет — свободное + маржа и итог позиций копи-трейдинга")
        self.assertIn("/api/v3/copy/futures/max-transferable?coin=USDT", [a[1] for a in fake.asked])
        fake.replies["/api/v3/copy/futures/max-transferable"] = "x"
        fake.replies["/api/v3/copy/futures/position-summary"] = [{"margin": "-50", "unrealizedPnl": "0"}]
        self.assertEqual(el.equity(), 0.0, "не меньше 0")
        fake.replies["/api/v3/account/assets"] = {"code": "40037", "msg": "Apikey does not exist"}
        with self.assertRaises(lv.OkxError) as ctx:
            el.equity()
        self.assertEqual(ctx.exception.code, "51001", "прочий отказ — наружу")

    def test_positions_leverage_margin(self) -> None:
        el, fake = self.el({"/api/v3/position/current-position": {"list": [
            {"symbol": "BTCUSDT", "posSide": "long", "total": "0.5", "avgPrice": "100000", "positionBalance": "5000",
             "unrealisedPnl": "12", "leverage": "10", "liquidationPrice": "1", "createdTime": "7", "updatedTime": "8"},
            {"symbol": "ETHUSDT", "posSide": "short", "total": "2", "avgPrice": "3000", "positionBalance": "600"},
            {"symbol": "SOLUSDT", "posSide": "net", "total": "1"}, {"symbol": "XRPUSDT", "posSide": "long", "total": "0"},
            {"symbol": "", "posSide": "long", "total": "1"}, "мусор"]},
            "/api/v3/account/set-leverage": "success"})
        el._sym["BTC-USDT-SWAP"] = "BTCUSDT"
        self.assertEqual(el.positions(), [
            {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "posSide": "long", "pos": "0.5", "avgPx": "100000", "mgnMode": "cross",
             "margin": "", "imr": "5000", "upl": "12", "lever": "10", "liqPx": "1", "cTime": "7", "uTime": "8"},
            {"instId": "ETH-USDT-SWAP", "instType": "SWAP", "posSide": "short", "pos": "2.0", "avgPx": "3000", "mgnMode": "cross",
             "margin": "", "imr": "600", "upl": "", "lever": "", "liqPx": "", "cTime": "", "uTime": ""}],
            "двусторонний — long/short, объём без знака; кросс — маржа в imr; без стороны и пустые — мимо")
        self.assertEqual(fake.asked[0][1], "/api/v3/position/current-position?category=USDT-FUTURES")
        fake.replies["/api/v3/position/current-position"] = []
        self.assertEqual(el.positions(), [])
        el._lever["BTCUSDT"] = 20
        el.set_leverage("BTC-USDT-SWAP", 25, "long", "isolated")
        el.set_leverage("ETH-USDT-SWAP", 7)
        bodies = [a[3] for a in fake.asked if a[1] == "/api/v3/account/set-leverage"]
        self.assertEqual(bodies, [{"category": "USDT-FUTURES", "symbol": "BTCUSDT", "leverage": "20", "marginMode": "crossed"},
                                  {"category": "USDT-FUTURES", "symbol": "ETHUSDT", "leverage": "7", "marginMode": "crossed"}],
                         "плечо — не выше предела копи-трейдинга, всегда кросс")
        fake.replies["/api/v3/account/set-leverage"] = {"code": "40014", "msg": "Incorrect permissions"}
        el.set_leverage("BTC-USDT-SWAP", 5)   # права на плечо нет — не ошибка
        fake.replies["/api/v3/account/set-leverage"] = {"code": "40000", "msg": "symbol not found"}
        with self.assertRaises(lv.OkxError):
            el.set_leverage("BTC-USDT-SWAP", 5)
        with self.assertRaises(lv.OkxError) as ctx:
            el.add_margin("BTC-USDT-SWAP", "long", 10)
        self.assertEqual(ctx.exception.code, "51000")

    def test_orders_history_closed(self) -> None:
        el, fake = self.el({"/api/v3/trade/place-order": {"orderId": "9", "clientOid": "c"}, "/api/v3/trade/cancel-order": {},
                            "/api/v3/trade/order-info": {"orderId": "9", "clientOid": "c", "orderStatus": "new", "orderType": "limit",
                                                         "timeInForce": "post_only", "cumExecQty": "0.1", "avgPrice": "100", "qty": "0.5",
                                                         "price": "99", "side": "sell", "createdTime": "1", "updatedTime": "2",
                                                         "feeDetail": [{"fee": "0.3"}, {"fee": "-0.2"}, "мусор"]}})
        el._sym["BTC-USDT-SWAP"] = "BTCUSDT"
        self.assertEqual(el.order({"instId": "BTC-USDT-SWAP", "tdMode": "isolated", "side": "sell", "posSide": "short", "ordType": "market",
                                   "sz": "0.5", "clOrdId": "c"}), "9")
        el.order({"instId": "BTC-USDT-SWAP", "side": "sell", "posSide": "long", "ordType": "post_only", "sz": "0.5", "px": "99"})
        el.order({"instId": "BTC-USDT-SWAP", "side": "buy", "posSide": "net", "ordType": "limit", "sz": "1", "px": "98"})
        bodies = [a[3] for a in fake.asked]
        self.assertEqual(bodies[0], {"category": "USDT-FUTURES", "symbol": "BTCUSDT", "qty": "0.5", "side": "sell", "orderType": "market",
                                     "marginMode": "crossed", "posSide": "short", "clientOid": "c"},
                         "side и posSide — как у OKX; кросс при любом tdMode; рыночный — без цены")
        self.assertEqual(bodies[1], {"category": "USDT-FUTURES", "symbol": "BTCUSDT", "qty": "0.5", "side": "sell", "orderType": "limit",
                                     "marginMode": "crossed", "posSide": "long", "price": "99", "timeInForce": "post_only"},
                         "выход мейкером — post_only")
        self.assertEqual((bodies[2]["timeInForce"], "posSide" in bodies[2]), ("gtc", False), "лимит — gtc; net — без стороны позиции")
        fake.replies["/api/v3/trade/place-order"] = "x"
        self.assertEqual(el.order({"instId": "BTC-USDT-SWAP", "side": "buy", "sz": "1"}), "")
        row = {"ordId": "9", "clOrdId": "c", "state": "live", "accFillSz": "0.1", "avgPx": "100", "fee": "-0.1", "sz": "0.5", "px": "99",
               "side": "sell", "ordType": "post_only", "cTime": "1", "uTime": "2"}
        got = el.get_order("BTC-USDT-SWAP", ord_id="9")
        self.assertEqual({**got, "fee": f"{float(got['fee']):.1f}"}, row, "new — live; комиссия — сумма, расход со знаком минус")
        self.assertEqual(fake.asked[-1][1], "/api/v3/trade/order-info?orderId=9")
        fake.replies["/api/v3/trade/order-info"] = {"orderStatus": "cancelled", "orderType": "market"}
        got = el.get_order("BTC-USDT-SWAP", cl_id="c")
        self.assertEqual((got["state"], got["ordType"], got["accFillSz"], got["fee"], fake.asked[-1][1]),
                         ("canceled", "market", "0", "0", "/api/v3/trade/order-info?clientOid=c"))
        fake.replies["/api/v3/trade/order-info"] = {"orderStatus": "filled", "orderType": "limit", "timeInForce": "gtc"}
        self.assertEqual((el.get_order("BTC-USDT-SWAP", "9")["state"], el.get_order("BTC-USDT-SWAP", "9")["ordType"]), ("filled", "limit"))
        fake.replies["/api/v3/trade/order-info"] = "x"
        self.assertEqual(el.get_order("BTC-USDT-SWAP", "9"), {})
        el.cancel("BTC-USDT-SWAP", "9")
        self.assertEqual(fake.asked[-1][1:4:2], ("/api/v3/trade/cancel-order", {"category": "USDT-FUTURES", "orderId": "9"}))
        page = [{"orderId": str(i), "orderStatus": "filled"} for i in range(100)]
        fake.replies["/api/v3/trade/history-orders"] = [{"_seq": {"list": page, "cursor": "c1"}}, {"_seq": {"list": page[:1], "cursor": "c2"}},
                                                        {"_seq": {"list": page, "cursor": "c3"}}, {"_seq": {"list": page, "cursor": "c4"}},
                                                        {"_seq": "x"}]
        fake.asked.clear()
        self.assertEqual(len(el.history("BTC-USDT-SWAP")), 101, "дальше первой сотни — по cursor; неполная страница — последняя")
        self.assertEqual([a[1] for a in fake.asked], ["/api/v3/trade/history-orders?category=USDT-FUTURES&limit=100&symbol=BTCUSDT",
                                                      "/api/v3/trade/history-orders?category=USDT-FUTURES&cursor=c1&limit=100&symbol=BTCUSDT"])
        self.assertEqual(len(el.history("BTC-USDT-SWAP", pages=1)), 100, "не больше pages страниц")
        self.assertEqual(len(el.history("BTC-USDT-SWAP", pages=1)), 100)
        self.assertEqual(el.history("BTC-USDT-SWAP"), [])
        fake.replies["/api/v3/position/history-position"] = {"list": [
            {"posSide": "short", "netProfit": "-45.5", "cumRealisedPnl": "-0.1", "openFeeTotal": "-22.5", "closeFeeTotal": "-22.75",
             "totalFunding": "-0.2", "openPriceAvg": "1960", "closePriceAvg": "1959", "createdTime": "1", "updatedTime": "2"}, {}, "мусор"]}
        self.assertEqual(el.closed("BTC-USDT-SWAP"), [
            {"instId": "BTC-USDT-SWAP", "type": "2", "posSide": "short", "realizedPnl": "-45.5", "pnl": "-0.1", "fee": "-45.25",
             "fundingFee": "-0.2", "openAvgPx": "1960", "closeAvgPx": "1959", "cTime": "1", "uTime": "2"},
            {"instId": "BTC-USDT-SWAP", "type": "2", "posSide": "", "realizedPnl": "", "pnl": "", "fee": "0.0", "fundingFee": "0",
             "openAvgPx": "", "closeAvgPx": "", "cTime": "", "uTime": ""}], "итог — netProfit (с комиссиями и фандингом)")
        self.assertEqual(fake.asked[-1][1], "/api/v3/position/history-position?category=USDT-FUTURES&limit=100&symbol=BTCUSDT")
        fake.replies["/api/v3/position/history-position"] = "x"
        self.assertEqual(el.closed("BTC-USDT-SWAP"), [])

    def test_bitget_trader_from_env(self) -> None:
        sh = lv.Shared(hl=self.hl)
        sh.ws = lv.HlWatch(mock.Mock())
        sig = lv.Signals(self.db)
        self.assertIsNone(lv.bitget_trader(self.dir, sig, sh, env={"BITGET_API_KEY": "k", "BITGET_DEMO": "1"}))
        self.assertFalse(os.path.exists(os.path.join(self.dir, lv.BITGET_DIR)), "ключа портфеля нет — не подключали (обычного Bitget нет)")
        self.assertIsNone(lv.bitget_trader(self.dir, sig, sh, env={"BITGET_ELITE_API_SECRET": "s"}))
        with open(os.path.join(self.dir, lv.BITGET_DIR, "live", "state.json"), encoding="utf-8") as f:
            self.assertIn("ключ Bitget неполный (нужны BITGET_ELITE_API_KEY, BITGET_ELITE_API_SECRET, "
                          "BITGET_ELITE_API_PASSPHRASE", json.load(f)["error"])
        env = {"BITGET_ELITE_API_KEY": "k", "BITGET_ELITE_API_SECRET": "s", "BITGET_ELITE_API_PASSPHRASE": "p"}
        fake = FakeBitget({"/api/v3/account/assets": {"usdtEquity": "500"},
                           "/api/v3/copy/futures/trading-pairs": [{"symbol": "BTCUSDT", "leverage": "20"}],
                           "/api/v3/market/instruments": [{"symbol": "BTCUSDT", "baseCoin": "BTC", "type": "perpetual", "status": "online",
                                                           "priceMultiplier": "0.1", "quantityMultiplier": "0.0001"}],
                           "/api/v3/account/info": {"ips": "", "traderType": "not_trader", "permissions": ["uta_trade"]}})
        kept = lv.Kept(self.dir)
        tr = lv.bitget_trader(self.dir, sig, sh, kept, env=env, transport=fake)
        if tr is None:
            self.fail("ключ принят — трейдер есть")
        self.assertIsInstance(tr.okx, lv.Bitget)
        self.assertEqual((tr.ws, tr.hl_after), (sh.ws, sh.hl_after), "звонок WebSocket — общий и у Bitget")
        self.assertEqual((tr.okx.simulated, tr.st["venue"], tr.st["error"], tr.kept is kept, tr.snap, list(tr.instr), tr.switch),
                         (False, "Bitget", "", True, False, ["BTC-USDT-SWAP"], os.path.join(self.dir, lv.BITGET_DIR, "switch.json")))
        self.assertFalse(tr.is_on(), "по умолчанию — выключен")
        events = " ".join(str(e) for e in tr.st["events"])
        for s in ("ключ Bitget принят (портфель элитного трейдера); позиции: long_short_mode; права ключа: uta_trade",
                  "ключ Bitget без привязки к IP", "Bitget не считает счёт элитным трейдером",
                  "старт Bitget (портфель элитного трейдера, РЕАЛЬНЫЙ счёт)"):
            self.assertIn(s, events)
        fake.replies["/api/v3/account/info"] = {"ips": "1.2.3.4", "traderType": "trader"}
        tr = lv.bitget_trader(self.dir, sig, sh, env=env, transport=fake)
        if tr is None:
            self.fail("ключ принят — трейдер есть")
        events = " ".join(str(e) for e in tr.st["events"][-3:])
        self.assertNotIn("элитным трейдером —", events)
        self.assertNotIn("без привязки к IP", events)
        fake.replies["/api/v3/account/assets"] = {"code": "40037", "msg": "Apikey does not exist"}
        self.assertIsNone(lv.bitget_trader(self.dir, sig, sh, env=env, transport=fake))
        with open(os.path.join(self.dir, lv.BITGET_DIR, "live", "state.json"), encoding="utf-8") as f:
            st = json.load(f)
        self.assertIn("Apikey does not exist", st["error"])
        self.assertIn("ключ Bitget не принят", " ".join(str(e) for e in st["events"][-1:]))
        self.assertEqual(lv.BITGET_DIR, "bitget_elite")
        self.assertIn(os.path.join(self.dir, lv.BITGET_DIR, "live", "trades.jsonl"), lv.trade_files(self.dir),
                      "сделки портфеля — в статистику сохранённых")

class SimElite:
    """Простой портфель элитного трейдера Bitget (API v3): двусторонний режим,
    только кросс; рыночный ордер исполняется сразу по цене. Для сценария
    «трейдер вошёл — бот вошёл; вышел — вышел» через модуль портфеля."""

    def __init__(self, px: float = 100_000.0) -> None:
        self.px = px
        self.pos: dict[tuple[str, str], dict[str, Any]] = {}
        self.orders: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> Any:
        path, _, query = url.removeprefix(lv.BITGET_API).partition("?")
        q = dict(x.split("=", 1) for x in query.split("&") if x)
        b = json.loads(body) if body else {}
        if method == "POST":
            self.posts.append((path, b))
        data: Any = {}
        if path == "/api/v3/copy/futures/trading-pairs":
            data = [{"symbol": "BTCUSDT", "leverage": "20"}]
        elif path == "/api/v3/market/instruments":
            data = [{"symbol": "BTCUSDT", "baseCoin": "BTC", "type": "perpetual", "status": "online", "priceMultiplier": "0.1",
                     "quantityMultiplier": "0.0001", "minOrderQty": "0.0001", "maxMarketOrderQty": "100"}]
        elif path == "/api/v3/market/tickers":
            data = [{"lastPrice": str(self.px), "bid1Price": str(self.px - 1), "ask1Price": str(self.px + 1), "turnover24h": "1e10"}]
        elif path == "/api/v3/account/assets":
            data = {"usdtEquity": "120000"}
        elif path == "/api/v3/account/info":
            data = {"traderType": "trader", "ips": "1.2.3.4"}
        elif path == "/api/v3/position/current-position":
            data = {"list": [{"symbol": s, "posSide": side, "total": str(p["size"]), "avgPrice": str(p["avg"]), "marginMode": "crossed",
                              "positionBalance": "1000", "unrealisedPnl": "0", "leverage": "5"} for (s, side), p in self.pos.items()]}
        elif path == "/api/v3/trade/place-order":
            data = self.place(b)
        elif path == "/api/v3/trade/order-info":
            hit = [o for o in self.orders if o["orderId"] == q.get("orderId") or o["clientOid"] == q.get("clientOid")]
            if not hit:
                return {"code": "40109", "msg": "The data of the order cannot be found"}
            data = hit[0]
        elif path == "/api/v3/trade/history-orders":
            data = {"list": list(self.orders), "cursor": ""}
        elif path == "/api/v3/position/history-position":
            data = {"list": list(self.closed), "cursor": ""}
        return {"code": "00000", "msg": "success", "data": data}

    def place(self, b: dict[str, Any]) -> dict[str, Any]:
        oid = str(len(self.orders) + 1)
        size, key = float(b["qty"]), (b["symbol"], b["posSide"])
        o = {"orderId": oid, "clientOid": b.get("clientOid", ""), "symbol": b["symbol"], "qty": b["qty"], "side": b["side"],
             "orderType": b["orderType"], "timeInForce": b.get("timeInForce", ""), "price": b.get("price", ""), "orderStatus": "live",
             "cumExecQty": "0", "avgPrice": "", "feeDetail": [], "createdTime": "1", "updatedTime": "1"}
        self.orders.append(o)
        if b["orderType"] == "market":
            opening = (b["side"] == "buy") == (b["posSide"] == "long")
            cur = self.pos.get(key)
            if opening:
                if cur:
                    cur["size"] += size
                else:
                    self.pos[key] = {"size": size, "avg": self.px}
            elif cur:
                cur["size"] -= size
                if cur["size"] < 1e-12:
                    sign = 1 if b["posSide"] == "long" else -1
                    pnl = (self.px - cur["avg"]) * size * sign
                    self.closed.append({"posSide": b["posSide"], "netProfit": str(round(pnl - 1, 6)), "cumRealisedPnl": str(pnl),
                                        "openFeeTotal": "-0.5", "closeFeeTotal": "-0.5", "totalFunding": "0",
                                        "openPriceAvg": str(cur["avg"]), "closePriceAvg": str(self.px), "createdTime": "1",
                                        "updatedTime": str(10**15)})
                    del self.pos[key]
            o.update(orderStatus="filled", cumExecQty=b["qty"], avgPrice=str(self.px), feeDetail=[{"fee": str(0.0006 * size * self.px)}])
        return {"orderId": oid, "clientOid": o["clientOid"]}


class BitgetScenarioTest(base.Base):
    """Сценарий через портфель элитного трейдера: та же логика торговли, кросс."""

    def test_enter_and_exit_with_the_trader_cross_only(self) -> None:
        tr = self.go()
        sim = SimElite()
        tr.okx = lv.Bitget("K", "S", "P", transport=sim, clock=lambda: self.now / 1000)
        tr.pos_mode = ""
        self.opened(tr)
        self.assertIn(("BTCUSDT", "long"), sim.pos, "трейдер открыл лонг — бот вошёл в портфель")
        op = self.open()
        if op is None:
            self.fail("вошли — запись есть")
        self.assertEqual((op["inst"], op["side"], op["td"]), ("BTC-USDT-SWAP", 1, "cross"),
                         "изолированной у портфеля нет — копия в кроссе (у трейдера — изолированная)")
        enter = [b for path, b in sim.posts if path == "/api/v3/trade/place-order"]
        self.assertEqual((enter[0]["side"], enter[0]["posSide"], enter[0]["marginMode"]), ("buy", "long", "crossed"))
        lev = [b for path, b in sim.posts if path == "/api/v3/account/set-leverage"]
        self.assertEqual([(x["marginMode"], x["leverage"]) for x in lev], [("crossed", "10")],
                         "плечо на бирже — его 10× (правило владельца 15.12.2026), кросса, до ордера")
        self.assertEqual((op["lev"], float(op["size"])), (5, 0.5),
                         "размер и запись — по правилам, как было (плечо правил — 5×): его плечо меняет только залог на бирже")
        self.assertTrue(any("плечо 5×, на бирже — его 10×" in str(e) for e in self.state()["events"]))
        tr.positions = tr.okx.positions()   # залог на бирже — 1000 $ (у простого портфеля), не 50 000 / 5
        self.assertEqual(len(tr.positions), 1)
        self.assertEqual(tr.op_margin(op), op["notional"] / 5, "маржа стойла — объём / плечо правил, не залог биржи")
        sim.px = 101_000.0
        self.his("0xt", "BTC", 0.5, 0.5, "A", 101_000.0)   # вышел
        for _ in range(4):
            self.step(tr)
        self.assertEqual(sim.pos, {}, "вышел — и мы вышли")
        exits = [b for path, b in sim.posts if path == "/api/v3/trade/place-order" and b["side"] == "sell"]
        self.assertEqual(exits[0]["posSide"], "long", "выход из лонга — продажей по стороне long")
        self.assertEqual(self.state()["opens"], [])
        t = self.trades()
        self.assertEqual(len(t), 1)
        self.assertAlmostEqual(t[0]["pnl"], float(sim.closed[0]["netProfit"]), msg="итог — из истории позиций портфеля")


    def test_leverage_unknown_keeps_rule(self) -> None:
        """Плеча трейдера нет (ни на Hyperliquid, ни в опросе) — на бирже плечо по правилам."""
        tr = self.go()
        sim = SimElite()
        tr.okx = lv.Bitget("K", "S", "P", transport=sim, clock=lambda: self.now / 1000)
        tr.pos_mode = ""
        self.his("0xt", "BTC", 0, 0.5, "B", 100_000.0, ago=MIN, lev=0)   # в опросе плеча нет
        self.book["0xt"]["BTC"][2] = float("inf")   # и Hyperliquid — без плеча (мусор)
        tr.step()
        lev = [b["leverage"] for path, b in sim.posts if path == "/api/v3/account/set-leverage"]
        self.assertEqual(lev, [str(lv.core.ISO_MAX_LEV)], "его плеча нет — плечо правил")


class WsSock:
    """Поддельное TLS-соединение WebSocket: inbox — что «пришло» от
    Hyperliquid по порядку (байты или исключение; пусто — тайм-аут чтения),
    sent — что ушло (по вызову sendall)."""

    def __init__(self, *inbox: bytes | Exception) -> None:
        self.inbox = list(inbox)
        self.sent: list[bytes] = []
        self.timeouts: list[float] = []
        self.closed = 0
        self.send_err: Exception | None = None
        self.close_err: Exception | None = None

    def settimeout(self, t: float) -> None:
        self.timeouts.append(t)

    def sendall(self, b: bytes) -> None:
        if self.send_err is not None and self.sent:
            raise self.send_err
        self.sent.append(bytes(b))

    def recv(self, _n: int) -> bytes:
        if not self.inbox:
            raise TimeoutError("timed out")
        x = self.inbox.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    def close(self) -> None:
        self.closed += 1
        if self.close_err is not None:
            raise self.close_err


WS_KEY = base64.b64encode(bytes(16)).decode()   # rand — нули: ключ рукопожатия известен заранее
WS_HEAD = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
           f"Sec-WebSocket-Accept: {lv.ws_accept(WS_KEY)}\r\n\r\n").encode()


def srv(op: int, data: bytes = b"", fin: bool = True) -> bytes:
    """Кадр Hyperliquid (сервер — без маски)."""
    n = len(data)
    size = bytes([n]) if n < 126 else bytes([126]) + n.to_bytes(2, "big") if n < 1 << 16 else bytes([127]) + n.to_bytes(8, "big")
    return bytes([(0x80 if fin else 0) | op]) + size + data


def srv_json(obj: object, fin: bool = True) -> bytes:
    return srv(1, json.dumps(obj).encode(), fin)


def fills(user: str, n: int = 1, snapshot: bool | None = None) -> bytes:
    d: dict = {"user": user, "fills": [{"coin": "BTC", "px": "100", "sz": "1"}] * n}
    if snapshot is not None:
        d["isSnapshot"] = snapshot
    return srv_json({"channel": "userFills", "data": d})


def client(frame: bytes) -> tuple[int, bool, bytes]:
    """Кадр клиента → (код, последний ли, данные без маски); маска обязательна."""
    b0, b1 = frame[0], frame[1]
    if not b1 & 0x80:
        raise AssertionError("клиент обязан маскировать")
    n, at = b1 & 0x7F, 2
    if n == 126:
        n, at = int.from_bytes(frame[2:4], "big"), 4
    elif n == 127:
        n, at = int.from_bytes(frame[2:10], "big"), 10
    mask = frame[at:at + 4]
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(frame[at + 4:at + 4 + n]))
    if len(frame) != at + 4 + n:
        raise AssertionError("в кадре лишнее или не хватает")
    return b0 & 0x0F, bool(b0 & 0x80), data


class WsFrameTest(unittest.TestCase):
    """Кадры WebSocket (RFC 6455): свои — с маской и тремя видами длины;
    чужие — по правилам, частями, с пределом размера."""

    def test_client_frames_roundtrip(self) -> None:
        for n in (0, 125, 126, 65535, 65536):
            data = bytes(i % 251 for i in range(n))
            fr = lv.ws_frame(1, data, b"\x01\x02\x03\x04")
            self.assertEqual(client(fr), (1, True, data), n)
        self.assertEqual(lv.ws_frame(10, b"x", b"\x00\x00\x00\x00")[:2], b"\x8a\x81", "pong, длина 1, маска есть")

    def test_server_frames(self) -> None:
        buf = bytearray()
        self.assertIsNone(lv.ws_take(buf, 100), "пусто — кадра нет")
        buf += srv(1, b"hi")[:1]
        self.assertIsNone(lv.ws_take(buf, 100), "один байт — ждём")
        buf[:] = srv(1, b"hi") + srv(9, b"p", fin=False)
        self.assertEqual(lv.ws_take(buf, 100), (1, True, b"hi"))
        self.assertEqual(lv.ws_take(buf, 100), (9, False, b"p"))
        self.assertEqual(buf, bytearray(), "забранные кадры — из буфера вон")
        big = bytes(300)
        whole = srv(1, big)
        buf[:] = whole[:3]
        self.assertIsNone(lv.ws_take(buf, 1000), "длина в 2 байта — ещё не дошла")
        buf[:] = whole[:100]
        self.assertIsNone(lv.ws_take(buf, 1000), "данные — не целиком")
        self.assertEqual(len(buf), 100, "неполный кадр — остаётся")
        buf[:] = whole
        self.assertEqual(lv.ws_take(buf, 300), (1, True, big), "ровно предел — можно")
        huge = srv(2, bytes(70_000))
        buf[:] = huge[:9]
        self.assertIsNone(lv.ws_take(buf, 100_000), "длина в 8 байт — ещё не дошла")
        buf[:] = huge
        self.assertEqual(lv.ws_take(buf, 100_000), (2, True, bytes(70_000)))
        for bad, why in ((srv(1, big), "больше предела"), (b"\x81\x82abcdxy", "с маской"), (b"\xc1\x00", "RSV1"),
                         (b"\xa1\x00", "RSV2"), (b"\x91\x00", "RSV3")):
            buf[:] = bad
            with self.assertRaises(ValueError, msg=why):
                lv.ws_take(buf, 299)

    def test_accept_key(self) -> None:
        # Пример из RFC 6455, раздел 1.3.
        self.assertEqual(lv.ws_accept("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")


class HlWatchTest(unittest.TestCase):
    """Звонок «трейдер торговал» (правило владельца 15.12.2026): одно
    соединение, подписка на сделки до 10 кошельков, сделка — счётчик и
    будильник; обрыв, молчание, кадр не по правилам — заново, по нарастающей."""

    def setUp(self) -> None:
        self.t = 1000.0
        self.logs: list[str] = []
        self.socks: list[WsSock | Exception] = []

    def watch(self, *socks: WsSock | Exception) -> lv.HlWatch:
        self.socks = list(socks)

        def connect() -> WsSock:
            s = self.socks.pop(0)
            if isinstance(s, Exception):
                raise s
            return s
        return lv.HlWatch(connect, clock=lambda: self.t, wall=lambda: int(self.t * 1000), rand=bytes,
                          log=self.logs.append)

    def sent(self, sock: WsSock) -> list[object]:
        """Что ушло после рукопожатия: сообщения JSON, pong — ('pong', данные)."""
        out: list[object] = []
        for fr in sock.sent[1:]:
            op, fin, data = client(fr)
            self.assertTrue(fin)
            out.append(json.loads(data) if op == 1 else ("pong", data))
        sock.sent[1:] = []
        return out

    def test_subscribe_events_and_wake(self) -> None:
        sock = WsSock(WS_HEAD + fills("0xa", n=0, snapshot=True) + srv(9, b"hs"))   # хвост рукопожатия — разобрать сразу
        w = self.watch(sock)
        w.want(["0xb", "0xa", "0xb"])
        self.assertEqual(w.status(), {"on": False, "users": 0, "since": 0, "event": 0, "err": ""})
        self.assertEqual(w.pump(), 0.0)
        hand = sock.sent[0].decode()
        self.assertTrue(hand.startswith("GET /ws HTTP/1.1\r\nHost: api.hyperliquid.xyz\r\nUpgrade: websocket\r\n"), hand)
        self.assertIn(f"Sec-WebSocket-Key: {WS_KEY}\r\nSec-WebSocket-Version: 13\r\n", hand)
        self.assertEqual(sock.timeouts, [15, lv.HL_WS_WAIT_SEC], "рукопожатие — 15 с, потом чтение по секунде")
        self.assertEqual(self.sent(sock), [{"method": "subscribe", "subscription": {"type": "userFills", "user": "0xa"}},
                                           {"method": "subscribe", "subscription": {"type": "userFills", "user": "0xb"}},
                                           ("pong", b"hs")], "кадры, пришедшие с ответом на рукопожатие, — сразу")
        # Снимок 0xa (даже без сделок) — подписка подтверждена и звонок (исходная точка); 0xb ещё не подтверждён —
        # круг его опрашивает.
        self.assertEqual(w.events(), {"0xa": (1, 1000.0)})
        self.assertEqual(w.covered(), {"0xa"})
        self.assertEqual(w.status(), {"on": True, "users": 1, "since": 1_000_000, "event": 1_000_000, "err": ""})
        self.assertEqual(self.logs, ["WebSocket Hyperliquid на связи — сделки сохранённых трейдеров видны сразу"])
        # Ответ на подписку 0xb — подтверждена (без звонка); ответ на отписку или о чужом — ничего.
        sock.inbox.append(srv_json({"channel": "subscriptionResponse", "data": {"method": "subscribe",
                                                                                 "subscription": {"type": "userFills", "user": "0xB"}}})
                          + srv_json({"channel": "subscriptionResponse", "data": {"method": "subscribe",
                                                                                   "subscription": {"type": "userFills", "user": "0xc"}}})
                          + srv_json({"channel": "subscriptionResponse", "data": {"method": "subscribe",
                                                                                   "subscription": {"type": "l2Book", "coin": "BTC"}}})
                          + srv_json({"channel": "subscriptionResponse", "data": {"method": "unsubscribe",
                                                                                   "subscription": {"type": "userFills", "user": "0xa"}}})
                          + srv_json({"channel": "subscriptionResponse", "data": {"method": "subscribe", "subscription": "x"}}))
        w.pump()
        self.assertEqual((w.covered(), w.status()["users"], set(w.events())), ({"0xa", "0xb"}, 2, {"0xa"}))
        self.t += 10
        w.pump()
        self.assertTrue(w.wake.is_set(), "снимок — тоже звонок: будим")
        w.wake.clear()
        # Сделка 0xa (адрес — в любом регистре): сквозной номер и будильник через WS_SETTLE_SEC.
        sock.inbox.append(fills("0xA", n=3, snapshot=False))
        w.pump()
        self.assertEqual(w.events(), {"0xa": (2, 1010.0)})
        self.t += lv.WS_SETTLE_SEC - 0.5
        w.pump()
        self.assertFalse(w.wake.is_set(), "серия исполнений ещё идёт — не будим")
        self.t += 0.5
        w.pump()
        self.assertTrue(w.wake.is_set(), "через WS_SETTLE_SEC — будим главный цикл")
        w.wake.clear()
        # Две сделки подряд — будильник по первой; ping сервера — pong с теми же данными.
        sock.inbox += [fills("0xb") + srv(9, b"hb") + srv(10), fills("0xa")]
        w.pump()
        self.t += 0.5
        w.pump()
        self.assertEqual(w.events(), {"0xa": (4, 1012.0), "0xb": (3, 1011.5)})
        self.assertEqual(self.sent(sock), [("pong", b"hb")])
        self.t += lv.WS_SETTLE_SEC - 0.5
        w.pump()
        self.assertTrue(w.wake.is_set(), "по первой из двух")
        # Сообщение из двух кадров (продолжение — код 0) — одно.
        msg = json.dumps({"channel": "userFills", "data": {"user": "0xb", "fills": [{}]}}).encode()
        sock.inbox.append(srv(1, msg[:10], fin=False) + srv(0, msg[10:]))
        w.pump()
        self.assertEqual(w.events()["0xb"][0], 5)
        # Не сделки: не JSON, не объект, чужой канал, не подписан, пусто, мусор; двоичный кадр.
        junk = [srv(1, b"{not json"), srv_json([1, 2]), srv_json({"channel": "pong"}), fills("0xc"), fills("0xc", snapshot=True),
                srv_json({"channel": "notification", "data": {"notification": "x", "user": "0xa", "fills": [{}]}}),
                srv_json({"channel": "userFills", "data": {"user": "0xa", "fills": []}}),
                srv_json({"channel": "userFills", "data": {"user": 5, "fills": [{}]}}),
                srv_json({"channel": "userFills", "data": {"user": "0xa", "fills": {"x": 1}}}),
                srv_json({"channel": "userFills", "data": [1]}), srv_json({"channel": "subscriptionResponse", "data": 1}), srv(2, b"\x00")]
        sock.inbox.append(b"".join(junk))
        before = w.events()
        w.pump()
        self.assertEqual(w.events(), before)
        # Отказ Hyperliquid — в журнал по разу.
        err = srv_json({"channel": "error", "data": "Cannot track more than 10 total users."})
        sock.inbox.append(err + err)
        w.pump()
        self.assertEqual(self.logs[-1], "WebSocket Hyperliquid: отказ — Cannot track more than 10 total users.")
        self.assertEqual(sum("отказ" in x for x in self.logs), 1)
        # ping — раз в HL_WS_PING_SEC.
        self.t = w._ping + lv.HL_WS_PING_SEC - 1
        w.pump()
        self.assertEqual(self.sent(sock), [])
        self.t += 1
        w.pump()
        self.assertEqual(self.sent(sock), [{"method": "ping"}])
        # Кого слушать — поменялся: лишних — отписать (и не в силе), их сделки — забыть; новый — не в силе до ответа.
        w.want(["0xb", "0xd"])
        w.pump()
        self.assertEqual(self.sent(sock), [{"method": "unsubscribe", "subscription": {"type": "userFills", "user": "0xa"}},
                                           {"method": "subscribe", "subscription": {"type": "userFills", "user": "0xd"}}])
        self.assertEqual((set(w.events()), w.covered(), w.status()["users"]), ({"0xb"}, {"0xb"}, 1))
        # Вернулся в подписку — номер сделки продолжается, а не с единицы (счета её не пропустят).
        w.want(["0xa", "0xb"])
        sock.inbox.append(fills("0xa", snapshot=True))
        w.pump()
        self.assertEqual(w.events()["0xa"][0], 6)
        w.want([f"0x{i:02d}" for i in range(15)])
        w.pump()
        self.assertNotIn("0x10", {m["subscription"]["user"] for m in self.sent(sock) if isinstance(m, dict)},
                         "Hyperliquid: не больше 10 кошельков на адрес")
        self.assertEqual(len(w._subs), lv.HL_WS_USERS)

    def test_refusals_and_retry(self) -> None:
        bad_status = WsSock(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        bad_key = WsSock(WS_HEAD.replace(lv.ws_accept(WS_KEY).encode(), b"x" * 28))
        no_upgrade = WsSock(WS_HEAD.replace(b"Upgrade: websocket", b"Upgrade: h2c"))
        closed = WsSock(b"HTTP/1.1 101", b"")
        long_head = WsSock(*[b"x" * 4096] * 5)
        good = WsSock(WS_HEAD[:20], WS_HEAD[20:])
        w = self.watch(OSError("нет сети"), bad_status, bad_key, no_upgrade, closed, long_head, good)
        self.assertEqual(w.pump(), lv.HL_WS_WAIT_SEC)
        st = w.status()
        self.assertEqual((st["on"], st["err"]), (False, "нет сети"))
        self.assertEqual(self.logs, ["WebSocket Hyperliquid: нет связи — нет сети; сделки трейдеров — по опросу, переподключение"])
        self.t += 1.5
        self.assertEqual(w.pump(), 0.5, "до повтора — ждём (2 с после первого сбоя)")
        waits, errs = [], []
        for s in (bad_status, bad_key, no_upgrade, closed, long_head):
            self.t = w._retry_at
            self.assertEqual(w.pump(), lv.HL_WS_WAIT_SEC)
            waits.append(w._retry_at - self.t)
            errs.append(w.status()["err"])
            self.assertEqual(s.closed, 1, "соединение после отказа — закрыто")
            self.assertFalse(w.status()["on"])
        self.assertEqual(waits, [4, 8, 16, 32, 60], "повторы — по нарастающей, не реже раза в минуту")
        self.assertEqual(errs[:3], ["WebSocket: Hyperliquid не принял — HTTP/1.1 403 Forbidden"]
                         + ["WebSocket: Hyperliquid не принял — HTTP/1.1 101 Switching Protocols"] * 2)
        self.assertEqual(errs[3:], ["WebSocket: соединение закрыто до ответа", "WebSocket: ответ на рукопожатие слишком длинный"])
        self.assertEqual(len(self.logs), 1, "о сбоях подряд — одна строка")
        self.t = w._retry_at
        self.assertEqual(w.pump(), 0.0)
        self.assertTrue(w.status()["on"], "ответ частями — рукопожатие собрано")
        self.assertEqual(self.logs[-1], "WebSocket Hyperliquid на связи — сделки сохранённых трейдеров видны сразу"
                                        " (после 6 неудачных попыток)")
        self.assertEqual(w._fails, 6, "рукопожатие — ещё не связь: сбои не обнулены")
        good.inbox.append(srv_json({"channel": "pong"}))
        w.pump()
        self.assertEqual(w._fails, 0, "первое сообщение Hyperliquid — связь живая")

    def test_flapping_backs_off(self) -> None:
        # Hyperliquid принимает рукопожатие и сразу рвёт — переподключение всё реже, а не раз в 2 с.
        socks = [WsSock(WS_HEAD, TimeoutError("timed out"), b"") for _ in range(4)]
        w = self.watch(*socks)
        waits = []
        for _ in socks:
            self.t = w._retry_at
            w.pump()
            self.assertTrue(w.status()["on"])
            w.pump()
            waits.append(w._retry_at - self.t)
        self.assertEqual(waits, [2, 4, 8, 16])
        self.assertEqual(sum("нет связи" in x for x in self.logs), 1, "в журнал — один раз")

    def test_drops(self) -> None:
        # Каждый обрыв: соединение закрыто, подписки забыты, переподключение — по сроку.
        cases = [(b"", "закрыл соединение"), (srv(8, b"\x03\xe8"), "кадр close"), (b"\x81\x85mask!", "не по правилам"),
                 (OSError("reset"), "reset")]
        for got, why in cases:
            sock = WsSock(WS_HEAD, fills("0xa", snapshot=True), got)
            w = self.watch(sock)
            w.want(["0xa"])
            w.pump()
            self.assertEqual((w.status()["on"], w.covered()), (True, {"0xa"}))
            w.pump()
            st = w.status()
            self.assertEqual((st["on"], st["users"], sock.closed, w.covered()), (False, 0, 1, frozenset()), why)
            self.assertIn(why, st["err"])
            self.assertEqual(w._subs, set())
        # Молчание дольше HL_WS_SILENT_SEC (даже на ping) — соединение мёртвое.
        sock = WsSock(WS_HEAD)
        w = self.watch(sock, WsSock(WS_HEAD))
        w.pump()
        self.t += lv.HL_WS_SILENT_SEC
        w.pump()
        self.assertTrue(w.status()["on"], "ровно предел — ещё живо")
        self.t += 1
        w.pump()
        self.assertIn("молчит", w.status()["err"])
        # Сообщение частями больше предела — обрыв; не отправилось — обрыв; закрыть не вышло — всё равно забыто.
        with mock.patch.object(lv, "HL_WS_MAX", 10):
            sock = WsSock(WS_HEAD, TimeoutError("timed out"), srv(1, b"0123456789", fin=False) + srv(0, b"x"))
            w = self.watch(sock)
            w.pump()
            w.pump()
            self.assertIn("сообщение больше предела", w.status()["err"])
        sock = WsSock(WS_HEAD)
        sock.send_err, sock.close_err = OSError("broken pipe"), OSError("уже закрыт")
        w = self.watch(sock)
        w.want(["0xa"])
        w.pump()
        self.assertEqual((w.status()["err"], w._sock), ("broken pipe", None))

    def test_run_and_nap(self) -> None:
        sock = WsSock(WS_HEAD)
        w = self.watch(OSError("нет сети"), sock)

        class Stop:
            def __init__(self) -> None:
                self.left, self.waits = 2, []

            def is_set(self) -> bool:
                self.left -= 1
                return self.left < 0

            def wait(self, t: float) -> None:
                self.waits.append(t)
                tick.t = w._retry_at   # поток ждал — срок повтора пришёл
        tick = self
        stop = Stop()
        w.run(stop)  # type: ignore[arg-type]
        self.assertEqual(stop.waits, [lv.HL_WS_WAIT_SEC], "без связи — пауза; на связи — сразу дальше")
        self.assertEqual(sock.closed, 1, "служба остановилась — соединение закрыто")
        self.assertEqual((w.status()["on"], w.status()["err"]), (False, ""), "остановка — не сбой (ошибки нет: перед ней был на связи)")
        # Пауза главного цикла: без связи — sleep; на связи — до звонка.
        with mock.patch.object(lv.time, "sleep") as sleep:
            w.state["on"] = False
            w.nap(5)
            sleep.assert_called_once_with(5)
            w.state["on"] = True
            w.wake.set()
            w.nap(5)
            self.assertFalse(w.wake.is_set(), "звонок разобран")
            t0 = time.monotonic()
            w.nap(0.05)
            self.assertGreaterEqual(time.monotonic() - t0, 0.04, "звонка нет — ждём срок")
            self.assertEqual(sleep.call_count, 1)


class WsScanTest(base.Base):
    """Звонок WebSocket в опросе (правило владельца 15.12.2026): сделка
    трейдера — его позиция сразу, тем же разбором; ответ — не старше
    сделки; серия исполнений — один раз; не чаще WS_GAP_SEC."""

    class Stub:
        def __init__(self) -> None:
            self.t = 100.0
            self.ev: dict[str, tuple[int, float]] = {}
            self.wanted: list[str] = []
            self.subs: set[str] = set()

        def clock(self) -> float:
            return self.t

        def want(self, wallets: list[str]) -> None:
            self.wanted = list(wallets)

        def covered(self) -> frozenset[str]:
            return frozenset(self.subs)

        def events(self) -> dict[str, tuple[int, float]]:
            return dict(self.ev)

        def status(self) -> dict:
            return {"on": True, "users": 2, "since": 1, "event": 2, "err": ""}

    def setUp(self) -> None:
        super().setUp()
        self.tr = self.go()
        self.tr.leaders = {"0xt": [10.0, 10.0, 0.0], "0xu": [10.0, 10.0, 0.0]}
        self.tr.scan_pos = {"0xt": {}, "0xu": {}}
        self.ws = self.Stub()
        self.tr.ws = self.ws  # type: ignore[assignment]
        self.after: list[tuple[str, float]] = []

        def after(p: dict, t: float) -> object:
            self.after.append((p["user"], t))
            return self.hl(p)
        self.tr.hl_after = after
        self.book = {}
        p = mock.patch.object(lv, "SCAN_SEC", 10**9)   # круг — один раз, в первом опросе: сигнал — только по звонку
        p.start()
        self.addCleanup(p.stop)

    def test_fill_brings_position_now(self) -> None:
        tr, ws = self.tr, self.ws
        tr.st["opens"] = [{"inst": "BTC-USDT-SWAP", "copy": {"wallet": "0xt"}}]
        tr.hot_at["0xt"] = self.now   # с копией — опрошен только что
        lv.Trader.scan(tr)
        self.assertEqual(ws.wanted, [], "кого слушать — задаёт свой счёт (у него история трейдеров), не этот")
        self.assertEqual(tr.st["scan"]["ws"], ws.status(), "состояние WebSocket — во вкладку")
        self.assertEqual(self.after, [])
        # 0xu открыл позицию; сделка — 1 с назад: серия исполнений ещё может идти — позже.
        self.book = {"0xu": {"ETH": [1.0, 3000.0, 10]}}
        self.book_acct = {"0xu": 20_000.0}
        ws.ev = {"0xu": (1, ws.t - lv.WS_SETTLE_SEC + 0.5)}
        self.hl_calls.clear()
        self.assertEqual(lv.Trader.scan(tr), [], "круга нет, звонок — рано: сигнала нет")
        self.assertEqual((self.after, self.hl_calls), ([], []))
        ws.t += 0.5
        self.hl_calls.clear()
        got = lv.Trader.scan(tr)
        at = ws.ev["0xu"][1]
        self.assertEqual(self.after, [("0xu", at), ("0xu", at)], "обе площадки — ответ не старше сделки")
        self.assertEqual([(s["wallet"], s["coin"]) for s in got if s["wallet"] == "0xu"], [("0xu", "ETH")],
                         "новая позиция — сигнал сразу, не через круг")
        self.assertEqual(tr.ws_seen, {"0xu": 1})
        # Та же сделка — второй раз не разбираем; новая — не раньше WS_GAP_SEC.
        self.after.clear()
        lv.Trader.scan(tr)
        self.assertEqual(self.after, [])
        ws.ev["0xu"] = (2, ws.t - lv.WS_SETTLE_SEC)
        lv.Trader.scan(tr)
        self.assertEqual(self.after, [], "позицию по звонку брали только что — ждём WS_GAP_SEC")
        ws.t += lv.WS_GAP_SEC
        lv.Trader.scan(tr)
        self.assertEqual([u for u, _ in self.after], ["0xu", "0xu"], "через WS_GAP_SEC — снова")
        # Сделка трейдера с копией — его позиция сразу, и опрос «раз в 30 с» считает от неё.
        self.after.clear()
        self.now += 1000
        ws.ev["0xt"] = (1, ws.t - lv.WS_SETTLE_SEC)
        self.hl_calls.clear()
        lv.Trader.scan(tr)
        self.assertEqual([u for u, _ in self.after], ["0xt", "0xt"])
        self.assertEqual(tr.hot_at["0xt"], self.now)
        # Ушёл из сохранённых и без копий — его сделки не разбираем, память о нём — вон.
        self.after.clear()
        tr.st["opens"] = []
        tr.hot = lv.Hot()
        tr.leaders = {"0xt": [10.0, 10.0, 0.0]}
        ws.t += lv.WS_GAP_SEC
        ws.ev["0xu"] = (5, ws.t - lv.WS_SETTLE_SEC)
        lv.Trader.scan(tr)
        self.assertEqual(self.after, [])
        self.assertEqual((set(tr.ws_seen), set(tr.ws_at)), ({"0xt"}, {"0xt"}))

    def test_listen_by_number(self) -> None:
        """Слушать — по номеру во вкладке (#1, #2…; правило владельца 15.12.2026), задаёт свой счёт."""
        tr, ws = self.tr, self.ws
        tr.snap = True
        rows = {w: {"wallet": w, "pnl": p} for w, p in (("0xa", 1.0), ("0xb", 5.0), ("0xz", 0.0))}
        tr.kept = mock.Mock(get=lambda: rows)
        tr._profiles = {"0xa": {"v": 3, "portfolio": {"perpAllTime": {"pnl": 500, "avg": 1000}}}}
        tr._hist = {w: {"at": 1, "closes": 10, "wins": n, "plus": 30, "minus": 10} for w, n in (("0xa", 9), ("0xb", 5))}
        tr.st["opens"] = [{"inst": "BTC-USDT-SWAP", "copy": {"wallet": "0xz"}}]
        lv.Trader.scan(tr)
        self.assertEqual(ws.wanted, ["0xa", "0xb", "0xz"], "#1, #2, без номера — после; копия номер не меняет")
        tr.kept, tr._profiles, tr._hist = None, None, None
        lv.Trader.scan(tr)
        self.assertEqual(ws.wanted, [], "сохранённых нет (или ещё не прочитаны) — слушать некого")

    def test_circle_without_subscribed(self) -> None:
        """На связи — круг только по тем, на ком подписки нет; нет связи — по всем, как раньше."""
        tr, ws = self.tr, self.ws
        tr.leaders = {w: [10.0, 10.0, 0.0] for w in ("0xt", "0xu", "0xv")}
        tr.scan_pos = {"0xt": {}, "0xu": {}, "0xv": {}}
        ws.subs = {"0xt", "0xu"}
        lv.Trader.scan(tr)
        self.assertEqual((tr.st["scan"]["wallet"], tr.st["scan"]["wallets"]), ("0xv", 1), "11-й — в круге один")
        self.assertEqual([c["user"] for c in self.hl_calls], ["0xv", "0xv"])
        ws.subs = {"0xt", "0xu", "0xv"}
        tr.scan_m = -1
        lv.Trader.scan(tr)
        self.assertEqual((tr.st["scan"]["wallet"], tr.st["scan"]["wallets"]), ("", 0), "все на WebSocket — круга нет")
        ws.subs = set()
        tr.scan_m = -1
        lv.Trader.scan(tr)
        self.assertEqual(tr.st["scan"]["wallets"], 3, "нет связи — круг по всем")

    def test_order_matches_tab(self) -> None:
        """Номер — ровно как во вкладке: общие случаи с Wallet-Tracker (его tests/test_autotrade.py)."""
        path = os.path.join(lv.os.path.dirname(os.path.dirname(os.path.abspath(lv.__file__))), "tests", "fixtures", "kept_order_cases.json")
        with open(path, encoding="utf-8") as f:
            cases = json.load(f)
        self.assertGreaterEqual(len(cases), 4)
        for c in cases:
            rows = {r["wallet"]: r for r in c["rows"]}
            self.assertEqual(lv.kept_order(rows, c["profiles"], c["hist"]), c["order"], c["name"])
        self.assertIsNone(lv.perp_rate(None, "мусор"))

    def test_failed_answer_keeps_the_call(self) -> None:
        """Hyperliquid не ответил на позицию по звонку — звонок не разобран: снова через WS_GAP_SEC."""
        tr, ws = self.tr, self.ws
        lv.Trader.scan(tr)
        self.book = {"0xu": {"ETH": [1.0, 3000.0, 10]}}
        self.book_acct = {"0xu": 20_000.0}
        ws.ev = {"0xu": (7, ws.t - lv.WS_SETTLE_SEC)}
        self.hl_orders = lv.OkxError("net", "сеть")
        self.assertEqual(lv.Trader.scan(tr), [])
        self.assertEqual((tr.ws_seen, len(self.after)), ({}, 1), "не ответил — не разобран")
        self.hl_orders = base.BOOK
        lv.Trader.scan(tr)
        self.assertEqual(len(self.after), 1, "повтор — не раньше WS_GAP_SEC (бюджет)")
        ws.t += lv.WS_GAP_SEC
        got = lv.Trader.scan(tr)
        self.assertEqual([(g["wallet"], g["coin"]) for g in got], [("0xu", "ETH")], "повтор — сигнал не потерян")
        self.assertEqual(tr.ws_seen, {"0xu": 7})

    def test_series_waits_no_longer_than_max(self) -> None:
        """Исполнения без пауз дольше WS_SETTLE_SEC — позиция всё равно не позже WS_SETTLE_MAX после первой."""
        tr, ws = self.tr, self.ws
        lv.Trader.scan(tr)
        self.book = {"0xu": {"ETH": [1.0, 3000.0, 10]}}
        self.book_acct = {"0xu": 20_000.0}
        for i in range(20):
            ws.ev = {"0xu": (i + 1, ws.t - 0.5)}   # новая сделка каждые полсекунды
            got = lv.Trader.scan(tr)
            if got:
                break
            ws.t += 0.5
        self.assertEqual(i, int(lv.WS_SETTLE_MAX / 0.5), "серия — не дольше WS_SETTLE_MAX")
        self.assertEqual([g["wallet"] for g in got], ["0xu"])
        self.assertEqual(tr.ws_wait, {}, "разобран — ожидание серии сброшено")

    def test_answer_time_is_request_start(self) -> None:
        """Ответ на запрос, начатый до сделки, — не «после неё», даже если пришёл позже."""
        t = [0.0]

        def slow(_p: dict) -> dict:
            t[0] += 3.0   # ответ идёт 3 с
            return {"at": t[0]}
        sh = lv.Shared(hl=slow, clock=lambda: t[0])
        p = {"type": "clearinghouseState", "user": "0xt"}
        sh.hl(p)                                   # запрос в 0, ответ в 3; сделка — в 0,5
        self.assertEqual(sh.hl_after(p, 0.5), {"at": 6.0}, "запрос до сделки — заново")
        self.assertEqual(sh.hl_after(p, 0.5), {"at": 6.0}, "запрос начат в 3 — после сделки: из памяти")
        sh.hl_fresh(p)                             # подтверждение: начат в 6
        self.assertEqual(sh.hl_after(p, 7.0), {"at": 12.0}, "и у подтверждения — время начала")

        def bad(_p: dict) -> dict:
            t[0] += 3.0
            raise lv.OkxError("net", "сеть")
        sh = lv.Shared(hl=bad, clock=lambda: t[0])
        with self.assertRaises(lv.OkxError):
            sh.hl(p)                               # начат в 12, отказ в 15
        with self.assertRaises(lv.OkxError):
            sh.hl_after(p, 12.5)                   # отказ запроса до сделки — не помним: спросили снова (и снова отказ)
        self.assertEqual(t[0], 18.0)

    def test_no_watch_no_change(self) -> None:
        tr = self.tr
        tr.ws = None
        self.assertEqual(tr._ws_scan(frozenset(), self.now), [])
        own = lv.Trader(tr.okx, tr.sig, self.dir, clock=lambda: self.now, hl=self.hl)
        self.hl_calls.clear()
        own.hl_after({"type": "clearinghouseState", "user": "0xu"}, 5.0)
        self.assertEqual([c["user"] for c in self.hl_calls], ["0xu"], "свой счёт без общих — просто запрос")

    def test_shared_answer_after_fill(self) -> None:
        t = [0.0]
        n = [0]

        def hl(_p: dict) -> dict:
            n[0] += 1
            if n[0] == 3:
                raise lv.OkxError("net", "сеть")
            return {"n": n[0]}
        sh = lv.Shared(hl=hl, clock=lambda: t[0])
        p = {"type": "clearinghouseState", "user": "0xt"}
        self.assertEqual(sh.hl(p), {"n": 1})
        t[0] = 2.0
        self.assertEqual(sh.hl_after(p, 1.0), {"n": 2}, "ответ из памяти — до сделки: заново")
        self.assertEqual(sh.hl_after(p, 1.5), {"n": 2}, "после сделки — из памяти (другим счетам — тот же)")
        self.assertEqual(sh.hl(p), {"n": 2})
        t[0] = 3.0
        with self.assertRaises(lv.OkxError):
            sh.hl_after(p, 2.5)
        with self.assertRaises(lv.OkxError):
            sh.hl_after(p, 2.9)   # отказ после сделки — помним (SHARED_ERR_SEC): не повторяем всем счетом
        t[0] = 3.5
        self.assertEqual(sh.hl_after(p, 3.2), {"n": 4}, "отказ — до сделки: спрашиваем снова")


if __name__ == "__main__":
    unittest.main()
