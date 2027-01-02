#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Модуль ws_heads вживую: настоящий libcurl против узлов-обманщиков.

Узел — настоящий сервер WebSocket поверх TLS на 127.0.0.1 со своим
сертификатом (выпускается на время проверки, корень передаётся сборке
проверки через WS_HEADS_TEST_CA — в боте этого пути нет). Каждый узел
ведёт себя по сценарию: честный, отказывает «Too Many Requests», чужая сеть,
молчит, присылает невозможный номер блока, огромное сообщение, закрывает
соединение, чужой сертификат, висит на рукопожатии. Проверяется то, что
видно снаружи: куда и что модуль отправил, какой номер и узел показал
боту, что написал в журнал (и чего не написал — ключа из адреса), как быстро
остановился.

Нужен libcurl с WebSocket (на сервере, Debian 13, — есть; в Ubuntu 24.04 —
нет). Нет — проверка пропускается, а при WS_HEADS_LIVE_REQUIRED=1 (CI) —
проваливается. Другой libcurl: CURL_CONFIG=/путь/curl-config.

    python3 tests/ws_heads_live_test.py
"""
import base64
import hashlib
import json
import os
import re
import resource
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CURL_CONFIG = os.environ.get("CURL_CONFIG", "curl-config")
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
KEY = "SECRETKEY42"  # «ключ» в пути адреса: в журнал попасть не должен


def frame(op: int, data: bytes, fin: bool = True) -> bytes:
    n = len(data)
    head = bytes([(0x80 if fin else 0) | op])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + data


class Conn:
    """Одно соединение клиента: кадры клиента читаются из буфера без
    блокировки, чтобы узел мог одновременно слать блоки."""

    def __init__(self, sock: ssl.SSLSocket) -> None:
        self.s = sock
        self.buf = b""
        self.texts: list[str] = []
        self.pongs: list[bytes] = []
        self.closes: list[bytes] = []   # кадры закрытия от клиента (полезная нагрузка — код)
        self.closed = False

    def handshake(self) -> bool:
        self.s.settimeout(5)
        while b"\r\n\r\n" not in self.buf:
            chunk = self.s.recv(4096)
            if not chunk or len(self.buf) > 16384:
                return False
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        key = next((ln.split(b":", 1)[1].strip() for ln in head.split(b"\r\n") if ln.lower().startswith(b"sec-websocket-key:")), b"")
        acc = base64.b64encode(hashlib.sha1(key + GUID, usedforsecurity=False).digest())  # так требует RFC 6455
        self.s.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
        return True

    def pump(self, wait: float = 0.0) -> None:
        """Прочитать, что пришло (до wait секунд), и разобрать целые кадры."""
        self.s.settimeout(wait if wait > 0 else 0.001)
        try:
            chunk = self.s.recv(65536)
            if not chunk:
                self.closed = True
            self.buf += chunk
        except (TimeoutError, ssl.SSLWantReadError, BlockingIOError):
            pass
        except OSError:
            self.closed = True
        while len(self.buf) >= 2:
            op, ln, off = self.buf[0] & 0x0F, self.buf[1] & 0x7F, 2
            if ln == 126:
                ln, off = struct.unpack(">H", self.buf[2:4])[0], 4
            elif ln == 127:
                ln, off = struct.unpack(">Q", self.buf[2:10])[0], 10
            masked = self.buf[1] & 0x80
            end = off + (4 if masked else 0) + ln
            if len(self.buf) < end:
                return
            mask = self.buf[off:off + 4] if masked else b"\0\0\0\0"
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(self.buf[end - ln:end]))
            self.buf = self.buf[end:]
            if op == 1:
                self.texts.append(data.decode())
            elif op == 10:
                self.pongs.append(data)
            elif op == 8:
                self.closes.append(data)
                self.closed = True

    def send(self, data: bytes) -> bool:
        try:
            self.s.sendall(data)
            return True
        except OSError:
            self.closed = True
            return False

    def text(self, obj: object) -> bool:
        return self.send(frame(1, json.dumps(obj).encode()))

    def requests(self) -> bool:
        """Дождаться двух запросов клиента (сеть и подписка)."""
        until = time.time() + 3
        while len(self.texts) < 2 and time.time() < until and not self.closed:
            self.pump(0.05)
        return len(self.texts) >= 2


def head(sub: str, n: int, ts: float | None = None) -> dict[str, object]:
    return {"jsonrpc": "2.0", "method": "eth_subscription",
            "params": {"subscription": sub, "result": {"number": hex(n), "timestamp": hex(int(ts or time.time())), "hash": "0x" + "ab" * 32}}}


Script = Callable[["Conn", "Node"], None]   # что узел делает с клиентом


class Node:
    """Узел на своём порту; script(conn, node) — что он делает с клиентом."""

    def __init__(self, script: Script, cert: tuple[str, str], tls: bool = True) -> None:
        self.script = script
        self.conns: list[Conn | None] = []
        self.stop = False
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(*cert)
        self.tls = tls
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.url = f"wss://127.0.0.1:{self.port}/ws/{KEY}?token={KEY}"
        self.t = threading.Thread(target=self.serve, daemon=True)
        self.t.start()


    def got(self, i: int) -> Conn:
        """Соединение номер i, дошедшее до WebSocket (не None)."""
        c = self.conns[i]
        if c is None:
            raise AssertionError(f"соединение {i} не дошло до WebSocket")
        return c

    def serve(self) -> None:
        while not self.stop:
            try:
                raw, _ = self.sock.accept()
            except TimeoutError:
                continue
            threading.Thread(target=self.one, args=(raw,), daemon=True).start()

    def one(self, raw: socket.socket) -> None:
        if not self.tls:  # висит: TCP принят, TLS не начинается
            self.conns.append(None)
            while not self.stop:
                time.sleep(0.05)
            raw.close()
            return
        if self.script is no_upgrade:  # TLS принят, на переход к WebSocket — молчание
            try:
                s = self.ctx.wrap_socket(raw, server_side=True)
            except (ssl.SSLError, OSError):
                raw.close()
                return
            self.conns.append(None)
            while not self.stop:
                time.sleep(0.05)
            s.close()
            return
        try:
            s = self.ctx.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError):
            self.conns.append(None)  # клиент не поверил сертификату
            raw.close()
            return
        c = Conn(s)
        self.conns.append(c)
        try:
            if c.handshake():
                self.script(c, self)
        except OSError:
            pass
        finally:
            s.close()

    def close(self) -> None:
        self.stop = True
        self.t.join()
        self.sock.close()


def honest(start: int, sub: str = "0xs1", extras: bool = False, first_pause: float = 0.2) -> Script:
    """Честный узел: ответы в обратном порядке, блок каждые 0,2 с (после
    первого — first_pause)."""
    def run(c: Conn, node: Node) -> None:
        if not c.requests():
            return
        c.text({"jsonrpc": "2.0", "id": 2, "result": sub})
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
        if extras:
            c.send(frame(2, b"\x00\x01binary"))   # двоичное — мимо
            c.send(frame(9, b"hi"))               # PING — libcurl отвечает сам
            c.send(frame(10, b"pong?"))           # PONG без PING — мимо
        i = 0
        while not node.stop and not c.closed:
            msg = json.dumps(head(sub, start + i)).encode()
            if extras and i == 2:  # сообщение из трёх кадров
                a, b = len(msg) // 3, 2 * len(msg) // 3
                ok = c.send(frame(1, msg[:a], fin=False) + frame(0, msg[a:b], fin=False) + frame(0, msg[b:]))
            else:
                ok = c.send(frame(1, msg))
            if not ok:
                return
            i += 1
            c.pump(first_pause if i == 1 else 0.2)
    return run


def refuses(c: Conn, node: Node) -> None:
    if c.requests():
        for i in (1, 2):
            c.text({"jsonrpc": "2.0", "id": i, "error": {"code": -32029, "message": "Too Many Requests\n[ПОДДЕЛКА] строка"}})
        c.pump(1)


def refuses_new_text(c: Conn, node: Node) -> None:
    # Отказ с новым текстом при каждой попытке.
    if c.requests():
        for i in (1, 2):
            c.text({"jsonrpc": "2.0", "id": i, "error": {"code": -32029, "message": f"Too Many Requests #{len(node.conns)}"}})
        c.pump(1)


def wrong_chain(c: Conn, node: Node) -> None:
    if c.requests():
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x1"})
        c.text({"jsonrpc": "2.0", "id": 2, "result": "0xs1"})
        c.pump(1)


def silent(c: Conn, node: Node) -> None:
    while not node.stop and not c.closed:
        c.pump(0.2)


def jumps(c: Conn, node: Node) -> None:
    if not c.requests():
        return
    c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
    c.text({"jsonrpc": "2.0", "id": 2, "result": "0xj"})
    for n in (1000, 1001, 1002, 900_000):
        c.text(head("0xj", n))
        c.pump(0.2)
    c.pump(1)


def too_big(c: Conn, node: Node) -> None:
    if c.requests():
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
        c.text({"jsonrpc": "2.0", "id": 2, "result": "0xb"})
        c.send(frame(1, b'{"x":"' + b"a" * 300_000 + b'"}'))
        c.pump(1)


def closes(c: Conn, node: Node) -> None:
    if c.requests():
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
        c.text({"jsonrpc": "2.0", "id": 2, "result": "0xc"})
        for n in (500, 501):
            c.text(head("0xc", n))
            c.pump(0.2)
        if node.script is closes:
            c.send(frame(8, struct.pack(">H", 1000)))
            c.pump(0.5)
        # drops — тот же узел, но рвёт TCP без кадра закрытия


def floods(c: Conn, node: Node) -> None:
    """Сеть и подписку не подтверждает, шлёт мусор без пауз — сколько влезет."""
    burst = frame(1, b'{"x":1}') * 4000
    while not node.stop and not c.closed:
        c.send(burst)


def noisy(c: Conn, node: Node) -> None:
    """Подтверждает и шлёт настоящие блоки, а между ними — мусор без пауз."""
    if not c.requests():
        return
    c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
    c.text({"jsonrpc": "2.0", "id": 2, "result": "0xn"})
    junk = frame(1, b'{"x":1}') * 2000
    n = 4000
    while not node.stop and not c.closed:
        c.text(head("0xn", n))
        n += 1
        c.send(junk)


def no_upgrade(c: Conn, node: Node) -> None:
    """Сценарий-метка: Node.one сам держит TLS и молчит на переход."""


def single(c: Conn, node: Node) -> None:
    """Один блок — и закрывает: и он должен дойти до бота."""
    if c.requests():
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
        c.text({"jsonrpc": "2.0", "id": 2, "result": "0x1b"})
        c.text(head("0x1b", 400))
        c.pump(0.3)
        c.send(frame(8, struct.pack(">H", 1000)))
        c.pump(0.3)


def fades(c: Conn, node: Node) -> None:
    """Первый раз — три блока и закрытие, дальше — только отказы."""
    if len(node.conns) > 1:
        refuses(c, node)
        return
    if c.requests():
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
        c.text({"jsonrpc": "2.0", "id": 2, "result": "0xf"})
        for n in (300, 301, 302):
            c.text(head("0xf", n))
            c.pump(0.2)
        c.send(frame(8, struct.pack(">H", 1000)))
        c.pump(0.3)


def drops(c: Conn, node: Node) -> None:
    closes(c, node)


def lags(c: Conn, node: Node) -> None:
    if c.requests():
        c.text({"jsonrpc": "2.0", "id": 1, "result": "0x38"})
        c.text({"jsonrpc": "2.0", "id": 2, "result": "0xl"})
        c.text(head("0xl", 700, time.time() - 3600))  # блок часовой давности
        c.pump(1)


def curl_flags() -> list[str] | None:
    """Флаги сборки с libcurl, умеющим WebSocket; None — такого нет."""
    if not shutil.which(CURL_CONFIG):
        return None
    protos = subprocess.run([CURL_CONFIG, "--protocols"], capture_output=True, text=True, check=False).stdout.split()
    if "WSS" not in protos:
        return None
    cflags = subprocess.run([CURL_CONFIG, "--cflags"], capture_output=True, text=True, check=True).stdout.split()
    libs = subprocess.run([CURL_CONFIG, "--libs"], capture_output=True, text=True, check=True).stdout.split()
    prefix = subprocess.run([CURL_CONFIG, "--prefix"], capture_output=True, text=True, check=True).stdout.strip()
    rpath = [f"-Wl,-rpath,{prefix}/lib"] if prefix not in ("/usr", "/usr/local") else []
    return cflags + libs + rpath


class Live(unittest.TestCase):
    tmp = ""
    exe = ""

    @classmethod
    def setUpClass(cls) -> None:
        flags = curl_flags()
        if flags is None:
            if os.environ.get("WS_HEADS_LIVE_REQUIRED"):
                raise RuntimeError("нет libcurl с WebSocket (WSS) — живая проверка обязательна")
            raise unittest.SkipTest("нет libcurl с WebSocket (WSS): CURL_CONFIG=… или Debian 13")
        cls.tmp = tempfile.mkdtemp()
        for name in ("good", "evil"):
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                            "-days", "1", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", f"{cls.tmp}/{name}.key", "-out", f"{cls.tmp}/{name}.crt"],
                           check=True, capture_output=True)
        cls.exe = f"{cls.tmp}/live"
        cxx = os.environ.get("CXX", "g++")
        extra = os.environ.get("WS_HEADS_LIVE_FLAGS", "").split()
        if os.environ.get("SANITIZE"):
            extra += ["-fsanitize=address,undefined", "-fno-sanitize-recover=all", "-g"]
        subprocess.run([cxx, "-std=c++20", "-O0", "-pthread", "-DWS_HEADS_TEST", "-Wall", "-Wextra", "-Werror", "-I", ROOT,
                        *extra, f"{ROOT}/tests/ws_heads_live.cpp", f"{ROOT}/ws_heads.cpp", *flags, "-o", cls.exe],
                       check=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.tmp:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def cert(self, name: str = "good") -> tuple[str, str]:
        return f"{self.tmp}/{name}.crt", f"{self.tmp}/{name}.key"

    def drive(self, urls: str, secs: float, ca: bool = True, idle: bool = True,
              fault: str = "", leave: bool = False) -> tuple[list[tuple[int, int, int, str]], str, int]:
        env = {**os.environ, "WS_HEADS_TEST_CA": self.cert()[0]} if ca else dict(os.environ)
        env.pop("WS_HEADS_TEST_FAULT", None)
        if fault:
            env["WS_HEADS_TEST_FAULT"] = fault
        # Всегда свой список: узлы по умолчанию — в интернете, проверка туда не ходит.
        env["WHALE_WS_URL"] = urls
        if os.environ.get("WS_HEADS_PROFILE_DIR"):  # покрытие: свой файл на каждый запуск
            env["LLVM_PROFILE_FILE"] = os.path.join(os.environ["WS_HEADS_PROFILE_DIR"], "live-%p.profraw")
        cpu0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        wall0 = time.monotonic()
        r = subprocess.run([self.exe, str(secs), *(["exit"] if leave else [])], capture_output=True, text=True, env=env,
                           timeout=secs + 30, check=False)
        wall = time.monotonic() - wall0
        cpu1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        self.assertEqual(r.returncode, 3 if leave else 0, r.stdout + r.stderr)
        # Холостого цикла нет: поток спит в poll, а не крутится (под
        # санитайзерами и покрытием всё медленнее — предел с запасом).
        cpu = (cpu1.ru_utime - cpu0.ru_utime) + (cpu1.ru_stime - cpu0.ru_stime)
        if idle:
            self.assertLess(cpu, 0.35 * wall + 0.3, f"процессор занят {cpu:.2f} с из {wall:.2f} с — холостой цикл")
        rows, stop = [], -1
        for ln in r.stdout.splitlines():
            if ln.startswith("@ "):
                _, ms, ok, num, label = ln.split(" ", 4)
                rows.append((int(ms), int(ok), int(num), label))
            elif ln.startswith("@files "):
                before, after = (int(x) for x in ln.split()[1:])
                self.assertEqual(after, before, "после остановки открытых файлов больше, чем до запуска")
            elif ln.startswith("@stop "):
                stop = int(ln.split()[1])
                self.assertEqual(ln.split()[2], "0", "после остановки узел не может быть живым")
        log = r.stdout + r.stderr
        self.assertNotIn(KEY, log, "ключ из адреса узла попал в журнал")
        if leave:
            self.assertIn("@exit\n", log)
            self.assertNotIn("@files", log)
            self.assertLess(wall, secs + 2, "выход ждал поток дольше ~1 с")
            return rows, log, stop
        self.assertGreaterEqual(stop, 0)
        self.assertLess(stop, 1500, "остановка дольше 1,5 с")
        self.assertIn("@files ", log)
        return rows, log, stop

    def test_refusal_wrong_chain_then_honest(self) -> None:
        nodes = [Node(refuses, self.cert()), Node(wrong_chain, self.cert()), Node(honest(1000, extras=True), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes) + ",ws://127.0.0.1:1/plain", 6)
        finally:
            for n in nodes:
                n.close()
        good = nodes[2]
        # Первый блок сессии — одна строка в журнале: по нему видно, что блоки идут.
        went = re.findall(rf"^\[WS\] 127\.0\.0\.1:{good.port}: блоки идут, лучший № (\d+)$", log, re.M)
        self.assertEqual(len(went), 1, log)
        self.assertGreaterEqual(int(went[0]), 1000)
        self.assertNotIn(f"127.0.0.1:{nodes[0].port}: блоки идут", log)
        self.assertIn("отброшено адресов: 1 ", log)
        self.assertIn("узел отказал — Too Many Requests [ПОДДЕЛКА] строка", log)  # одной строкой
        self.assertNotIn("\n[ПОДДЕЛКА]", log)
        self.assertIn("не та сеть — сеть 1", log)
        # Последний отказ — для /stats: узел, причина, давность.
        self.assertRegex(log, rf"@fail 127\.0\.0\.1:{nodes[1].port}: не та сеть — сеть 1, блоков не было \(\d+ с назад\)\n")
        self.assertEqual(len(nodes[0].conns), 1)
        self.assertEqual(len(nodes[1].conns), 1)
        c = good.got(0)
        self.assertEqual([json.loads(t) for t in c.texts[:2]],
                         [{"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
                          {"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["newHeads"]}])
        self.assertEqual(len(c.texts), 2, "кроме двух запросов модуль ничего не шлёт")
        self.assertIn(b"hi", c.pongs, "на PING нет ответа")
        live = [r for r in rows if r[1]]
        self.assertTrue(live, "модуль так и не поверил честному узлу")
        self.assertTrue(all(r[3] == f"127.0.0.1:{good.port}" for r in live))
        nums = [r[2] for r in rows]
        self.assertEqual(nums, sorted(nums), "номер блока не может убывать")
        self.assertIn(1002, nums, "сообщение из трёх кадров потерялось")
        self.assertGreaterEqual(nums[-1], 1008)
        self.assertEqual(rows[0][3], "—")

    def test_jump_and_lag_are_rejected(self) -> None:
        # Честный узел начинает ниже лучшего известного (1002): такие блоки —
        # знак жизни, но лучший номер не падает.
        nodes = [Node(jumps, self.cert()), Node(lags, self.cert()), Node(honest(1001), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes), 7)
        finally:
            for n in nodes:
                n.close()
        self.assertIn("невозможный номер блока", log)
        self.assertRegex(log, r"узел отстал — на 36\d\d с, блоков не было")   # на сколько — видно в журнале
        # Уходя с узла — кадр закрытия с кодом 1000 (RFC 6455).
        self.assertEqual(nodes[0].got(0).closes, [b"\x03\xe8"])
        self.assertEqual(nodes[1].got(0).closes, [b"\x03\xe8"])
        nums = [r[2] for r in rows]
        self.assertLess(max(nums), 900_000)
        self.assertIn(1002, nums)
        self.assertEqual(nums, sorted(nums), "номер блока не может убывать")
        self.assertGreater(nums[-1], 1003)
        self.assertTrue(rows[-1][1])

    def test_bad_cert_big_message_close(self) -> None:
        nodes = [Node(honest(1), self.cert("evil")), Node(too_big, self.cert()), Node(single, self.cert()),
                 Node(closes, self.cert()), Node(drops, self.cert()), Node(honest(502), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes), 8)
        finally:
            for n in nodes:
                n.close()
        self.assertIn(f"127.0.0.1:{nodes[0].port}: нет соединения", log)
        self.assertEqual(nodes[0].conns, [None], "чужому сертификату поверили")
        self.assertIn("слишком большое сообщение", log)
        for n in nodes[2:5]:  # один блок и закрытие, кадр закрытия, обрыв без кадра
            self.assertIn(f"127.0.0.1:{n.port}: соединение закрыто, блоки были", log)
        self.assertTrue(any(r[2] == 400 for r in rows), "единственный блок сессии не дошёл до бота")
        self.assertTrue(any(r[2] == 501 for r in rows))
        self.assertNotIn("отброшено", log)
        self.assertTrue(rows[-1][1] and rows[-1][2] > 502)

    def test_silent_node_is_left(self) -> None:
        nodes = [Node(silent, self.cert()), Node(honest(10), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes), 9)
        finally:
            for n in nodes:
                n.close()
        self.assertIn("не подтвердил сеть и подписку", log)
        first = next(r[0] for r in rows if r[1])
        self.assertGreater(first, 5000, "молчащего узла ждут HELLO_SEC")
        self.assertTrue(rows[-1][1])

    def test_flood_does_not_hold_the_thread(self) -> None:
        # Узел шлёт мусор без пауз: поток без меры — сразу другой узел (а не
        # через 5 с молчания); разбор при этом идёт порциями.
        nodes = [Node(floods, self.cert()), Node(honest(30), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes), 5, idle=False)
        finally:
            for n in nodes:
                n.close()
        self.assertIn(f"127.0.0.1:{nodes[0].port}: поток без меры", log)
        first = next(r[0] for r in rows if r[1])
        self.assertLess(first, 4000)
        # И остановка посреди потока мусора — не дольше 1,5 с (проверяет drive).
        node = Node(floods, self.cert())
        try:
            self.drive(node.url, 2.5, idle=False)
        finally:
            node.close()

    def test_blocks_with_junk_flood(self) -> None:
        # Узел шлёт настоящие блоки вперемешку с потоком мусора: блоки держали бы
        # сессию, а мусор — ядро процессора. Мера потока — другой узел.
        nodes = [Node(noisy, self.cert()), Node(honest(5000), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes), 5, idle=False)
        finally:
            for n in nodes:
                n.close()
        self.assertRegex(log, rf"127\.0\.0\.1:{nodes[0].port}: поток без меры, блоки были")
        self.assertTrue(rows[-1][1] and rows[-1][3] == f"127.0.0.1:{nodes[1].port}")

    def test_fault_inside_session_does_not_kill(self) -> None:
        # Исключение посреди сессии (в боте — например, нет памяти): бот жив,
        # соединение закрыто (под ASan утечка — провал), «живого узла» нет,
        # через паузу — снова узел. Текст сбоя — одной строкой.
        node = Node(honest(1), self.cert())
        try:
            rows, log, _ = self.drive(node.url, 4.5, fault="session")
        finally:
            node.close()
        # Одной строкой, без перевода строки из текста сбоя; длинный текст —
        # до FAULT_MAX = 300 байт по границе буквы и «…» (49 байт + 125 «я»).
        self.assertRegex(log, "(?m)^\\[WS\\] сбой в сессии: сбой для проверки подделка" + "я" * 125 + "… — дальше по кругу$")
        self.assertNotIn("\nподделка", log)
        self.assertEqual(len(node.conns), 2)
        # Номер блока появился (publish) — и сразу сбой: дальше пауза без
        # «живого узла» до следующей сессии.
        first = next(i for i, r in enumerate(rows) if r[2] > 0)
        back = next(i for i, r in enumerate(rows) if i > first and r[1])
        gap = [r[0] for r in rows[first:back] if not r[1]]
        self.assertTrue(gap, "после сбоя узел остался «живым»")
        # Сбой — неудачная сессия: пауза 2 с (как после отказа), а не 1 с.
        self.assertGreater(gap[-1] - gap[0], 1600)
        self.assertTrue(rows[-1][1])

    def test_thread_start_failure_does_not_kill(self) -> None:
        # Поток не создался: бот жив, номер блока — по HTTP. Следующий запуск
        # (проверка зовёт startWsBsc дважды) — уже удачный.
        node = Node(honest(1), self.cert())
        try:
            rows, log, _ = self.drive(node.url, 2.5, fault="thread")
        finally:
            node.close()
        self.assertRegex(log, "(?m)^\\[WS\\] поток не запущен: не std::exception — номер блока по HTTP$")
        self.assertEqual(log.count("[WS] узлов: 1:"), 2)
        self.assertEqual(len(node.conns), 1)
        self.assertTrue(rows[-1][1])

    def test_upgrade_never_answered(self) -> None:
        # TLS принят, на переход к WebSocket узел молчит: через 10 с — другой узел.
        nodes = [Node(no_upgrade, self.cert()), Node(honest(20), self.cert())]
        try:
            rows, log, _ = self.drive(",".join(n.url for n in nodes), 13)
        finally:
            for n in nodes:
                n.close()
        self.assertEqual(nodes[0].conns, [None])
        self.assertIn(f"127.0.0.1:{nodes[0].port}: нет соединения", log)
        first = next(r[0] for r in rows if r[1])
        self.assertGreater(first, 9500)
        self.assertLess(first, 12500)

    def test_session_outlives_handshake_limit(self) -> None:
        # Предел в 10 с — только на соединение: сессия идёт дальше без обрыва.
        node = Node(honest(1), self.cert())
        try:
            rows, log, _ = self.drive(node.url, 12.5)
        finally:
            node.close()
        self.assertEqual(len(node.conns), 1, "сессию оборвало")
        self.assertEqual(node.got(0).closes, [b"\x03\xe8"], "остановка — без кадра закрытия")
        self.assertTrue(all(r[1] for r in rows if r[0] > 1500))
        self.assertNotIn("соединение закрыто", log)

    def test_stop_while_handshake_hangs(self) -> None:
        node = Node(silent, self.cert(), tls=False)
        try:
            rows, log, stop = self.drive(node.url, 1.5, ca=False)
        finally:
            node.close()
        self.assertEqual(node.conns, [None])
        self.assertFalse(any(r[1] for r in rows))
        self.assertLess(stop, 1500)
        # Соединение прервала остановка бота — это не отказ узла.
        self.assertNotIn("нет соединения", log)
        self.assertIn("@fail \n", log)

    def test_exit_without_stop(self) -> None:
        # std::exit при живом потоке (в боте — не открылась база после запуска
        # слежения): поток останавливается сам, код выхода — заданный, а не
        # падение в std::terminate; соединение закрыто кадром закрытия.
        node = Node(honest(1), self.cert())
        try:
            rows, log, _ = self.drive(node.url, 2, leave=True)
        finally:
            node.close()
        self.assertTrue(rows[-1][1])
        self.assertNotIn("@stop", log)
        self.assertEqual(len(node.conns), 1)
        self.assertIn(b"\x03\xe8", node.got(0).closes)

    def test_failures_back_off(self) -> None:
        # Узел отказывает или не проходит проверку сертификата: повторы — через
        # 2, 4… с, а не каждую секунду (за 4,5 с — не больше трёх попыток).
        for script, cert in ((refuses, "good"), (honest(1), "evil")):
            node = Node(script, self.cert(cert))
            try:
                rows, log, _ = self.drive(node.url, 4.5)
            finally:
                node.close()
            self.assertGreaterEqual(len(node.conns), 2)
            self.assertLessEqual(len(node.conns), 3, f"{len(node.conns)} попыток за 4,5 с")
            # Тот же узел, та же причина — в журнал один раз (дальше — раз в 10 минут с числом).
            why = "узел отказал — Too Many Requests" if script is refuses else "нет соединения — "
            self.assertIn(f"@fail 127.0.0.1:{node.port}: {why}", log)   # последний отказ — для /stats
            lines = [ln for ln in log.splitlines() if ln.startswith(f"[WS] 127.0.0.1:{node.port}: ")]
            self.assertTrue(lines)
            self.assertEqual(len(lines), len(set(lines)), log)
            self.assertFalse(any(r[1] for r in rows))

    def test_many_sessions_keep_no_files(self) -> None:
        # Много сессий подряд (узел закрывает, рвёт TCP, не проходит проверку
        # сертификата): открытые файлы не копятся — каждое соединение
        # закрыто (drive сверяет их число до запуска и после остановки).
        nodes = [Node(closes, self.cert()), Node(drops, self.cert()), Node(honest(1), self.cert("evil"))]
        try:
            self.drive(",".join(n.url for n in nodes), 7)
        finally:
            for n in nodes:
                n.close()
        self.assertGreaterEqual(sum(len(n.conns) for n in nodes), 5)

    def test_setopt_refused_means_no_connection(self) -> None:
        # libcurl не принял настройку (в первой сессии): соединения нет, в
        # журнал и в /stats — причина; следующая сессия — как обычно.
        node = Node(honest(1), self.cert())
        try:
            rows, log, _ = self.drive(node.url, 3.5, fault="setopt")
        finally:
            node.close()
        self.assertIn(f"[WS] 127.0.0.1:{node.port}: libcurl не принял настроек соединения: 1\n", log)
        self.assertEqual(len(node.conns), 1, "с непринятой настройкой соединяться нельзя")
        self.assertIn(f"@fail 127.0.0.1:{node.port}: libcurl не принял настроек соединения: 1 (", log)  # для /stats
        # Это неудачная сессия: один узел — следующая попытка через 2 с, а не через 1.
        first = next(r[0] for r in rows if r[1])
        self.assertGreater(first, 1700)
        self.assertTrue(rows[-1][1])

    def test_first_block_is_logged(self) -> None:
        # Первый блок сессии — строка «блоки идут» с его номером (по журналу
        # видно, что блоки идут); следующие блоки в журнал не пишутся. После
        # первого блока узел молчит 1,5 с — номер в строке однозначен.
        node = Node(honest(5000, first_pause=1.5), self.cert())
        try:
            rows, log, _ = self.drive(node.url, 3)
        finally:
            node.close()
        went = re.findall(rf"^\[WS\] 127\.0\.0\.1:{node.port}: (блоки идут.*)$", log, re.M)
        self.assertEqual(went, ["блоки идут, лучший № 5000"], log)
        self.assertGreater(rows[-1][2], 5000)

    def test_new_text_does_not_flood_log(self) -> None:
        # Узел отказывает каждый раз другими словами: в журнал — одна строка
        # (ключ повтора — узел и вид причины, не текст узла), а последний
        # отказ для /stats — со свежим текстом.
        node = Node(refuses_new_text, self.cert())
        try:
            _, log, _ = self.drive(node.url, 4.5)
        finally:
            node.close()
        self.assertGreaterEqual(len(node.conns), 2)
        lines = [ln for ln in log.splitlines() if ln.startswith(f"[WS] 127.0.0.1:{node.port}: узел отказал")]
        self.assertEqual(lines, [f"[WS] 127.0.0.1:{node.port}: узел отказал — Too Many Requests #1, блоков не было"], log)
        self.assertIn(f"@fail 127.0.0.1:{node.port}: узел отказал — Too Many Requests #{len(node.conns)}, блоков не было", log)
        self.assertEqual(log.count(f"[WS] 127.0.0.1:{node.port}: соединено"), 1)

    def test_backoff_schedule(self) -> None:
        # Два узла, оба отказывают: попытки по кругу через 1, 2, 2, 4 с —
        # за 6,5 с ровно четыре (по две на узел), следующая — около 9-й секунды.
        nodes = [Node(refuses, self.cert()), Node(refuses, self.cert())]
        try:
            self.drive(",".join(n.url for n in nodes), 6.5)
        finally:
            for n in nodes:
                n.close()
        self.assertEqual([len(n.conns) for n in nodes], [2, 2])

    def test_node_gone_means_not_ok(self) -> None:
        # Узел дал блоки и закрылся, дальше отказывает: «живого узла» больше
        # нет сразу, а не через 15 с.
        node = Node(fades, self.cert())
        try:
            rows, log, _ = self.drive(node.url, 3.5)
        finally:
            node.close()
        self.assertTrue(any(r[1] and r[2] == 302 for r in rows))
        gone = next(r[0] for r in rows if r[2] == 302) + 1500
        self.assertTrue(all(r[1] == 0 for r in rows if r[0] > gone), "после закрытия узел всё ещё «живой»")
        self.assertIn("соединение закрыто, блоки были", log)

    def test_disabled_and_bad_lists(self) -> None:
        rows, log, _ = self.drive("", 0.3)
        self.assertIn("выключено (WHALE_WS_URL пуст)", log)
        self.assertIn("@fail \n", log)
        self.assertTrue(rows and all(r[1] == 0 and r[2] == 0 and r[3] == "—" for r in rows))
        rows, log, _ = self.drive("ws://127.0.0.1:1/x, https://h ;wss://bad_host;junk", 0.3)
        self.assertIn("отброшено адресов: 4", log)
        self.assertIn("выключено: в WHALE_WS_URL нет годного адреса", log)
        self.assertTrue(all(r[1] == 0 for r in rows))


if __name__ == "__main__":
    unittest.main(verbosity=2)
