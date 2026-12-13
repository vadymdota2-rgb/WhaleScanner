#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Общее торговли (tools/autotrade_core.py): база только на чтение, закрытие
позиции без известного начала, имя бумаги на OKX. Отбор трейдеров и
размер по ликвидации — autotrade_live_test.CopyTest.
"""
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import autotrade_core as core  # noqa: E402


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

    def test_close_of_position_with_unknown_start_has_no_hold(self) -> None:
        """Строка с испорченным размером сбрасывает позицию; следующая — с
        позицией до сделки, но без её открытия в окне: полное закрытие
        считается заходом, а длительность неизвестна — не считается."""
        rows = [("0xw", "BTC", 1000, 1, 0, 0, 0, "мусор", "B"),
                ("0xw", "BTC", 2000, 3, 1, 5 * core.NANOS, core.NANOS, "1", "A")]
        r = core.trader_results(rows, 10_000, 0)["0xw"]
        self.assertEqual((r[12], r[3]), (1, 0))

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
        self.assertFalse(core.is_perp("#1890"), "рынок событий — не фьючерс (13.12.2026)")

if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1).result
    if r.wasSuccessful():
        print(f"autotrade_core: {r.testsRun} проверок общего кода и повтора на большой базе")
    sys.exit(0 if r.wasSuccessful() else 1)
