# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Правила торговли (autotrade_live.py) отдельно от службы: база бота только
на чтение, коды сделок, имя бумаги на OKX, отбор трейдеров, размер копии,
общий учёт публичных запросов OKX, транспорт к биржам. Бэктест удалён
(правило владельца 06.12.2026: «с него толку 0»).
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sqlite3
import ssl
import statistics
import time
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
    (xyz:TSLA, …). Спот у Hyperliquid — «@107» или «PURR/USDC» — и рынки
    событий — «#1890» (13.12.2026) — не берём."""
    return bool(coin) and not coin.startswith(("@", "#")) and "/" not in coin


# Неликвидные монеты (правило владельца 04.12.2026: «запрет торговать
# неликвидные монеты на крипте»): крипта — основная площадка Hyperliquid (не
# HIP-3: акции, золото — xyz:…); новую позицию открываем, только если оборот
# монеты на OKX ({монета}-USDT-SWAP) за 24 часа — от MIN_VOLUME_USD.
# Правило владельца 06.12.2026: порог ниже (было 10 млн $), но разумно —
# вход по рынку не больше MAX_VOLUME_SHARE суточного оборота монеты (больше —
# позиция урезается до него): на 3 млн $ — до 3 000 $, на 100 млн $ — до 100 000 $.
# Доливы — лимитом мейкера (цену не двигают) — без этого предела.
MIN_VOLUME_USD = 3_000_000
MAX_VOLUME_SHARE = 0.001


def volume_cap(vol: float) -> float:
    """Наибольший вход по рынку, $, при суточном обороте монеты vol $."""
    return max(0.0, vol) * MAX_VOLUME_SHARE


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


# Трейдеры для копирования — кандидаты торговли (торгуем только с
# сохранёнными владельцем, 06.12.2026). Правило владельца 11.12.2026 («отбор,
# который бы сделал гений»): вопрос не «кто заработал больше всех», а «за кем
# наша копия — с опозданием и комиссией — заработает и дальше». Окно —
# LEADER_DAYS до начала суток (UTC), без будущего; список — раз в сутки; всё —
# из базы бота (ни одного запроса к Hyperliquid). Позиция — заход от нуля до
# нуля (или разворота), сколькими частями ни закрывалась бы.
#
# Отсев (trader_rules):
# - мало истории — меньше TRADER_MIN_POSITIONS полностью закрытых позиций
#   (меньше — ещё удача, а не умение);
# - молодой — первая сделка окна позже TRADER_MIN_AGE_DAYS до суток отбора;
# - бросил — последняя сделка раньше TRADER_ACTIVE_DAYS до суток отбора;
# - скальпер — позиций короче TRADER_SHORT_MS TRADER_SHORT_PCT % и больше
#   (копия через минуту не успеет);
# - нет запаса на опоздание — средний ход цены в его пользу за позицию (от его
#   средней входа до средней выхода) меньше TRADER_MIN_EDGE_PCT %: минута
#   опоздания и комиссии съедают около 0,15–0,2 %;
# - (правило «позиции не дольше 14 дней» снято 11.12.2026: на полугодии хоть
#   одна долгая позиция есть почти у всех; копия держит, сколько держит он);
# - ликвидации — хоть одна;
# - «бомба» — убыток одной позиции больше TRADER_MAX_LOSS_PCT % его капитала
#   при её открытии;
# - усредняет убытки — доливал в убыточную позицию (цена долива хуже его
#   средней) в каждой TRADER_AVGDOWN_PART-й позиции и чаще;
# - пополнял счёт, пока позиция в убытке, больше TRADER_MAX_DEPOSITS раз
#   (капитал вырос на TRADER_DEPOSIT_PCT % от капитала при открытии — копия
#   так не может: стойло не пополняется);
# - робот или маркет-мейкер — оборот больше TRADER_MAX_TURNOVER его капиталов
#   (на самой ранней сделке окна) в сутки; капитал неизвестен — не пройдено;
# - профит-фактор (плюсы закрытий / минусы) ниже TRADER_MIN_PF;
# - умение не доказано — дефлированный коэффициент Шарпа (score) ниже
#   TRADER_MIN_DSR %: дневной доход (закрытия / его капитал) за окно за вычетом
#   беты к BTC (рост рынка — не умение), с поправкой на асимметрию и толстые
#   хвосты (Mertens, 2002) и на то, что лучших выбираем из многих (Bailey и
#   López de Prado, 2014).
# Порядок кандидатов — по нему же; похожий на кого-то выше (корреляция
# дневного дохода больше TRADER_TWIN_CORR) — «близнец»: один трейдер с двойным
# риском.
LEADER_DAYS = 180
TRADER_MIN_POSITIONS = 25
TRADER_MIN_AGE_DAYS = 60
TRADER_ACTIVE_DAYS = 14
TRADER_SHORT_MS = 20 * 60_000
TRADER_SHORT_PCT = 50
TRADER_MIN_EDGE_PCT = 0.3
TRADER_MAX_LOSS_PCT = 25
TRADER_AVGDOWN_PART = 3
TRADER_DEPOSIT_PCT = 25
TRADER_MAX_DEPOSITS = 2
TRADER_MAX_TURNOVER = 50
TRADER_MIN_PF = 1.5
TRADER_MIN_DSR = 50
TRADER_TWIN_CORR = 0.6
TWINS_MAX = 200   # близнецов ищем среди первых (попарное сравнение — не на всех)
GAMMA = 0.5772156649015329   # постоянная Эйлера — Маскерони (ожидание максимума)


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


def trader_results(rows: Iterable[Any], until: int, since: int | None = None,
                   daily: dict[str, dict[int, float]] | None = None,
                   btc: dict[int, tuple[int, float]] | None = None,
                   ledger: dict[str, list[tuple[int, float]]] | None = None) -> dict[str, list[float]]:
    """Сделки кошельков (кошелёк, бумага, время, код, flat, closed_pnl,
    start_pos, размер, сторона[, цена, его капитал нано]) по кошельку, бумаге
    и времени → {кошелёк: [0 сделок, 1 плюсовых, 2 итог $, 3 самая долгая
    позиция мс, 4 первая сделка мс, 5 разных суток (UTC) с полными закрытиями,
    6 ликвидаций, 7 сумма плюсов $, 8 сумма минусов $, 9 позиций с
    пополнением в убытке, 10 его капитал $ на самой ранней сделке окна (0 —
    неизвестен), 11 время этой сделки мс, 12 полностью закрытых позиций,
    13 последняя сделка мс, 14 позиций короче TRADER_SHORT_MS, 15 сумма хода
    цены в его пользу за позицию (доля), 16 позиций с известным ходом, 17
    наибольший убыток позиции (доля его капитала при открытии), 18 позиций с
    доливом в убыток, 19 оборот в его капиталах (каждая сделка — от его
    капитала на неё), 20 коэффициент Шарпа, 21 дефлированный Шарп (20–21 —
    score; до него 0 и −1), 22 итог в его капиталах (доля: каждая сделка — от
    его капитала на неё; столько заработала бы копия — пополнения ROI не
    раздувают, проверка на сервере 13.12.2026)]}. Капитал на сделку
    неизвестен — её оборот и итог — от капитала на самой ранней сделке окна.

    Полное закрытие — сделка, после которой позиция 0 или развёрнута: один
    заход, сколькими бы частями он ни закрывался. Ход позиции — от его
    средней входа до его средней выхода (частичные закрытия — тоже), только
    у позиций, открытых в окне. Пополнение в убытке — сделка по открытой
    позиции, когда она в убытке (по цене этой сделки от его средней), а его
    капитал больше капитала при её открытии на TRADER_DEPOSIT_PCT % и больше
    (позиция считается один раз). Долив в убыток — позиция выросла сделкой по
    цене хуже его средней. Длительность — от сделки, открывшей позицию (было
    0), до сделки, после которой 0 или разворот; открытая к until — до until;
    была уже в начале окна since (первая сделка по бумаге — с ненулевой
    позиции до неё) — держится как минимум с since (по умолчанию — until −
    LEADER_DAYS). Позиции до сделки нет в базе (старые записи) — её
    длительность не считается. Ликвидация — закрытие с кодом 6–8 в минус (ADL
    в плюс — не его ошибка, не ликвидация).

    daily — сюда дневной доход кошелька {сутки: доля капитала} (закрытия /
    его капитал на той сделке); btc — цена BTC на последней сделке суток
    {сутки: (время мс, цена)} — для беты в score. ledger — настоящие
    пополнения счёта {кошелёк: [(время мс, $)]} (сверка с Hyperliquid,
    13.12.2026): есть — «пополнял в убытке» по ним (пополнений с открытия
    позиции до сделки в убытке — на TRADER_DEPOSIT_PCT % её капитала при
    открытии и больше; капитал неизвестен — любое), а не по росту капитала
    (тот растёт и от прибыли других позиций)."""
    since = until - LEADER_DAYS * DAY_MS if since is None else since
    out: dict[str, list[float]] = {}
    days: dict[str, set[int]] = {}
    key: tuple[str, str] | None = None
    pos: int | None = None
    opened: int | None = None
    fresh = False   # первая сделка кошелька по бумаге в окне
    avg, acct0 = 0.0, 0.0   # его средняя цена позиции и капитал при её открытии (0 — неизвестны)
    dep = False   # пополнял ли в этой позиции
    down = False  # доливал ли в убыток в этой позиции
    pos_pnl = exit_q = exit_v = 0.0   # итог позиции $, закрыто (нано) и на сколько $·нано
    unknown: dict[str, list[float]] = {}   # кошелёк → [оборот $, итог $] сделок без капитала

    def hold(r: list[float], till: int) -> None:
        if opened is not None and pos:
            r[3] = max(r[3], till - opened)

    for wallet, coin, ts, code, flat, nanos, start, sz, side, *more in rows:
        r = out.setdefault(str(wallet), [0, 0, 0.0, 0, int(ts), 0, 0, 0.0, 0.0, 0, 0.0, 0, 0,
                                         0, 0, 0.0, 0, 0.0, 0, 0.0, 0.0, -1.0, 0.0])
        r[4] = min(r[4], int(ts))
        r[13] = max(r[13], int(ts))
        px, acct = (_num(more[0]), _num(more[1]) / NANOS) if len(more) >= 2 else (0.0, 0.0)
        if acct > 0 and (r[10] <= 0 or int(ts) < r[11]):
            r[10], r[11] = acct, int(ts)   # капитал на самой ранней сделке окна — база ROI
        if (str(wallet), str(coin)) != key:
            if key is not None:
                hold(out[key[0]], until)
            key, pos, opened, fresh, avg, acct0, dep = (str(wallet), str(coin)), None, None, True, 0.0, 0.0, False
            down, pos_pnl, exit_q, exit_v = False, 0.0, 0.0, 0.0
        pnl = int(nanos or 0)
        if pnl != 0 or flat == 1 or int(code or 0) >= CLOSE_LONG:
            r[0] += 1
            r[1] += pnl > 0
            r[2] += pnl / NANOS
            r[7 if pnl > 0 else 8] += abs(pnl) / NANOS
        if int(code or 0) >= LIQ_LONG and pnl < 0:
            r[6] += 1   # ликвидация (6, 7) или иная (8); ADL в плюс — нет
        if pnl != 0 and acct > 0 and daily is not None:
            day = daily.setdefault(str(wallet), {})
            day[int(ts) // DAY_MS] = day.get(int(ts) // DAY_MS, 0.0) + pnl / NANOS / acct
        if btc is not None and coin == "BTC" and px > 0 and int(ts) >= btc.get(int(ts) // DAY_MS, (-1, 0.0))[0]:
            btc[int(ts) // DAY_MS] = (int(ts), px)
        n = size_nanos(sz)
        if acct > 0:   # оборот и итог — в его капиталах на сделку
            r[19] += (n or 0) / NANOS * px / acct
            r[22] += pnl / NANOS / acct
        else:          # капитал неизвестен — от капитала на самой ранней сделке окна (в конце)
            u = unknown.setdefault(str(wallet), [0.0, 0.0])
            u[0], u[1] = u[0] + (n or 0) / NANOS * px, u[1] + pnl / NANOS
        was = int(start) if start is not None else pos if pos is not None else 0 if code in (OPEN_LONG, OPEN_SHORT) else None
        after = position_after(was, sz, side)
        if was is None or after is None:
            pos, opened, fresh, avg, acct0, dep = None, None, False, 0.0, 0.0, False
            down, pos_pnl, exit_q, exit_v = False, 0.0, 0.0, 0.0
            continue
        pos_pnl += pnl / NANOS if was != 0 else 0.0
        losing = was != 0 and avg > 0 and px > 0 and was * (px - avg) < 0
        if losing and not dep and (_deposited(ledger, str(wallet), since if opened is None else opened, int(ts), acct0)
                                   if ledger is not None else acct0 > 0 and acct * 100 >= acct0 * (100 + TRADER_DEPOSIT_PCT)):
            dep = True
            r[9] += 1   # позиция в убытке, а он пополнил счёт (позиция — один раз)
        same = after != 0 and was != 0 and (after > 0) == (was > 0)
        if losing and same and abs(after) > abs(was):
            down = True   # долил в убыточную — усредняет против себя
        if same and abs(after) < abs(was):
            exit_q, exit_v = exit_q + abs(was) - abs(after), exit_v + (abs(was) - abs(after)) * px
        old_avg, old_acct0, old_open = avg, acct0, opened
        if after != 0 and (was == 0 or (was > 0) != (after > 0)):
            avg, acct0, dep = px, acct, False   # новая позиция: его цена и капитал
        elif abs(after) > abs(was) and avg > 0 and px > 0:
            avg = (abs(was) * avg + (abs(after) - abs(was)) * px) / abs(after)   # долил — средняя
        elif after == 0:
            avg, acct0, dep = 0.0, 0.0, False
        if fresh and start is not None and int(start) != 0:
            opened = since   # позиция была до окна — держится как минимум с его начала
        fresh = False
        if was != 0 and (after == 0 or (after > 0) != (was > 0)):
            r[12] += 1   # позиция закрыта полностью (или развёрнута) — один заход
            days.setdefault(str(wallet), set()).add(int(ts) // DAY_MS)
            if opened is not None:
                r[3] = max(r[3], int(ts) - opened)        # закрыта или развёрнута
            exit_q, exit_v = exit_q + abs(was), exit_v + abs(was) * px
            if old_avg > 0 and px > 0:   # открыта в окне — ход и длительность известны
                r[15] += (1 if was > 0 else -1) * (exit_v / exit_q - old_avg) / old_avg
                r[16] += 1
                if old_open is not None and int(ts) - old_open < TRADER_SHORT_MS:
                    r[14] += 1
            if old_acct0 > 0 and pos_pnl < 0:
                r[17] = max(r[17], -pos_pnl / old_acct0)
            r[18] += down
            down, pos_pnl, exit_q, exit_v = False, 0.0, 0.0, 0.0
            opened = int(ts) if after != 0 else None
        elif was == 0 and after != 0:
            opened = int(ts)
        pos = after
    if key is not None:
        hold(out[key[0]], until)
    for w, d in days.items():
        out[w][5] = len(d)
    for w, (val, got) in unknown.items():
        if out[w][10] > 0:
            out[w][19] += val / out[w][10]
            out[w][22] += got / out[w][10]
    return out


# База — сито, Hyperliquid — правда (правило владельца 13.12.2026: «сверка вся
# с Hyperliquid, она самая главная перед добавлением в сохранённые; формирует
# перед сверкой база, в которой мы можем ослаблять фильтры; в сверке с
# Hyperliquid мы никогда ничего не ослабляем»). Пороги правил — строгие
# (TRADER_*): по ним сверка с Hyperliquid (карточки службы, trader_fails), и
# они не ослабляются. Сито базы (sieve) — те же правила, но порог можно
# ослабить здесь (ключ — порог, значение — для базы): positions, age_days,
# active_days, short_pct, edge_pct, loss_pct, avgdown_part, deposits,
# turnover, pf, dsr. Пусто — сито как сверка.
# Сито ослаблено (правило владельца 13.12.2026: «давай послабим фильтры сита»): база
# видит не все его сделки, капитал на сделку и пополнения оценивает грубо — у
# правил по данным и по капиталу запас; сверка с Hyperliquid — строгие пороги.
# Больше всего отсеивали (проверка на сервере 13.12.2026: 2782 → … → 4): ход в его
# пользу (367 → 119), убыток позиции (116 → 51), доливы (51 → 16), пополнения (16 → 7).
SIEVE: dict[str, float] = {"positions": 20, "age_days": 45, "active_days": 21, "edge_pct": 0.2, "loss_pct": 35,
                           "avgdown_part": 2, "deposits": 4, "turnover": 100, "pf": 1.3, "dsr": 35}


def _deposited(ledger: dict[str, list[tuple[int, float]]], wallet: str, opened: int, ts: int, acct0: float) -> bool:
    """Пополнил ли счёт с открытия позиции (opened) до сделки ts: на
    TRADER_DEPOSIT_PCT % капитала при открытии и больше; капитал неизвестен —
    любое пополнение."""
    got = sum(a for t, a in ledger.get(wallet, ()) if opened < t <= ts)
    return got > 0 and got * 100 >= acct0 * TRADER_DEPOSIT_PCT   # капитал 0 — любое пополнение


ORDINAL: dict[float, str] = {2: "второй", 3: "третьей"}   # «в каждой третьей позиции»


def trader_rules(start: int, sieve: bool = False) -> list[tuple[str, bool, Callable[[list[float]], bool]]]:
    """Правила отбора трейдеров на сутки с началом start, по порядку:
    [название, правило против «залётных», проверка итогов trader_results].
    Последнее — умение (дефлированный Шарп, score): считается только у
    прошедших все прежние. sieve — пороги сита базы (SIEVE поверх строгих);
    нет — строгие (сверка с Hyperliquid)."""
    p = SIEVE if sieve else {}
    pos, age, active = p.get("positions", TRADER_MIN_POSITIONS), p.get("age_days", TRADER_MIN_AGE_DAYS), \
        p.get("active_days", TRADER_ACTIVE_DAYS)
    short, edge, loss = p.get("short_pct", TRADER_SHORT_PCT), p.get("edge_pct", TRADER_MIN_EDGE_PCT), \
        p.get("loss_pct", TRADER_MAX_LOSS_PCT)
    part, deps, turn = p.get("avgdown_part", TRADER_AVGDOWN_PART), p.get("deposits", TRADER_MAX_DEPOSITS), \
        p.get("turnover", TRADER_MAX_TURNOVER)
    pf, dsr = p.get("pf", TRADER_MIN_PF), p.get("dsr", TRADER_MIN_DSR)
    return [(f"от {pos:g} закрытых позиций за {LEADER_DAYS} дней", False, lambda r: r[12] >= pos),
            (f"торгует от {age:g} дней", True, lambda r: r[4] <= start - age * DAY_MS),
            (f"торговал за последние {active:g} дней", False, lambda r: r[13] >= start - active * DAY_MS),
            (f"не скальпер: позиций короче {TRADER_SHORT_MS // 60_000} минут — меньше {short:g} %", False,
             lambda r: 100 * r[14] < short * r[12]),
            (f"запас на опоздание: ход в его пользу от {edge:g} % за позицию", False,
             lambda r: r[16] > 0 and 100 * r[15] >= edge * r[16]),
            ("без ликвидаций", True, lambda r: r[6] == 0),
            (f"убыток позиции не больше {loss:g} % капитала", True, lambda r: 100 * r[17] <= loss),
            (f"не усредняет убытки: доливал в минус реже чем в каждой {ORDINAL.get(part, f'{part:g}-й')} позиции", True,
             lambda r: part * r[18] < r[12]),
            (f"пополнял счёт в убытке не больше {deps:g} раз", True, lambda r: r[9] <= deps),
            (f"оборот не больше {turn:g} капиталов в сутки", False,
             lambda r: r[10] > 0 and r[19] <= turn * LEADER_DAYS),
            (f"профит-фактор от {pf:g}", True, lambda r: r[7] > 0 and r[7] >= pf * r[8]),
            (f"умение доказано: дефлированный Шарп от {dsr:g} %", False, lambda r: 100 * r[21] >= dsr)]


# ── умение: дефлированный коэффициент Шарпа ──────────────────────────────────

def moments(xs: list[float]) -> tuple[float, float, float, float]:
    """Среднее, выборочное отклонение, асимметрия и эксцесс (у нормального —
    3). Меньше двух или без разброса — (среднее, 0, 0, 3)."""
    if len(xs) < 2:
        return (xs[0] if xs else 0.0), 0.0, 0.0, 3.0
    m = statistics.fmean(xs)
    sd = statistics.stdev(xs)
    if sd <= 1e-12:
        return m, 0.0, 0.0, 3.0
    z = [(x - m) / sd for x in xs]
    return m, sd, statistics.fmean(v ** 3 for v in z), statistics.fmean(v ** 4 for v in z)


def sharpe_se(sr: float, n: int, skew: float, kurt: float) -> float:
    """Ошибка оценки коэффициента Шарпа по n наблюдениям с поправкой на
    асимметрию и эксцесс (Mertens, 2002): минус-перекос и толстые хвосты —
    оценка ненадёжнее."""
    return math.sqrt(max(1e-12, (1 - skew * sr + (kurt - 1) / 4 * sr * sr) / max(1, n - 1)))


def sr_bar(srs: list[float]) -> float:
    """Лучший коэффициент Шарпа, которого среди N кандидатов ждём и без
    всякого умения (Bailey и López de Prado, 2014): планка."""
    if len(srs) < 2:
        return 0.0
    nd = statistics.NormalDist()
    n = len(srs)
    return math.sqrt(statistics.pvariance(srs)) * ((1 - GAMMA) * nd.inv_cdf(1 - 1 / n) + GAMMA * nd.inv_cdf(1 - 1 / (n * math.e)))


def corr(a: list[float], b: list[float]) -> float:
    """Корреляция Пирсона; без разброса — 0."""
    ma, mb = statistics.fmean(a), statistics.fmean(b)
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    if va <= 0 or vb <= 0:
        return 0.0
    return sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True)) / math.sqrt(va * vb)


def skill_pool(res: dict[str, list[float]], start: int) -> list[str]:
    """У кого score считает умение: прошли все правила, кроме «против
    залётных» и самого умения. Их дневной доход служба собирает вторым
    проходом (полгода дневного дохода всех кошельков — лишняя память). Сито базы."""
    rules = trader_rules(start, sieve=True)[:-1]
    return [w for w, r in res.items() if all(ok(r) for _, anti, ok in rules if not anti)]


def _skill_base(btc: dict[int, tuple[int, float]], start: int) -> tuple[range, list[float], float, float]:
    """Сутки окна умения и дневной доход BTC за них: (сутки, доход BTC,
    его среднее, сумма квадратов отклонений). Сутки — только те, за которые
    в базе есть данные (первая цена BTC): база моложе окна — без нулей до её
    начала (они искажают оценку); не меньше двух."""
    lo, hi = start // DAY_MS - LEADER_DAYS, start // DAY_MS
    span = range(max(lo, min(min(btc, default=lo), hi - 2)), hi)
    px = {d: v[1] for d, v in btc.items()}
    b = [px[d] / px[d - 1] - 1 if px.get(d) and px.get(d - 1) else 0.0 for d in span]
    mb = statistics.fmean(b)
    return span, b, mb, sum((y - mb) ** 2 for y in b)


def skill_one(mine: dict[int, float], base: tuple[range, list[float], float, float]) -> tuple[float, float, list[float]]:
    """Умение одного кошелька: его дневной доход за сутки окна за вычетом
    беты к BTC → (коэффициент Шарпа, его ошибка, остаток по суткам)."""
    span, b, mb, vb = base
    x = [mine.get(d, 0.0) for d in span]
    mx = statistics.fmean(x)
    beta = sum((xi - mx) * (yi - mb) for xi, yi in zip(x, b, strict=True)) / vb if vb > 0 else 0.0
    e = [xi - beta * yi for xi, yi in zip(x, b, strict=True)]
    m, sd, skew, kurt = moments(e)
    sr = m / sd if sd > 0 else 0.0
    return sr, sharpe_se(sr, len(e), skew, kurt), e


def dsr_of(sr: float, se: float, bar: float) -> float:
    """Вероятность, что коэффициент Шарпа выше планки bar (дефлированный)."""
    return 0.5 * (1 + math.erf((sr - bar) / se / math.sqrt(2)))


def skill_bar(res: dict[str, list[float]], start: int) -> float:
    """Планка умения на сутки start (после score): лучший Шарп, какого ждём
    и без умения среди прошедших все правила, кроме самого умения (сито базы)."""
    rules = trader_rules(start, sieve=True)[:-1]
    return sr_bar([res[w][20] for w in skill_pool(res, start) if all(ok(res[w]) for _, _, ok in rules)])


def trader_fails(r: list[float], start: int) -> list[str]:
    """Какие правила отбора кошелёк не прошёл бы (названия по порядку) —
    строгие (сверка с Hyperliquid: не ослабляется)."""
    return [name for name, _, ok in trader_rules(start) if not ok(r)]


def score(res: dict[str, list[float]], daily: dict[str, dict[int, float]], btc: dict[int, tuple[int, float]],
          start: int) -> dict[str, str]:
    """Умение: дневной доход за LEADER_DAYS до start за вычетом беты к BTC →
    коэффициент Шарпа (r[20]) и вероятность, что он выше лучшего, какого
    ждём и без умения среди прошедших все прочие правила (r[21]). Считается у
    прошедших все правила, кроме «против залётных» и самого умения (чтобы
    отбор по шагам честно показывал, сколько было бы без каждого из них);
    планка — по прошедшим все прочие. → близнецы {кошелёк: на кого из
    стоящих выше похож}. Сито базы."""
    rules = trader_rules(start, sieve=True)[:-1]
    base = _skill_base(btc, start)
    series: dict[str, list[float]] = {}
    se: dict[str, float] = {}
    for w in skill_pool(res, start):
        res[w][20], se[w], series[w] = skill_one(daily.get(w, {}), base)
    pool = [w for w in series if all(ok(res[w]) for _, _, ok in rules)]
    bar = sr_bar([res[w][20] for w in pool])
    for w in series:
        res[w][21] = dsr_of(res[w][20], se[w], bar)
    order = sorted((w for w in pool if 100 * res[w][21] >= SIEVE.get("dsr", TRADER_MIN_DSR)), key=lambda w: (-res[w][21], -res[w][20]))
    twins: dict[str, str] = {}
    lead: list[str] = []
    for w in order[:TWINS_MAX]:
        twin = next((u for u in lead if corr(series[w], series[u]) > TRADER_TWIN_CORR), None)
        if twin is None:
            lead.append(w)
        else:
            twins[w] = twin
    return twins


# Сделки с Hyperliquid (userFillsByTime) — в строки, как в базе бота: код
# направления (hyperliquid_core.cpp dirCode), позиция до сделки, итог — нано.
HL_DIRS = {"Open Long": OPEN_LONG, "Open Short": OPEN_SHORT, "Close Long": CLOSE_LONG, "Close Short": 4,
           "Long > Short": 5, "Short > Long": 5}


def hl_dir(d: str) -> int:
    """Код направления сделки Hyperliquid — как у бота (hyperliquid_core.cpp,
    dir_code): открытие, закрытие, разворот; ликвидация шорта (7), лонга (6),
    иная ликвидация и авто-делевередж (8); прочее (Settlement — расчёт рынка
    событий, Buy/Sell, …) — 0, обычная сделка: не ликвидация (проверка
    13.12.2026: «Settlement» в минус считался ликвидацией)."""
    if d in HL_DIRS:
        return HL_DIRS[d]
    if "Liquidat" in d or "ADL" in d or "Deleverag" in d:
        return 7 if "Short" in d else LIQ_LONG if "Long" in d else 8
    return 0


def _signed_nanos(v: Any) -> int | None:
    try:
        d = Decimal(str(v)) * NANOS
    except (InvalidOperation, ValueError):
        return None
    return int(d) if d.is_finite() else None


def hl_rows(wallet: str, fills: Iterable[Any], acct: float | Callable[[int], float]) -> list[tuple[Any, ...]]:
    """Сделки кошелька с Hyperliquid → строки trader_results (по бумаге и
    времени): кошелёк, бумага, время, код, flat, итог нано, позиция до нано,
    размер, сторона, цена, капитал нано. В сделках Hyperliquid капитала нет:
    acct — его капитал на время сделки (функция; как в базе бота — свой у
    каждой сделки: убыток позиции — от капитала при открытии, пополнение в
    убытке — по росту капитала) или одно число на все. Спот и мусор — мимо."""
    at = acct if callable(acct) else (lambda _t: acct)
    out = []
    for f in fills:
        if not isinstance(f, dict) or not is_perp(str(f.get("coin") or "")):
            continue
        t, pnl, start = _num(f.get("time")), _signed_nanos(f.get("closedPnl") or 0), _signed_nanos(f.get("startPosition"))
        if t <= 0 or pnl is None:
            continue
        out.append((wallet, str(f["coin"]), int(t), hl_dir(str(f.get("dir") or "")), 0, pnl, start, str(f.get("sz")),
                    str(f.get("side")), str(f.get("px")), int(at(int(t)) * NANOS), str(f.get("tid"))))
    out.sort(key=lambda x: (x[1], x[2], x[11]))
    return [x[:11] for x in out]


# Пограничные (правило владельца 12.12.2026: в базе бота сделок трейдера
# бывает меньше, чем на самом деле): не прошли по базе ровно одно правило о
# количестве данных — позиций за 180 дней, «торгует от 60 дней», «торговал за
# последние 14 дней» — а все прочие, кроме умения (его у них нет), прошли.
# Служба перепроверяет их по полным сделкам с Hyperliquid — до NEAR_MAX за
# сутки, у кого в базе больше позиций, — первыми.
NEAR_RULES = (0, 1, 2)
NEAR_MAX = 20


def near_miss(res: dict[str, list[float]], start: int) -> dict[str, str]:
    """Пограничные отбора на сутки start: {кошелёк: правило, которое он не
    прошёл по базе} — до NEAR_MAX, больше позиций в базе — первыми (сито базы)."""
    rules = trader_rules(start, sieve=True)[:-1]
    out: dict[str, str] = {}
    for w, r in res.items():
        bad = [i for i, (_, _, ok) in enumerate(rules) if not ok(r)]
        if len(bad) == 1 and bad[0] in NEAR_RULES:
            out[w] = rules[bad[0]][0]
    return {w: out[w] for w in sorted(out, key=lambda w: (-res[w][12], w))[:NEAR_MAX]}


def pick_traders(res: dict[str, list[float]], start: int) -> dict[str, list[float]]:
    """Отобранные из trader_results на сутки с началом start — прошли все
    trader_rules сита базы (дальше — сверка с Hyperliquid по строгим)."""
    rules = trader_rules(start, sieve=True)
    return {w: r for w, r in res.items() if all(ok(r) for _, _, ok in rules)}


def trader_funnel(res: dict[str, list[float]], start: int) -> dict[str, list[list[Any]]]:
    """Отбор по шагам — какое правило сколько отсеивает: steps — [правило,
    сколько кошельков прошло его и все прежние], первая строка — все
    кошельки, последняя — отобранные; without — [правило «залётных»,
    сколько было бы отобрано без него одного]. Сито базы."""
    rules = trader_rules(start, sieve=True)
    rows = [r for r in res.values() if r[0] > 0]   # кошельки с одними открытиями за окно — не «с закрытиями»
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
    """Трейдер закрыл COPY_CLOSE_PCT % позиции и больше: его позиция сейчас —
    не больше остатка от самой большой (обе — по модулю, нано-единиц; целыми,
    без погрешности)."""
    return his * 100 <= peak * (100 - COPY_CLOSE_PCT)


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


# ── публичные запросы OKX с сервера: торговле — в первую очередь ───────────
# Правило владельца 05.12.2026: «так же в приоритете запросы на OKX для
# автоторговли». Публичный API OKX ограничен на адрес сервера и на каждый
# путь отдельно (за 2 секунды); его делят служба торговли и
# API Wallet-Tracker (цены токенов, каталоги, фандинг). Приватные запросы
# (ордера, позиции) ограничены на ключ — их делить не с кем. Учёт — общий
# файл okx_budget.json в каталоге модуля под flock:
#
#     {"auto_at": мс — признак жизни службы (0 — не было),
#      "ep": {"<путь>": {"<секунда UTC>": [запросов всех, из них торговли]}}}
#
# Правило — общее со стороной API (Wallet-Tracker wt_hl_budget.okx_decide;
# общие случаи — tests/okx_budget_cases.json): торговля не ждёт никого (её
# запросов мало; только запись и признак жизни); остальные — до предела
# пути, а на путях торговли, пока служба жива, — до половины. Здесь —
# только сторона службы: запись своего запроса.
OKX_WINDOW_S = 2
OKX_BUDGET_FILE = "okx_budget.json"
OKX_PATH = re.compile(r"/api/v5/[a-z0-9/-]{1,64}")
okx_budget_path: str | None = None   # файл учёта (служба — в каталоге модуля); None — без учёта


def _cnt(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100_000 else None


def okx_decide(led: object, ep: str, now_ms: int) -> tuple[dict[str, Any], bool]:
    """Правило учёта OKX — сторона службы: прочистить запись (старше окна и
    порча — вон), записать её запрос по пути ep (торговля не ждёт: можно
    всегда; пустой или чужой путь — без записи) и признак жизни. →
    (запись, записан ли запрос)."""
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
    ok = bool(OKX_PATH.fullmatch(ep))
    if ok:
        cell = keep.setdefault(ep, {}).setdefault(str(now_s), [0, 0])
        cell[0] += 1
        cell[1] += 1
    return {"auto_at": now_ms, "ep": keep}, ok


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


def okx_take(path: str, ep: str, now_ms: int | None = None) -> bool | None:
    """Запрос службы к OKX по пути ep — в общий учёт: True — записан, False —
    путь пустой или чужой (только признак жизни), None — учёт недоступен."""
    now = now_ms if now_ms is not None else int(time.time() * 1000)
    return ledger_update(path, lambda led: okx_decide(led, ep, now))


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


def direct_opener(no_redirect: urllib.request.HTTPRedirectHandler) -> urllib.request.OpenerDirector:
    """«Открывалка» к биржам: прокси из окружения не берётся (пустой
    ProxyHandler), перенаправления — отказ (no_redirect), TLS — tls_context."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), no_redirect,
                                       urllib.request.HTTPSHandler(context=tls_context()))
