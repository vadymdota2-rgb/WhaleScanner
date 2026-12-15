"""Правила кода автоторговли — «что модулю можно» (как у карточки халвинга).

Защита, которая не зависит от внимательности ревьюера: если кто-то — человек
или ИИ-агент — впишет в торговую службу опасное (eval, pickle, запуск
процессов, новый адрес в сети, новый вид запроса к OKX — вывод
или перевод средств, — ключ в журнал, новое место, откуда уходит ордер),
тест упадёт, и в main это не попадёт. Код проверяется по дереву разбора
Python (AST), а не поиском текста: обойти переименованием или пробелами не
выйдет. Список того, что можно, — здесь; расширить его — осознанная правка
этого файла, видная в ревью.
"""
from __future__ import annotations

import ast
import functools
import inspect
import os
import ssl
import sys
import unittest
import urllib.request
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import autotrade_core as core  # noqa: E402
import autotrade_live as lv  # noqa: E402

FILES = {"live": "tools/autotrade_live.py", "core": "tools/autotrade_core.py"}
STD = {"__future__", "collections.abc", "contextlib", "decimal", "json", "math", "os", "re", "time", "typing"}
# Только стандартная библиотека и только то, что нужно каждому файлу.
IMPORTS = {
    # bisect — капитал трейдера на время сделки из истории (card_capital, 12.12.2026).
    # socket — WebSocket Hyperliquid (15.12.2026: звонок «трейдер торговал»): только hl_ws_open, ниже.
    "live": STD | {"argparse", "autotrade_core", "base64", "bisect", "concurrent.futures", "datetime", "functools", "gc",
                   "hashlib", "hmac", "http.client", "shutil", "socket", "sqlite3", "sys", "threading", "urllib.error",
                   "urllib.parse", "urllib.request"},
    "core": STD | {"fcntl", "sqlite3", "ssl", "statistics", "urllib.request"},
}
BANNED_CALLS = {"eval", "exec", "compile", "__import__", "input", "breakpoint", "globals", "locals", "vars", "setattr",
                "delattr"}
BANNED_ATTRS = {("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execve"), ("os", "execvp"), ("os", "spawnv"),
                ("os", "fork"), ("os", "kill"), ("shutil", "chown")}
# Адреса — только https и только бирж: OKX (три адреса ключа) и Hyperliquid.
HOSTS = {"www.okx.com", "eea.okx.com", "us.okx.com", "api.hyperliquid.xyz", "api.bitget.com"}   # Bitget — свой счёт владельца (14.12.2026)
# Запросы к OKX, которые служба вообще делает. Вывода, перевода, субсчетов,
# займов — нет; новый путь — только правкой этого списка.
OKX_PATHS = {"/api/v5/account/balance", "/api/v5/account/config", "/api/v5/account/position/margin-balance",
             "/api/v5/account/positions", "/api/v5/account/positions-history", "/api/v5/account/set-leverage",
             "/api/v5/market/ticker", "/api/v5/public/instruments", "/api/v5/trade/cancel-order",
             "/api/v5/trade/order", "/api/v5/trade/orders-history"}
# Куда уходят действия со счётом — поимённо.
ACTIONS = {"order": {"Trader.try_enter", "Trader._copy_resize", "Trader._follow_one", "Trader._exit_maker"},
           "add_margin": {"Trader._copy_margin"}, "cancel": {"Trader._resize_pending", "Trader._exit_maker"},
           "set_leverage": {"Trader.try_enter"}}
# Журналы и вывод: сюда — ни ключа, ни секрета, ни Passphrase.
LOG_CALLS = {"print", "event", "_log", "_log_once", "_fail", "_log_acc", "note", "refuse", "write"}
SECRET_NAMES = {"key", "secret", "pw", "passphrase"}
SECRET_ATTRS = {"_key", "_secret", "_pass"}
# Внутри этих функций секрет — и эти переменные (ключ друга из входящего и из хранилища).
SECRET_LOCALS = {"Accounts._take_inbox": {"got"}, "Accounts._build_one": {"raw", "k"}}


@functools.cache
def tree(name: str) -> ast.Module:
    with open(os.path.join(ROOT, FILES[name]), encoding="utf-8") as f:
        return ast.parse(f.read())


def owned(t: ast.Module) -> list[tuple[ast.AST, str]]:
    """Каждый узел — с именем своей функции («Класс.метод», «функция» или «»)."""
    out: list[tuple[ast.AST, str]] = []

    def visit(node: ast.AST, where: str) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(ch, f"{where}.{ch.name}" if where else ch.name)
            else:
                out.append((ch, where))
                visit(ch, where)
    visit(t, "")
    return out


def calls_to(t: ast.Module, attr: str) -> set[str]:
    return {w for n, w in owned(t) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == attr}


def strings(t: ast.Module) -> list[str]:
    """Строки кода: константы и начала f-строк."""
    out = []
    for n in ast.walk(t):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            out.append(n.value)
        elif isinstance(n, ast.JoinedStr) and n.values and isinstance(n.values[0], ast.Constant):
            out.append(str(n.values[0].value))
    return out


class ImportsAndBuiltinsTest(unittest.TestCase):
    def test_imports_are_on_the_list(self) -> None:
        for name in FILES:
            found = set()
            for n in ast.walk(tree(name)):
                if isinstance(n, ast.Import):
                    found |= {a.name for a in n.names}
                elif isinstance(n, ast.ImportFrom):
                    found.add(n.module or "")
            self.assertLessEqual(found, IMPORTS[name], f"{name}: новый импорт {found - IMPORTS[name]}")

    def test_no_dangerous_builtins_or_process_calls(self) -> None:
        for name in FILES:
            t = tree(name)
            bad = [(n.lineno, n.func.id) for n in ast.walk(t)
                   if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in BANNED_CALLS]
            bad += [(n.lineno, f"{n.value.id}.{n.attr}") for n in ast.walk(t) if isinstance(n, ast.Attribute)
                    and isinstance(n.value, ast.Name) and (n.value.id, n.attr) in BANNED_ATTRS]
            self.assertEqual(bad, [], name)

    def test_no_processes(self) -> None:
        # Бэктест удалён (06.12.2026) — служба не запускает никаких процессов и оболочки.
        for name in FILES:
            t = tree(name)
            users = [n.lineno for n in ast.walk(t) if isinstance(n, ast.Name) and n.id == "subprocess"]
            self.assertEqual(users, [], f"{name}: subprocess")
            shell = [n.lineno for n in ast.walk(t) if isinstance(n, ast.keyword) and n.arg == "shell"]
            self.assertEqual(shell, [], f"{name}: shell=")


class NetworkTest(unittest.TestCase):
    def test_every_address_is_https_to_an_exchange(self) -> None:
        for name in FILES:
            urls = [s for s in strings(tree(name)) if "://" in s]
            for u in urls:
                self.assertRegex(u, r"^https://[a-z.]+(/|$)", f"{name}: {u}")
                self.assertIn(u.split("/")[2], HOSTS, f"{name}: {u}")
        self.assertEqual({b.split("/")[2] for b in lv.OKX_BASES} | {lv.HL_INFO.split("/")[2], lv.BITGET_API.split("/")[2]}, HOSTS)

    def test_network_goes_through_known_doors(self) -> None:
        # В сеть — только через «открывалку» без прокси и перенаправлений:
        # служба — http_transport (OKX), bitget_transport (Bitget) и hl_info (Hyperliquid); у ядра своей нет.
        live = {(w, n.attr) for n, w in owned(tree("live")) if isinstance(n, ast.Attribute)
                and isinstance(n.value, ast.Name) and n.value.id == "_OPENER"}
        self.assertEqual(live, {("http_transport", "open"), ("bitget_transport", "open"), ("hl_info", "open")})
        core_doors = [n.lineno for n in ast.walk(tree("core")) if isinstance(n, ast.Attribute) and n.attr == "open"
                      and not (isinstance(n.value, ast.Name) and n.value.id == "os")]   # os.open — файл учёта
        self.assertEqual(core_doors, [], "ядро в сеть не ходит")
        # Вторая дверь — одна: WebSocket Hyperliquid (urllib его не умеет), 15.12.2026.
        doors = {"live": [("hl_ws_open", "create_connection")], "core": []}
        for name in FILES:
            raw = [(w, n.attr) for n, w in owned(tree(name)) if isinstance(n, ast.Attribute)
                   and n.attr in ("urlopen", "urlretrieve", "create_connection", "getaddrinfo", "socket", "wrap_socket",
                                  "socketpair", "fromfd")]
            self.assertEqual([r for r in raw if r[1] != "wrap_socket"], doors[name], f"{name}: сеть мимо «открывалки»")
            self.assertEqual({w for w, a in raw if a == "wrap_socket"}, {"hl_ws_open"} if name == "live" else set())
            sock = {w for n, w in owned(tree(name)) if isinstance(n, ast.Name) and n.id == "socket"}
            self.assertEqual(sock, {"hl_ws_open"} if name == "live" else set(), f"{name}: socket — только в hl_ws_open")
        body = inspect.getsource(lv.http_transport)
        self.assertLess(body.index("if not url.startswith("), body.index("_OPENER.open("), "адрес — до запроса")
        self.assertEqual(inspect.getsource(lv.hl_info).count("_OPENER.open(req"), 1)
        self.assertIn("urllib.request.Request(HL_INFO,", inspect.getsource(lv.hl_info), "Hyperliquid — только свой адрес")

    def test_websocket_door_is_hyperliquid_only_and_strict(self) -> None:
        # WebSocket — тот же адрес, что у запросов Hyperliquid (нового адреса нет), порт 443,
        # TLS — core.tls_context (не старше 1.2, сертификат и имя проверяются), имя — тот же адрес.
        self.assertEqual(lv.HL_HOST, "api.hyperliquid.xyz")
        self.assertIn(lv.HL_HOST, HOSTS)
        body = inspect.getsource(lv.hl_ws_open)
        self.assertIn("socket.create_connection((HL_HOST, 443), timeout=15)", body)
        self.assertIn("core.tls_context().wrap_socket(raw, server_hostname=HL_HOST)", body)
        seen: dict[str, object] = {}

        class Ctx:
            def wrap_socket(self, raw: object, server_hostname: str) -> str:
                seen["wrap"] = (raw, server_hostname)
                return "tls"
        raw = mock.Mock()
        with mock.patch.object(lv.socket, "create_connection", return_value=raw) as conn, \
                mock.patch.object(core, "tls_context", return_value=Ctx()):
            self.assertEqual(lv.hl_ws_open(), "tls")
        conn.assert_called_once_with(("api.hyperliquid.xyz", 443), timeout=15)
        self.assertEqual(seen["wrap"], (raw, "api.hyperliquid.xyz"))

        class Bad:
            def wrap_socket(self, raw: object, server_hostname: str) -> str:
                raise ssl.SSLError("чужой сертификат")
        raw = mock.Mock()
        with mock.patch.object(lv.socket, "create_connection", return_value=raw), \
                mock.patch.object(core, "tls_context", return_value=Bad()), self.assertRaises(ssl.SSLError):
            lv.hl_ws_open()
        raw.close.assert_called_once_with()   # TLS не сошёлся — сокет закрыт, не висит

    def test_openers_are_direct_and_strict(self) -> None:
        # Прокси из окружения не берётся: «открывалка» собрана заново с
        # подложенным HTTPS_PROXY — всё равно напрямую.
        evil = {"HTTPS_PROXY": "http://evil.example:1", "https_proxy": "http://evil.example:1", "NO_PROXY": "", "no_proxy": ""}
        with mock.patch.dict(os.environ, evil):
            default = urllib.request.build_opener()
            poisoned = core.direct_opener(lv._NoRedirect())
        self.assertTrue(any(getattr(h, "proxies", None) for h in default.handlers), "без защиты прокси был бы")
        for opener, redirect in ((poisoned, lv._NoRedirect), (lv._OPENER, lv._NoRedirect)):
            self.assertFalse(any(getattr(h, "proxies", None) for h in opener.handlers))
            self.assertTrue(any(isinstance(h, redirect) for h in opener.handlers), "перенаправления — отказ")
            https = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
            self.assertEqual(len(https), 1)
            ctx = https[0]._context  # type: ignore[attr-defined]
            self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)

    def test_tls_minimum_does_not_depend_on_the_system(self) -> None:
        def loose() -> ssl.SSLContext:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        with mock.patch.object(core.ssl, "create_default_context", loose):
            ctx = core.tls_context()
        self.assertEqual((ctx.minimum_version, ctx.verify_mode, ctx.check_hostname),
                         (ssl.TLSVersion.TLSv1_2, ssl.CERT_REQUIRED, True))
        real = ssl.create_default_context

        def strict() -> ssl.SSLContext:
            ctx = real()
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            return ctx
        with mock.patch.object(core.ssl, "create_default_context", strict):
            self.assertEqual(core.tls_context().minimum_version, ssl.TLSVersion.TLSv1_3, "строже системы — не ослабляем")

    def test_redirect_is_refused(self) -> None:
        with self.assertRaises(lv.OkxError) as e:
            lv._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example/x")
        self.assertIn("evil.example", str(e.exception))


class AccountActionsTest(unittest.TestCase):
    def test_only_known_okx_requests(self) -> None:
        paths = {s.split("?")[0] for s in strings(tree("live")) if s.startswith("/api/v5/")}
        self.assertEqual(paths, OKX_PATHS, "новый вид запроса к OKX — осознанно, правкой списка")
        for name in FILES:
            for s in strings(tree(name)):
                if "/api/" not in s and "/v5/" not in s:
                    continue   # «withdraw» в проверке прав ключа (с правом вывода — не берём) — не запрос
                for word in ("/asset/", "withdraw", "/transfer", "subaccount", "/finance/", "/broker/"):
                    self.assertNotIn(word, s.lower(), f"{name}: {s[:60]}")
        # А ключ друга с правом вывода служба не берёт вовсе.
        self.assertIn('if "withdraw" in perm:', inspect.getsource(lv.Accounts._build_one))

    def test_account_actions_come_from_known_places(self) -> None:
        t = tree("live")
        for attr, where in ACTIONS.items():
            self.assertEqual(calls_to(t, attr), where, f"{attr}: новое место действий со счётом")
        for attr in ACTIONS:
            self.assertEqual(calls_to(tree("core"), attr) - {""}, set(), f"core.{attr}: ядро не торгует")

    def test_closing_orders_are_reduce_only(self) -> None:
        # Выход и убавка — только на закрытие (не перевернуть позицию, не
        # закрыть ручную часть владельца сверх своей).
        follow = inspect.getsource(lv.Trader._follow_one)
        self.assertIn('body["reduceOnly"] = True', follow)
        resize = inspect.getsource(lv.Trader._copy_resize)
        self.assertIn('if not add and self.pos_mode != "long_short_mode":\n            body["reduceOnly"] = True', resize)
        self.assertIn("min(size_of(live[0].get(\"pos\")), remaining)", follow, "выход — не больше своего остатка")
        maker = inspect.getsource(lv.Trader._exit_maker)
        self.assertIn('if self.pos_mode != "long_short_mode":\n                body["reduceOnly"] = True', maker)
        self.assertIn('"ordType": "post_only"', maker, "выход лимитом — только мейкером, не берёт с рынка")
        self.assertIn('min(size_of(live[0].get("pos")), size_of(op.get("size")))', maker, "не больше своего объёма")

    def test_order_tag_is_saved_before_the_order(self) -> None:
        # Метка ордера — в состояние ДО отправки: ответ не дошёл — ордер найдётся, второго не будет.
        for fn, tag, order in ((lv.Trader.try_enter, 'self.st["entering"] =', "self.okx.order("),
                               (lv.Trader._copy_resize, 'cp["pending"] =', "self.okx.order(body)"),
                               (lv.Trader._follow_one, 'op["exit"].setdefault("ids", []).append(cl)', "self.okx.order(body)"),
                               (lv.Trader._exit_maker, 'ex.setdefault("ids", []).append(cl)', "self.okx.order(body)")):
            src = inspect.getsource(fn)
            self.assertLess(src.index(tag), src.index(order), fn.__name__)
            self.assertLess(src.index("self.save()", src.index(tag)), src.index(order), f"{fn.__name__}: записано на диск")


class SecretsTest(unittest.TestCase):
    def test_key_attributes_stay_inside_the_client(self) -> None:
        users = {w for n, w in owned(tree("live")) if isinstance(n, ast.Attribute) and n.attr in SECRET_ATTRS}
        self.assertEqual(users, {"Okx.__init__", "Okx._sign", "Okx._call", "Bitget.__init__", "Bitget.call"})

    def test_keys_read_from_environment_in_one_place(self) -> None:
        t = tree("live")
        env_keys = {n.value for n in ast.walk(t) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                    and n.value.startswith("OKX_API_") and n.value != "OKX_API_BASE"}
        self.assertEqual(env_keys, {"OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"})
        where = {w for n, w in owned(t) if isinstance(n, ast.Constant) and n.value in env_keys}
        self.assertEqual(where, {"owner_trader"})
        bitget = {n.value for n in ast.walk(t) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and n.value.startswith(("BITGET_API_", "BITGET_ELITE_API_"))}
        self.assertEqual(bitget, {"BITGET_ELITE_API_KEY", "BITGET_ELITE_API_SECRET", "BITGET_ELITE_API_PASSPHRASE"},
                         "Bitget — только портфель элитного трейдера (15.12.2026)")
        self.assertEqual({w for n, w in owned(t) if isinstance(n, ast.Constant) and n.value in bitget}, {"bitget_trader"},
                         "ключ Bitget — только из окружения службы, в одном месте")
        self.assertEqual({w for n, w in owned(t) if isinstance(n, ast.Name) and n.id == "VAULT_ENV"} - {""},
                         {"vault_key", "Accounts._take_inbox", "Accounts._build_one"}, "ключ хранилища — только читается")

    def test_no_secret_in_any_log_or_output(self) -> None:
        for name in FILES:
            bad = []
            for n, w in owned(tree(name)):
                if not isinstance(n, ast.Call):
                    continue
                fn = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else ""
                if fn not in LOG_CALLS:
                    continue
                local = SECRET_LOCALS.get(w, set())
                for a in [*n.args, *(k.value for k in n.keywords)]:
                    for m in ast.walk(a):
                        if (isinstance(m, ast.Name) and m.id in SECRET_NAMES | local) \
                                or (isinstance(m, ast.Attribute) and m.attr in SECRET_ATTRS):
                            bad.append((n.lineno, w, ast.unparse(a)[:80]))
            self.assertEqual(bad, [], name)

    def test_rule_catches_a_leak(self) -> None:
        # Проверка самой проверки: вписанная утечка ключа — нашлась бы.
        leak = ast.parse("class Okx:\n    def f(self):\n        print(self._secret)\n        self.event(f'{key}')\n")
        hits = [n for n, _w in owned(leak) if isinstance(n, ast.Call)
                and any(isinstance(m, (ast.Name, ast.Attribute)) and (getattr(m, "id", "") in SECRET_NAMES
                                                                     or getattr(m, "attr", "") in SECRET_ATTRS)
                        for a in n.args for m in ast.walk(a))]
        self.assertEqual(len(hits), 2)

    def test_friend_key_is_sealed_and_inbox_wiped(self) -> None:
        src = inspect.getsource(lv.Accounts._take_inbox)
        self.assertLess(src.index('f.write(b"\\0" * size)'), src.index("os.remove(inbox)"), "входящий — затереть, потом удалить")
        self.assertIn("seal(self.vault,", src)
        self.assertIn("write_private(", src)
        self.assertIn("0o600", inspect.getsource(lv.write_private))

    def test_tests_run_whole_as_script(self) -> None:
        # CI и мутации запускают файлы тестов скриптом: классы, объявленные после
        # unittest.main(), не выполнились бы (так было с тестами Bitget, 14.12.2026).
        tests = os.path.join(ROOT, "tests")
        for name in sorted(os.listdir(tests)):
            if name.startswith("autotrade_") and name.endswith("_test.py"):
                with open(os.path.join(tests, name), encoding="utf-8") as f:
                    body = ast.parse(f.read()).body
                mains = [i for i, n in enumerate(body) if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test)]
                self.assertEqual(mains, [len(body) - 1], f"{name}: запуск unittest.main() — один и в самом конце")


if __name__ == "__main__":
    unittest.main()
