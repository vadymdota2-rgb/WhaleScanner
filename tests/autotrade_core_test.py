#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Общее торговли и бэктеста-повтора (tools/autotrade_core.py): база только
на чтение, имя бумаги на OKX, предел памяти — код 3 у бэктеста; и бэктест на
базе размером с настоящую — быстро и в пределах памяти. Отбор трейдеров и
размер по ликвидации — autotrade_live_test.CopyTest.
"""
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import autotrade_core as core  # noqa: E402
import autotrade_replay as rp  # noqa: E402


class CoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_db_read_only_and_missing_is_oserror(self) -> None:
        db = os.path.join(self.tmp.name, "hl.db")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE hl_fills (tid INTEGER)")
        con.commit()
        con.close()
        ro = core.open_ro(db)
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("DELETE FROM hl_fills")
        with self.assertRaises(sqlite3.OperationalError):  # и временные таблицы — запрет «только запросы»
            ro.execute("CREATE TEMP TABLE x (a)")
        ro.close()
        with self.assertRaises(OSError):  # не SystemExit: у службы это ошибка шага, а не выход
            core.open_ro(os.path.join(self.tmp.name, "нет.db"))

    def test_okx_names(self) -> None:
        self.assertEqual(core.okx_candidate("kPEPE"), ("PEPE", 1000.0))
        self.assertEqual(core.okx_candidate("xyz:GOLD"), ("XAU", 1.0))
        # Anthropic на xyz — «ANT» (раньше «ANTH»), на OKX — ANTHROPIC-USDT-SWAP / ANTHROPIC-USD_UM_XPERP.
        self.assertEqual((core.okx_candidate("xyz:ANT"), core.okx_candidate("xyz:ANTH")), (("ANTHROPIC", 1.0), ("ANTHROPIC", 1.0)))
        self.assertEqual(core.okx_candidate("ANT"), ("ANT", 1.0), "без площадки — криптовалюта, имя как есть")
        self.assertEqual(core.okx_candidate("xyz:TSLA"), ("TSLA", 1.0))
        self.assertEqual(core.okx_candidate("BTC"), ("BTC", 1.0))
        self.assertEqual(core.okx_candidate("xyz:kAPPA"), ("kAPPA", 1.0))  # у акций «k» — часть имени
        self.assertTrue(core.is_perp("xyz:TSLA") and core.is_perp("BTC"))
        self.assertFalse(core.is_perp("@107") or core.is_perp("PURR/USDC") or core.is_perp(""))

    def test_memory_cap_any_flavour_is_code_3(self) -> None:
        """Предел памяти: MemoryError, «out of memory» от SQLite и SystemError
        (так падает sqlite3 в некоторых сборках) — код 3 и понятная строка;
        без предела SystemError — настоящая ошибка, не 3."""
        out = self.tmp.name
        for exc in (MemoryError(), sqlite3.OperationalError("out of memory"), SystemError("x")):
            err = io.StringIO()
            with mock.patch.object(rp, "run", side_effect=exc), mock.patch.object(core, "limit_memory"), \
                    mock.patch("sys.stderr", err):
                self.assertEqual(rp.main(["--out", out, "--max-mem-mb", "150"]), 3, repr(exc))
            self.assertIn("предела памяти", err.getvalue())
        with mock.patch.object(rp, "run", side_effect=SystemError("x")), self.assertRaises(SystemError):
            rp.main(["--out", out, "--max-mem-mb", "0"])
        with mock.patch.object(rp, "run", side_effect=sqlite3.OperationalError("no such table")), \
                mock.patch.object(core, "limit_memory"), self.assertRaises(sqlite3.OperationalError):
            rp.main(["--out", out, "--max-mem-mb", "150"])


class ScaleTest(unittest.TestCase):
    """База размером с настоящую: 300 000 сделок, 60 бумаг, 30 дней —
    повтор отдельным процессом без сети (кеш свечей готов) укладывается в
    две минуты и в 400 МБ (предел памяти — код 3 — CoreTest)."""

    def test_big_db_fast_and_within_memory(self) -> None:
        import autotrade_replay_test as t
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db, cache, out = (os.path.join(tmp.name, x) for x in ("hl.db", "cache", "out"))
        r = random.Random(11)
        coins = ["BTC", "ETH", *(f"C{i}" for i in range(58))]
        n = int(os.environ.get("AUTOTRADE_SCALE_ROWS", "300000"))
        # «Сейчас» — один и тот же момент (--now): сутки отбора и визиты опроса
        # по часам не зависят от времени запуска теста (иначе итог плавал).
        now = t.NOW - 5 * t.DAY + 13 * 3_600_000
        start = now - 30 * t.DAY + 60_000
        # Пары «открыл — закрыл в течение часа» у 2000 кошельков; у первых W —
        # все закрытия в плюс и каждая пятая пара — их (≈ 50 закрытий за 30
        # дней в разные дни: давние, не «залётные» — отбираются в трейдеры,
        # повтор их копирует).
        pairs = []
        top = max(20, n // 500)
        for _ in range(n // 2):
            wi = r.randrange(top) if r.random() < 0.2 else r.randrange(top, 2000)
            c = r.choice(coins)
            ts = start + r.randrange(now - 2 * 3_600_000 - start)
            px = 100_000.0 if c == "BTC" else 3000.0
            sz = r.choice([0.1, 0.5, 1.0])
            side = r.choice("BA")
            pnl = 5.0 if wi < top else r.choice([5.0, -1.0])
            w = f"0x{wi:04x}"
            pairs.append((ts, w, c, 1 if side == "B" else 2, sz, side, px, 0.0, 0.0))
            # Отобранные держат до суток: опрос по кругу (при W трейдерах — круг W
            # минут) видит их позиции; остальные — до часа.
            hold = min(r.randrange(1, 24 * 3_600_000) if wi < top else r.randrange(1, 3_600_000), now - 60_000 - ts)
            pairs.append((ts + hold, w, c, 3 if side == "B" else 4, sz, "A" if side == "B" else "B", px,
                          sz if side == "B" else -sz, pnl))
        rows = [(i + 1, w, c, code, ts, int(sz * px * 1e9), repr(sz), int(pnl * 1e9), "", side, repr(px), 0,
                 round(st * 1e9), 10, int(50_000e9))
                for i, (ts, w, c, code, sz, side, px, st, pnl) in enumerate(sorted(pairs))]
        t.make_db(db, rows)
        # Кеш свечей и каталога — заранее (как после прошлого прогона): процесс без сети.
        mk = t.FakeMarket(lambda c, ts: 100_000.0 if c == "BTC" else 3000.0)
        rp.run(rp.parser().parse_args(["--db", db, "--out", out, "--cache", cache, "--pause", "0", "--max-mem-mb", "0",
                                       "--since-days", "1"]), fetch=mk, now_ms=now)
        cmd = [sys.executable, "-I", os.path.join(ROOT, "tools", "autotrade_replay.py"), "--db", db, "--out", out,
               "--cache", cache, "--offline", "--max-mem-mb", "600", "--now", str(now)]
        t0 = time.time()
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        took = time.time() - t0
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        with open(os.path.join(out, "progress.json"), encoding="utf-8") as f:
            prog = json.load(f)
        self.assertEqual((prog["stage"], prog["total"]), ("готово", len(rows)), "прошли все сделки")
        self.assertLess(took, 120, f"{n} сделок — {took:.0f} с")
        import resource
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024
        self.assertLess(peak, 400, f"пик памяти повтора {peak:.0f} МБ")
        print(f"autotrade_replay: {n} сделок — {took:.1f} с, пик памяти {peak:.0f} МБ", flush=True)
        with open(os.path.join(out, "summary.json"), encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual((len(s["halves"]), "variants" in s), (2, False), "один расчёт — по текущим правилам")
        # Трейдеры отобраны, повтор копирует: на полной базе (600 отобранных — круг
        # опроса 10 часов, свечи в кеше — за последние сутки) — несколько сделок,
        # на уменьшенной (мутационный прогон, AUTOTRADE_SCALE_ROWS) — хотя бы одна.
        self.assertGreater(s["full"]["trades"], 3 if n >= 100_000 else 0, "трейдеры отобраны, повтор копирует")

if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_core: {r.testsRun} проверок общего кода и повтора на большой базе")
    sys.exit(0 if r.wasSuccessful() else 1)
