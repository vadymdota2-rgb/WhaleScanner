# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Общее для торговли (autotrade_live.py) и бэктеста (autotrade_replay.py):
база бота только на чтение, коды сделок, имя бумаги на OKX, отбор
трейдеров, размер копии, публичный запрос к OKX, предел памяти.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sqlite3
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from decimal import Decimal, InvalidOperation
from typing import Any

OKX_API = "https://www.okx.com"
# Имена на OKX, которые отличаются от Hyperliquid (сверено по цене в ноябре
# 2026). Совпадение имени ничего не доказывает: xyz:STX — акции Seagate, а STX
# на OKX — токен Stacks; поэтому вход всё равно сверяет цену (±10 %, MATCH_TOL).
OKX_ALIASES = {"GOLD": "XAU", "SILVER": "XAG", "COPPER": "XCU", "PLATINUM": "XPT", "PALLADIUM": "XPD",
               "NATGAS": "NG", "BRENTOIL": "BZ", "SP500": "US500", "XYZ100": "US100", "ANTH": "ANTHROPIC",
               "ANT": "ANTHROPIC",   # xyz переименовала ANTH → ANT (29.11.2026: «ANT-USDT-SWAP нет на OKX»)
               "OAI": "OPENAI", "SMSN": "SAMSUNG", "SKHX": "SKHYNIX", "TCNT": "TENCENT"}
NANOS = 1_000_000_000
DAY_MS = 86_400_000
HOUR_MS = 3_600_000

# dir_code в hl_fills (hyperliquid_core.cpp, dirCode): 1, 2 — открытие лонга и
# шорта; 3–5 — закрытие лонга, шорта, разворот; 6, 7 — ликвидация лонга и
# шорта; 8 — иная. Закрытия — код от CLOSE_LONG, ликвидации — от LIQ_LONG.
OPEN_LONG, OPEN_SHORT, CLOSE_LONG, LIQ_LONG = 1, 2, 3, 6


def open_ro(path: str) -> sqlite3.Connection:
    """База бота — только на чтение: запись в неё невозможна даже по ошибке."""
    if not os.path.isfile(path):
        raise OSError(f"нет базы бота: {path}")
    con = sqlite3.connect("file:" + os.path.abspath(path) + "?mode=ro", uri=True)
    con.execute("PRAGMA query_only=1")
    return con


def is_perp(coin: str) -> bool:
    """Фьючерс (бессрочный): основная площадка (BTC, ETH, …) и HIP-3
    (xyz:TSLA, …). Спот у Hyperliquid — «@107» или «PURR/USDC» — не берём."""
    return bool(coin) and not coin.startswith("@") and "/" not in coin


# Неликвидные монеты (правило владельца 04.12.2026: «запрет торговать
# неликвидные монеты на крипте»): крипта — основная площадка Hyperliquid (не
# HIP-3: акции, золото — xyz:…); новую позицию открываем, только если оборот
# монеты на OKX ({монета}-USDT-SWAP) за 24 часа — от MIN_VOLUME_USD.
# Бэктест — оборот прошлых суток UTC по дневным свечам OKX.
MIN_VOLUME_USD = 10_000_000


def is_crypto(coin: str) -> bool:
    """Крипта: основная площадка Hyperliquid (BTC, kPEPE…), не HIP-3 (xyz:TSLA)."""
    return ":" not in coin


def okx_candidate(coin: str) -> tuple[str, float]:
    """Имя бумаги на OKX по имени на Hyperliquid и масштаб цены (сколько
    единиц OKX в одной единице Hyperliquid): kPEPE — 1000 PEPE."""
    base = coin.split(":", 1)[1] if ":" in coin else coin
    if ":" not in coin and len(base) > 1 and base[0] == "k" and base[1:].isupper():
        return base[1:], 1000.0
    return (OKX_ALIASES.get(base, base) if ":" in coin else base), 1.0


# Трейдеры для копирования (правила владельца 29.11.2026) — торговля и
# бэктест. Отбор — как рейтинг Hyperliquid во вкладке
# (Wallet-Tracker whale_api.load_perp_rank): сделка — каждая строка закрытия
# (closed_pnl не 0, flat или код 3–7), плюсовая — closed_pnl > 0;
# от TRADER_MIN_TRADES до TRADER_MAX_TRADES сделок (больше — бот), винрейт
# от TRADER_WINRATE % — точно, без округления (97,9 % — нет, хоть во вкладке
# и «98 %»; до 50 закрытий это значит — ни одного убытка), забаненные боты — нет.
# Плюс стиль: ни одна его позиция не держалась дольше TRADER_MAX_HOLD_MS, и
# сейчас нет открытой старше. Окно — LEADER_DAYS до начала суток (UTC), без
# будущего; список — раз в сутки.
# Против «залётных» (правило владельца 29.11.2026: «недавно торганул 6 раз в
# плюс, а потом его ликвидировало»): торгует давно — первая сделка не позже
# TRADER_MIN_AGE_DAYS до суток отбора; не одним заходом — полностью закрыл
# от TRADER_MIN_POSITIONS позиций (заходы, а не строки: одна позиция, закрытая
# пятью частями, — один заход; правило владельца 06.12.2026), и не в одни
# сутки — в TRADER_MIN_DAYS разных (UTC): шесть плюсов за вечер — не стиль, а удача; ни одной ликвидации за окно; прибыль закрытий — не
# меньше TRADER_MIN_PF × убытков (9 мелких плюсов не прячут один огромный минус).
LEADER_DAYS = 30
TRADER_MIN_TRADES = 5
TRADER_MAX_TRADES = 200
TRADER_WINRATE = 98   # правило владельца 03.12.2026 (было 99)
TRADER_MAX_HOLD_MS = 14 * 24 * 3_600_000   # правило владельца 06.12.2026 (было 7, потом 10 дней)
TRADER_MIN_AGE_DAYS = 14
TRADER_MIN_DAYS = 2
TRADER_MIN_POSITIONS = 3   # правило владельца 06.12.2026: заходы, а не строки закрытий
TRADER_MIN_PF = 2.0
# Не спасает позиции пополнениями (правило владельца 30.11.2026): его капитал
# на Hyperliquid вырос на TRADER_DEPOSIT_PCT % и больше от капитала при
# открытии позиции, пока эта позиция в убытке, — он докладывал деньги (копия
# так не может: стойло не пополняется). «Пара — ок»: таких позиций за 30 дней
# — не больше TRADER_MAX_DEPOSITS.
TRADER_DEPOSIT_PCT = 25
TRADER_MAX_DEPOSITS = 2
# Доливы в убыточную позицию (усреднение): «пара доливов — ок, 10 —
# фильтруем» — в одной позиции не больше TRADER_MAX_LOSS_ADDS (сделки одного
# долива в пределах LOSS_ADD_GAP_MS — один долив).
TRADER_MAX_LOSS_ADDS = 3
LOSS_ADD_GAP_MS = 60_000
# Доходность (правило владельца 03.12.2026: «фильтр по ROI»): итог его
# закрытий за окно — не меньше TRADER_MIN_ROI % от его капитала на самой
# ранней сделке окна. Винрейт 98 % на копейках от большого капитала — не тот,
# за кем стоит идти: стойло — доля его капитала, и наш доход — его ROI.
# Капитала нет (старые записи базы) — правило не пройдено.
TRADER_MIN_ROI = 10


def size_nanos(sz: Any) -> int | None:
    """Размер сделки (строка десятичная) — в нано-единицах монеты; мусор — None."""
    try:
        d = Decimal(str(sz)) * NANOS
    except (InvalidOperation, ValueError):
        return None
    return abs(int(d)) if d.is_finite() else None


def position_after(start: Any, sz: Any, side: Any) -> int | None:
    """Позиция кошелька после сделки, нано-единиц (лонг > 0): позиция до
    сделки (start_pos_nanos) плюс сделка по стороне (B — покупка). Чего-то
    нет — None."""
    n = size_nanos(sz)
    if start is None or n is None or side not in ("A", "B"):
        return None
    return int(start) + (n if side == "B" else -n)


def _num(v: Any) -> float:
    """Число из базы (текст или число); мусор, бесконечность и NaN — 0."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def trader_results(rows: Iterable[Any], until: int, since: int | None = None) -> dict[str, list[float]]:
    """Сделки кошельков (кошелёк, бумага, время, код, flat, closed_pnl,
    start_pos, размер, сторона[, цена, его капитал нано]) по кошельку, бумаге
    и времени → {кошелёк: [сделок, плюсовых, итог $, самая долгая позиция мс,
    первая сделка мс, разных суток (UTC) с полными закрытиями позиций, ликвидаций, сумма плюсов $, сумма
    минусов $, позиций с пополнением в убытке, наибольшее число доливов в
    убыток в одной позиции, его капитал $ на самой ранней сделке окна (0 —
    неизвестен), время этой сделки мс, полностью закрытых позиций]}. Полное
    закрытие — сделка, после которой позиция 0 или развёрнута: один заход,
    сколькими бы частями он ни закрывался. Пополнение в убытке — сделка по открытой
    позиции, когда она в убытке (по цене этой сделки от его средней), а его
    капитал больше капитала при её открытии на TRADER_DEPOSIT_PCT % и больше
    (позиция считается один раз). Долив в убыток — увеличение позиции по
    цене хуже его средней; сделки ближе LOSS_ADD_GAP_MS к прошлому доливу —
    тот же долив. Длительность — от
    сделки, открывшей позицию (было 0), до сделки, после которой 0 или
    разворот; открытая к until — до until; была уже в начале окна since
    (первая сделка по бумаге — с ненулевой позиции до неё) — держится как
    минимум с since (по умолчанию — until − LEADER_DAYS). Позиции до сделки
    нет в базе (старые записи) — её длительность не считается. Ликвидация —
    закрытие с кодом 6–8 в минус (ADL в плюс — не его ошибка, не ликвидация)."""
    since = until - LEADER_DAYS * DAY_MS if since is None else since
    out: dict[str, list[float]] = {}
    days: dict[str, set[int]] = {}
    key: tuple[str, str] | None = None
    pos: int | None = None
    opened: int | None = None
    fresh = False   # первая сделка кошелька по бумаге в окне
    avg, acct0 = 0.0, 0.0   # его средняя цена позиции и капитал при её открытии (0 — неизвестны)
    dep, adds, last_add = False, 0, -LOSS_ADD_GAP_MS   # в этой позиции: пополнял ли, доливов в убыток, время последнего

    def hold(r: list[float], till: int) -> None:
        if opened is not None and pos:
            r[3] = max(r[3], till - opened)

    for wallet, coin, ts, code, flat, nanos, start, sz, side, *more in rows:
        r = out.setdefault(str(wallet), [0, 0, 0.0, 0, int(ts), 0, 0, 0.0, 0.0, 0, 0, 0.0, 0, 0])
        r[4] = min(r[4], int(ts))
        px, acct = (_num(more[0]), _num(more[1]) / NANOS) if len(more) >= 2 else (0.0, 0.0)
        if acct > 0 and (r[11] <= 0 or int(ts) < r[12]):
            r[11], r[12] = acct, int(ts)   # капитал на самой ранней сделке окна — база ROI
        if (str(wallet), str(coin)) != key:
            if key is not None:
                hold(out[key[0]], until)
            key, pos, opened, fresh, avg, acct0 = (str(wallet), str(coin)), None, None, True, 0.0, 0.0
            dep, adds, last_add = False, 0, -LOSS_ADD_GAP_MS
        pnl = int(nanos or 0)
        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:
            r[0] += 1
            r[1] += pnl > 0
            r[2] += pnl / NANOS
            r[7 if pnl > 0 else 8] += abs(pnl) / NANOS
        if int(code or 0) >= LIQ_LONG and pnl < 0:
            r[6] += 1   # ликвидация (6, 7) или иная (8); ADL в плюс — нет
        was = int(start) if start is not None else pos if pos is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None
        after = position_after(was, sz, side)
        if was is None or after is None:
            pos, opened, fresh, avg, acct0, dep, adds, last_add = None, None, False, 0.0, 0.0, False, 0, -LOSS_ADD_GAP_MS
            continue
        losing = was != 0 and avg > 0 and px > 0 and was * (px - avg) < 0
        if losing and not dep and acct0 > 0 and acct * 100 >= acct0 * (100 + TRADER_DEPOSIT_PCT):
            dep = True
            r[9] += 1   # позиция в убытке, а капитал вырос — пополнял (позиция — один раз)
        if after != 0 and (was == 0 or (was > 0) != (after > 0)):
            avg, acct0, dep, adds, last_add = px, acct, False, 0, -LOSS_ADD_GAP_MS   # новая позиция: его цена и капитал
        elif abs(after) > abs(was) and avg > 0 and px > 0:
            if losing and int(ts) - last_add >= LOSS_ADD_GAP_MS:
                adds += 1
                r[10] = max(r[10], adds)                  # долил в убыток
            if losing:
                last_add = int(ts)
            avg = (abs(was) * avg + (abs(after) - abs(was)) * px) / abs(after)   # долил — средняя
        elif after == 0:
            avg, acct0, dep, adds, last_add = 0.0, 0.0, False, 0, -LOSS_ADD_GAP_MS
        if fresh and start is not None and int(start) != 0:
            opened = since   # позиция была до окна — держится как минимум с его начала
        fresh = False
        if was != 0 and (after == 0 or (after > 0) != (was > 0)):
            r[13] += 1   # позиция закрыта полностью (или развёрнута) — один заход
            days.setdefault(str(wallet), set()).add(int(ts) // DAY_MS)
            if opened is not None:
                r[3] = max(r[3], int(ts) - opened)        # закрыта или развёрнута
            opened = int(ts) if after != 0 else None
        elif was == 0 and after != 0:
            opened = int(ts)
        pos = after
    if key is not None:
        hold(out[key[0]], until)
    for w, d in days.items():
        out[w][5] = len(d)
    return out


def trader_rules(start: int) -> list[tuple[str, bool, Callable[[list[float]], bool]]]:
    """Правила отбора трейдеров на сутки с началом start, по порядку:
    [название, правило против «залётных», проверка итогов trader_results].
    Сделок от TRADER_MIN_TRADES до TRADER_MAX_TRADES, винрейт от
    TRADER_WINRATE (точно, без округления), позиции не дольше
    TRADER_MAX_HOLD_MS; не «залётный»: первая сделка не позже
    TRADER_MIN_AGE_DAYS до start, полностью закрыл от TRADER_MIN_POSITIONS
    позиций, и не в одни сутки — в TRADER_MIN_DAYS разных (UTC), ни одной ликвидации, плюсов не меньше TRADER_MIN_PF ×
    минусов, пополнял
    счёт, пока позиция в убытке, не больше TRADER_MAX_DEPOSITS раз, доливал
    в убыток не больше TRADER_MAX_LOSS_ADDS раз в одной позиции; ROI за окно
    (итог закрытий / капитал на самой ранней сделке) — от TRADER_MIN_ROI %."""
    return [(f"{TRADER_MIN_TRADES}–{TRADER_MAX_TRADES} закрытий", False, lambda r: TRADER_MIN_TRADES <= r[0] <= TRADER_MAX_TRADES),
            (f"винрейт от {TRADER_WINRATE} %", False, lambda r: 100 * r[1] >= TRADER_WINRATE * r[0]),
            (f"позиции не дольше {TRADER_MAX_HOLD_MS // DAY_MS} дней", False, lambda r: r[3] <= TRADER_MAX_HOLD_MS),
            (f"торгует от {TRADER_MIN_AGE_DAYS} дней", True, lambda r: r[4] <= start - TRADER_MIN_AGE_DAYS * DAY_MS),
            (f"полностью закрыл от {TRADER_MIN_POSITIONS} позиций", True, lambda r: r[13] >= TRADER_MIN_POSITIONS),
            (f"закрывал позиции минимум в {TRADER_MIN_DAYS} разных днях", True, lambda r: r[5] >= TRADER_MIN_DAYS),
            ("без ликвидаций", True, lambda r: r[6] == 0),
            (f"плюсов не меньше {TRADER_MIN_PF:g} × минусов", True, lambda r: r[7] >= TRADER_MIN_PF * r[8]),
            (f"пополнял счёт в убытке не больше {TRADER_MAX_DEPOSITS} раз", True, lambda r: r[9] <= TRADER_MAX_DEPOSITS),
            (f"доливов в убыток не больше {TRADER_MAX_LOSS_ADDS} в позиции", True, lambda r: r[10] <= TRADER_MAX_LOSS_ADDS),
            (f"ROI за {LEADER_DAYS} дней от {TRADER_MIN_ROI} %", False,
             lambda r: r[11] > 0 and 100 * r[2] >= TRADER_MIN_ROI * r[11])]


def pick_traders(res: dict[str, list[float]], start: int) -> dict[str, list[float]]:
    """Отобранные из trader_results на сутки с началом start — прошли все trader_rules."""
    rules = trader_rules(start)
    return {w: r for w, r in res.items() if all(ok(r) for _, _, ok in rules)}


def trader_funnel(res: dict[str, list[float]], start: int) -> dict[str, list[list[Any]]]:
    """Отбор по шагам — какое правило сколько отсеивает: steps — [правило,
    сколько кошельков прошло его и все прежние], первая строка — все
    кошельки, последняя — отобранные; without — [правило «залётных»,
    сколько было бы отобрано без него одного]."""
    rules = trader_rules(start)
    rows = list(res.values())
    steps: list[list[Any]] = [["все кошельки с закрытиями", len(rows)]]
    for name, _, ok in rules:
        rows = [r for r in rows if ok(r)]
        steps.append([name, len(rows)])
    good = [r for r in res.values() if all(ok(r) for _, anti, ok in rules if not anti)]
    anti = [(name, ok) for name, is_anti, ok in rules if is_anti]
    without = [[name, sum(all(ok(r) for j, (_, ok) in enumerate(anti) if j != i) for r in good)]
               for i, (name, _) in enumerate(anti)]
    return {"steps": steps, "without": without}


COPY_CLOSE_PCT = 90   # трейдер закрыл 90 % позиции (от самой большой за копию) и больше — закрываем всё


def copy_closed(his: int, peak: int) -> bool:
    """Трейдер закрыл COPY_CLOSE_PCT % позиции и больше: его позиция сейчас
    (по модулю) — не больше остатка от самой большой (целыми, без погрешности)."""
    return abs(his) * 100 <= abs(peak) * (100 - COPY_CLOSE_PCT)


# Плечо копии — как у трейдера, но не выше этого (правило владельца 29.11.2026:
# «всё, что выше 10 плеча, ставим 10»).
COPY_MAX_LEV = 10
# Изолированная (правило владельца 03.12.2026: «на изолированной марже
# максимум до 50 % от стойла и на ×5»): маржа позиции — не больше
# ISO_MAX_SHARE стойла (с доливами и докладкой маржи тоже), плечо — не выше
# ISO_MAX_LEV.
ISO_MAX_SHARE = 0.5
ISO_MAX_LEV = 5
# Кросс (правило владельца 30.11.2026): весь его капитал — половина стойла,
# вторая половина — запас против ликвидации; доливы кросса — тоже в этой
# половине (иначе они съели бы запас).
COPY_CROSS_SHARE = 0.5
# Стоп-кран (правило владельца 05.12.2026): мы зеркалим трейдера, поэтому
# по кроссу теряем не больше половины стойла — столько дала бы его полная
# ликвидация. Убыток всех наших кросс-копий трейдера больше этого с допуском
# BRAKE_TOL — зеркало сломано (он докладывал деньги на счёт, обвал быстрее
# опроса, сбой) — закрываем их по рынку. У изолированной предел уже есть:
# убыток не больше маржи позиции.
BRAKE_TOL = 0.10


def brake_limit(slot_cap: float) -> float:
    """Убыток кросс-копий трейдера в стойле slot_cap, после которого — стоп-кран."""
    return COPY_CROSS_SHARE * slot_cap * (1 + BRAKE_TOL)


def copy_add_max(cross: bool) -> float:
    """До какой доли стойла маржа позиции с доливами: кросс — COPY_CROSS_SHARE,
    изолированная — ISO_MAX_SHARE."""
    return COPY_CROSS_SHARE if cross else ISO_MAX_SHARE


def copy_size(avail: float, notional: float, lev: float, acct: float, margin: float = 0.0,
              cross: bool = False) -> tuple[float, int]:
    """Копия трейдера в стойле avail (правила владельца 29.11.2026) → (наша
    маржа $, наше плечо); его капитала acct нет — (0, плечо).

    Изолированная у него — и у нас: маржа — та же доля стойла, какую он
    вложил в позицию от своего капитала (его маржа margin; её нет — его
    позиция notional / его плечо lev; плечо неизвестно — notional /
    COPY_MAX_LEV), не больше ISO_MAX_SHARE стойла; плечо — его, выше
    ISO_MAX_LEV — ISO_MAX_LEV (неизвестно — ISO_MAX_LEV). Плечо не выше его —
    ликвидация не ближе, чем у него.

    Кросс у него (cross) — и у нас кросс: весь его капитал — половина
    стойла (COPY_CROSS_SHARE; вторая — запас против ликвидации): наша
    позиция — половина стойла × его позиция / его капитал, не больше
    COPY_MAX_LEV половин стойла; плечо на OKX —
    COPY_MAX_LEV (у кросса оно задаёт лишь начальную маржу: позиция /
    плечо — та маржа, что занята от стойла); ликвидацию держит весь счёт."""
    known = math.isfinite(lev) and lev >= 1
    ours = min(ISO_MAX_LEV, int(lev)) if known else ISO_MAX_LEV
    if not (math.isfinite(avail) and avail > 0 and math.isfinite(acct) and acct > 0):
        return 0.0, COPY_MAX_LEV if cross else ours
    if cross:
        e = notional / acct
        return (avail * COPY_CROSS_SHARE * min(1.0, e / COPY_MAX_LEV), COPY_MAX_LEV) if math.isfinite(e) and e > 0 \
            else (0.0, COPY_MAX_LEV)
    m = margin if math.isfinite(margin) and margin > 0 else notional / (lev if known else COPY_MAX_LEV)
    if not (math.isfinite(m) and m > 0):
        return 0.0, ours
    return avail * min(ISO_MAX_SHARE, m / acct), ours


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


# ── публичные запросы OKX с сервера: торговле — в первую очередь ───────────
# Правило владельца 05.12.2026: «так же в приоритете запросы на OKX для
# автоторговли». Публичный API OKX ограничен на адрес сервера и на каждый
# путь отдельно (за 2 секунды); его делят служба торговли, ночной бэктест и
# API Wallet-Tracker (цены токенов, каталоги, фандинг). Приватные запросы
# (ордера, позиции) ограничены на ключ — их делить не с кем. Учёт — общий
# файл okx_budget.json в каталоге модуля под flock:
#
#     {"auto_at": мс — признак жизни службы (0 — не было),
#      "ep": {"<путь>": {"<секунда UTC>": [запросов всех, из них торговли]}}}
#
# Правило (okx_decide; то же — Wallet-Tracker wt_hl_budget.okx_decide, общие
# случаи — tests/okx_budget_cases.json): торговля не ждёт никого (её
# запросов мало; только запись); остальные — до предела пути за
# OKX_WINDOW_S секунды, а на путях торговли (OKX_TRADE_PATHS), пока служба
# жива, — до половины предела: вторая половина — торговле.
OKX_WINDOW_S = 2
OKX_LIMITS = {"/api/v5/market/ticker": 20, "/api/v5/market/tickers": 20, "/api/v5/market/books": 40,
              "/api/v5/market/candles": 40, "/api/v5/market/history-candles": 20, "/api/v5/market/index-tickers": 20,
              "/api/v5/public/instruments": 20, "/api/v5/public/funding-rate": 20,
              "/api/v5/public/funding-rate-history": 10, "/api/v5/public/open-interest": 20,
              "/api/v5/public/underlying": 20}
OKX_LIMIT_DEFAULT = 5          # путь не в списке (статистика rubik, объявления) — с запасом
OKX_TRADE_PATHS = frozenset({"/api/v5/market/ticker", "/api/v5/public/instruments"})
OKX_ALIVE_MS = 120_000
OKX_BUDGET_FILE = "okx_budget.json"
OKX_PATH = re.compile(r"/api/v5/[a-z0-9/-]{1,64}")
okx_budget_path: str | None = None   # файл учёта (служба и бэктест — в каталоге модуля); None — без учёта


def _cnt(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100_000 else None


def okx_decide(led: object, ep: str, trade: bool, now_ms: int) -> tuple[dict[str, Any], bool, int]:
    """Правило учёта OKX: прочистить запись (старше окна и порча — вон),
    решить, можно ли запрос по пути ep, и если можно — записать. trade —
    запрос службы торговли (всегда можно; заодно её признак жизни). →
    (запись, можно, сколько ещё можно по этому пути)."""
    led = led if isinstance(led, dict) else {}
    now_s = now_ms // 1000
    keep: dict[str, dict[str, list[int]]] = {}
    raw = led.get("ep")
    for path, cells in raw.items() if isinstance(raw, dict) else ():
        if not (isinstance(path, str) and OKX_PATH.fullmatch(path) and isinstance(cells, dict)):
            continue
        for k, v in cells.items():
            if not (isinstance(k, str) and 0 < len(k) <= 12 and k.isascii() and k.isdigit()
                    and now_s - OKX_WINDOW_S < int(k) <= now_s and isinstance(v, list) and len(v) == 2):
                continue
            t, a = _cnt(v[0]), _cnt(v[1])
            if t is not None and a is not None and a <= t:
                keep.setdefault(path, {})[k] = [t, a]
    at = led.get("auto_at")
    at = at if isinstance(at, int) and not isinstance(at, bool) else 0
    alive = at <= now_ms and now_ms - at < OKX_ALIVE_MS
    limit = OKX_LIMITS.get(ep, OKX_LIMIT_DEFAULT)
    room = limit - (limit // 2 if alive and ep in OKX_TRADE_PATHS and not trade else 0)
    used = sum(v[0] for v in keep.get(ep, {}).values())
    ok = bool(OKX_PATH.fullmatch(ep)) and (trade or used + 1 <= room)
    if ok:
        cell = keep.setdefault(ep, {}).setdefault(str(now_s), [0, 0])
        cell[0] += 1
        cell[1] += 1 if trade else 0
        used += 1
    return {"auto_at": now_ms if trade else at, "ep": keep}, ok, room - used


def ledger_update(path: str, fn: Callable[[object], tuple[dict[str, Any], bool]]) -> bool | None:
    """Общий файл учёта под flock: прочитать (порча, больше 1 МБ — с нуля),
    решить fn, записать. → решение fn; файл недоступен — None."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o660)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = b""
        while len(raw) <= 1 << 20:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            raw += chunk
        try:
            led: object = json.loads(raw)
        except ValueError:
            led = {}
        out, ok = fn(led)
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(out, separators=(",", ":")).encode(), 0)
        return ok
    except OSError:
        return None
    finally:
        os.close(fd)


def okx_take(path: str, ep: str, trade: bool, now_ms: int | None = None) -> bool | None:
    """Запрос OKX по пути ep через общий учёт: True — можно (записан), False —
    нельзя, None — учёт недоступен."""
    now = now_ms if now_ms is not None else int(time.time() * 1000)

    def fn(led: object) -> tuple[dict[str, Any], bool]:
        out, ok, _left = okx_decide(led, ep, trade, now)
        return out, ok
    return ledger_update(path, fn)


def okx_wait(ep: str, tries: int = 40, pause: float = 0.25) -> bool:
    """Бэктест (не торговля): ждать места по пути ep в общем учёте — до
    tries × pause секунд (окно — 2 с, место освобождается быстро). → можно
    ли запрос; учёта нет — можно (как до общего учёта); не дождался —
    нельзя: запроса нет, бэктест берёт кеш (как при сбое сети), а
    торговле её место остаётся."""
    if okx_budget_path is None:
        return True
    for _ in range(tries):
        if okx_take(okx_budget_path, ep, False) is not False:
            return True
        time.sleep(pause)
    return False


# ── транспорт: напрямую, без перенаправлений, TLS не старше 1.2 ──────────────

def tls_context() -> ssl.SSLContext:
    """TLS к биржам: сертификат и имя сервера проверяются, версия — не старше
    1.2 независимо от системного конфига OpenSSL (на Debian 13 системный
    минимум — MINIMUM_SUPPORTED)."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = max(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Перенаправление — отказ (взломанный или подменённый ответ не уведёт
    запрос на чужой или внутренний адрес)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise urllib.error.URLError(f"перенаправление на {urllib.parse.urlsplit(newurl).netloc} — отказ")


def direct_opener(no_redirect: urllib.request.HTTPRedirectHandler) -> urllib.request.OpenerDirector:
    """«Открывалка» к биржам: прокси из окружения не берётся (пустой
    ProxyHandler), перенаправления — отказ (no_redirect), TLS — tls_context."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), no_redirect,
                                       urllib.request.HTTPSHandler(context=tls_context()))


OPENER = direct_opener(NoRedirect())


def okx_public(path: str, params: dict[str, Any]) -> object:
    """GET публичного API OKX (ключ не нужен) → data; ошибка OKX — None.
    Сначала — общий учёт OKX сервера (торговле — в первую очередь): места
    не дождались — тоже None, без запроса."""
    if not okx_wait(path):
        return None
    url = OKX_API + path + "?" + urllib.parse.urlencode(params)
    # Без своего User-Agent OKX отвечает 403 стандартному urllib.
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; backtest)"})
    with OPENER.open(req, timeout=20) as r:
        try:
            got = json.loads(r.read(16 << 20))
        except (ValueError, RecursionError):   # не JSON или сверхглубокая вложенность — как ошибка OKX
            return None
    return got.get("data") if isinstance(got, dict) and str(got.get("code")) == "0" else None


def limit_memory(mb: int) -> None:
    """Жёсткий предел памяти процесса (RLIMIT_AS): дальше — MemoryError и
    понятный выход, а не съеденная память сервера, где живут бот и API."""
    if mb <= 0:
        return
    import resource  # noqa: PLC0415 — только Unix; нужен лишь при пределе памяти
    cap = mb * 1024 * 1024
    _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        cap = min(cap, hard)
    resource.setrlimit(resource.RLIMIT_AS, (cap, hard))


def out_of_memory(e: BaseException, capped: bool) -> bool:
    """Упёрлись в предел памяти? Python говорит MemoryError, но SQLite на
    нехватке памяти — по-разному в разных сборках: sqlite3.Error «out of
    memory» или SystemError (функция вернула ошибку без исключения — так
    падает модуль sqlite3, когда malloc отказал). SystemError считаем
    нехваткой только под пределом памяти: без него это настоящая ошибка."""
    if isinstance(e, MemoryError):
        return True
    if isinstance(e, sqlite3.Error) and "memory" in str(e).lower():
        return True
    return capped and isinstance(e, SystemError)
