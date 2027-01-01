#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Правила кода модуля ws_heads — то, что тест поведения не увидит:

- корень проверки (WS_HEADS_TEST_CA) есть только в сборке живой проверки:
  в боте (build.sh, сборка CI) его нет, а в коде он — внутри #ifdef;
- только wss://, проверка сертификата и имени узла включена, протоколы —
  только wss, адрес узла в журнал не пишется (в нём бывает ключ);
- узлы по умолчанию — те, чьи условия проверены (OnFinality — нет);
- пометка © в каждом файле модуля, договор с main.cpp — пять функций.

    python3 tests/ws_heads_policy.py
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = ["ws_heads.cpp", "ws_heads.h", "ws_heads_logic.h", "tests/ws_heads_test.cpp", "tests/ws_heads_live.cpp",
         "tests/ws_heads_live_test.py", "tests/ws_heads_policy.py", "tests/fuzz/ws_heads_fuzz.cpp", "tools/mutate-ws-heads.py",
         "tools/coverage-ws-heads.sh"]


def read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def code(text: str) -> str:
    """Текст C++ без комментариев // и /* */ (строки остаются)."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(re.sub(r"(^|\s)//.*$", "", ln) for ln in text.split("\n"))


class Policy(unittest.TestCase):
    def test_copyright_in_every_file(self) -> None:
        for f in FILES:
            head = read(f).split("\n")[:3]
            self.assertTrue(any("© 2026 Wallet Tracker" in ln for ln in head), f"{f}: нет пометки ©")

    def test_test_root_only_in_test_build(self) -> None:
        src = read("ws_heads.cpp")
        blocks = re.findall(r"#ifdef WS_HEADS_TEST\n(.*?)#endif", src, flags=re.S)
        # Корень проверки, подмена сбоя и обе точки сбоя — только в сборке проверки.
        self.assertEqual(len(blocks), 4)
        self.assertTrue(any("WS_HEADS_TEST_CA" in b for b in blocks))
        self.assertTrue(any("WS_HEADS_TEST_FAULT" in b for b in blocks))
        outside = re.sub(r"#ifdef WS_HEADS_TEST\n.*?#endif", "", src, flags=re.S)
        self.assertNotIn("WS_HEADS_TEST", outside)
        self.assertNotIn("CURLOPT_CAINFO", outside)
        self.assertNotIn("testFault", outside)
        self.assertNotRegex(code(outside), r"\bthrow\b[^;]", "в боте модуль сам ничего не бросает")
        for f in ("build.sh", ".github/workflows/tests.yml", "tests/run.sh"):
            for ln in read(f).split("\n"):
                if "whale_bot" in ln or "./*.cpp" in ln:
                    self.assertNotIn("WS_HEADS_TEST", ln, f"{f}: сборка бота с корнем проверки")
        for base, _, names in os.walk(os.path.join(ROOT, "deploy")):
            for n in names:
                with open(os.path.join(base, n), encoding="utf-8", errors="replace") as fh:
                    self.assertNotIn("WS_HEADS_TEST", fh.read(), f"{n}: корень проверки в выкате")

    def test_tls_and_protocol(self) -> None:
        src = code(read("ws_heads.cpp"))
        self.assertIn('refused += curl_easy_setopt(c, CURLOPT_PROTOCOLS_STR, "wss") != CURLE_OK;', src)
        # Каждая настройка соединения проверена: не принята — не соединяться.
        self.assertEqual(src.count("curl_easy_setopt("), src.count("refused += curl_easy_setopt("))
        self.assertLess(src.index("if (refused != 0) {"), src.index("curl_easy_perform(c)"))
        self.assertIn("refused += curl_easy_setopt(c, CURLOPT_SSL_VERIFYPEER, 1L) != CURLE_OK;", src)
        self.assertIn("refused += curl_easy_setopt(c, CURLOPT_SSL_VERIFYHOST, 2L) != CURLE_OK;", src)
        self.assertNotRegex(src, r"VERIFY(PEER|HOST),\s*0")
        self.assertNotIn("FOLLOWLOCATION", src)
        # Предел на всё соединение вместе с переходом к WebSocket: без него узел,
        # принявший TLS и молчащий на переход, держал бы поток вечно.
        self.assertIn("refused += curl_easy_setopt(c, CURLOPT_TIMEOUT, HANDSHAKE_SEC) != CURLE_OK;", src)
        self.assertNotIn("ws://", read("ws_heads_logic.h").split("DEFAULT_URLS")[1].split(";")[0])

    def test_url_never_logged(self) -> None:
        # В журнал — только hostOf(url): строки, где поток пишет в cout/cerr,
        # не упоминают ни url, ни список адресов.
        src = code(read("ws_heads.cpp"))
        for stmt in re.findall(r"std::c(?:out|err)\s*<<.*?;", src, flags=re.S):
            self.assertNotRegex(stmt, r"<<\s*(url|u|env|g_urls|list\.ok)\s*(<<|;|\[)", f"адрес узла в журнале: {stmt}")
            self.assertNotIn("c_str()", stmt)

    def test_default_nodes(self) -> None:
        logic = read("ws_heads_logic.h")
        m = re.search(r'DEFAULT_URLS = "([^"]+)"', logic)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1) if m else "", "wss://bsc-rpc.publicnode.com,wss://rpc-bsc.blockmachine.io")
        for f in ("ws_heads.cpp", "ws_heads.h", "ws_heads_logic.h"):
            self.assertNotIn("onfinality.io", code(read(f)), f"{f}: узел, чьи условия запрещают коммерческое использование")

    def test_contract_with_main(self) -> None:
        h = code(read("ws_heads.h"))
        funcs = re.findall(r"^\s*[\w:<>]+\s+(\w+)\(\)(?: noexcept)?;", h, flags=re.M)
        self.assertEqual(sorted(funcs), sorted(["startWsBsc", "stopWsBsc", "wsHeadsOk", "wsHeadsLatest", "wsHeadsActiveLabel",
                                                "wsHeadsLastFailure"]))
        main = read("main.cpp")
        self.assertIn('#include "ws_heads.h"', main)
        self.assertNotIn("ws_heads_logic.h", main)
        self.assertNotIn("wsheads::", main)
        # Последний отказ — с текстом узла: в /stats (HTML) — только экранированным.
        uses = re.findall(r"wsHeadsLastFailure\(\)[^;]*;", main)
        self.assertTrue(uses)
        self.assertIn("escapeHtml(lf)", main)
        self.assertEqual(main.count("wsHeadsLastFailure()"), 1)

    def test_never_kills_the_bot(self) -> None:
        # Сбой внутри модуля не выходит наружу: иначе std::terminate уронил бы
        # весь бот. Сессия — под catch (...), запуск — noexcept с catch (...),
        # соединение и «живой узел» закрываются при любом выходе (RAII).
        src = code(read("ws_heads.cpp"))
        loop = src.split("void loop() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("catch (...)", loop)
        self.assertLess(loop.index("try {"), loop.index("session(url"))
        start = src.split("void startWsBsc() noexcept {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("startThread();", start)
        self.assertIn("catch (...)", start)
        self.assertIn("void startWsBsc() noexcept;", code(read("ws_heads.h")))
        self.assertIn("using Handle = std::unique_ptr<CURL, decltype(&curl_easy_cleanup)>;", src)
        self.assertEqual(src.count("curl_easy_cleanup"), 2, "соединение закрывает только Handle")
        self.assertIn("const Bye bye(c);", src)   # кадр закрытия при любом выходе из сессии
        self.assertIn("const NotLive guard;", src)
        self.assertIn("refused += curl_easy_setopt(c, CURLOPT_SSLVERSION, CURL_SSLVERSION_TLSv1_2) != CURLE_OK;", src)
        # std::exit при живом потоке: поток останавливает обработчик atexit,
        # поставленный до запуска потока (иначе поток не запускается).
        start = src.split("void startThread() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(start.index("std::atexit(stopThread)"), start.index("g_thread = std::thread(loop);"))
        self.assertEqual(src.count("std::thread("), 1)

    def test_log_lines_whole(self) -> None:
        # Строка журнала — одной записью (say или logFault): из нескольких «<<»
        # она могла бы перемешаться со строками других потоков бота.
        src = code(read("ws_heads.cpp"))
        for bad in ("std::cout <<", "std::cerr <<", "std::endl", "printf("):
            self.assertNotIn(bad, src)
        self.assertEqual(src.count(".write("), 2, "пишут только say и logFault")
        fault = src.split("void logFault(", 1)[1].split("\n}\n", 1)[0]
        for alloc in ("std::string ", "std::string(", "new ", "+ ", "std::to_string", "std::vector"):
            self.assertNotIn(alloc, fault, "logFault — без выделения памяти")

    def test_clocks(self) -> None:
        # Настенные часы — только чтобы сравнить с меткой блока: сроки и паузы —
        # по монотонным (перевод часов сервера их не сдвигает).
        src = code(read("ws_heads.cpp"))
        self.assertEqual(src.count("time(nullptr)"), 1)
        self.assertEqual(src.count("wallSec()"), 2, "wallSec — определение и одно место: onMessage")
        self.assertIn("s.onMessage(asm_.take(), wallSec(), monoSec())", src)
        self.assertNotIn("system_clock", src)

    def test_no_shared_globals(self) -> None:
        # Модуль не зависит от running из main.cpp: остановка — только stopWsBsc.
        src = code(read("ws_heads.cpp"))
        self.assertNotIn("extern", src)
        self.assertNotIn("running", src)


if __name__ == "__main__":
    unittest.main(verbosity=1)
