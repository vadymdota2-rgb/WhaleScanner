#!/usr/bin/env python3
"""Копирование спотовых покупок кошельков на BSC DEX — реальные деньги.

Отдельная служба (deploy/whale-bsccopy.service): свой пользователь, своя база,
свой кошелёк. С автоторговлей OKX/Bitget и ботом ничего общего нет.
Устройство, настройки и команды — docs/bsccopy.md.

Правила владельца 27.12.2026 — в коде с пометкой «правило N»:
 1 кошельки добавляются вручную        2 купил новую монету — покупаем на 5 $
 3 продал любую часть — продаём всё    4 дальнейшие его продажи не важны
 5 купил снова после закрытия — новая сделка
 6 не продаёт — держим, выхода по времени нет
 7 нет денег — не покупаем и ждём      8 цена — любая в пределах разумного
 9 только спот, только BSC DEX
Уточнение владельца 27.12.2026: «Полное зеркало по 5 долларов на монету пока есть
деньги без никаких правил», единственное — ушло выше на 30 % — не покупаем.
Поэтому налог и непродаваемость монеты только пишутся в журнал."""
from __future__ import annotations

import contextlib
import fnmatch
import getpass
import glob
import json
import os
import pwd
import queue
import re
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bsccopy_core as core
from bsccopy_core import Key, Rpc, RpcError, RpcRevert, abi_bytes, call_data, word

WEI = 10**18
Z = "0x" + "0" * 40
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
USDT = "0x55d398326f99059ff775485246999027b3197955"
USDC = "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"
USD1 = "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d"
USDS = (USDT, USDC, USD1)            # стейблы BSC, у всех 18 знаков
# Деньги, а не «монета»: их покупка — не сделка, ими платят.
BASE = {WBNB, *USDS, "0xe9e7cea3dedca5984780bafc599bd69add087d56", "0xc5f0f7b66764f6ec8c8dff7ba683102295e16409",
        "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c", "0x2170ed0880ac9a755fd29b2688956bd959f933f8"}
# Flap Portal (кривая) — docs.flap.sh → Deployed Contract Addresses, BNB Chain, v5.29.1; сверено в сети 27.12.2026:
# сам ведёт и монеты на кривой, и вышедшие на DEX, берёт и отдаёт BNB.
PORTAL = "0xe2ce6ab80874fa9fa2aae65d277dd6b8e65c9de0"
# four.meme (просьба владельца 29.12.2026: «Добавь пусть будет»): кривая и её помощник — он сам меняет BNB на монету,
# за которую кривая продаёт. Сверено 29.12.2026 в сети на 5 монетах (eth_simulateV1): покупка, продажа, минимумы.
FOUR = "0x5c952063c7fc8610ffdb798152d69f0b9550762b"
FOUR_HELP = "0xf251f83e40a78868fcfa3fa4599dad6494e46034"
V2_ROUTER = "0x10ed43c718714eb63d5aa57b78b54704e256024e"      # PancakeSwap Router v2
SMART_ROUTER = "0x13f4ea83d0bd40e75c8222255bc855a974568dd4"   # PancakeSwap SmartRouter (v3)
# Редкая пара (монету продают не за BNB и не за доллар): цепочка обменов одной транзакцией
# через открытый контракт 0x Settler. Шаги составляем мы сами, чужого сервера нет.
SETTLER = "0x3e62e6b1d3f22408f24f052b5451cdaee061badc"        # версия закреплена: новую — только вместе с проверкой
HOLDER = "0x0000000000001ff3684f28c67538d4d072c22734"         # 0x AllowanceHolder: берёт монету, только когда зовём его мы
UNI_ROUTER = "0xb971ef87ede563556b2ed4b1c0b0019111dd85d2"     # Uniswap SwapRouter02
ETH = "0x" + "e" * 40                                         # так Settler называет BNB
MULTICALL = "0xca11bde05977b3631167028862be2a173976ca11"      # Multicall3: getEthBalance

T_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def topic(sig: str) -> str:
    return "0x" + core.keccak(sig.encode()).hex()


# Виды пулов, через которые идёт цепочка обменов редкой пары (via).
T_V2 = topic("Swap(address,uint256,uint256,uint256,uint256,address)")                  # v2 и кривая Flap
T_UNI3 = topic("Swap(address,address,int256,int256,uint160,uint128,int24)")
T_PCS3 = topic("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)")

T_SOLD = topic("TokenSold(uint256,address,address,uint256,uint256,uint256,uint256)")   # Flap Portal
T_FOUR = topic("TokenSale(address,address,uint256,uint256,uint256,uint256,uint256,uint256)")
SOLD = {(T_SOLD, PORTAL), (T_FOUR, FOUR)}
T_TRADE = {                                                                            # обмен в пуле DEX
    T_V2, T_UNI3, T_PCS3,
    topic("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)"),         # Uniswap v4
    topic("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24,uint16)"),  # Pancake Infinity
    topic("Withdrawal(address,uint256)"),                                              # WBNB → BNB
}

# Узлы. Опрос и симуляция — не те адреса, что в списке бота (chains.cpp), чтобы не
# занимать его лимиты; zan и pocket помнят старые блоки (dataseed — около минуты).
# sequence.app — только догнать большой пропуск после простоя.
SIM_URLS = ("https://bsc-dataseed2.bnbchain.org", "https://bsc-dataseed1.ninicoin.io",
            "https://bsc-dataseed2.defibit.io", "https://api.zan.top/bsc-mainnet", "https://bsc.api.pocket.network")
LOG_URLS = {"https://bsc-mainnet.gateway.tatum.io": 100, "https://public-bsc-mainnet.fastnode.io": 100,
            "https://bsc.drpc.org": 100}
FAR_URLS = {"https://nodes.sequence.app/bsc": 5000, "https://bsc-mainnet.gateway.tatum.io": 100}
WS_URLS = ("wss://bsc-rpc.publicnode.com", "wss://bsc.drpc.org")
SEND_URLS = ("https://bscrpc.pancakeswap.finance",)          # MEV Guard PancakeSwap: мимо общей очереди

# Настройки: значение по умолчанию, от, до, что это.
SETTINGS: dict[str, tuple[Any, Any, Any, str]] = {
    "enabled": (False, None, None, "покупать новые монеты (start/stop); продажи идут всегда"),
    "amount_usd": (5.0, 1.0, 50.0, "сколько долларов на монету — правило 2"),
    "max_above_pct": (30.0, 0.0, 1000.0, "не входить, если цена выше его цены на столько %; 0 — не проверять"),
    # Техника.
    "max_age_sec": (600, 5, 3600, "сигнал старше — не покупаем"),
    "buy_slippage_pct": (10.0, 0.5, 50.0, "проскальзывание покупки"),
    "reserve_bnb": (0.005, 0.0005, 1.0, "BNB, которые не тратятся на покупки: комиссия продаж"),
    "gas_gwei": (0.125, 0.05, 5.0, "цена газа"),
}
BUYING, OPEN, SELLING, CLOSED, SKIPPED = "BUYING", "OPEN", "SELLING", "CLOSED", "SKIPPED"
LIVE = (BUYING, OPEN, SELLING)

POLL_SEC, WATCH_SEC, MARK_SEC, MOVED_SEC = 5.0, 20.0, 20.0, 5.0
RESEND_SEC, REPLACE_SEC, LOST_CHECKS = 3.0, 15.0, 8
GUARD_SEC = 10.0           # правило владельца 29.12.2026: «10 секунд пусть пробует» — столько продажа идёт только через защищённый узел
GAS_MAX_GWEI = 5.0
GAS_ROOM = 3               # во столько раз больше газа, чем взяла проба: монета с налогом иногда распродаёт его
                           # внутри чужой сделки (28.12.2026: проба 352 тысячи, понадобилось 643). Неистраченное не платится
GAS_LIMIT = 16_000_000      # больше газа в одну транзакцию BSC не берёт (EIP-7825: 2^24)
APPROVES = 3                # разрешений на сделку: дальше верим пробной продаже, а не allowance()
CONFIRM = 2                 # блоков поверх нашей транзакции: блок без них сеть ещё может отбросить
HIST_SEC = 120              # столько ждём остатки прошлого блока, потом считаем по нынешним
OVERLAP = 20               # блоков назад при каждом опросе: узел мог отдать блок без журнала
TAX_NOTE = 10.0             # налог с комиссией на сторону, %, о котором пишем в журнал
PANEL_SETS = ("amount_usd", "max_above_pct")   # что меняет закрытая вкладка; остальное — только на сервере
WAIT_BEST = 6              # попыток продажи (2+4+8+16+16+16 с), пока ждём свой путь вместо почти пустого пула
# Беда с одной монетой или транзакцией, даже непредвиденная, не останавливает остальные.
TROUBLE = (RpcError, RpcRevert, ArithmeticError, *core.ODD)
DUST = 100                 # остаток меньше 1/100 — пыль

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS leaders(addr TEXT PRIMARY KEY, active INTEGER NOT NULL, added INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS seen(leader TEXT, tx TEXT, block INTEGER NOT NULL, idx INTEGER NOT NULL,
  done INTEGER NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(leader, tx));
CREATE INDEX IF NOT EXISTS seen_new ON seen(done, block, idx);
CREATE TABLE IF NOT EXISTS events(leader TEXT, token TEXT, tx TEXT, kind TEXT NOT NULL, block INTEGER NOT NULL,
  idx INTEGER NOT NULL, ts INTEGER NOT NULL, PRIMARY KEY(leader, token, tx));
CREATE TABLE IF NOT EXISTS deals(id INTEGER PRIMARY KEY, leader TEXT NOT NULL, token TEXT NOT NULL,
  state TEXT NOT NULL, sig_tx TEXT NOT NULL, sig_block INTEGER NOT NULL, sig_ts INTEGER NOT NULL,
  rate REAL, qty TEXT NOT NULL DEFAULT '0', full TEXT NOT NULL DEFAULT '0', route TEXT, reason TEXT NOT NULL DEFAULT '',
  cost_usd REAL NOT NULL DEFAULT 0, got_usd REAL NOT NULL DEFAULT 0, mark_usd REAL NOT NULL DEFAULT 0,
  bought INTEGER, closed INTEGER, tries INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0,
  his_bal TEXT, his_block INTEGER, drops INTEGER NOT NULL DEFAULT 0, approved INTEGER NOT NULL DEFAULT 0, moved INTEGER NOT NULL DEFAULT 0,
  UNIQUE(leader, token, sig_tx));
CREATE TABLE IF NOT EXISTS txs(id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, deal INTEGER NOT NULL, kind TEXT NOT NULL,
  nonce INTEGER NOT NULL, dst TEXT NOT NULL, data TEXT NOT NULL, value TEXT NOT NULL, gas INTEGER NOT NULL,
  gas_price INTEGER NOT NULL, pre_qty TEXT NOT NULL, bnb_usd REAL NOT NULL, state TEXT NOT NULL,
  hashes TEXT NOT NULL, raws TEXT NOT NULL, sent REAL NOT NULL, first REAL NOT NULL, checks INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS one_in_flight ON txs(state) WHERE state='pending';
"""


def log(s: str) -> None:
    print(f"[BSC-COPY] {s}", flush=True)


def is_addr(s: str) -> bool:
    return re.fullmatch(r"0x[0-9a-f]{40}", s) is not None


def short(a: str) -> str:
    return a[:8] + "…" + a[-4:]


# ── база ────────────────────────────────────────────────────────────────────
class Store:
    """Своя база SQLite. Всё, что решено, записано до того, как сделано."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def q(self, sql: str, *a: Any) -> list[sqlite3.Row]:
        return self.db.execute(sql, a).fetchall()

    def one(self, sql: str, *a: Any) -> Any:
        r = self.db.execute(sql, a).fetchone()
        return r[0] if r else None

    @contextlib.contextmanager
    def tx(self) -> Any:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def meta(self, k: str) -> str | None:
        v: str | None = self.one("SELECT v FROM meta WHERE k=?", k)
        return v

    def own(self) -> set[str]:
        """Адреса всех своих кошельков (базы соседних служб — только чтение): копировать самих себя нельзя."""
        out = {self.meta("me")}
        for p in glob.glob(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(self.path))), "whale-bsccopy*", "bsccopy.db")):
            for how in ("mode=ro", "immutable=1"):       # второе — сосед остановлен: из песочницы иначе не прочесть
                with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(f"file:{p}?{how}", uri=True, timeout=1)) as db:
                    out |= {r[0] for r in db.execute("SELECT v FROM meta WHERE k='me'")}
        return {x for x in out if x}

    def put(self, k: str, v: object) -> None:
        self.db.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    def get(self, name: str) -> Any:
        v = self.meta("set:" + name)
        return SETTINGS[name][0] if v is None else json.loads(v)

    def set(self, name: str, raw: str) -> Any:
        """Настройка из строки; чужое имя или значение вне пределов — ValueError."""
        if name not in SETTINGS:
            raise ValueError(f"нет такой настройки: {name}")
        default, lo, hi, _ = SETTINGS[name]
        v: Any
        if isinstance(default, bool):
            if raw not in ("0", "1"):
                raise ValueError("нужно 0 или 1")
            v = raw == "1"
        else:
            v = type(default)(raw)
            if not lo <= v <= hi:      # nan сюда тоже не проходит
                raise ValueError(f"нужно от {lo} до {hi}")
        self.put("set:" + name, json.dumps(v))
        return v

    def deal(self, i: int, **kv: Any) -> None:
        self.db.execute("UPDATE deals SET " + ",".join(k + "=?" for k in kv) + " WHERE id=?", (*kv.values(), i))  # noqa: S608 — имена полей из кода

    def leaders(self) -> list[str]:
        """За кем следим: активные и те, по чьим сделкам у нас ещё есть монеты."""
        return [r[0] for r in self.q("SELECT addr FROM leaders WHERE active=1 UNION "
                                     "SELECT leader FROM deals WHERE state IN ('BUYING','OPEN','SELLING')")]


# ── разбор его транзакции ───────────────────────────────────────────────────
def net_moves(receipt: dict[str, Any], who: str) -> dict[str, int]:
    """Монета → сколько пришло (+) или ушло (−) у who за транзакцию."""
    net: dict[str, int] = {}
    for lg in receipt["logs"]:
        t = lg["topics"]
        if len(t) == 3 and t[0] == T_TRANSFER and len(lg["data"]) == 66:
            v, a = int(lg["data"], 16), lg["address"].lower()
            net[a] = net.get(a, 0) + v * (("0x" + t[2][-40:] == who) - ("0x" + t[1][-40:] == who))
    return {a: v for a, v in net.items() if v}


def biggest(receipt: dict[str, Any], token: str) -> int:
    """Самый большой перевод монеты в транзакции."""
    return max(int(lg["data"], 16) for lg in receipt["logs"]
               if lg["address"].lower() == token and lg["topics"][:1] == [T_TRANSFER] and len(lg["data"]) == 66)


def is_trade(tx: dict[str, Any], receipt: dict[str, Any], token: str, who: str) -> bool:
    """Обмен, а не перевод: вызван не сам токен (transfer монеты с налогом тоже
    задевает пул — её же налог продаётся), и в журнале — обмен в пуле, продажа
    через Portal или four.meme, или деньги, пришедшие кошельку."""
    if (tx["to"] or "").lower() == token:
        return False
    if any(v > 0 for a, v in net_moves(receipt, who).items() if a in BASE):
        return True
    for lg in receipt["logs"]:
        if lg["topics"] and lg["topics"][0] in T_TRADE:
            return True
        if lg["topics"] and (lg["topics"][0], lg["address"].lower()) in SOLD:
            return True
    return False


def classify(tx: dict[str, Any], receipt: dict[str, Any], who: str, bnb_usd: Callable[[], float]) -> list[dict[str, Any]]:
    """События кошелька who: buy (монет за 1 BNB — rate), sell, transfer.
    Покупка — только им самим подписанная и оплаченная: чужие рассылки токенов — не покупка."""
    if receipt["status"] != "0x1":
        return []
    net, own = net_moves(receipt, who), tx["from"].lower() == who
    paid = int(tx["value"], 16) if own else 0
    out: list[dict[str, Any]] = []
    coins = [a for a in net if a not in BASE]
    named = [a for a in coins if a[2:] in str(tx.get("input")).lower()] or coins
    for a in coins:
        v = net[a]
        if v > 0 and (a not in named or v * DUST < biggest(receipt, a)):
            continue                   # не покупка: награда монеты за чужой обмен или сдача от промежуточной монеты
        if v < 0:
            out.append({"token": a, "kind": "sell" if is_trade(tx, receipt, a, who) else "transfer", "rate": None})
        elif own and (paid or any(x < 0 for x in net.values())) and (tx["to"] or "").lower() != a:
            bnb = paid - net.get(WBNB, 0)
            usd = -sum(net.get(u, 0) for u in USDS)
            if usd > 0:
                bnb += int(usd / bnb_usd())
            out.append({"token": a, "kind": "buy", "got": v, "rate": v / bnb if bnb > 0 else None})
    return sorted(out, key=lambda e: e["kind"] == "buy")    # обмен монеты на монету: сначала продажа


# ── маршруты: Portal, four.meme, PancakeSwap v2 и v3 ───────────────────────────────────
Route = dict[str, Any]
NEVER = 2**40
MAX_HOPS = 3                # обменов в цепочке редкой пары после BNB или доллара
V3_POOLS = [("pcs3", f) for f in (100, 500, 2500, 10000)] + [("uni3", f) for f in (100, 500, 3000, 10000)]
START: dict[str, list[tuple[str, str, str, int]]] = {       # чем начинается цепочка: наши BNB → монета из BASE
    WBNB: [], USDT: [("pcs3", WBNB, USDT, 100)], **{u: [("v2", WBNB, u, 0)] for u in USDS if u != USDT}}


def routes(token: str) -> list[list[Route]]:
    """Группы маршрутов: вторая — если в первой ничего не вышло."""
    r: list[Route] = [{"k": "v2", "path": [WBNB, token]}]
    r += [{"k": "v2", "path": [WBNB, u, token]} for u in USDS]
    for fee in (100, 500, 2500, 10000):
        r += [{"k": "v3", "path": [WBNB, token], "fees": [fee]}, {"k": "v3", "path": [WBNB, USDT, token], "fees": [100, fee]}]
    return [[{"k": "portal"}, {"k": "four"}, {"k": "fourx"}], r]


def via(hops: Sequence[Sequence[Any]]) -> Route:
    """Редкая пара: цепочка обменов [где, что, на что, комиссия пула] от WBNB до монеты."""
    return {"k": "via", "hops": [list(h) for h in hops]}


def chains(token: str, edges: Sequence[tuple[str, str, str, int]]) -> list[list[Route]]:
    """Цепочки через редкую монету, группами: сначала — его же путь по пулам его транзакции
    (edges), потом — обычные пулы v3 той монеты, в паре с которой торгуется наша."""
    todo: list[tuple[str, list[tuple[str, str, str, int]]]] = [(token, [])]
    seen, near = {token}, []
    exact: list[Route] = []
    while todo:                            # от нашей монеты к BNB или доллару, самым коротким путём
        at, tail = todo.pop(0)
        for v, a, b, fee in edges:
            other = b if a == at else a if b == at else at
            if other in seen or len(tail) >= MAX_HOPS:
                continue
            path = [(v, other, at, fee), *tail]
            if other in START:
                exact += [via([*START[other], *x]) for x in _venues(path)]
            else:
                seen.add(other)
                near += [other] if at == token else []
                todo.append((other, path))
    out = [exact[:8]] if exact else []
    for q in near[:2]:
        mine = [(("portal", 0), ("v2", 0)) if v in ("v2", "portal") else ((v, fee),) for v, a, b, fee in edges if {a, b} == {q, token}]
        for last in list(dict.fromkeys(x for m in mine for x in m))[:3]:       # последний обмен — в пуле того же вида, что у него
            out.append([via([*START[base], (v, base, q, fee), (last[0], q, token, last[1])]) for base in (WBNB, USDT) for v, fee in V3_POOLS])
    return out


def _venues(path: Sequence[tuple[str, str, str, int]]) -> list[list[tuple[str, str, str, int]]]:
    """Пул вида v2 — это или PancakeSwap v2, или Flap: пробуем оба."""
    out: list[list[tuple[str, str, str, int]]] = [[]]
    for v, a, b, fee in path:
        out = [[*x, (w, a, b, fee)] for x in out for w in (("portal", "v2") if v == "v2" else (v,))]
    return out


def spender(r: Route) -> str:
    return {"portal": PORTAL, "four": FOUR, "fourx": FOUR, "v2": V2_ROUTER, "v3": SMART_ROUTER, "via": HOLDER}[r["k"]]


def _basic(token: str, to: str, at: int, data: str) -> str:
    """Шаг Settler: весь остаток token (1 000 000 — это 100 %) отдать в вызов data контракта to; at — место суммы в data."""
    return call_data("BASIC(address,uint256,address,uint256,bytes)", token, 1_000_000, to, at, 160) + abi_bytes(data[2:])


def _hop(v: str, a: str, b: str, fee: int) -> str:
    if v == "portal":
        return _basic(a, PORTAL, 100, _portal(a, b, 0, 0))
    if v == "v2":
        return _basic(a, V2_ROUTER, 4, call_data("swapExactTokensForTokensSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)",
                                                 0, 0, 160, SETTLER, NEVER, 2, a, b))
    return _basic(a, {"pcs3": SMART_ROUTER, "uni3": UNI_ROUTER}[v], 100, _v3([a, b], [fee], SETTLER, 0, 0))


def _settle(me: str, want: str, least: int, steps: Sequence[str]) -> str:
    """Все шаги — одной транзакцией: получили меньше least — отменяется всё целиком."""
    parts, at, head = [abi_bytes(x[2:]) for x in steps], 32 * len(steps), ""
    for p in parts:
        head += core.word(at)
        at += len(p) // 2
    return call_data("execute((address,address,uint256),bytes[],bytes32)", me, want, least, 160, 0, len(parts)) + head + "".join(parts)


def _portal(a: str, b: str, amount: int, least: int) -> str:
    return call_data("swapExactInput((address,address,uint256,uint256,bytes))", 32, a, b, amount, least, 160, 0)


def _v3(tokens: Sequence[str], fees: Sequence[int], to: str, amount: int, least: int) -> str:
    p = tokens[0][2:] + "".join(f"{f:06x}{t[2:]}" for f, t in zip(fees, tokens[1:], strict=True))
    return call_data("exactInput((bytes,address,uint256,uint256))", 32, 128, to, amount, least) + abi_bytes(p)


def buy_call(r: Route, token: str, me: str, value: int, least: int) -> dict[str, str]:
    if r["k"] == "portal":
        d = _portal(Z, token, value, least)
    elif r["k"] == "four":
        d = call_data("buyTokenAMAP(address,uint256,uint256)", token, value, least)
    elif r["k"] == "fourx":
        return {"from": me, "to": FOUR_HELP, "value": hex(value), "data": call_data("buyWithEth(uint256,address,address,uint256,uint256)", 0, token, me, value, least)}
    elif r["k"] == "v2":
        d = call_data("swapExactETHForTokensSupportingFeeOnTransferTokens(uint256,address[],address,uint256)",
                      least, 128, me, NEVER, len(r["path"]), *r["path"])
    elif r["k"] == "via":
        d = _settle(me, token, least, [_basic(ETH, WBNB, 4, call_data("deposit()", 0)), *(_hop(*h) for h in r["hops"])])
        return {"from": me, "to": SETTLER, "value": hex(value), "data": d}
    else:
        d = _v3(r["path"], r["fees"], me, value, least)
    return {"from": me, "to": spender(r), "value": hex(value), "data": d}


def sell_call(r: Route, token: str, me: str, amount: int, least: int) -> dict[str, str]:
    if r["k"] == "portal":
        d = _portal(token, Z, amount, least)
    elif r["k"] in ("four", "fourx"):            # сумму кривая берёт только кратную 10^9; остаток — пыль
        amount -= amount % 10**9
        if r["k"] == "fourx":
            return {"from": me, "to": FOUR_HELP, "value": "0x0", "data": call_data("sellForEth(uint256,address,uint256,uint256)", 0, token, amount, least)}
        d = call_data("sellToken(uint256,address,uint256,uint256)", 0, token, amount, least)
    elif r["k"] == "v2":
        d = call_data("swapExactTokensForETHSupportingFeeOnTransferTokens(uint256,uint256,address[],address,uint256)",
                      amount, least, 160, me, NEVER, len(r["path"]), *r["path"][::-1])
    elif r["k"] == "via":
        take = call_data("TRANSFER_FROM(address,((address,uint256),uint256,uint256),bytes)", SETTLER, token, amount, 0, NEVER, 192, 0)
        x = _settle(me, ETH, least, [take, *(_hop(v, b, a, fee) for v, a, b, fee in r["hops"][::-1]),
                                     _basic(WBNB, WBNB, 4, call_data("withdraw(uint256)", 0))])
        d = call_data("exec(address,address,uint256,address,bytes)", SETTLER, token, amount, SETTLER, 160) + abi_bytes(x[2:])
    else:   # v3 отдаёт WBNB: обмен на адрес роутера и сразу BNB нам
        a = _v3(r["path"][::-1], r["fees"][::-1], "0x" + "0" * 39 + "2", amount, 0)[2:]
        b = call_data("unwrapWETH9(uint256,address)", least, me)[2:]
        parts = [abi_bytes(a), abi_bytes(b)]
        d = call_data("multicall(bytes[])", 32, 2, 64, 64 + len(parts[0]) // 2) + "".join(parts)
    return {"from": me, "to": spender(r), "value": "0x0", "data": d}


def approve_call(token: str, me: str, who: str, amount: int) -> dict[str, str]:
    return {"from": me, "to": token, "value": "0x0", "data": call_data("approve(address,uint256)", who, amount)}


def bal_call(token: str, who: str) -> dict[str, str]:
    return {"from": who, "to": token, "data": call_data("balanceOf(address)", who)}


def bnb_call(who: str) -> dict[str, str]:
    return {"from": who, "to": MULTICALL, "data": call_data("getEthBalance(address)", who)}


def before_fees(call: dict[str, Any], me: str, out: int) -> int:
    """Кривая four.meme сверяет минимум с суммой до своей комиссии и налога монеты (29.12.2026: выше полученного
    на 1–12 %). Эта сумма — пятое число в её записи о нашей продаже; записи нет — берём полученное."""
    return max([out, *(int(lg["data"][258:322], 16) for lg in call.get("logs", [])
                       if lg["address"].lower() == FOUR and lg["topics"][:1] == [T_FOUR] and "0x" + lg["data"][90:130] == me)])


def num(h: Any) -> int:
    """Число из ответа контракта; пусто — ошибка узла, а не ноль."""
    if not isinstance(h, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,64}", h[:66]):
        raise RpcError("ответ — не число")
    return int(h[:66], 16)


class Chain:
    """Всё, что нужно от сети."""

    def __init__(self, sim: Rpc, logs: dict[str, int], far: dict[str, int], send: Sequence[str],
                 clock: Callable[[], float] = time.time) -> None:
        self.rpc, self.send_first, self.clock = sim, list(send), clock
        self.logs, self.far = Rpc(list(logs), 8, sim.dial), Rpc(list(far), 15, sim.dial)
        self.span = {**far, **logs}
        self.far_span = far
        self.sender = Rpc([*send, *sim.urls], 5, sim.dial)
        self._usd, self._gas = (0.0, 0.0), (0, 0.0)
        self._turn = 0
        self.floor = 0        # блок нашей последней транзакции: узел, который его не видел, не годится

    def bnb_usd(self) -> float:
        """Цена BNB: пул WBNB/USDT на PancakeSwap v2, раз в минуту."""
        if self.clock() - self._usd[1] > 60:
            r = self.rpc.call("eth_call", [{"to": V2_ROUTER, "data": call_data(
                "getAmountsOut(uint256,address[])", WEI, 64, 2, WBNB, USDT)}, "latest"])
            p = num("0x" + str(r)[2 + 64 * 3:2 + 64 * 4]) / WEI
            if not 10 < p < 100000:
                raise RpcError(f"цена BNB {p} — не похоже на правду")
            self._usd = (p, self.clock())
        return self._usd[0]

    def simulate(self, me: str, batches: Sequence[Sequence[dict[str, str]]], block: int,
                 extra: int = 0) -> list[list[dict[str, Any]]]:
        """Каждая пачка вызовов — подряд от нашего адреса на последнем блоке, ничего не
        отправляя. Узел, не видевший block, не годится. extra — BNB сверх нашего остатка."""
        over = {"stateOverrides": {me: {"balance": hex(extra)}}} if extra else {}
        ask: list[tuple[str, list[Any]]] = [("eth_blockNumber", [])]
        ask += [("eth_simulateV1", [{"blockStateCalls": [{**over, "calls": list(b)}]}, "latest"]) for b in batches]

        def fresh(url: str) -> list[list[dict[str, Any]]]:
            head, *sims = self.rpc.many_at(url, ask)
            if num(head) < max(block, self.floor):
                raise RpcError("узел отстал")
            for r in sims:
                if isinstance(r, RpcRevert):
                    raise RpcError(str(r))
            out = [r[0]["calls"] for r in sims]
            for b, calls in zip(batches, out, strict=True):      # форма — здесь: врёт узел, спросим другой
                if len(calls) != len(b) or not all(isinstance(int(c["gasUsed"], 16) and c["returnData"], str) and c["status"] for c in calls):
                    raise RpcError("симуляция не по правилам")
            return out
        got: list[list[dict[str, Any]]] = self.rpc.any(fresh)
        return got

    def latest(self, method: str, params: list[Any]) -> Any:
        """Ответ последнего блока; узел, не видевший нашей последней транзакции, не годится."""
        def ask(url: str) -> Any:
            head, got = self.rpc.many_at(url, [("eth_blockNumber", []), (method, [*params, "latest"])])
            if num(head) < self.floor:
                raise RpcError("узел отстал")
            if isinstance(got, RpcRevert):
                raise got
            return got
        return self.rpc.any(ask)

    def balance(self, token: str, who: str, block: int | None = None) -> int:
        """Остаток монеты. RpcRevert — у монеты сломан сам контракт: другой узел скажет то же."""
        c = bal_call(token, who)
        raw = self.rpc.call("eth_call", [c, hex(block)]) if block else self.latest("eth_call", [c])
        if raw == "0x":
            raise RpcRevert("контракта монеты больше нет")
        return num(raw)

    def bnb(self, who: str, block: int | None = None) -> int:
        return num(self.rpc.call("eth_getBalance", [who, hex(block)]) if block else self.latest("eth_getBalance", [who]))

    def nonce(self, who: str) -> int:
        return self.account(who)[0]

    def account(self, who: str) -> tuple[int, int]:
        """Номер следующей транзакции и остаток BNB — одним запросом, с одного блока."""
        def ask(url: str) -> tuple[int, int]:
            head, n, bnb = self.rpc.many_at(url, [("eth_blockNumber", []), ("eth_getTransactionCount", [who, "latest"]), ("eth_getBalance", [who, "latest"])])
            if num(head) < self.floor:
                raise RpcError("узел отстал")
            return num(n), num(bnb)
        got: tuple[int, int] = self.rpc.any(ask)
        return got

    def head(self) -> int:
        return num(self.rpc.call("eth_blockNumber", []))

    def gas(self) -> int:
        """Цена газа сети, раз в 5 секунд."""
        if self.clock() - self._gas[1] > 5:
            self._gas = (num(self.rpc.call("eth_gasPrice", [])), self.clock())
        return self._gas[0]

    def details(self, tx: str, block: int) -> tuple[dict[str, Any], dict[str, Any], int] | None:
        """(транзакция, её чек, время блока); ни один узел её не видит — None."""
        dead = 0
        for url in self.rpc.order():
            try:
                t, r, b = self.rpc.many_at(url, [("eth_getTransactionByHash", [tx]), ("eth_getTransactionReceipt", [tx]),
                                                 ("eth_getBlockByNumber", [hex(block), False])])
                if isinstance(t, dict) and isinstance(r, dict) and isinstance(b, dict):
                    return t, r, int(b["timestamp"], 16)
            except (RpcError, *core.ODD):
                self.rpc.tired(url)
                dead += 1
        if dead == len(self.rpc.urls):
            raise RpcError("ни один узел не ответил про транзакцию")
        return None

    def receipt(self, h: str, everywhere: bool = False) -> dict[str, Any] | None:
        def ask(url: str) -> dict[str, Any] | None:
            r: dict[str, Any] | None = self.rpc.at(url, "eth_getTransactionReceipt", [h])
            if r is not None and not (r["status"] in ("0x0", "0x1") and all(int(r[k], 16) >= 0 for k in ("blockNumber", "gasUsed", "effectiveGasPrice"))):
                raise RpcError("чек не по правилам")
            return r
        if not everywhere:
            got: dict[str, Any] | None = self.rpc.any(ask)
            return got
        # Отказ любого узла — RpcError: «нет» должны сказать все.
        return next((r for r in [self.rpc.any_of([u], ask) for u in self.rpc.urls] if r), None)

    def moves(self, leaders: Sequence[str], a: int, token: str | None = None, far: bool = False) -> tuple[int, list[tuple[str, str, int, int]]]:
        """Движения токенов у кошельков с блока a: (по какой блок включительно, [(кошелёк, tx, блок, номер)]).
        Узел сам говорит свой последний блок: журнал дальше него не спрашиваем."""
        pads = ["0x" + word(x) for x in leaders]
        spans = self.far_span if far else self.span
        rpc = self.far if far else self.logs
        if not far:                       # опрос — по кругу, чтобы не занимать один узел
            self._turn += 1
            rpc.urls = rpc.urls[1:] + rpc.urls[:1]

        def ask(url: str) -> tuple[int, list[tuple[str, str, int, int]]]:
            b = min(num(rpc.at(url, "eth_blockNumber", [])), a + spans[url] - 1)
            if b < a:
                raise RpcError("узел отстал")
            got = []
            for side in ([[T_TRANSFER], pads], [[T_TRANSFER], None, pads]):
                if token and side[1] is None:
                    continue              # по одной монете ищем только то, что ушло
                f: dict[str, Any] = {"fromBlock": hex(a), "toBlock": hex(b), "topics": side}
                if token:
                    f["address"] = token
                for lg in rpc.at(url, "eth_getLogs", [f]):
                    got.append(hit(lg, 2 if side[1] is None else 1))
            return b, got
        out: tuple[int, list[tuple[str, str, int, int]]] = rpc.any(ask)
        return out

    def send(self, raw: str, everywhere: bool) -> None:
        """Отправка. Одна и та же подписанная транзакция сколько угодно раз — одна сделка."""
        for u in self.sender.urls if everywhere else self.send_first:
            try:
                self.sender.at(u, "eth_sendRawTransaction", [raw])
            except (RpcError, RpcRevert) as e:
                if "known" not in str(e) and "nonce too low" not in str(e):
                    log(f"узел не принял транзакцию: {e}")


def hit(lg: dict[str, Any], side: int) -> tuple[str, str, int, int]:
    return ("0x" + lg["topics"][side][-40:], lg["transactionHash"], int(lg["blockNumber"], 16),
            int(lg["transactionIndex"], 16))


# ── служба ──────────────────────────────────────────────────────────────────
class Copier:
    def __init__(self, store: Store, chain: Chain, key: Key, clock: Callable[[], float] = time.time) -> None:
        self.s, self.c, self.key, self.clock = store, chain, key, clock
        self.me = key.address
        self.bell: queue.Queue[tuple[str, str, int, int]] = queue.Queue()
        self._poll = self._moved = self._watch = self._mark = self._resent = 0.0
        self._bad: dict[int, int] = {}       # сделка → отказов сети подряд

    def adopt(self) -> None:
        """Кошелёк сменили — сделки старого кошелька этой службе уже не продать."""
        old = self.s.meta("me")
        if old and old != self.me:
            with self.s.tx():
                self.s.db.execute("UPDATE txs SET state='lost' WHERE state='pending'")
                for d in self.s.q("SELECT id FROM deals WHERE state IN ('BUYING','OPEN','SELLING')"):
                    self.close(d["id"], f"кошелёк сменён, монеты остались на {old}")
        self.s.put("me", self.me)

    # — сигналы —
    def hear(self) -> None:
        """Звонки WebSocket — в очередь на диске."""
        while True:
            try:
                h = self.bell.get_nowait()
            except queue.Empty:
                return
            self.enqueue([h])

    def enqueue(self, hits: Sequence[tuple[str, str, int, int]]) -> None:
        for h in hits:
            self.s.db.execute("INSERT OR IGNORE INTO seen(leader,tx,block,idx) VALUES(?,?,?,?)", h)

    def poll(self) -> None:
        """Опрос журнала с последнего просмотренного блока: после обрыва связи или
        перезапуска догоняет всё. Курсор двигается, только когда журнал получен."""
        ls = self.s.leaders()
        cur = self.s.meta("cursor")
        if cur is None or not ls:
            self.s.put("cursor", self.c.head())
            return
        a = max(1, int(cur) - OVERLAP + 1)
        far = self.c.head() - int(cur) > 1000
        b, hits = self.c.moves(ls, a, far=far)
        with self.s.tx():
            self.enqueue(hits)
            self.s.put("cursor", max(b, int(cur)))
        if b > int(cur) + 50:
            self._poll = 0.0               # отстаём — следующий кусок сразу

    def digest(self) -> None:
        """Разбор очереди строго по порядку блоков: не разобрана одна транзакция
        кошелька — следующие его транзакции ждут."""
        stuck: set[str] = set()
        # По 200 на кошелёк: застрявший кошелёк с длинной очередью не заслоняет остальные.
        for r in self.s.q("SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY leader ORDER BY block, idx) n FROM seen WHERE done=0) "
                          "WHERE n<=200 ORDER BY block, idx"):
            if r["leader"] in stuck:
                continue
            try:
                d = self.read(r)
            except TROUBLE as err:      # одна транзакция не держит ни продажи, ни другие кошельки
                stuck.add(r["leader"])
                log(f"{r['tx']}: {type(err).__name__} {err}")
                with contextlib.suppress(RpcError):   # сеть жива, а эту транзакцию не прочесть — ждём не вечно
                    self.c.head()
                    self.unread(r)
                continue
            if d is None:
                # Блок отброшен сетью — транзакции нет ни у кого; через минуты перестаём ждать.
                stuck.add(r["leader"])
                self.unread(r)
                continue
            evs, ts = d
            with self.s.tx():
                for e in evs:
                    self.on_event(r, e, ts)
                self.s.db.execute("UPDATE seen SET done=1 WHERE leader=? AND tx=?", (r["leader"], r["tx"]))

    def unread(self, r: sqlite3.Row) -> None:
        self.s.db.execute("UPDATE seen SET tries=tries+1, done=(tries>=300) WHERE leader=? AND tx=?", (r["leader"], r["tx"]))

    def read(self, r: sqlite3.Row) -> tuple[list[dict[str, Any]], int] | None:
        """События одной его транзакции и её время; узлы её не видят — None."""
        d = self.c.details(r["tx"], r["block"])
        if d is None:
            return None
        tx, rec, ts = d
        evs = classify(tx, rec, r["leader"], self.c.bnb_usd)
        if any(e["kind"] == "transfer" and (tx["to"] or "").lower() != e["token"] for e in evs) and tx["from"].lower() == r["leader"]:
            # Площадка могла заплатить голым BNB, которого в журнале не видно (Four.meme): прибавилось BNB — это продажа.
            was, now = self.c.bnb(r["leader"], r["block"] - 1), self.c.bnb(r["leader"], r["block"])
            if now + int(tx["value"], 16) + int(rec["gasUsed"], 16) * int(rec["effectiveGasPrice"], 16) > was:
                for e in evs:
                    if e["kind"] == "transfer":
                        e["kind"] = "sell"
        for e in evs:                  # остаток до покупки: узнать до записи в базу
            if e["kind"] == "buy" and self.fresh(ts) and self.known(r["leader"], e["token"]) in (None, CLOSED):
                with contextlib.suppress(RpcRevert):      # монета не говорит остаток — считаем новой
                    e["had"] = max(0, self.c.balance(e["token"], r["leader"], r["block"]) - e["got"])
        return evs, ts

    def fresh(self, ts: int) -> bool:
        return self.clock() - ts <= float(self.s.get("max_age_sec"))

    def known(self, leader: str, token: str) -> str | None:
        r = self.last(leader, token)
        return r["state"] if r else None

    def last(self, leader: str, token: str) -> sqlite3.Row | None:
        r = self.s.q("SELECT * FROM deals WHERE leader=? AND token=? ORDER BY sig_block DESC, id DESC LIMIT 1", leader, token)
        return r[0] if r else None

    def on_event(self, r: sqlite3.Row, e: dict[str, Any], ts: int) -> None:
        """Правила владельца 27.12.2026 — здесь; только запись решений, без сети."""
        leader, token, kind = r["leader"], e["token"], e["kind"]
        new = self.s.db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
                                (leader, token, r["tx"], kind, r["block"], r["idx"], ts)).rowcount
        if not new:
            return
        d = self.last(leader, token)
        if kind != "buy" and d and self.s.one("SELECT 1 FROM events WHERE leader=? AND token=? AND tx=? AND (block>? OR (block=? AND idx>?))",
                                              leader, token, d["sig_tx"], r["block"], r["block"], r["idx"]):
            return                         # узел показал с опозданием: это было до покупки, по которой открыта сделка
        if kind == "transfer":
            if d and d["state"] in LIVE:
                # правило владельца 27.12.2026: «если он перевел монету и мы в плюсе то продаем
                # если нет то ждем хотя-бы без убыток» — цену сторожит even()
                log(f"{short(leader)} перевёл {token} на другой адрес: продаём, как только без убытка")
                if d["state"] != SELLING:
                    self.s.deal(d["id"], moved=1)
                    self._moved = 0.0      # правило владельца 28.12.2026: «в плюсе — продаем сразу»: сверяем цену сейчас, а не через 5 секунд
            return
        if kind == "sell":
            # правило владельца 27.12.2026: «продал любую часть — продаём всё своё»;
            # «дальнейшие продажи остатка этой старой сделки игнорируем» (CLOSED — ничего).
            if d and d["state"] in (BUYING, OPEN, SKIPPED):
                self.exit(d, "он продал")
            elif d and d["state"] == SELLING and d["moved"]:
                self.s.deal(d["id"], moved=0, reason="он продал")     # теперь продаём по любой цене
            return
        # Покупка. Правило владельца 27.12.2026: «купил новую монету — покупаем её на 5 $»;
        # открытая монета второй раз не покупается; пропущенная — не догоняется, пока он не продаст.
        if d and d["state"] in (BUYING, OPEN, SKIPPED):
            return
        why = ""
        if self.s.one("SELECT 1 FROM leaders WHERE addr=? AND active=1", leader) is None:
            why = "кошелёк снят с копирования"
        elif leader in self.s.own():
            why = "это свой же кошелёк"          # иначе кошельки покупали бы друг за другом по второму разу
        elif self.s.one("SELECT 1 FROM events WHERE leader=? AND token=? AND kind='sell' AND (block>? OR (block=? AND idx>?))",
                        leader, token, r["block"], r["block"], r["idx"]):
            why = "он уже продаёт"
        elif d is None and e.get("had", 0) * DUST > e["got"]:
            # Только до первой сделки: «купил ту же монету снова после закрытия — новая сделка» (правило 5)
            why = "монета была у него до начала копирования"
        his = str(e["had"] + e["got"]) if "had" in e else None
        self.s.db.execute("INSERT INTO deals(leader,token,state,sig_tx,sig_block,sig_ts,rate,reason,his_bal,his_block) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (leader, token, SKIPPED if why else BUYING, r["tx"], r["block"], ts, e["rate"], why, his, r["block"]))
        log(f"{short(leader)} купил {token}: " + (f"пропуск — {why}" if why else "покупаем"))

    def exit(self, d: sqlite3.Row, why: str, moved: int = 0) -> None:
        """Сделка на выход; покупка, которой ещё нет ни в сети, ни в кошельке, просто отменяется."""
        flying = self.s.one("SELECT 1 FROM txs WHERE deal=? AND kind='buy' AND state='pending'", d["id"])
        if d["state"] == SKIPPED or (d["state"] == BUYING and not flying):
            self.close(d["id"], d["reason"] or why + " раньше, чем мы купили")
        else:
            self._bad.pop(d["id"], None)        # паузы за отказы при покупке продажу не держат
            self.s.deal(d["id"], state=SELLING, moved=moved, reason="; ".join(x for x in (why, d["reason"]) if x), tries=0, next_try=0)
            log(f"продаём {d['token']}: {why}")

    def close(self, i: int, why: str) -> None:
        self.s.deal(i, state=CLOSED, reason=why, closed=int(self.clock()), mark_usd=0)

    def skip(self, d: sqlite3.Row, why: str) -> None:
        self.s.deal(d["id"], state=SKIPPED, reason=why, mark_usd=0)
        log(f"не купили {d['token']}: {why}")

    # — наша транзакция: в полёте всегда не больше одной —
    def submit(self, deal: int, kind: str, call: dict[str, str], gas: int, pre: int) -> None:
        """Подписать, записать на диск и только потом отправить. Перезапуск между
        записью и отправкой не страшен: settle() пошлёт ту же самую транзакцию."""
        nonce, had = self.c.account(self.me)
        done = self.s.one("SELECT MAX(nonce) FROM txs WHERE wallet=?", self.me)
        if done is not None and nonce <= done:
            raise RpcError("узел отстал: старый nonce")
        usd, price, now, gas = self.c.bnb_usd(), self.gas_price(), self.clock(), min(gas, GAS_LIMIT)
        raw, h = core.sign_tx(self.key, nonce=nonce, gas_price=price, gas=gas, to=call["to"],
                              value=int(call["value"], 16), data=call["data"])
        with self.s.tx():
            self.s.put("pre_bnb", had)
            self.s.db.execute("INSERT INTO txs(wallet,deal,kind,nonce,dst,data,value,gas,gas_price,pre_qty,bnb_usd,state,hashes,raws,sent,first)"
                              " VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,?)",
                              (self.me, deal, kind, nonce, call["to"], call["data"], str(int(call["value"], 16)), gas, price, str(pre), usd,
                               json.dumps([h]), json.dumps([raw]), now, now))
        log(f"{kind}: сделка {deal}, nonce {nonce}, {h}")
        self.c.send(raw, everywhere=False)

    def gas_price(self) -> int:
        return int(min(max(self.c.gas(), self.s.get("gas_gwei") * 1e9), GAS_MAX_GWEI * 1e9))

    def settle(self) -> bool:
        """Довести нашу транзакцию до ответа сети. → свободны ли мы для следующей."""
        rows = self.s.q("SELECT * FROM txs WHERE state='pending'")
        if not rows:
            return True
        t, now = rows[0], self.clock()
        for i, h in enumerate(json.loads(t["hashes"])):
            rec = self.c.receipt(h)
            if rec:
                if self.c.head() < num(rec["blockNumber"]) + CONFIRM:
                    return False
                self.finish(t, rec, i)
                return True
        if self.c.nonce(self.me) > t["nonce"]:
            # Номер занят, а чека нет: узел отстал или кошельком пользовались вручную.
            self.s.db.execute("UPDATE txs SET checks=checks+1 WHERE id=?", (t["id"],))
            if t["checks"] + 1 >= LOST_CHECKS and now - t["first"] > 20:
                for i, h in enumerate(json.loads(t["hashes"])):
                    rec = self.c.receipt(h, everywhere=True)
                    if rec:
                        self.finish(t, rec, i)
                        return True
                self.lost(t)
                return True
            return False
        if now - t["sent"] > REPLACE_SEC:
            self.replace(t, now)
        elif now - max(t["first"], self._resent) > RESEND_SEC:
            self._resent = now
            self.c.send(json.loads(t["raws"])[-1], everywhere=t["kind"] != "sell" or now - t["first"] >= GUARD_SEC)
        return False

    def replace(self, t: sqlite3.Row, now: float) -> None:
        """Застряла: тот же nonce, комиссия выше — в сеть попадёт только одна. Покупка,
        не прошедшая вовремя, заменяется пустым переводом себе: цена уже ушла."""
        cap = int(GAS_MAX_GWEI * 1e9)
        price = min(max(t["gas_price"] * 13 // 10, self.gas_price()), cap)
        poor = t["kind"] != "buy" and self.c.bnb(self.me) < t["gas"] * price
        if poor:
            log(f"{t['kind']}: на комиссию не хватает BNB — пополните кошелёк")
        if poor or price <= t["gas_price"]:
            self.c.send(json.loads(t["raws"])[-1], everywhere=True)
            self.s.db.execute("UPDATE txs SET sent=? WHERE id=?", (now, t["id"]))
            return
        buy = t["kind"] == "buy"
        raw, h = core.sign_tx(self.key, nonce=t["nonce"], gas_price=price, gas=21000 if buy else t["gas"],
                              to=self.me if buy else t["dst"], value=0 if buy else int(t["value"]), data="0x" if buy else t["data"])
        self.s.db.execute("UPDATE txs SET hashes=?, raws=?, gas_price=?, sent=? WHERE id=?",
                          (json.dumps([*json.loads(t["hashes"]), h]), json.dumps([*json.loads(t["raws"]), raw]), price, now, t["id"]))
        log(f"{t['kind']} застряла — замена с комиссией {price / 1e9:.3f} gwei: {h}")
        self.c.send(raw, everywhere=True)

    def finish(self, t: sqlite3.Row, rec: dict[str, Any], which: int) -> None:
        """Итог по факту: монеты и BNB — из остатков кошелька на блоке чека, а не из расчёта."""
        d = self.s.q("SELECT * FROM deals WHERE id=?", t["deal"])[0]
        ok, block = rec["status"] == "0x1", int(rec["blockNumber"], 16)
        cancelled = t["kind"] == "buy" and which > 0
        fee = int(rec["gasUsed"], 16) * int(rec["effectiveGasPrice"], 16)
        usd, pre = t["bnb_usd"], int(t["pre_qty"])
        self.c.floor = max(self.c.floor, block)
        old = self.clock() - t["first"] > HIST_SEC
        try:
            wei = self.c.bnb(self.me, block) - self.c.bnb(self.me, block - 1)
        except RpcError:
            if not old:
                raise
            # После простоя узлы прошлых остатков уже не помнят. В полёте одна транзакция: между
            # остатком, записанным вместе с ней, и нынешним — только она.
            wei = self.c.bnb(self.me) - int(self.s.meta("pre_bnb") or 0)
            log(f"сделка {d['id']}: сумма — по нынешнему остатку")
        broken = False
        try:
            have = self.c.balance(d["token"], self.me, block)
        except RpcRevert:                # остаток монеты не читается: ждать нечего, остальные сделки важнее
            have, broken = pre if t["kind"] == "buy" else 0, True
        except RpcError:
            if not old:
                raise
            have = self.c.balance(d["token"], self.me)
        with self.s.tx():
            self.s.db.execute("UPDATE txs SET state=? WHERE id=?", ("ok" if ok else "fail", t["id"]))
            if t["kind"] == "sell" and ok:
                self.s.deal(d["id"], got_usd=d["got_usd"] + max(0, wei + fee) / WEI * usd, cost_usd=d["cost_usd"] + fee / WEI * usd)
                self.sold(d, pre - have)
            else:
                self.s.deal(d["id"], cost_usd=d["cost_usd"] + max(fee, -wei) / WEI * usd)
            if t["kind"] == "approve":
                self.s.deal(d["id"], approved=1)      # заранее — одна попытка; дальше разрешение проверит продажа
            if t["kind"] != "buy" and not ok:
                self.later(d, f"{t['kind']} не прошла в сети", paid=True)
            if t["kind"] == "buy" and broken and ok and not cancelled:
                self.close(d["id"], "куплено, но контракт монеты сломан: остаток не читается")
            elif t["kind"] == "buy":
                self.bought(d, max(0, have - pre) if ok and not cancelled else 0,
                            "покупка не успела" if cancelled else "покупка не прошла в сети")

    def bought(self, d: sqlite3.Row, got: int, why: str) -> None:
        if got:
            self.s.deal(d["id"], qty=str(got), full=str(got), bought=int(self.clock()), tries=0, next_try=0,
                        state=SELLING if d["state"] == SELLING else OPEN)
            log(f"куплено {d['token']}: {got / WEI:.6g}")
        elif d["state"] == SELLING:
            self.close(d["id"], why)
        elif why == "покупка не прошла в сети" and d["tries"] < 1 and self.fresh(d["sig_ts"]):
            self.s.deal(d["id"], tries=d["tries"] + 1)      # цена ушла за предел проскальзывания — ещё одна попытка
        else:
            self.skip(d, why)

    def sold(self, d: sqlite3.Row, gone: int) -> None:
        left = max(0, int(d["qty"]) - gone)
        if left * DUST <= int(d["full"]):
            self.close(d["id"], d["reason"])
            log(f"продано {d['token']}, сделка {d['id']} закрыта")
        else:
            self.s.deal(d["id"], qty=str(left), next_try=0)

    def lost(self, t: sqlite3.Row) -> None:
        """Нашей транзакции в сети нет, а номер занят другой. Верим кошельку."""
        d = self.s.q("SELECT * FROM deals WHERE id=?", t["deal"])[0]
        try:
            have = self.c.balance(d["token"], self.me)
        except RpcRevert:
            have = 0
        with self.s.tx():
            self.s.db.execute("UPDATE txs SET state='lost' WHERE id=?", (t["id"],))
            if t["kind"] == "buy":
                got = max(0, have - int(t["pre_qty"]))
                if got:
                    self.s.deal(d["id"], cost_usd=d["cost_usd"] + int(t["value"]) / WEI * t["bnb_usd"])
                self.bought(d, got, "покупка вытеснена другой транзакцией кошелька")
        log(f"{t['kind']} сделки {d['id']}: номер занят другой транзакцией — сверились с кошельком")

    # — покупка —
    def reserve(self) -> int:
        """BNB, которых хватит на разрешение и продажу каждой открытой монеты с двойным запасом."""
        n = self.s.one("SELECT COUNT(*) FROM deals WHERE state IN ('BUYING','OPEN','SELLING')") + 1
        return int(max(self.s.get("reserve_bnb") * WEI, 2 * n * 1_200_000 * self.gas_price()))

    def buy(self, d: sqlite3.Row) -> None:
        why = "" if self.s.get("enabled") else "покупки выключены"
        why = why or ("" if self.fresh(d["sig_ts"]) else "сигнал устарел")
        if why:
            self.skip(d, why)
            return
        usd = self.c.bnb_usd()
        value = int(self.s.get("amount_usd") / usd * WEI)      # правило 2: «на 5 $. Никаких пропорций»
        if self.c.bnb(self.me) < value + self.reserve():
            # правило владельца 27.12.2026: «нет денег — ничего не покупаем и ждём его продажи или пополнения»
            self.skip(d, "нет денег на покупку и запас на комиссию")
            return
        found = self.find_buy(routes(d["token"]), d["token"], value, d["sig_block"])
        cap = self.s.get("max_above_pct")
        if found is None or (cap and d["rate"] and d["rate"] * value > found[1] * (1 + cap / 100)):
            # Редкая пара (просьба владельца 27.12.2026): повторяем его цепочку обменов. И когда прямой
            # пул есть, но дорог: рядом с редкой парой бывает почти пустой.
            other = self.find_buy(chains(d["token"], self.pools(d)), d["token"], value, d["sig_block"])
            if other and (found is None or other[1] > found[1]):
                found = other
        if found is None:
            self.skip(d, "нет пути покупки за BNB")
            return
        r, got, gas, pre = found
        # правило владельца 27.12.2026: «если ушло выше на 30% то не покупаем»
        least = int(got * (1 - self.s.get("buy_slippage_pct") / 100))
        if cap:
            if not d["rate"]:
                self.skip(d, "не видно его цены")
                return
            above = (d["rate"] * value / got - 1) * 100
            if above > cap:
                self.skip(d, f"цена уже на {above:.0f} % выше его цены")
                return
            least = max(least, int(d["rate"] * value / (1 + cap / 100)))
        # Не запрет (уточнение владельца 27.12.2026), а запись: чтобы была видна причина потерь.
        back = self.trial(d["token"], r, value, got, d["sig_block"])
        note = "ВНИМАНИЕ: пробная продажа не проходит" if back is None else ""
        if back is not None and (side := (1 - (back / value) ** 0.5) * 100) > TAX_NOTE:
            note = f"ВНИМАНИЕ: налог с комиссией {side:.0f} % на сторону"
        if note:
            log(f"{d['token']}: {note}")
        self.s.deal(d["id"], reason=note, route=json.dumps(r), mark_usd=(back or 0) / WEI * usd)
        self.submit(d["id"], "buy", buy_call(r, d["token"], self.me, value, least), gas * GAS_ROOM, pre)

    def pools(self, d: sqlite3.Row) -> list[tuple[str, str, str, int]]:
        """Пулы его сделки (сначала её транзакции): где, монета, монета, комиссия."""
        got = self.c.details(d["sig_tx"], d["sig_block"])
        kinds = {T_V2: "v2", T_UNI3: "uni3", T_PCS3: "pcs3"}
        logs = got[1]["logs"] if got else []
        found = list(dict.fromkeys((lg["address"].lower(), kinds[lg["topics"][0]]) for lg in logs if lg["topics"] and lg["topics"][0] in kinds))[:8]
        out = []
        for p, v in found:
            a, b, fee = self.c.rpc.many([("eth_call", [{"to": p, "data": call_data(s)}, "latest"]) for s in ("token0()", "token1()", "fee()")])
            if not isinstance(a, RpcRevert) and not isinstance(b, RpcRevert) and (v == "v2" or not isinstance(fee, RpcRevert)):
                out.append((v, f"0x{num(a):040x}", f"0x{num(b):040x}", 0 if v == "v2" else num(fee)))
        return out

    def find_buy(self, groups: Sequence[Sequence[Route]], token: str, value: int, block: int) -> tuple[Route, int, int, int] | None:
        for group in groups:
            sims = self.c.simulate(self.me, [[bal_call(token, self.me), buy_call(r, token, self.me, value, 1),
                                              bal_call(token, self.me)] for r in group], block, extra=value + WEI)
            best: tuple[Route, int, int, int] | None = None
            for r, (a, b, c) in zip(group, sims, strict=True):
                if a["status"] == b["status"] == c["status"] == "0x1":
                    got = num(c["returnData"]) - num(a["returnData"])
                    if got > (best[1] if best else 0):
                        best = r, got, int(b["gasUsed"], 16), num(a["returnData"])
            if best:
                return best
        return None

    def trial(self, token: str, r: Route, value: int, got: int, block: int) -> int | None:
        """Пробная сделка целиком — купить, разрешить, продать: сколько BNB вернётся. Продаём половину: цена могла
        подрасти после подсчёта got, монет вышло бы меньше, и проба срывалась бы зря (29.12.2026)."""
        part = max(1, got // 2)
        a = self.c.simulate(self.me, [[buy_call(r, token, self.me, value, 1), approve_call(token, self.me, spender(r), got),
                                       bnb_call(self.me), sell_call(r, token, self.me, part, 0), bnb_call(self.me)]],
                            block, extra=value + WEI)[0]
        if any(x["status"] != "0x1" for x in a):
            return None
        return max(0, num(a[4]["returnData"]) - num(a[2]["returnData"])) * got // part

    # — продажа —
    def amount(self, d: sqlite3.Row) -> tuple[int, int]:
        """(сколько продавать, сколько в кошельке): всё; если монету держат и другие сделки — долю этой."""
        have = self.c.balance(d["token"], self.me)
        total = sum(int(x["qty"]) for x in self.s.q("SELECT qty FROM deals WHERE token=? AND state IN ('OPEN','SELLING')", d["token"]))
        return (have if total <= int(d["qty"]) else have * int(d["qty"]) // total), have

    def quote_sell(self, d: sqlite3.Row, amount: int) -> tuple[Route, int, int, int] | None:
        """Лучший маршрут продажи сейчас (монета могла уйти с кривой на DEX): путь, сколько придёт, газ,
        и с какой суммой площадка сверит наш минимум."""
        token = d["token"]
        mine = [json.loads(d["route"])] if d["route"] else []
        hops = [(v, a, b, fee) for r in mine for v, a, b, fee in r.get("hops", [])]      # редкая пара: пул опустел — другой
        for group in [mine, *routes(token), *(chains(token, hops) if hops else [])]:
            if not group:
                continue
            sims = self.c.simulate(self.me, [[approve_call(token, self.me, spender(r), amount), bnb_call(self.me),
                                              sell_call(r, token, self.me, amount, 0), bnb_call(self.me)] for r in group], 0, extra=WEI)
            best: tuple[Route, int, int, int] | None = None
            for r, s in zip(group, sims, strict=True):
                if all(x["status"] == "0x1" for x in s):
                    out = num(s[3]["returnData"]) - num(s[1]["returnData"])
                    if out > (best[1] if best else 0):
                        best = r, out, int(s[2]["gasUsed"], 16), before_fees(s[2], self.me, out) if r["k"] == "four" else out
            if best:
                return best
        return None

    def approve(self, d: sqlite3.Row, r: Route, amount: int) -> None:
        """Разрешение роутеру — ровно на то, что продаём."""
        self.submit(d["id"], "approve", approve_call(d["token"], self.me, spender(r), amount), 500_000, 0)

    def sell(self, d: sqlite3.Row) -> None:
        amount, have = self.amount(d)
        if amount == 0:
            if d["tries"] < 5:              # один отставший узел — ещё не пустой кошелёк
                self.later(d, "монет в кошельке не видно")
            else:
                self.close(d["id"], "монет в кошельке уже нет")
            return
        part, found = amount, None
        for k in (1,) if d["tries"] < 3 else (1, 2, 4):      # не берёт всё сразу — пробуем частями
            part = max(1, amount // k)
            found = self.quote_sell(d, part)
            if found:
                break
        if found is None:
            self.later(d, "продажа сейчас не проходит")
            return
        r, out, gas, gross = found
        if d["tries"] < WAIT_BEST and d["route"] and r != json.loads(d["route"]) and out / WEI * self.c.bnb_usd() * 2 < d["cost_usd"] * part / amount:
            # Наш путь отказал, а другой даёт гроши — рядом бывает почти пустой пул. Около минуты ждём свой.
            self.s.deal(d["id"], tries=d["tries"] + 1, next_try=self.clock() + 2 ** min(d["tries"] + 1, 4))
            log(f"{d['token']}: другой путь даёт меньше половины вложенного, ждём свой")
            return
        floor = self.even(d, gas) * part // amount if d["moved"] else 0
        if out < floor:                    # цена ушла, пока собирались: снова ждём без убытка
            self.s.deal(d["id"], state=OPEN, tries=0, next_try=0)
            return
        allowed = num(self.c.latest("eth_call", [{"to": d["token"], "data": call_data(
            "allowance(address,address)", self.me, spender(r))}]))
        gave = self.s.one("SELECT COUNT(*) FROM txs WHERE deal=? AND kind='approve' AND state='ok'", d["id"])
        if allowed < part and gave < APPROVES * (1 + d["tries"]):     # монета врёт про разрешение — не платим за него вечно
            self.approve(d, r, part)
            return
        self.s.deal(d["id"], route=json.dumps(r), qty=str(amount), tries=d["tries"] + 1, next_try=self.clock() + 2)
        # правило владельца 29.12.2026: «продаем все сразу по стакану и все» — минимальной цены у продажи нет: с пределом 10 %
        # она отменялась в сети, а повтор выходил дешевле. Предел «без убытка» — только у монет, которые он перевёл (floor).
        self.submit(d["id"], "sell", sell_call(r, d["token"], self.me, part, floor * gross // out), gas * GAS_ROOM, have)

    def later(self, d: sqlite3.Row, why: str, paid: bool = False) -> None:
        """Повторяем, пока не продадим: 2, 4, 8 … до 600 секунд. Отказы в сети стоят комиссии
        (paid): первые два повтора — сразу, после пятого подряд — реже, до 6 часов, иначе повторы съедят BNB остальных монет."""
        n = d["tries"] + 1
        fails = self.s.one("SELECT COUNT(*) FROM txs WHERE deal=? AND kind<>'buy' AND state='fail'", d["id"]) if paid else 0
        wait = min(600, 2 ** min(n, 10)) if fails <= 5 else min(21600, 600 * 2 ** min(fails - 5, 6))
        if paid and fails <= 2:
            wait = 0           # правило владельца 28.12.2026: «убрать паузу если продажа сорвалась» — цена падает, пока ждём
        self.s.deal(d["id"], mark_usd=0, tries=n, next_try=self.clock() + wait)
        log(f"{d['token']}: {why}, повторим")

    def even(self, d: sqlite3.Row, gas: int) -> int:
        """Сколько BNB должна дать продажа, чтобы сделка вышла без убытка — с комиссиями."""
        return int((d["cost_usd"] - d["got_usd"]) / self.c.bnb_usd() * WEI) + gas * self.gas_price()

    def moved(self) -> None:
        """Монеты, которые он перевёл на другой адрес: без убытка — продаём, иначе держим."""
        for d in self.s.q("SELECT * FROM deals WHERE state='OPEN' AND moved=1"):
            try:
                amount, _ = self.amount(d)
                found = self.quote_sell(d, amount) if amount else None
                if found and found[1] >= self.even(d, found[2]):
                    self.exit(d, "он перевёл монету, продаём без убытка", moved=1)
            except TROUBLE as e:
                log(f"{d['token']}: {type(e).__name__} {e}")

    # — страховка —
    def watch(self) -> None:
        """Остатки его монет по нашим открытым сделкам: упал, а продажи в журнале нет —
        ищем её по самой монете; не нашли за три проверки — считаем продажей."""
        last = int(self.s.meta("watch") or 0)
        rows = self.s.q("SELECT * FROM deals WHERE state='OPEN' ORDER BY id<=?, id LIMIT 20", last)
        if not rows:
            return
        self.s.put("watch", rows[-1]["id"])
        head = self.c.head() - 3
        bals = self.c.rpc.many([("eth_call", [bal_call(d["token"], d["leader"]), hex(head)]) for d in rows])
        for d, raw in zip(rows, bals, strict=True):
            if isinstance(raw, RpcRevert) or raw == "0x":      # контракт монеты сломан — остальные проверяем
                continue
            now = num(raw)
            was, since = int(d["his_bal"] or -1), d["his_block"] or d["sig_block"]
            if was < 0 or now * 1000 >= was * 999:
                self.s.deal(d["id"], his_bal=str(max(now, was)), his_block=head, drops=0)
            elif self.s.one("SELECT 1 FROM events WHERE leader=? AND token=? AND kind='transfer' AND block>=?",
                            d["leader"], d["token"], since):
                self.s.deal(d["id"], his_bal=str(now), his_block=head, drops=0)
            elif d["drops"] >= 3:
                self.exit(d, "его остаток упал, продажу в журнале узлы не показали")
            else:
                self.s.deal(d["id"], drops=d["drops"] + 1)
                with contextlib.suppress(RpcError):
                    a = max(1, since - OVERLAP)
                    while a <= head:
                        b, hits = self.c.moves([d["leader"]], a, token=d["token"], far=True)
                        self.enqueue(hits)
                        a = b + 1

    def name(self) -> None:
        """Имя монеты и знаки после запятой — только для вкладки; имя — чужой текст, поэтому буквы и цифры, не длиннее 16."""
        t = self.s.one("SELECT token FROM deals WHERE 'dec:' || token NOT IN (SELECT k FROM meta) ORDER BY id DESC LIMIT 1")
        if t:
            sym, dec = self.c.rpc.many([("eth_call", [{"to": t, "data": "0x" + core.selector(f)}, "latest"]) for f in ("symbol()", "decimals()")])
            self.s.put("sym:" + t, "" if isinstance(sym, RpcRevert) else clean_name(sym))
            n = -1
            with contextlib.suppress(RpcError):      # мусор вместо числа — цену не показываем
                n = num(dec)
            self.s.put("dec:" + t, n if n <= 36 else -1)

    def mark(self) -> None:
        """Сколько дадут за одну из открытых монет — по кругу, для итога в status."""
        rows = self.s.q("SELECT * FROM deals WHERE state='OPEN' ORDER BY id")
        if not rows:
            return
        i = int(self.s.meta("mark") or 0)
        d = next((x for x in rows if x["id"] > i), rows[0])
        self.s.put("mark", d["id"])
        found = None
        with contextlib.suppress(RpcRevert):      # контракт монеты сломан — за неё ничего не дадут
            amount, _ = self.amount(d)
            found = self.quote_sell(d, amount) if amount else None
        self.s.deal(d["id"], mark_usd=found[1] / WEI * self.c.bnb_usd() if found else 0)

    def trouble(self, d: sqlite3.Row, e: Exception) -> None:
        """Сеть отказала на этой монете: 1, 2, 4 … 60 с паузы, попытки продажи не тратятся."""
        n = self._bad[d["id"]] = self._bad.get(d["id"], 0) + 1
        self.s.deal(d["id"], next_try=self.clock() + min(60, 2 ** min(n - 1, 6)))
        log(f"{d['token']}: {type(e).__name__} {e}")

    # — один шаг —
    def step(self) -> None:
        now = self.clock()
        self.hear()
        self.digest()
        if now >= self._poll:
            self._poll = now + POLL_SEC
            self.poll()
            self.digest()
        if not self.settle():
            return
        for d in self.s.q("SELECT * FROM deals WHERE state='SELLING' AND next_try<=? ORDER BY next_try, id", now):
            try:
                self.sell(d)
            except TROUBLE as e:       # беда с одной монетой не держит остальные
                self.trouble(d, e)
            else:
                self._bad.pop(d["id"], None)
            if self.s.one("SELECT 1 FROM txs WHERE state='pending'"):
                return
        for d in self.s.q("SELECT * FROM deals WHERE state='BUYING' AND next_try<=? ORDER BY id", now):
            if self.s.one("SELECT 1 FROM deals WHERE token=? AND state='SELLING'", d["token"]) and self.fresh(d["sig_ts"]):
                continue                   # сначала продать старое: иначе не разобрать, где чьё
            try:
                self.buy(d)
            except TROUBLE as e:
                self.trouble(d, e)
                continue
            return
        for d in self.s.q("SELECT * FROM deals WHERE state='OPEN' AND approved=0 AND next_try<=? LIMIT 1", now):
            try:
                self.approve(d, json.loads(d["route"]), self.amount(d)[0])      # заранее: продажа — одной транзакцией
            except TROUBLE as e:
                self.trouble(d, e)
            return
        if now >= self._moved:
            self._moved = now + MOVED_SEC
            self.moved()
        if now >= self._watch:
            self._watch = now + WATCH_SEC
            self.watch()
        elif now >= self._mark:
            self._mark = now + MARK_SEC
            with contextlib.suppress(RpcError):      # имя — только для вкладки, оценку не держит
                self.name()
            self.mark()


def clean_name(raw: Any) -> str:
    """Ответ symbol(): строка ABI или bytes32. Мусор — пустая строка."""
    try:
        b = bytes.fromhex(raw[2:])
    except (TypeError, ValueError):
        return ""
    b = b[64:64 + int.from_bytes(b[32:64], "big")] if len(b) > 32 else b
    return "".join(c for c in b[:200].decode("utf-8", "ignore") if c.isalnum() or c in "$_-.")[:16]


def notify(env: dict[str, str]) -> None:
    """«Жив» для systemd (WatchdogSec): главный цикл завис на чём угодно — служба перезапустится."""
    path = env.get("NOTIFY_SOCKET")
    if path:
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as c:
            c.sendto(b"WATCHDOG=1", "\0" + path[1:] if path[0] == "@" else path)


class Bell(threading.Thread):
    """Звонок: журнал переводов кошельков по WebSocket. Молчит или оборвался —
    соединение заново; пропущенное догоняет опрос (Copier.poll)."""

    def __init__(self, url: str, leaders: Callable[[], list[str]], out: queue.Queue[tuple[str, str, int, int]],
                 ring: threading.Event, dial: Callable[[str], Any] = core.ws_dial) -> None:
        super().__init__(daemon=True)
        self.url, self.leaders, self.out, self.ring, self.dial = url, leaders, out, ring, dial

    def session(self) -> None:
        want = self.leaders()
        if not want:
            return
        pads = ["0x" + word(x) for x in want]
        ws = core.Ws(self.url, self.dial)
        try:
            for i, topics in enumerate(([[T_TRANSFER], pads], [[T_TRANSFER], None, pads])):
                ws.send(json.dumps({"jsonrpc": "2.0", "id": i, "method": "eth_subscribe", "params": ["logs", {"topics": topics}]}).encode())
            quiet = 0
            while quiet < 3 and self.leaders() == want:
                m = ws.recv(20)
                if m is None:
                    quiet += 1
                    ws.send(b"", 9)
                    continue
                quiet = 0
                if m:
                    self.take(json.loads(m), want)
        finally:
            ws.close()

    def take(self, m: dict[str, Any], want: list[str]) -> None:
        if "error" in m:
            raise OSError("узел отказал в подписке")
        lg = m.get("params", {}).get("result")
        if isinstance(lg, dict) and not lg.get("removed"):
            for side in range(1, min(3, len(lg["topics"]))):      # чужая монета пишет Transfer и без получателя
                h = hit(lg, side)
                if h[0] in want:
                    self.out.put(h)
                    self.ring.set()

    def run(self) -> None:
        while True:
            try:
                self.session()
            except Exception as e:  # noqa: BLE001 — обрыв любой природы: просто заново
                log(f"звонок {self.url}: {type(e).__name__}, заново")
            time.sleep(5)


# ── команды владельца ───────────────────────────────────────────────────────
def load_key(env: dict[str, str]) -> Key | None:
    """Ключ — файл, который systemd показывает только службе (LoadCredential)."""
    return read_key(os.path.join(env.get("CREDENTIALS_DIRECTORY") or "/nonexistent", "wallet_key"))


def read_key(path: str) -> Key | None:
    try:
        with open(path, encoding="ascii") as f:
            h = f.read().strip()
    except OSError:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", h):
        return None
    return Key(bytes.fromhex(h))


def like(s: Store, path: str) -> str:
    """Новый свой кошелёк повторяет за теми же, что и первый, с теми же настройками; покупки включает владелец."""
    if s.one("SELECT 1 FROM leaders") is None:
        first = Store(path)
        for a in first.q("SELECT addr FROM leaders WHERE active=1"):
            with contextlib.suppress(ValueError):      # среди них свой же кошелёк — без него
                command(s, ["add", a["addr"]])
        for r in first.q("SELECT k, v FROM meta WHERE k LIKE 'set:%' AND k<>'set:enabled'"):
            s.put(r["k"], r["v"])
    return "кошелёк повторяет за: " + (", ".join(s.leaders()) or "никем — добавьте адрес во вкладке")


def set_key(path: str, ask: Callable[[str], str] = getpass.getpass, say: Callable[[str], str] = input) -> str:
    """Фраза или ключ — скрытым вводом; на диск идёт только ключ первого адреса, права 600."""
    if os.path.exists(path) and say("Ключ уже есть. Заменить? Старый кошелёк служба продавать перестанет (да/нет): ").strip().lower() != "да":
        raise SystemExit("оставлен прежний ключ")
    s = ask("Фраза НОВОГО кошелька (12 слов) или приватный ключ — ввод не виден: ").strip()
    try:
        key = Key(bytes.fromhex(s.removeprefix("0x")) if re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", s) else core.key_from_phrase(s))
    except ValueError as e:
        raise SystemExit(f"не принято: {e}") from None
    print("Адрес кошелька: " + key.address)
    d = os.path.dirname(path)
    for name in fnmatch.filter(os.listdir(d), "wallet_key*"):      # один ключ в двух службах: они спорили бы за номера транзакций
        other = read_key(os.path.join(d, name)) if name != os.path.basename(path) else None
        if other and other.address == key.address:
            raise SystemExit("не записано: этот кошелёк уже торгует, для второго нужен другой")
    if say("Это тот же адрес BNB Smart Chain, что в Trust Wallet? (да/нет): ").strip().lower() != "да":
        raise SystemExit("не записано: проверьте слова")
    fd, tmp = tempfile.mkstemp(dir=d)          # mkstemp: права 600 сразу
    with os.fdopen(fd, "w") as f:
        f.write(f"{key._d:064x}\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return key.address


def status(s: Store) -> str:
    n = {r[0]: r[1] for r in s.q("SELECT state, COUNT(*) FROM deals GROUP BY state")}
    c, g, m = (s.one(f"SELECT TOTAL({k}) FROM deals") for k in ("cost_usd", "got_usd", "mark_usd"))  # noqa: S608
    beat = int(time.time() - float(s.meta("beat") or 0))
    who = ", ".join(s.leaders()) or "никого"
    out = [f"покупки: {'ВКЛЮЧЕНЫ' if s.get('enabled') else 'выключены'}; служба: "
           + (f"жива ({beat} с назад)" if beat < 60 else "НЕ РАБОТАЕТ"),
           f"кошелёк: {s.meta('me') or 'ключа нет'}; BNB: {s.meta('bnb') or '?'}",
           "следим за: " + who,
           f"открыто {n.get(OPEN, 0)}, продаём {n.get(SELLING, 0)}, покупаем {n.get(BUYING, 0)}, закрыто {n.get(CLOSED, 0)}, пропущено {n.get(SKIPPED, 0)}",
           f"потрачено {c:.2f} $, получено {g:.2f} $, за открытые сейчас дадут {m:.2f} $, итог {g + m - c:+.2f} $"]
    for d in s.q("SELECT * FROM deals ORDER BY id DESC LIMIT 15"):
        out.append(f"  #{d['id']} {d['token']} {d['state']} −{d['cost_usd']:.2f} +{d['got_usd']:.2f} {d['reason']}")
    out += ["настройки:"] + [f"  {k} = {s.get(k)} — {v[3]}" for k, v in SETTINGS.items()]
    return "\n".join(out)


def command(s: Store, a: Sequence[str]) -> str:
    match list(a):
        case ["status"]:
            return status(s)
        case ["start"]:
            s.set("enabled", "1")
            return "покупки включены"
        case ["stop"]:
            s.set("enabled", "0")
            return "покупки остановлены; купленное продаётся вслед за ним, как раньше"
        case ["set", k, v]:
            return f"{k} = {s.set(k, v)}"
        case ["add", x] if is_addr(x.lower()) and x.lower() not in {Z, *s.own()}:      # правило 1: кошельки — только вручную
            s.db.execute("INSERT INTO leaders VALUES(?,1,?) ON CONFLICT(addr) DO UPDATE SET active=1", (x.lower(), int(time.time())))
            return "копируем " + x.lower()
        case ["remove", x] if s.db.execute("UPDATE leaders SET active=0 WHERE addr=?", (x.lower(),)).rowcount:
            return "новых покупок за ним не будет; открытые сделки продадим вслед за ним"
    raise ValueError("команды: status | start | stop | add АДРЕС | remove АДРЕС | set ИМЯ ЗНАЧЕНИЕ")


# ── закрытая вкладка владельца ───────────────────────────────────────────────
def prices(d: sqlite3.Row) -> dict[str, float]:
    """Просьба владельца 29.12.2026: «хочу видеть, по какой цене купили и по какой продали». Доллары за монету
    без комиссии сети; у открытой вместо продажи — сколько дадут сейчас. 0 — неизвестно.
    his_px — просьба владельца 30.12.2026: «чтобы видно было цену покупки трейдера»: его первая покупка,
    по которой мы вошли (та же, что у предела «выше его цены»), по курсу BNB нашей покупки."""
    one, full, left = 10.0 ** int(d["dec"] or -1), int(d["full"]), int(d["qty"])
    if one < 1 or not full:
        return {"buy_px": 0.0, "sell_px": 0.0, "his_px": 0.0}
    return {"buy_px": d["paid"] / full * one, "his_px": (d["at"] or 0) / WEI / d["rate"] * one if d["rate"] else 0.0,
            "sell_px": d["got_usd"] / full * one if d["state"] == CLOSED else d["mark_usd"] / left * one}


def snapshot(s: Store) -> dict[str, Any]:
    """Всё, что показывает вкладка (Wallet-Tracker, wt_bsccopy.py). Ключа здесь нет и взять его неоткуда."""
    def deals(where: str, limit: int) -> list[dict[str, Any]]:
        return [{"id": d["id"], "leader": d["leader"], "token": d["token"], "sym": d["sym"] or "", "state": d["state"],
                 "sig": d["sig_ts"], "bought": d["bought"] or 0, "closed": d["closed"] or 0, "cost": d["cost_usd"], "got": d["got_usd"],
                 "mark": d["mark_usd"], **prices(d), "moved": bool(d["moved"]), "why": d["reason"]}
                for d in s.q("SELECT d.*, m.v AS sym, n.v AS dec, (SELECT TOTAL(value * bnb_usd) / 1e18 FROM txs WHERE deal=d.id AND kind='buy' AND state<>'fail') AS paid, "  # noqa: S608 — условия из кода
                             "(SELECT bnb_usd FROM txs WHERE deal=d.id AND kind='buy' AND state<>'fail' ORDER BY id DESC LIMIT 1) AS at "
                             "FROM deals d LEFT JOIN meta m ON m.k='sym:' || d.token LEFT JOIN meta n ON n.k='dec:' || d.token WHERE "
                             + where + " LIMIT ?", limit)]

    def total(who: str = "") -> dict[str, Any]:
        r = s.q("""SELECT TOTAL(cost_usd) cost, TOTAL(got_usd) got, TOTAL(CASE WHEN state IN ('OPEN','SELLING') THEN mark_usd END) mark,
                   COUNT(CASE WHEN state IN ('BUYING','OPEN','SELLING') THEN 1 END) live,
                   COUNT(CASE WHEN state='CLOSED' AND cost_usd>0 THEN 1 END) closed,
                   COUNT(CASE WHEN state='CLOSED' AND cost_usd>0 AND got_usd>cost_usd THEN 1 END) wins,
                   TOTAL(CASE WHEN state='CLOSED' THEN got_usd-cost_usd END) closed_net,
                   COUNT(CASE WHEN state='SKIPPED' OR (state='CLOSED' AND cost_usd=0) THEN 1 END) skipped
                   FROM deals WHERE ? IN (leader, '')""", who)[0]
        return dict(r)

    def real(k: str) -> float | None:
        v = s.meta(k)
        return None if v is None else float(v)
    return {"ok": True, "now": int(time.time()), "beat": int(real("beat") or 0), "on": s.get("enabled"), "me": s.meta("me") or "",
            "bnb": real("bnb"), "bnb_usd": real("bnb_usd"), "reserve": real("reserve"),
            "set": {k: {"v": s.get(k), "lo": SETTINGS[k][1], "hi": SETTINGS[k][2]} for k in PANEL_SETS},
            "leaders": [{"addr": r["addr"], "active": bool(r["active"]), "added": r["added"], **total(r["addr"])}
                        for r in s.q("SELECT * FROM leaders WHERE active=1 OR addr IN (SELECT leader FROM deals "
                                     "WHERE state IN ('BUYING','OPEN','SELLING')) ORDER BY added, addr")],
            "total": total(),
            "open": deals("state IN ('BUYING','OPEN','SELLING') ORDER BY id DESC", 200),
            "closed": deals("state='CLOSED' AND cost_usd>0 ORDER BY closed DESC, id DESC", 50),
            "skipped": deals("state='SKIPPED' OR (state='CLOSED' AND cost_usd=0) ORDER BY id DESC", 30)}


def panel(s: Store, req: Any) -> dict[str, Any]:
    """Команда вкладки: те же команды и пределы, что у `sudo bsccopy`, и ни одной больше."""
    a = req.get("cmd") if isinstance(req, dict) else None
    if not isinstance(a, list) or not a or not all(isinstance(x, str) for x in a) or a[0] not in ("status", "start", "stop", "add", "remove", "set") \
            or (a[0] == "set" and a[1:2] and a[1] not in PANEL_SETS):
        return {"ok": False, "error": "bad"}
    if a != ["status"]:
        try:
            log(f"вкладка: {command(s, a)}")
        except ValueError:
            return {"ok": False, "error": "bad"}
    return snapshot(s)


class Panel(threading.Thread):
    """Сокет закрытой вкладки: строка JSON — ответ JSON. Пускает только пользователя API
    (номер говорит ядро); из сети сокет не виден, базы и ключа API не видит."""

    def __init__(self, db: str, path: str, uid: int) -> None:
        super().__init__(daemon=True)
        self.db, self.uid = db, uid
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        os.chmod(path, 0o666)  # noqa: S103 — кто пришёл, проверяет answer()
        self.srv.listen(8)

    def answer(self, s: Store, c: socket.socket) -> None:
        c.settimeout(3)
        _, uid, _ = struct.unpack("3i", c.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != self.uid:
            log(f"вкладка: чужой пользователь {uid} — отказ")
            return
        b = b""
        while not b.endswith(b"\n"):
            x = c.recv(4096)
            if not x or len(b) > 4096:
                return
            b += x
        c.sendall(json.dumps(panel(s, json.loads(b)), ensure_ascii=False).encode() + b"\n")

    def run(self) -> None:
        s = Store(self.db)
        while True:
            try:
                c, _ = self.srv.accept()
                with c:
                    self.answer(s, c)
            except Exception as e:  # noqa: BLE001 — битый запрос вкладку не останавливает
                log(f"вкладка: {type(e).__name__}")
                time.sleep(0.05)


def open_panel(db: str, env: dict[str, str]) -> None:
    """Нет пользователя или каталога — службе без вкладки жить можно."""
    try:
        Panel(db, os.path.join(env["RUNTIME_DIRECTORY"], "panel.sock"), pwd.getpwnam(env["BSCCOPY_PANEL_USER"]).pw_uid).start()
    except (KeyError, OSError) as e:
        log(f"без вкладки: {type(e).__name__}")


def serve(path: str, env: dict[str, str]) -> None:
    s, key = Store(path), load_key(env)
    open_panel(path, env)
    while key is None:                       # без ключа — ни одного запроса в сеть
        s.put("beat", time.time())
        log("ключа нет — жду (sudo bash tools/bsccopy-install.sh key)")
        notify(env)
        time.sleep(60)
        key = load_key(env)
    chain = Chain(Rpc(SIM_URLS), LOG_URLS, FAR_URLS, SEND_URLS)
    c, ring = Copier(s, chain, key), threading.Event()
    c.adopt()
    log(f"кошелёк {key.address}, покупки {'включены' if s.get('enabled') else 'выключены'}")
    now: list[list[str]] = [s.leaders()]
    for u in WS_URLS:
        Bell(u, lambda: now[0], c.bell, ring).start()
    beat = 0.0
    while True:
        try:
            c.step()
            if time.time() - beat > 20:
                beat = time.time()
                now[0] = s.leaders()
                s.put("bnb_usd", chain.bnb_usd())      # цена заранее: покупке ждать нечего
                s.put("reserve", c.reserve() / WEI)
                s.put("bnb", f"{chain.bnb(key.address) / WEI:.5f}")
                s.put("beat", beat)
        except (RpcError, RpcRevert) as e:
            log(f"сеть: {e}")
            time.sleep(1)
        except Exception as e:  # noqa: BLE001 — всё решённое на диске: следующий шаг начнёт с него
            log(f"сбой: {type(e).__name__} {traceback.extract_tb(e.__traceback__)[-1].lineno}")
            time.sleep(5)
        notify(env)
        ring.wait(0.3)
        ring.clear()


def main(argv: Sequence[str]) -> int:
    os.umask(0o077)
    path = os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/whale-bsccopy"), "bsccopy.db")
    if list(argv) == ["serve"]:
        serve(path, dict(os.environ))
    if len(argv) == 2 and argv[0] == "setkey":
        set_key(argv[1])
        return 0
    if len(argv) == 2 and argv[0] == "like":
        print(like(Store(path), argv[1]))
        return 0
    try:
        print(command(Store(path), argv))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
