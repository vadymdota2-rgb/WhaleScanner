#!/usr/bin/env python3
"""Ядро копирования спота на BSC (tools/bsccopy_live.py): keccak, secp256k1,
кошелёк из фразы, подпись транзакций, ABI, узлы BSC (HTTP и WebSocket).

Только стандартная библиотека: на сервере с ключом нет чужих пакетов.
Криптография сверена с эталонами (EIP-155, BIP-32/39, адреса) — tests/bsccopy_test.py."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import socket
import ssl
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlsplit

CHAIN_ID = 56

# ── keccak-256 ──────────────────────────────────────────────────────────────
_M64 = (1 << 64) - 1


def _round_constants() -> list[int]:
    out, r = [], 1
    for _ in range(24):
        c = 0
        for j in range(7):
            if r & 1:
                c ^= 1 << ((1 << j) - 1)
            r = (r << 1) ^ (0x171 if r & 0x80 else 0)
        out.append(c)
    return out


_RC = _round_constants()


def _rol(v: int, n: int) -> int:
    return ((v << n) | (v >> (64 - n))) & _M64 if n else v


def _keccak_f(a: list[int]) -> None:
    for rc in _RC:
        c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
        for i in range(25):
            a[i] ^= d[i % 5]
        x, y, cur = 1, 0, a[1]
        for t in range(24):
            x, y = y, (2 * x + 3 * y) % 5
            cur, a[x + 5 * y] = a[x + 5 * y], _rol(cur, ((t + 1) * (t + 2) // 2) % 64)
        for y5 in range(0, 25, 5):
            row = a[y5:y5 + 5]
            for x in range(5):
                a[y5 + x] = row[x] ^ (~row[(x + 1) % 5] & _M64 & row[(x + 2) % 5])
        a[0] ^= rc


def keccak(data: bytes) -> bytes:
    rate = 136
    pad = rate - len(data) % rate
    msg = data + (b"\x81" if pad == 1 else b"\x01" + b"\0" * (pad - 2) + b"\x80")
    st = [0] * 25
    for off in range(0, len(msg), rate):
        for i in range(rate // 8):
            st[i] ^= int.from_bytes(msg[off + 8 * i:off + 8 * i + 8], "little")
        _keccak_f(st)
    return b"".join(v.to_bytes(8, "little") for v in st[:4])


# ── secp256k1 ───────────────────────────────────────────────────────────────
_P = 2**256 - 2**32 - 977
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)
_Point = tuple[int, int] | None


def _add(p: _Point, q: _Point) -> _Point:
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0]:
        if (p[1] + q[1]) % _P == 0:
            return None
        s = 3 * p[0] * p[0] * pow(2 * p[1], -1, _P) % _P
    else:
        s = (q[1] - p[1]) * pow(q[0] - p[0], -1, _P) % _P
    x = (s * s - p[0] - q[0]) % _P
    return x, (s * (p[0] - x) - p[1]) % _P


def _mul(k: int, p: _Point = _G) -> tuple[int, int]:
    out: _Point = None
    while k:
        if k & 1:
            out = _add(out, p)
        p = _add(p, p)
        k >>= 1
    if out is None:
        raise ValueError("точка на бесконечности")
    return out


class Key:
    """Приватный ключ. Наружу — только адрес и подпись: repr и pickle ключ не показывают."""

    __slots__ = ("_d", "address")

    def __init__(self, secret: bytes) -> None:
        d = int.from_bytes(secret, "big")
        if len(secret) != 32 or not 0 < d < N:
            raise ValueError("это не приватный ключ")
        self._d = d
        x, y = _mul(d)
        self.address = "0x" + keccak(x.to_bytes(32, "big") + y.to_bytes(32, "big"))[12:].hex()

    def __repr__(self) -> str:
        return f"Key({self.address})"

    def __reduce__(self) -> Any:
        raise TypeError("ключ не сохраняется")

    def sign(self, digest: bytes) -> tuple[int, int, int]:
        """(r, s, чётность): RFC 6979 (без случайных чисел), s — в нижней половине."""
        z = int.from_bytes(digest, "big") % N
        seed = self._d.to_bytes(32, "big") + z.to_bytes(32, "big")
        k, v = b"\0" * 32, b"\1" * 32
        for sep in (b"\0", b"\1"):
            k = hmac.digest(k, v + sep + seed, "sha256")
            v = hmac.digest(k, v, "sha256")
        while True:
            v = hmac.digest(k, v, "sha256")
            n = int.from_bytes(v, "big")
            if 0 < n < N:
                x, y = _mul(n)
                r = x % N
                s = pow(n, -1, N) * (z + r * self._d) % N
                if r and s and x < N:
                    odd = y & 1
                    return (r, N - s, odd ^ 1) if s > N // 2 else (r, s, odd)
            k = hmac.digest(k, v + b"\0", "sha256")
            v = hmac.digest(k, v, "sha256")


def key_from_phrase(phrase: str, path: Sequence[int] = (44 + 2**31, 60 + 2**31, 2**31, 0, 0)) -> bytes:
    """Фраза → приватный ключ первого адреса EVM (m/44'/60'/0'/0/0 — как в Trust Wallet)."""
    words = unicodedata.normalize("NFKD", phrase).lower().split()
    if len(words) not in (12, 15, 18, 21, 24):
        raise ValueError(f"слов {len(words)}, а должно быть 12 или 24")
    seed = hashlib.pbkdf2_hmac("sha512", " ".join(words).encode(), b"mnemonic", 2048)
    return hd_key(seed, path)


def hd_key(seed: bytes, path: Sequence[int]) -> bytes:
    """BIP-32: ключ по пути."""
    h = hmac.digest(b"Bitcoin seed", seed, "sha512")
    k, chain = int.from_bytes(h[:32], "big"), h[32:]
    for i in path:
        if i >= 2**31:
            data = b"\0" + k.to_bytes(32, "big")
        else:
            x, y = _mul(k)
            data = bytes([2 + (y & 1)]) + x.to_bytes(32, "big")
        h = hmac.digest(chain, data + i.to_bytes(4, "big"), "sha512")
        k, chain = (int.from_bytes(h[:32], "big") + k) % N, h[32:]
    return k.to_bytes(32, "big")


# ── транзакция ──────────────────────────────────────────────────────────────
def _rlp(v: Any) -> bytes:
    if isinstance(v, int):
        v = v.to_bytes((v.bit_length() + 7) // 8, "big")
    if isinstance(v, bytes):
        if len(v) == 1 and v[0] < 0x80:
            return v
        body, base = v, 0x80
    else:
        body, base = b"".join(_rlp(x) for x in v), 0xC0
    if len(body) < 56:
        return bytes([base + len(body)]) + body
    n = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([base + 55 + len(n)]) + n + body


def sign_tx(key: Key, *, nonce: int, gas_price: int, gas: int, to: str, value: int, data: str,
            chain_id: int = CHAIN_ID) -> tuple[str, str]:
    """Подписанная транзакция (EIP-155) → (сырая, хеш)."""
    f = [nonce, gas_price, gas, bytes.fromhex(to[2:]), value, bytes.fromhex(data[2:])]
    r, s, odd = key.sign(keccak(_rlp([*f, chain_id, 0, 0])))
    raw = _rlp([*f, chain_id * 2 + 35 + odd, r, s])
    return "0x" + raw.hex(), "0x" + keccak(raw).hex()


# ── ABI ─────────────────────────────────────────────────────────────────────
def selector(sig: str) -> str:
    return keccak(sig.encode())[:4].hex()


def word(v: int | str) -> str:
    n = int(v, 16) if isinstance(v, str) else v
    if not 0 <= n < 1 << 256:
        raise ValueError("число не помещается в слово ABI")
    return n.to_bytes(32, "big").hex()


def abi_bytes(h: str) -> str:
    """bytes: длина и данные, добитые до слова."""
    return word(len(h) // 2) + h + "0" * (-len(h) % 64)


def call_data(sig: str, *words: int | str) -> str:
    return "0x" + selector(sig) + "".join(word(x) for x in words)


# ── узлы BSC ────────────────────────────────────────────────────────────────
class RpcError(Exception):
    """Узел не ответил или отказал — можно спросить другой."""


class RpcRevert(Exception):
    """Контракт отказал (revert) — другой узел скажет то же."""


MAX_REPLY = 32 << 20
# Ответ не той формы: виноват узел, а не служба — спросить другой.
ODD = (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError)


def _dial(url: str, timeout: float) -> http.client.HTTPConnection:
    u = urlsplit(url)
    if u.scheme == "https":
        return http.client.HTTPSConnection(u.hostname or "", u.port or 443, timeout=timeout,
                                           context=ssl.create_default_context())
    if u.hostname not in ("127.0.0.1", "localhost"):
        raise RpcError("узел без https")
    return http.client.HTTPConnection(u.hostname or "", u.port or 80, timeout=timeout)


class Rpc:
    """Несколько узлов по очереди. Соединения не закрываются (важны доли секунды);
    отказавший узел отдыхает REST_SEC. Лимиты не обходятся: отказ — другой узел."""

    REST_SEC = 20.0

    def __init__(self, urls: Sequence[str], timeout: float = 5.0,
                 dial: Callable[[str, float], http.client.HTTPConnection] = _dial,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.urls, self.timeout, self.dial, self.clock = list(urls), timeout, dial, clock
        self._conn = threading.local()
        self._rest: dict[str, float] = {}

    def _post(self, url: str, body: bytes) -> Any:
        conns: dict[str, http.client.HTTPConnection] = self._conn.__dict__.setdefault("c", {})
        u = urlsplit(url)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        while True:
            c = conns.pop(url, None)
            fresh = c is None
            c = c or self.dial(url, self.timeout)
            try:
                c.request("POST", path, body, {"Content-Type": "application/json", "User-Agent": "bsc-copy/1"})
                out = json.loads(self._read(c.getresponse()))
            except RpcError:
                c.close()
                raise
            except (OSError, http.client.HTTPException, ValueError, RecursionError) as e:
                c.close()
                if fresh:   # старое соединение узел мог закрыть сам — один раз заново
                    raise RpcError(f"{u.hostname}: {type(e).__name__}") from None
                continue
            conns[url] = c
            return out

    def _read(self, r: http.client.HTTPResponse) -> bytes:
        """Тело ответа со сроком на всё: узел, цедящий по байту, службу не держит."""
        end, raw = time.monotonic() + 3 * self.timeout, bytearray()
        while x := r.read1(1 << 16):
            raw += x
            if len(raw) > MAX_REPLY or time.monotonic() > end:
                raise RpcError("ответ слишком большой или долгий")
        return bytes(raw)

    @staticmethod
    def _unwrap(r: Any) -> Any:
        if not isinstance(r, dict):
            raise RpcError("ответ не по правилам")
        if r.get("error") is not None:
            e = r["error"]
            msg = str(e.get("message", e) if isinstance(e, dict) else e)[:200]
            if "revert" in msg.lower() or (isinstance(e, dict) and e.get("code") == 3):
                raise RpcRevert(msg)
            raise RpcError(msg)
        if "result" not in r:
            raise RpcError("ответ без result")
        return r["result"]

    def at(self, url: str, method: str, params: list[Any]) -> Any:
        return self._unwrap(self._post(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                        "params": params}).encode()))

    def order(self) -> list[str]:
        now = self.clock()
        return sorted(self.urls, key=lambda u: self._rest.get(u, 0.0) > now)

    def any(self, ask: Callable[[str], Any]) -> Any:
        """Первый узел, который ответил."""
        return self.any_of(self.order(), ask)

    def any_of(self, urls: Sequence[str], ask: Callable[[str], Any]) -> Any:
        err = "узлов нет"
        for url in urls:
            try:
                return ask(url)
            except RpcError as e:
                err = str(e)
            except ODD as e:
                err = f"{urlsplit(url).hostname}: ответ не по правилам ({type(e).__name__})"
            self.tired(url)
        raise RpcError(err)

    def tired(self, url: str) -> None:
        """Отказавший узел — в конец очереди на REST_SEC."""
        self._rest[url] = self.clock() + self.REST_SEC

    def call(self, method: str, params: list[Any]) -> Any:
        return self.any(lambda u: self.at(u, method, params))

    def many_at(self, url: str, calls: Sequence[tuple[str, list[Any]]]) -> list[Any]:
        """Пачка одним запросом; ответ на каждый — значение или RpcRevert.
        Отказ узла хотя бы по одному — отказ всей пачки."""
        r = self._post(url, json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p}
                                        for i, (m, p) in enumerate(calls)]).encode())
        if not isinstance(r, list):
            self._unwrap(r)
            raise RpcError("узел не принимает пачки")
        by = {x.get("id"): x for x in r if isinstance(x, dict)}
        out: list[Any] = []
        for i in range(len(calls)):
            try:
                out.append(self._unwrap(by.get(i)))
            except RpcRevert as e:
                out.append(e)
        return out

    def many(self, calls: Sequence[tuple[str, list[Any]]]) -> list[Any]:
        got: list[Any] = self.any(lambda u: self.many_at(u, calls))
        return got


# ── WebSocket: звонок «в кошельке движение» ─────────────────────────────────
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ws_dial(url: str) -> Any:
    u = urlsplit(url)
    raw = socket.create_connection((u.hostname or "", u.port or 443), timeout=10)
    try:
        return ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
    except Exception:
        raw.close()
        raise


class Ws:
    """Минимальный клиент RFC 6455: текст туда, текст обратно, ping."""

    def __init__(self, url: str, dial: Callable[[str], Any] = ws_dial) -> None:
        self.sock = dial(url)
        self.buf = bytearray()
        self.part = bytearray()
        u = urlsplit(url)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            self._more()
            if len(self.buf) > 1 << 16:
                raise OSError("рукопожатие WebSocket слишком длинное")
        head, _, rest = bytes(self.buf).partition(b"\r\n\r\n")
        self.buf = bytearray(rest)
        want = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode(), usedforsecurity=False).digest())
        if b" 101 " not in head.split(b"\r\n")[0] or want not in head:
            raise OSError("узел не открыл WebSocket")

    def _more(self) -> None:
        d = self.sock.recv(1 << 16)
        if not d:
            raise OSError("связь закрыта")
        self.buf += d

    def send(self, d: bytes, op: int = 1) -> None:
        mask = os.urandom(4)
        n = len(d)
        size = bytes([0x80 | n]) if n < 126 else bytes([0xFE]) + n.to_bytes(2, "big")
        self.sock.sendall(bytes([0x80 | op]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(d)))

    def _frame(self) -> tuple[int, bool, bytes] | None:
        b = self.buf
        if len(b) < 2:
            return None
        n, at = b[1] & 0x7F, 2
        if n >= 126:
            at = 4 if n == 126 else 10
            if len(b) < at:
                return None
            n = int.from_bytes(b[2:at], "big")
        if n > MAX_REPLY or b[1] & 0x80:
            raise OSError("кадр WebSocket не по правилам")
        if len(b) < at + n:
            return None
        out = b[0] & 15, bool(b[0] & 0x80), bytes(b[at:at + n])
        del b[:at + n]
        return out

    def recv(self, timeout: float) -> str | None:
        """Сообщение; "" — служебный кадр (узел жив); None — тишина дольше timeout."""
        self.sock.settimeout(timeout)
        while True:
            f = self._frame()
            if f is None:
                try:
                    self._more()
                except TimeoutError:
                    return None
                continue
            op, last, data = f
            if op == 8:
                raise OSError("узел закрыл WebSocket")
            if op == 9:
                self.send(data, 10)
            if op >= 8:
                return ""
            self.part += data
            if len(self.part) > MAX_REPLY:
                raise OSError("сообщение WebSocket без конца")
            if last:
                text = self.part.decode()
                self.part = bytearray()
                return text

    def close(self) -> None:
        self.sock.close()
