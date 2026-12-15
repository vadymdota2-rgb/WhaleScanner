#!/usr/bin/env python3
# © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
"""Копирование трейдеров Hyperliquid — РЕАЛЬНАЯ торговля на OKX (по команде владельца).

Отдельная служба (whale-autotrade.service): ключи OKX есть только у неё, API
и бот их не видят. Ключи — в /etc/whale-autotrade.env (root, 600), systemd
передаёт их через окружение:

    OKX_API_KEY, OKX_API_SECRET, OKX_API_PASSPHRASE   — ключ OKX (права: только торговля)
    OKX_SIMULATED=1                                    — демо-счёт OKX (по умолчанию 0 — реальный)
    BITGET_ELITE_API_KEY, BITGET_ELITE_API_SECRET, BITGET_ELITE_API_PASSPHRASE — портфель элитного трейдера
                                                       Bitget (копи-трейдинг, ключ «Elite Trading API», 15.12.2026;
                                                       параллельно со своим OKX); нет — Bitget не подключён

Правила владельца (28.11.2026 — 12.12.2026):
- отбор кандидатов — раз в сутки (UTC), по их сделкам в базе бота за 180
  дней до начала суток (core.LEADER_DAYS), в фоне (Signals: проход по базе —
  под своим замком, торговля его не ждёт): от 25 закрытых позиций, торгует от
  60 дней, торговал за последние 14 дней, не скальпер, запас на опоздание
  (ход в его пользу от 0,3 % за позицию), без ликвидаций, убыток позиции не
  больше 25 % капитала, не усредняет убытки, пополнял счёт в убытке не
  больше 2 раз, оборот не больше 50 капиталов в сутки, профит-фактор от 1,5,
  умение доказано (дефлированный Шарп от 50 %) — core.trader_rules; порядок —
  по умению, близнецы помечены (core.score);
- база — сито, Hyperliquid — правда (12.12.2026): каждый отобранный и до 20
  пограничных (не прошли по базе одно правило о количестве данных —
  core.near_miss) — по своим полным сделкам с Hyperliquid (cards_step,
  карточки — kept_cards.json); не прошёл правило — не в кандидатах, с
  причиной; пограничный прошёл всё — кандидат с пометкой; у сохранённых —
  та же карточка во вкладке;
- торгуем ТОЛЬКО с сохранёнными (06.12, Kept): отобранные фильтром — кандидаты
  (вкладка: всё о каждом, профиль Hyperliquid раз в сутки), владелец сохраняет
  лучших (или добавляет по адресу, 11.12) и удаляет их во вкладке; других правил сохранения нет; забаненных владельцем
  кандидатов (kept_banned.json) не опрашиваем и не показываем — и при смене
  фильтров (06.12); ждущие сигналы — по умению трейдера (skill_of: его
  карточка, нет — отбор по базе; 11–12.12);
- сигнал — новая позиция сохранённого трейдера только с Hyperliquid:
  сохранённые опрашиваются по кругу, пять кошельков в минуту (SCAN_SEC = 12,
  05.12; было два в минуту;
  основная площадка и xyz). База бота (только чтение) — лишь для отбора
  трейдеров;
- WebSocket Hyperliquid (15.12: «переводи автоторговлю на WebSocket»; «по
  номеру 1 2 3 4: сокет работает — опрашиваем только 11-го, не работает —
  всех по кругу»): подписка на сделки первых 10 сохранённых по номеру во
  вкладке (kept_order, HL_WS_USERS) — его сделка, и через 1,5 с
  (WS_SETTLE_SEC) его позиция берётся тем же запросом, что в круге, не чаще
  раза в 10 с (WS_GAP_SEC); на связи круг — только по неподписанным, без
  связи — по всем. Дверь — hl_ws_open: тот же адрес Hyperliquid, тот же
  строгий TLS;
- три «стойла» (MAX_OPEN) по трети капитала, одно стойло — на трейдера:
  его первый сигнал занимает свободное стойло, следующие его позиции,
  пока там есть его открытая, — в том же стойле (03.12), каждая — в той же
  доле стойла, какую он вложил от своего капитала, вместе — не больше
  стойла; по одной позиции на бумагу; последняя его сделка в стойле
  закрылась — стойло свободно;
- вход — в его сторону рыночным ордером, когда цена OKX не хуже 0,7 % от
  его цены входа (COPY_CHASE, 07.12; было 0,8 %, потом 0,5 %, 0,6 %: лонг — не выше его входа
  × 1,007, шорт — не ниже × 0,993); цена хуже — ждём до 10 минут с тех пор, как
  увидели его позицию (COPY_WAIT_MS, 03.12), за всеми сохранёнными сразу;
  трейдер вышел (или закрыл 90 %), пока ждали, — его сигнал снят;
- неликвидную крипту не берём (04.12): оборот монеты на OKX за 24 часа
  меньше core.MIN_VOLUME_USD (3 млн $, 06.12; было 10) — пропуск «illiquid»,
  а вход — не больше 0,1 % оборота (core.volume_cap; больше — урезаем); акции,
  золото и прочее HIP-3 (xyz:…) — без этого правила;
- маржа — как у него (core.copy_size): у него изолированная — и у нас: та
  же доля стойла, какую он вложил в позицию от своего капитала, но не
  больше половины стойла (core.ISO_MAX_SHARE), плечо — его, но не выше 5×
  (core.ISO_MAX_LEV; 03.12); у него кросс — и у нас кросс, а весь его
  капитал — половина стойла (30.11: вторая половина — запас против
  ликвидации): позиция — половина стойла × его позиция / его капитал (не
  больше 5 стойл), плечо на OKX — 10 (начальная маржа), ликвидацию держит
  весь счёт; его маржа, плечо, режим и капитал — с Hyperliquid в момент
  входа (не ответил — из опроса по кругу); его данных нет совсем — 5 %
  стойла × 5×, изолированная; не больше доступной маржи счёта;
- Bitget (15.12.2026: «только плечи зеркалим»): плечо на бирже — его (не выше
  предела бумаги на Bitget), всё прочее — как выше: размер, доля стойла,
  доливы и стоп-кран считаются по плечу правил;
- держим, сколько держит он: своего выхода по времени нет (правило
  владельца 29.11.2026: «полностью следуем за трейдером»);
- стоп-кран (05.12): убыток всех наших кросс-копий трейдера больше его
  полной ликвидации — половины стойла + 10 % (core.brake_limit) — зеркало
  сломано (он докладывал деньги на счёт, обвал быстрее опроса, сбой):
  закрываем их по рынку (_brake); у изолированной убыток и так не больше
  маржи позиции;
- дальше — всё как он: долил — доливаем в его пропорции, пока маржа позиции
  меньше половины её стойла (и у кросса, и у изолированной:
  core.copy_add_max; дальше не усредняем), закрыл часть — закрываем ту же
  долю; изолированная — он доложил маржу в позицию (без изменения размера),
  и мы докладываем до той же доли маржи от позиции (_copy_margin; до
  половины стойла); доливы и частичные закрытия — лимитным ордером мейкера
  (post_only) по своей стороне стакана (покупка — по лучшей цене
  покупателя, продажа — продавца): комиссия меньше; не исполнился за
  MAKER_WAIT_MS — снимаем и ставим заново по новой цене, пока не исполнится
  (правило владельца 29.11.2026); закрыл 90 % позиции и больше (от самой
  большой за копию, core.COPY_CLOSE_PCT), закрыл всё или развернул —
  закрываем всё (только на закрытие): копия в плюсе — сначала лимитом
  мейкера по своей стороне стакана до MAKER_WAIT_MS, неисполненное — по
  рынку; в минусе (его стоп, ликвидация) и по стоп-крану — сразу по рынку
  (правило владельца 06.12.2026, _exit_maker);
- зеркало — по времени, а не по цене: раз в 30 секунд (COPY_POLL_SEC) его
  позиция по бумаге прямо с Hyperliquid (один кошелёк, только пока копия
  открыта) — сработал его тейк или стоп, закрыл руками, долил — мы сразу так
  же; своих тейка и стопа нет; каждый счёт (свой и каждого друга) ведёт свои
  копии сам: закрыл позицию руками на своём — друзья ведут свои дальше;
- бумага должна быть на OKX и цена сходиться с ценой трейдера (±10 %) —
  иначе это другой актив; на бумагу с ручной позицией владельца бот не входит.

Кнопки «Старт»/«Стоп» во вкладке пишут switch.json: «Стоп» — новых входов
нет; открытые позиции бот ведёт вслед за трейдерами до выхода.

Счета друзей (правило владельца 01.12.2026, Accounts): владелец вписывает их
ключи OKX во вкладке; API кладёт ключ во входящий файл
accounts/<id>/key.inbox, служба сразу шифрует его в key.next (ключом
AUTOTRADE_VAULT_KEY из /etc/whale-autotrade.env — он есть только у службы)
и стирает входящий; OKX принял ключ — key.next становится key.vault (не
принял — прежний ключ и трейдер работают дальше). На каждый счёт — свой трейдер с теми же правилами, от
капитала этого счёта (те же сигналы, свои стойла и позиции), свой
«Старт»/«Стоп» (accounts/<id>/switch.json) и своё состояние
(accounts/<id>/live). Ключ с правом вывода — не принимается.

Состояние счёта — в каталоге модуля (WT_AUTOTRADE_DIR/live): state.json (для
вкладки; там же позиции сохранённых с прошлого опроса), trades.jsonl
(закрытые сделки), live.log. Общее на все счета — в самом каталоге:
kept.json (сохранённые), profiles.json (профили трейдеров с Hyperliquid),
perp_history.json (их фьючерсы за весь период — рейтинг), kept_cards.json
(карточки отбора по полным сделкам с Hyperliquid), last_trades.json
(последняя сделка трейдера), service.json (служба жива), hl_budget.json и
okx_budget.json (общий учёт запросов). Ключи туда не пишутся.

    python3 tools/autotrade_live.py --db ~/WhaleScanner/hyperliquid.db
"""
from __future__ import annotations

import argparse
import base64
import bisect
import contextlib
import functools
import gc
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import autotrade_core as core

# Ключ живёт на одном адресе: глобальный OKX, европейский (OKX EEA, вход
# через my.okx.com — API на eea.okx.com) или американский. Чужой адрес
# отвечает 50119 «ключа нет» — бот пробует по очереди и запоминает рабочий.
# OKX_API_BASE в /etc/whale-autotrade.env — проверяется первым.
OKX_BASES = ("https://www.okx.com", "https://eea.okx.com", "https://us.okx.com")
# Понятные причины частых отказов OKX (код → текст во вкладку).
OKX_HINTS = {
    "50119": "ключ не найден ни на одном адресе OKX (www, eea, us) — удалён или введён с ошибкой",
    "50111": "неверный API key", "50113": "неверная подпись — проверьте Secret key",
    "50105": "неверный Passphrase", "50110": "IP сервера не разрешён в настройках ключа OKX",
    "50101": "ключ от другого режима: демо-ключ на реальном счёте или наоборот (OKX_SIMULATED)",
    "50120": "у ключа нет права «Торговля»", "51008": "не хватает маржи на счёте",
    "50124": "ключу API закрыт этот рынок (фьючерсы): в OKX → API откройте ключ и разрешите торговлю "
             "фьючерсами; если такой настройки нет — создайте новый ключ (права «Торговля», без вывода)",
}
NANOS = core.NANOS

# Копирование трейдеров (правила владельца 28.11.2026, ночь — в начале файла).
COPY_CHASE = 0.007       # вход по рынку, когда цена не хуже 0,7 % от его цены входа (правило владельца 07.12.2026; было 0,8 %, потом 0,5 %, 0,6 %)
COPY_MIN_STEP = 0.05     # подстройка объёма — от 5 % позиции (мелочь не гоняем ордерами)
MARGIN_ADD_MIN_USD = 1.0   # доложить маржу вслед за трейдером — от 1 $ (и от COPY_MIN_STEP нашей маржи)
# Доливы и частичные закрытия — лимитом мейкера по своей стороне стакана; не
# исполнился за это время — снять и выставить заново по новой цене. Выход
# копии в плюсе — тоже сначала лимитом, не дольше этого, остаток — по рынку.
MAKER_WAIT_MS = 20_000
# Зеркало по времени («зеркалить будем по времени, а не по цене, опрашивать
# раз в 30 секунд»): позиция трейдера — прямо с Hyperliquid, один запрос раз в
# 30 секунд, только по трейдеру открытой копии; его тейки и стопы видны как
# изменение позиции.
COPY_POLL_SEC = 30
HL_INFO = "https://api.hyperliquid.xyz/info"
# Сигнал ждёт цену 10 минут с тех пор, как бот увидел позицию (правило
# владельца 03.12.2026: «не ждём 2 часа, а максимум 10 минут — за 2 часа цена
# может вырасти и упасть»).
COPY_WAIT_MS = 10 * 60_000
# Цена — дробь с погрешностью (100 000 × 1,007 = 100 700,00000000001): цена
# ровно на границе «его вход ± COPY_CHASE» должна проходить. Допуск — 1e-9.
PX_EPS = 1e-9
# Цена OKX дальше этого от цены трейдера — другой актив с тем же именем (пропуск).
MATCH_TOL = 0.10
# Размер без его данных (Hyperliquid не ответил и капитала в базе нет) — 5 % стойла, изолированная × ISO_MAX_LEV.
MARGIN_FRAC = 0.05
LEVERAGE = core.COPY_MAX_LEV   # плечо — его, но не выше 10×
MAX_OPEN = 3     # стойл — 3 по трети капитала (правило владельца 29.11.2026), в каждом одна позиция, по одной на бумагу
SCAN_SEC = 12    # сохранённые трейдеры — с Hyperliquid по кругу, пять кошельков в минуту (правило владельца 05.12.2026; было два)
SCAN_DEXES = ("", "xyz")   # площадки кошелька за один опрос: основная и HIP-3 xyz (акции, золото…)
# WebSocket Hyperliquid — звонок «трейдер торговал» (правило владельца 15.12.2026: «переводи
# автоторговлю на WebSocket»): подписка на его сделки; сделка — его позиция сразу, тем же
# запросом, что опрос; круг SCAN_SEC — страховка (обрыв, кошелёк сверх HL_WS_USERS).
HL_WS_USERS = 10        # Hyperliquid: подписок на сделки — не больше 10 разных кошельков на адрес сервера
HL_WS_PATH = "/ws"
HL_WS_PING_SEC = 30     # Hyperliquid закрывает соединение, если от нас 60 с ничего не было
HL_WS_SILENT_SEC = 90   # от Hyperliquid ничего (даже ответа на ping) дольше — соединение мёртвое: заново
HL_WS_WAIT_SEC = 1.0    # чтение — с этим сроком: поток успевает подписки, ping и звонок
HL_WS_HEAD_MAX = 16 << 10   # ответ на рукопожатие больше — не ответ
HL_WS_MAX = 8 << 20     # сообщение больше — обрыв (снимок сделок при подписке — до 2000 сделок)
HL_WS_RETRY_MAX = 60    # переподключение — 2, 4, 8… с, не реже раза в минуту
WS_SETTLE_SEC = 1.5     # после его сделки — позиция через 1,5 с: ордер, исполненный частями, — один сигнал
WS_SETTLE_MAX = 5.0     # серия исполнений без пауз — позиция всё равно не позже 5 с после первого из них
WS_GAP_SEC = 10         # позиция по звонку — не чаще раза в 10 с на кошелёк (бюджет Hyperliquid)
OPENS_KEEP = 12  # записей своих позиций при загрузке — не больше (порча файла — не больше)
SHORT_CONFIRM_MS = 60_000  # позиция на бирже меньше записи бота дольше — объём бота = позиции (_shrink)
CONTRACT_KEYS = ("ctVal", "ctMult", "ctValCcy")   # размер контракта бумаги — не меняется (instruments)
CONTRACT_USD_MIN, CONTRACT_USD_MAX = Decimal("0.0001"), Decimal(1_000_000)   # $ за контракт — правдоподобно
FILL_TOL = 0.05            # цена исполнения входа — не дальше 5 % от цены на решении
ADOPT_TOL = 0.5            # подхват позиции: средняя цена — не дальше 50 % от рынка
MISS_WAIT_MS = 60_000      # ордер входа не исполнился — этот сигнал снова не раньше чем через минуту
POLL_SEC = 5               # опрос базы
LEADER_CACHE_SEC = 600     # отбор на сутки — общий для всех счетов (Signals.leader_results)
ACCOUNTS_MAX = 500         # счетов друзей — не больше (правило владельца 01.12.2026)
ACCOUNT_WORKERS = 32       # шаги счетов друзей — параллельно (у каждого свой ключ OKX и свой предел запросов)
ACCOUNT_RETRY_SEC = 300    # ключ друга не принят — повтор через 5 минут
ACCOUNT_NET_RETRY_SEC = 60   # OKX не ответил при приёме ключа (сеть, а не ключ) — повтор через минуту
ACCOUNT_FAIL_PAUSE_SEC = 60   # шаг счёта друга упал — пауза только ему
ACCOUNT_ID = re.compile(r"[0-9a-f]{8}")
SYNC_SEC = 15              # сверка счёта
INSTR_TTL = 3600           # каталог OKX — раз в час
HL_DOWN_ALERT_MS = 3 * 60_000   # Hyperliquid молчит дольше — строка во вкладку
# Общие на все счета ответы (Shared): позиция трейдера на Hyperliquid — 10 с
# (опрос по кругу у всех счетов в одну минуту — один запрос), каталог OKX —
# 10 минут, цена OKX — 1 с.
SHARED_HL_SEC = 10.0
TOP_MAX = 100   # отобранных во вкладку (из них владелец сохраняет лучших)
SNAP_MAX, SNAP_POS = 60, 20   # снимков трейдеров во вкладке и позиций в каждом
HOT_TTL_MS = 10 * 60_000   # список трейдеров с копиями от счёта старше — счёта нет (Hot)
SHARED_PATHS = {"/api/v5/public/instruments": 600.0, "/api/v5/market/ticker": 1.0}
SHARED_MAX = 5000
SHARED_ERR_SEC = 5.0       # отказ общего запроса помнится (ждавшие не повторяют его по очереди)
PUBLIC_GAP_SEC = 0.11      # публичный OKX — до 20 запросов за 2 с с адреса
TAG = "wt"                 # приставка clOrdId наших ордеров
# Отказы OKX по самой бумаге (не по счёту): этой бумагой торговать нельзя —
# исключить её на неделю и искать следующие сигналы, а не долбить ордерами.
# 51001 — бумаги нет, 51155/51156 — ограничения по стране (compliance),
# 51010 — режим счёта не позволяет эту бумагу.
BLOCK_CODES = {"51001", "51155", "51156", "51010"}
# Отказы по КЛЮЧУ, а не по бумаге: 50124 — «ключу не разрешена торговля на
# этом рынке» (отказ по любой бумаге рынка). Бумаги не исключаются — пауза
# всего рынка (SWAP или FUTURES) на 30 минут: одна проверка ордером раз в
# полчаса; ключ исправлен — следующий сигнал входит.
MARKET_CODES = {"50124"}
# Ответ OKX, который не говорит, принят ли ордер: 50004 — «тайм-аут шлюза, это
# не значит, что запрос прошёл или нет», 50026 — «системная ошибка». Как
# ответа нет: ордер ищем по метке, а не считаем отказом.
AMBIGUOUS_CODES = {"50004", "50026"}
# Ордер не принят из-за частоты или занятости OKX — бумага ни при чём: без
# паузы по бумаге, сигнал ждёт, повтор на следующем шаге.
TRANSIENT_CODES = {"50001", "50011", "50013", "50061"}
MARKET_PAUSE_MS = 30 * 60_000
BLOCK_MS = 7 * 86_400_000
FAIL_PAUSE_MS = 15 * 60_000  # другой отказ ордера — эту бумагу не трогать 15 минут


def okx_answered(e: OkxError) -> bool:
    """Ответ — решение биржи по запросу (пятизначный код), а не сеть, шлюз или
    неясный ответ: ордера с таким ответом точно нет."""
    return e.code.isdigit() and len(e.code) == 5 and e.code not in AMBIGUOUS_CODES


def scanned(coin: str) -> bool:
    """Бумага, позицию по которой видит опрос по кругу: бессрочный контракт
    основной площадки или HIP-3 из SCAN_DEXES (спот и другие HIP-3 — нет)."""
    return core.is_perp(coin) and (coin.split(":", 1)[0] if ":" in coin else "") in SCAN_DEXES


def now_ms() -> int:
    return int(time.time() * 1000)


# ── OKX ──────────────────────────────────────────────────────────────────────

class OkxError(Exception):
    """Отказ биржи (OKX; Bitget — его отказ, переведённый в код OKX: bitget_code)
    или сети: code — по нему решает служба, текст — во вкладку и журнал."""
    def __init__(self, code: str, msg: str, venue: str = "OKX") -> None:
        hint = OKX_HINTS.get(code) if venue == "OKX" else None
        super().__init__(f"{venue} {code}: {msg}" + (f" — {hint}" if hint else ""))
        self.code = code


Transport = Callable[[str, str, dict[str, str], bytes | None], Any]


MAX_REPLY = 8 << 20  # ответ OKX больше — не ответ (каталог бумаг — ~0,6 МБ)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Перенаправление — отказ: иначе подписанные заголовки (ключ и
    Passphrase) ушли бы на адрес, который назвал чужой ответ."""

    def redirect_request(self, req, _fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        raise OkxError(str(code), f"перенаправление на {urllib.parse.urlsplit(newurl).netloc} — отказ")


# Без прокси из окружения (ключ — только напрямую на OKX), без перенаправлений,
# TLS не старше 1.2 с проверкой сертификата и имени (core.direct_opener).
_OPENER = core.direct_opener(_NoRedirect())


def _read_json(r: Any, limit: int) -> Any:
    raw = r.read(limit + 1)
    if len(raw) > limit:
        raise OkxError("size", f"ответ больше {limit >> 20} МБ — не ответ")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        # RecursionError — сверхглубокая вложенность ([[[[…): иначе она прошла бы
        # мимо всех проверок ответа и уронила шаг (и выходы по всем позициям).
        raise OkxError("json", "ответ не JSON") from None


def http_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Any:
    if not url.startswith(tuple(f"{b}/" for b in OKX_BASES)):
        raise OkxError("host", "адрес не из списка OKX — запрос не отправлен")
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={**headers, "Accept-Encoding": "identity"})
    try:
        with _OPENER.open(req, timeout=15) as r:
            return _read_json(r, MAX_REPLY)
    except urllib.error.HTTPError as e:
        try:
            return _read_json(e, 1 << 20)
        except OkxError:
            raise OkxError(str(e.code), "HTTP") from None
    except (OSError, http.client.HTTPException) as e:
        # Сеть (обрыв, тайм-аут, DNS, TLS, оборванный ответ) — одна ошибка OKX
        # «net»: её ловят все места, что ловят отказы OKX, а ордер с таким
        # ответом — «ответа нет» (мог уйти: сверка по метке), а не «отказ».
        raise OkxError("net", f"сеть: {type(e).__name__}: {e}"[:200]) from None


# ── общий бюджет Hyperliquid на сервер ──────────────────────────────────────
# Правило владельца 05.12.2026: «бюджет HL в первую очередь идёт на
# обслуживание автотрейдинга, а остаток — на остальные нужды». Лимит
# Hyperliquid — 1200 единиц веса в минуту на адрес; его делят бот
# WhaleScanner, API Wallet-Tracker и эта служба. Каждый запрос каждого из
# них — в общий файл учёта (каталог модуля, hl_budget.json, под flock) за
# последние 60 секунд. Правило — одно на три процесса (общие случаи —
# tests/hl_budget_cases.json): служба тратит до всего бюджета сервера и
# пишет признак жизни; остальные вместе — до него минус резерв службы, пока
# она жива (их сторона правила — у них: WhaleScanner hl_budget.h,
# Wallet-Tracker wt_hl_budget.py). Здесь — только сторона службы.
HL_SERVER_PER_MINUTE = 1150   # все процессы сервера (лимит адреса 1200, запас 50)
HL_CELL_MAX = 100_000         # вес в ячейке больше — порча записи
# Лёгкие запросы (вес 2 по документации Hyperliquid); остальные — 20.
HL_LIGHT = frozenset({"clearinghouseState", "allMids", "l2Book", "orderStatus", "spotClearinghouseState", "exchangeStatus"})
HL_BUDGET_FILE = "hl_budget.json"
hl_budget_path: str | None = None   # main: файл учёта в каталоге модуля; None — без учёта
_hl_warned: list[str] = []          # о недоступном учёте — одна строка на процесс


HL_FILLS_WEIGHT = 120   # userFills: 20 и по 1 за каждые 20 сделок ответа (до 2000) — по наибольшему


def hl_weight(payload: dict[str, Any]) -> int:
    """Вес запроса Hyperliquid: лёгкие — 2, сделки кошелька (userFills,
    userFillsByTime) — HL_FILLS_WEIGHT, остальные — 20."""
    kind = payload.get("type")
    return 2 if kind in HL_LIGHT else HL_FILLS_WEIGHT if kind in ("userFills", "userFillsByTime") else 20


def _hl_int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def hl_decide(led: object, weight: int, now_ms: int) -> tuple[dict[str, Any], bool]:
    """Правило учёта — сторона службы: прочистить запись (старше 60 с и
    порча — вон), решить, можно ли потратить weight (службе — до всего
    бюджета сервера), записать как её запрос и обновить её признак жизни
    (вес 0 — только признак). → (запись, можно)."""
    led = led if isinstance(led, dict) else {}
    now_s = now_ms // 1000
    keep: dict[str, list[int]] = {}
    total = 0
    sec = led.get("sec")
    for k, v in sec.items() if isinstance(sec, dict) else ():
        if not (isinstance(k, str) and 0 < len(k) <= 12 and k.isascii() and k.isdigit()):
            continue
        if not (now_s - 60 < int(k) <= now_s and isinstance(v, list) and len(v) == 2):
            continue
        t, a = _hl_int(v[0]), _hl_int(v[1])
        if t is None or a is None or not 0 <= a <= t <= HL_CELL_MAX:
            continue
        total += t
        keep[k] = [t, a]
    ok = weight >= 0 and total + weight <= HL_SERVER_PER_MINUTE
    if ok and weight > 0:
        cell = keep.setdefault(str(now_s), [0, 0])
        cell[0] += weight
        cell[1] += weight
    return {"auto_at": now_ms, "sec": keep}, ok


def hl_take(path: str, weight: int, now_ms: int) -> bool | None:
    """Потратить weight через общий учёт (файл под flock — core.ledger_update,
    как у учёта OKX): True — можно (записано), False — нельзя, None — учёт
    недоступен (живём без него)."""
    return core.ledger_update(path, lambda led: hl_decide(led, weight, now_ms))


def hl_info(payload: dict[str, Any]) -> Any:
    """Публичный запрос к Hyperliquid (без ключей): позиция трейдера.
    Без прокси и перенаправлений, ответ — не больше MAX_REPLY. Сначала —
    общий учёт бюджета сервера (служба — в первую очередь); выбран весь
    бюджет сервера — запроса нет (как сбой ответа: позиции — как были)."""
    if hl_budget_path is not None:
        got = hl_take(hl_budget_path, hl_weight(payload), now_ms())
        if got is False:
            raise OkxError("hl_budget", "бюджет Hyperliquid сервера выбран — запрос позже")
        if got is None and hl_budget_path not in _hl_warned:
            # Учёт не открыть (права) — бот и API не видят расход службы: приоритета нет.
            _hl_warned.append(hl_budget_path)
            print(f"[AUTO-LIVE] общий учёт бюджета Hyperliquid недоступен ({hl_budget_path}) — без приоритета", flush=True)
    req = urllib.request.Request(HL_INFO, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept-Encoding": "identity",
                                          "User-Agent": "wt-autotrade"})
    with _OPENER.open(req, timeout=15) as r:
        return _read_json(r, MAX_REPLY)


# ── WebSocket Hyperliquid: звонок «трейдер торговал» ────────────────────────
HL_HOST = HL_INFO.split("/")[2]   # тот же адрес, что у запросов: нового адреса в сети нет
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"   # RFC 6455: ключ ответа на рукопожатие


def hl_ws_open() -> Any:
    """Вторая дверь к Hyperliquid — только для WebSocket (urllib его не умеет):
    тот же адрес HL_HOST, порт 443, TLS — core.tls_context (не старше 1.2,
    сертификат и имя проверяются). Прокси из окружения не берётся
    (create_connection его не знает), перенаправлений у WebSocket нет."""
    raw = socket.create_connection((HL_HOST, 443), timeout=15)
    try:
        return core.tls_context().wrap_socket(raw, server_hostname=HL_HOST)
    except Exception:
        raw.close()
        raise


def ws_accept(key: str) -> str:
    """Ответ сервера на ключ рукопожатия (RFC 6455)."""
    return base64.b64encode(hashlib.sha1((key + _WS_GUID).encode(), usedforsecurity=False).digest()).decode()


def ws_frame(op: int, data: bytes, mask: bytes) -> bytes:
    """Кадр клиента: последний, код op, с маской (клиент обязан маскировать)."""
    n = len(data)
    if n < 126:
        size = bytes([0x80 | n])
    elif n < 1 << 16:
        size = bytes([0x80 | 126]) + n.to_bytes(2, "big")
    else:
        size = bytes([0x80 | 127]) + n.to_bytes(8, "big")
    return bytes([0x80 | op]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def ws_take(buf: bytearray, limit: int) -> tuple[int, bool, bytes] | None:
    """Кадр сервера из начала buf (забирается): (код, последний ли, данные);
    кадр дошёл не целиком — None. С маской, с зарезервированными битами или
    длиннее limit — ValueError (не по правилам — соединение заново)."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    if b0 & 0x70 or b1 & 0x80:
        raise ValueError("WebSocket: кадр сервера не по правилам")
    n, at = b1 & 0x7F, 2
    if n >= 126:
        at = 4 if n == 126 else 10
        if len(buf) < at:
            return None
        n = int.from_bytes(buf[2:at], "big")
    if n > limit:
        raise ValueError(f"WebSocket: кадр {n} байт — больше предела")
    if len(buf) < at + n:
        return None
    data = bytes(buf[at:at + n])
    del buf[:at + n]
    return b0 & 0x0F, bool(b0 & 0x80), data


class HlWatch:
    """Звонок «трейдер торговал» по WebSocket Hyperliquid (правило владельца
    15.12.2026): одно соединение на службу, подписка на сделки (userFills) до
    HL_WS_USERS кошельков — первых по номеру во вкладке (want, задаёт свой
    счёт). Подписка в силе (covered — круг её не опрашивает) только после
    ответа Hyperliquid. Сделка кошелька и снимок при подписке (исходная точка,
    сделки без связи) — событие со сквозным номером (events): счета берут
    позицию тем же запросом, что опрос (Trader.scan). ping — раз в
    HL_WS_PING_SEC; от Hyperliquid ничего дольше HL_WS_SILENT_SEC, обрыв, кадр
    не по правилам — соединение заново (2, 4… до HL_WS_RETRY_MAX с); пока
    связи нет — сделки видит опрос по кругу. Свой поток (run), общее — под
    замком. Через WS_SETTLE_SEC после сделки будит главный цикл (wake)."""

    def __init__(self, connect: Callable[[], Any], clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], int] = now_ms, rand: Callable[[int], bytes] = os.urandom,
                 log: Callable[[str], None] | None = None) -> None:
        self.connect, self.clock, self.wall, self.rand = connect, clock, wall, rand
        self.log = log or (lambda s: print(f"[AUTO-LIVE] {s}", flush=True))
        self._lock = threading.Lock()
        self.wake = threading.Event()
        self._want: tuple[str, ...] = ()
        self._ev: dict[str, tuple[int, float]] = {}   # кошелёк: (сделок с начала, когда последняя — clock)
        self._sock: Any = None
        self._buf, self._msg = bytearray(), bytearray()
        self._subs: set[str] = set()      # подписка отправлена
        self._acked: set[str] = set()     # подписку Hyperliquid подтвердил — только их круг не опрашивает
        self._seq = 0                     # сквозной номер сделки: не сбрасывается (вышел из 10 и вернулся — не путаем)
        self._ping = self._heard = self._retry_at = 0.0
        self._fails = 0
        self._ring: float | None = None   # когда разбудить главный цикл
        self._said: set[str] = set()      # отказы Hyperliquid — в журнал по разу
        self.state: dict[str, Any] = {"on": False, "users": 0, "since": 0, "event": 0, "err": ""}

    def want(self, wallets: Iterable[str]) -> None:
        """Кого слушать — по порядку, первые HL_WS_USERS (остальных — опрос по кругу)."""
        with self._lock:
            self._want = tuple(dict.fromkeys(wallets))[:HL_WS_USERS]

    def covered(self) -> frozenset[str]:
        """На ком подписка, подтверждённая Hyperliquid (ответ на подписку или её снимок):
        их сделки — звонком, круг их не опрашивает. Отказ, ответа ещё нет, нет связи
        (обрыв подписки сбрасывает — _drop) — круг опрашивает их, как раньше."""
        with self._lock:
            return frozenset(self._acked)

    def events(self) -> dict[str, tuple[int, float]]:
        with self._lock:
            return dict(self._ev)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.state)

    def nap(self, sec: float) -> None:
        """Пауза главного цикла: на связи — до звонка (сделка трейдера), без связи — как раньше."""
        if self.status()["on"]:
            if self.wake.wait(sec):
                self.wake.clear()
        else:
            time.sleep(sec)

    def run(self, stop: threading.Event) -> None:
        """Поток наблюдателя: шаг за шагом, пока служба не остановится."""
        while not stop.is_set():
            pause = self.pump()
            if pause > 0:
                stop.wait(pause)
        self._drop(None)

    def pump(self) -> float:
        """Один шаг: нет связи — подключиться (в свой срок); есть — подписки,
        ping, чтение. → сколько подождать до следующего шага."""
        now = self.clock()
        if self._ring is not None and now >= self._ring:
            self._ring = None
            self.wake.set()
        if self._sock is None:
            if now < self._retry_at:
                return min(self._retry_at - now, HL_WS_WAIT_SEC)
            try:
                self._open(now)
            except (OSError, ValueError) as e:
                self._drop(e)
                return HL_WS_WAIT_SEC
        try:
            self._sync()
            if now - self._ping >= HL_WS_PING_SEC:
                self._send({"method": "ping"})
                self._ping = now
            self._read()
            if self.clock() - self._heard > HL_WS_SILENT_SEC:
                raise OSError(f"Hyperliquid молчит дольше {HL_WS_SILENT_SEC} с")
        except (OSError, ValueError) as e:
            self._drop(e)
        return 0.0

    def _open(self, now: float) -> None:
        sock = self.connect()
        self._sock = sock
        sock.settimeout(15)
        key = base64.b64encode(self.rand(16)).decode()
        sock.sendall((f"GET {HL_WS_PATH} HTTP/1.1\r\nHost: {HL_HOST}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: wt-autotrade\r\n\r\n").encode())
        head = bytearray()
        while b"\r\n\r\n" not in head:
            got = sock.recv(4096)
            if not got:
                raise OSError("WebSocket: соединение закрыто до ответа")
            head += got
            if len(head) > HL_WS_HEAD_MAX:
                raise ValueError("WebSocket: ответ на рукопожатие слишком длинный")
        top, rest = bytes(head).split(b"\r\n\r\n", 1)
        lines = top.decode("latin-1").split("\r\n")
        hdr = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        if not lines[0].startswith("HTTP/1.1 101") or hdr.get("upgrade", "").lower() != "websocket" \
                or hdr.get("sec-websocket-accept") != ws_accept(key):
            raise ValueError(f"WebSocket: Hyperliquid не принял — {lines[0][:80]}")
        self._buf[:] = rest
        sock.settimeout(HL_WS_WAIT_SEC)
        self._ping = self._heard = now
        self.log("WebSocket Hyperliquid на связи — сделки сохранённых трейдеров видны сразу"
                 + (f" (после {self._fails} неудачных попыток)" if self._fails else ""))
        # Счётчик сбоев — не здесь, а с первым сообщением Hyperliquid (_read): связь, которую
        # рвут сразу после рукопожатия, переподключается всё реже, а не раз в 2 с.
        with self._lock:
            self.state.update(on=True, since=self.wall(), err="")

    def _send(self, obj: dict[str, Any]) -> None:
        self._sock.sendall(ws_frame(1, json.dumps(obj).encode(), self.rand(4)))

    def _sync(self) -> None:
        """Подписки — как в want: лишние снять, новые добавить."""
        with self._lock:
            want = set(self._want)
            self._ev = {w: v for w, v in self._ev.items() if w in want}
        for w in sorted(self._subs - want):
            self._send({"method": "unsubscribe", "subscription": {"type": "userFills", "user": w}})
            with self._lock:
                self._subs.discard(w)
                self._acked.discard(w)
        for w in sorted(want - self._subs):
            self._send({"method": "subscribe", "subscription": {"type": "userFills", "user": w}})
            with self._lock:
                self._subs.add(w)
        with self._lock:
            self.state["users"] = len(self._acked)

    def _read(self) -> None:
        try:
            got: bytes | None = self._sock.recv(65536)
        except TimeoutError:
            got = None   # нового нет — разобрать то, что уже пришло (хвост рукопожатия)
        if got is not None:
            if not got:
                raise OSError("WebSocket: Hyperliquid закрыл соединение")
            self._buf += got
        while (fr := ws_take(self._buf, HL_WS_MAX)) is not None:
            op, fin, data = fr
            self._heard = self.clock()
            if op == 8:
                raise OSError("WebSocket: Hyperliquid закрыл соединение (кадр close)")
            if op == 9:
                self._sock.sendall(ws_frame(10, data, self.rand(4)))
            elif op in (0, 1):
                self._msg += data
                if len(self._msg) > HL_WS_MAX:
                    raise ValueError("WebSocket: сообщение больше предела")
                if fin:
                    msg, self._msg = bytes(self._msg), bytearray()
                    self._fails = 0   # Hyperliquid прислал сообщение — связь живая
                    self._on(msg)

    def _on(self, raw: bytes) -> None:
        """Сообщение Hyperliquid: сделка подписанного кошелька — звонок; отказ — в журнал по разу."""
        try:
            msg = json.loads(raw)
        except ValueError:
            return   # не JSON — не сигнал; соединение живо
        if not isinstance(msg, dict):
            return
        d = msg.get("data")
        if msg.get("channel") == "error":
            text = str(d)[:200]
            if text not in self._said and len(self._said) < 100:
                self._said.add(text)
                self.log(f"WebSocket Hyperliquid: отказ — {text}")
            return
        if not isinstance(d, dict):
            return
        if msg.get("channel") == "subscriptionResponse":   # подписка подтверждена
            sub = d.get("subscription")
            user = sub.get("user") if isinstance(sub, dict) and sub.get("type") == "userFills" else None
            if d.get("method") == "subscribe" and isinstance(user, str):
                self._ack(user.lower())
            return
        if msg.get("channel") != "userFills":
            return
        user, fills = d.get("user"), d.get("fills")
        w = user.lower() if isinstance(user, str) else ""
        if w not in self._subs:
            return
        # Сделка — звонок. Снимок при подписке — не сделка, но тоже звонок: счёт берёт позицию
        # сразу — исходную точку новой подписки и всё, что трейдер сделал, пока связи не было.
        if d.get("isSnapshot") is True or (isinstance(fills, list) and fills):
            self._ack(w)
            self._ring_for(w)

    def _ack(self, w: str) -> None:
        with self._lock:
            if w in self._subs:
                self._acked.add(w)
            self.state["users"] = len(self._acked)

    def _ring_for(self, w: str) -> None:
        """Событие кошелька: сквозной номер +1, время; будильник — через WS_SETTLE_SEC."""
        now = self.clock()
        with self._lock:
            self._seq += 1
            self._ev[w] = (self._seq, now)
            self.state["event"] = self.wall()
        ring = now + WS_SETTLE_SEC
        self._ring = ring if self._ring is None else min(self._ring, ring)

    def _drop(self, err: Exception | None) -> None:
        """Соединение — закрыть; err — сбой: переподключение позже (2, 4, 8… с)."""
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        self._sock = None
        self._buf.clear()
        self._msg.clear()
        with self._lock:
            self._subs.clear()
            self._acked.clear()
            self.state.update(on=False, users=0)
            if err is not None:
                self.state["err"] = str(err)[:200]
        if err is None:
            return   # служба остановилась — не сбой
        self._fails += 1
        self._retry_at = self.clock() + min(HL_WS_RETRY_MAX, 2 ** min(self._fails, 6))
        if self._fails == 1:
            self.log(f"WebSocket Hyperliquid: нет связи — {err}; сделки трейдеров — по опросу, переподключение")


class Hot:
    """Трейдеры с открытыми копиями — по всем счетам службы (свой и друзья):
    их опрашивают каждые COPY_POLL_SEC сразу на обеих площадках (этот же
    ответ — и сигналы, и сопровождение копий), а круг идёт по остальным.
    Каждый счёт кладёт свой список на каждом шаге; список счёта старше
    HOT_TTL_MS (счёт удалён, служба друга стоит) — не в счёт. Потокобезопасно."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by: dict[str, tuple[int, frozenset[str]]] = {}

    def put(self, key: str, wallets: Iterable[str], now: int) -> None:
        with self._lock:
            self._by[key] = (now, frozenset(wallets))

    def all(self, now: int) -> frozenset[str]:
        with self._lock:
            self._by = {k: v for k, v in self._by.items() if now - v[0] < HOT_TTL_MS}
            return frozenset().union(*(v[1] for v in self._by.values()))


LAST_FILE = "last_trades.json"   # когда трейдер последний раз торговал (для вкладки: сохранённые)
LAST_KEEP = 1000                 # кошельков в файле — свежие


class LastTrade:
    """Последняя сделка трейдера (правило владельца 06.12.2026: «возле
    каждого сохранённого — его последняя сделка»): его позиция на
    Hyperliquid изменилась с прошлого опроса — значит, он торговал; время —
    этого опроса (точность — круг опроса). Общий на все счета службы
    (Shared.last); потокобезопасно; итог — last_trades.json {кошелёк: мс} в
    каталоге модуля (его читает вкладка вместе с профилем)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at: dict[str, int] = {}
        self._ver, self._saved = 0, 0

    def put(self, wallet: str, ms: int) -> None:
        with self._lock:
            if ms > self._at.get(wallet, 0):
                self._at[wallet] = ms
                self._ver += 1

    def get(self, wallet: str) -> int:
        with self._lock:
            return self._at.get(wallet, 0)

    def load(self, path: str) -> None:
        """Прежний файл (перезапуск службы не теряет времена); порча — пусто."""
        for w, t in stamps(path).items():
            if WALLET.fullmatch(w) and t > 0:
                self.put(w, int(t))
        with self._lock:
            self._saved = self._ver

    def save(self, path: str) -> None:
        """В файл — только когда что-то изменилось; не больше LAST_KEEP свежих."""
        with self._lock:
            if self._ver == self._saved:
                return
            got = dict(sorted(self._at.items(), key=lambda kv: -kv[1])[:LAST_KEEP])
            self._at, ver = got, self._ver
        with contextlib.suppress(OSError):
            write_private(path, json.dumps(got).encode())
            with self._lock:
                self._saved = ver


class Shared:
    """Общие для всех счетов (свой и до ACCOUNTS_MAX друзей) ответы публичных
    API: Hyperliquid (позиции трейдеров — у всех счетов одни и те же) и
    публичные запросы OKX (каталог, цена): один запрос на всех, а не по
    одному на счёт (у Hyperliquid и публичного OKX предел — на адрес
    сервера). Срок — ttl по пути запроса; потокобезопасно. Отказ (сеть,
    тайм-аут 15 с) помнится SHARED_ERR_SEC (не дольше срока ответа): ждавшие
    тот же ответ получают его сразу, а не повторяют по очереди тот же долгий
    отказ (16 потоков × 15 с — минуты простоя всех счетов). Частота
    публичных запросов OKX — не чаще PUBLIC_GAP_SEC."""

    def __init__(self, hl: Callable[[dict[str, Any]], Any] | None = None, clock: Callable[[], float] = time.monotonic,
                 hl_ttl: float = SHARED_HL_SEC, paths: dict[str, float] | None = None) -> None:
        self._hl = hl or hl_info
        self.clock = clock
        self.hl_ttl = hl_ttl
        self.paths = paths if paths is not None else dict(SHARED_PATHS)
        self._lock = threading.Lock()
        self._got: dict[str, tuple[float, Any]] = {}
        self._bad: dict[str, tuple[float, Exception]] = {}
        self._keys: dict[str, threading.Lock] = {}
        self._next = 0.0
        self.hot = Hot()   # трейдеры с открытыми копиями — по всем счетам
        self.last = LastTrade()   # последняя сделка каждого трейдера — по опросу всех счетов
        self.ws: HlWatch | None = None   # звонок «трейдер торговал» (WebSocket) — один на все счета (main)

    def _ttl(self, key: str) -> float:
        """Срок ответа: Hyperliquid — hl_ttl; OKX — по пути запроса (paths), прочее — не помним."""
        if key.startswith("hl "):
            return self.hl_ttl
        path = urllib.parse.urlparse(key[4:].split(" ", 1)[0]).path if key.startswith("okx ") else ""
        return self.paths.get(path, 0.0)

    def get(self, key: str, fetch: Callable[[], Any], after: float = -math.inf) -> Any:
        """Ответ по ключу: свежий — из памяти; нет — один запрос (остальные
        потоки с тем же ключом ждут его, а не спрашивают сами). after — ответ
        не раньше этого времени (clock): звонок WebSocket — сделка после него."""
        ttl = self._ttl(key)
        if ttl <= 0:
            return fetch()
        with self._lock:
            hit = self._got.get(key)
            if hit is not None and self.clock() - hit[0] < ttl and hit[0] >= after:
                return hit[1]
            one = self._keys.setdefault(key, threading.Lock())
        with one:
            with self._lock:
                hit = self._got.get(key)
                if hit is not None and self.clock() - hit[0] < ttl and hit[0] >= after:
                    return hit[1]
                bad = self._bad.get(key)
                if bad is not None and self.clock() - bad[0] < min(ttl, SHARED_ERR_SEC) and bad[0] >= after:
                    raise bad[1].with_traceback(None)
            t0 = self.clock()   # время ответа — начало запроса: ответ на запрос до сделки — не «после неё» (hl_after)
            try:
                got = fetch()
            except Exception as e:
                with self._lock:
                    self._bad[key] = (t0, e)
                raise
            with self._lock:
                if len(self._got) > SHARED_MAX:   # старое — вон (память не растёт)
                    now = self.clock()
                    self._got = {k: v for k, v in self._got.items() if now - v[0] < self._ttl(k)}
                    self._bad = {k: v for k, v in self._bad.items() if now - v[0] < SHARED_ERR_SEC}
                    self._keys = {k: v for k, v in self._keys.items() if k in self._got or v.locked()}
                self._got[key] = (t0, got)
                self._bad.pop(key, None)
            return got

    def hl(self, payload: dict[str, Any]) -> Any:
        return self.get("hl " + json.dumps(payload, sort_keys=True), lambda: self._hl(payload))

    def hl_after(self, payload: dict[str, Any], after: float) -> Any:
        """Ответ Hyperliquid не старше after (звонок WebSocket): из памяти — только
        полученный после него; нет — один запрос на все счета."""
        return self.get("hl " + json.dumps(payload, sort_keys=True), lambda: self._hl(payload), after)

    def hl_fresh(self, payload: dict[str, Any]) -> Any:
        """Мимо памяти — повторный запрос для подтверждения («трейдер закрыл»,
        «позиция пропала»): из памяти пришёл бы тот же ответ, который и
        проверяем. Свежий ответ — в память (другим счетам)."""
        t0 = self.clock()
        got = self._hl(payload)
        with self._lock:
            self._got["hl " + json.dumps(payload, sort_keys=True)] = (t0, got)
        return got

    def pace(self) -> None:
        """Публичный OKX — не чаще раза в PUBLIC_GAP_SEC на все потоки."""
        with self._lock:
            now = time.monotonic()
            at = max(now, self._next)
            self._next = at + PUBLIC_GAP_SEC
        if at > now:
            time.sleep(at - now)


def num(v: Any, default: float = 0.0) -> float:
    """Число из ответа OKX (строка или число): мусор, NaN, бесконечность,
    булево — default. Ответ биржи не должен ронять службу или попасть в ордер."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return default
    try:
        x = float(v)
    except (ValueError, OverflowError):
        return default
    return x if math.isfinite(x) else default


DEC_MAX = Decimal("1e15")  # параметр бумаги больше — не параметр, а порча


def td_of(op: dict[str, Any]) -> str:
    """Режим маржи позиции бота для её ордеров: как у трейдера при входе
    (isolated или cross); записи без режима (прежние версии) — кросс."""
    return "isolated" if op.get("td") == "isolated" else "cross"


def size_of(v: Any) -> Decimal:
    """Объём позиции из ответа OKX (со знаком в режиме net) — по модулю,
    точно; мусор — 0."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return Decimal(0)
    try:
        d = Decimal(str(v))
    except ArithmeticError:
        return Decimal(0)
    # copy_abs — без округления контекста: abs() огромного числа (1e999999999999)
    # бросает Overflow, а мусор должен давать 0, а не исключение посреди шага.
    return d.copy_abs() if d.is_finite() and d.copy_abs() <= DEC_MAX else Decimal(0)


def dec(v: Any) -> Decimal | None:
    """Параметр бумаги (размер контракта, шаг, минимум) — конечное
    положительное десятичное; иначе None."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        d = Decimal(str(v))
    except ArithmeticError:
        return None
    return d if d.is_finite() and 0 < d <= DEC_MAX else None


class Okx:
    """Подписанный REST OKX v5. Секреты — только в памяти этого объекта."""

    cross_only = False   # изолированная маржа есть
    lever_mirror = False  # плечо на бирже — по правилам (core.copy_size)

    def __init__(self, key: str, secret: str, passphrase: str, simulated: bool,
                 transport: Transport | None = None, base: str = core.OKX_API, shared: Shared | None = None) -> None:
        self._key, self._secret, self._pass = key, secret, passphrase
        self.simulated = simulated
        self._t = transport or http_transport
        self.base = base.rstrip("/")
        self.shared = shared   # общие публичные ответы на все счета (каталог, цена)

    def detect(self, first: str = "") -> str:
        """Найти адрес, на котором живёт ключ: «ключа нет» (50119) — следующий.
        Другая ошибка (подпись, IP, Passphrase) — сразу наружу: адрес верный,
        неверен ключ."""
        order = [b.rstrip("/") for b in (first, *OKX_BASES) if b]
        for b in dict.fromkeys(order):
            self.base = b
            try:
                self.call("GET", "/api/v5/account/config")
            except OkxError as e:
                if e.code == "50119":
                    continue
                raise
            return b
        self.base = order[0]
        raise OkxError("50119", "API key doesn't exist")

    def _sign(self, ts: str, method: str, path: str, body: str) -> str:
        mac = hmac.new(self._secret.encode(), (ts + method + path + body).encode(), hashlib.sha256)
        return base64.b64encode(mac.digest()).decode()

    def call(self, method: str, path: str, params: dict[str, Any] | None = None,
             body: dict[str, Any] | list[Any] | None = None, private: bool = True) -> list[Any]:
        # Только объекты: строка или число в списке ответа — порча, не запись.
        return [x for x in self.call_raw(method, path, params, body, private) if isinstance(x, dict)]

    def call_raw(self, method: str, path: str, params: dict[str, Any] | None = None,
                 body: dict[str, Any] | list[Any] | None = None, private: bool = True) -> list[Any]:
        """Ответ OKX — список data как есть; отказ — OkxError. Публичный GET
        при общем кеше (shared) — один на все счета."""
        if params:
            path += "?" + urllib.parse.urlencode(params)
        if self.shared is not None and not private and method == "GET" and body is None:
            sh = self.shared

            def fetch() -> list[Any]:
                sh.pace()
                return self._call(method, path, body, private)
            return list(sh.get(f"okx {self.base}{path}" + (" demo" if self.simulated else ""), fetch))
        return self._call(method, path, body, private)

    def _call(self, method: str, path: str, body: dict[str, Any] | list[Any] | None, private: bool) -> list[Any]:
        raw = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json", "User-Agent": "wt-autotrade"}
        if private:
            t = datetime.now(timezone.utc)
            ts = t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
            headers.update({"OK-ACCESS-KEY": self._key, "OK-ACCESS-SIGN": self._sign(ts, method, path, raw),
                            "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": self._pass})
        if self.simulated:
            headers["x-simulated-trading"] = "1"
        if not private and core.okx_budget_path is not None:
            # Публичный запрос — с адреса сервера (его делит с API
            # Wallet-Tracker): в общий учёт OKX. Торговля не ждёт — только запись,
            # по ней остальные оставляют ей место.
            core.okx_take(core.okx_budget_path, path.split("?", 1)[0])
        got = self._t(method, self.base + path, headers, raw.encode() if body is not None else None)
        if not isinstance(got, dict):
            raise OkxError("?", "ответ не JSON-объект")
        if str(got.get("code")) != "0":
            data = got.get("data") or [{}]
            d0 = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
            err = OkxError(str(d0.get("sCode") or got.get("code")), str(d0.get("sMsg") or got.get("msg") or ""))
            err.args = (f"{err.args[0]} [{method} {path.split('?', maxsplit=1)[0]}]",)  # какой запрос — для разбора
            raise err
        data = got.get("data")
        return data if isinstance(data, list) else []

    # Обёртки — только то, что нужно трейдеру.
    def instruments(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        return self.call("GET", "/api/v5/public/instruments", {"instType": inst_type}, private=False)

    def book(self, inst: str) -> tuple[float, float]:
        """Лучшие цены стакана: (покупателя, продавца); нет — 0."""
        d = self.call("GET", "/api/v5/market/ticker", {"instId": inst}, private=False)
        r = d[0] if d and isinstance(d[0], dict) else {}
        return max(0.0, num(r.get("bidPx"))), max(0.0, num(r.get("askPx")))

    def ticker(self, inst: str) -> float:
        return self.quote(inst)[0]

    def quote(self, inst: str) -> tuple[float, float]:
        """Цена и оборот за 24 часа в $ (volCcy24h — в монетах базы × цена);
        нет или мусор — 0."""
        d = self.call("GET", "/api/v5/market/ticker", {"instId": inst}, private=False)
        r = d[0] if d and isinstance(d[0], dict) else {}
        last = max(0.0, num(r.get("last")))
        return last, max(0.0, num(r.get("volCcy24h")) * last)

    def config(self) -> dict[str, Any]:
        d = self.call("GET", "/api/v5/account/config")
        return d[0] if d and isinstance(d[0], dict) else {}

    def equity(self) -> float:
        d = self.call("GET", "/api/v5/account/balance")
        return max(0.0, num(d[0].get("totalEq"))) if d and isinstance(d[0], dict) else 0.0

    def positions(self) -> list[dict[str, Any]]:
        """ВСЕ позиции счёта — бессрочные, срочные фьючерсы, маржа, опционы:
        ручная сделка владельца любого вида видна боту (на её бумагу бот не входит;
        своя ли позиция — по метке ордера)."""
        return [p for p in self.call("GET", "/api/v5/account/positions")
                if isinstance(p, dict) and num(p.get("pos")) != 0]

    def set_leverage(self, inst: str, lever: int, pos_side: str = "", mode: str = "isolated") -> None:
        """Плечо по бумаге в режиме маржи mode (isolated — по стороне в режиме
        long/short; cross — на бумагу)."""
        self.call("POST", "/api/v5/account/set-leverage",
                  body={"instId": inst, "lever": str(lever), "mgnMode": mode,
                        **({"posSide": pos_side} if pos_side and mode == "isolated" else {})})

    def add_margin(self, inst: str, pos_side: str, amt: float) -> None:
        """Доложить маржу в изолированную позицию (posSide: long/short или net)."""
        self.call("POST", "/api/v5/account/position/margin-balance",
                  body={"instId": inst, "posSide": pos_side, "type": "add", "amt": f"{amt:.2f}"})

    def order(self, body: dict[str, Any]) -> str:
        d = self.call("POST", "/api/v5/trade/order", body=body)
        return str(d[0].get("ordId") or "") if d and isinstance(d[0], dict) else ""

    def get_order(self, inst: str, ord_id: str = "", cl_id: str = "") -> dict[str, Any]:
        p = {"instId": inst, **({"ordId": ord_id} if ord_id else {"clOrdId": cl_id})}
        d = self.call("GET", "/api/v5/trade/order", p)
        return d[0] if d and isinstance(d[0], dict) else {}

    def cancel(self, inst: str, ord_id: str) -> None:
        self.call("POST", "/api/v5/trade/cancel-order", body={"instId": inst, "ordId": ord_id})

    def history(self, inst: str, pages: int = 4) -> list[dict[str, Any]]:
        """Последние ордера по бумаге (за 7 дней) — чтобы узнать свои по метке
        clOrdId: до pages страниц по 100 (лимиты подстройки переставляются
        каждые 20 с — ордер входа за неделю мог уйти дальше первой сотни)."""
        out: list[dict[str, Any]] = []
        after = ""
        while True:
            got = self.call("GET", "/api/v5/trade/orders-history",
                            {"instType": inst_type(inst), "instId": inst, "limit": "100", **({"after": after} if after else {})})
            out += got
            pages -= 1
            after = str(got[-1].get("ordId") or "") if len(got) == 100 else ""
            if not after or pages <= 0:
                return out

    def closed(self, inst: str) -> list[dict[str, Any]]:
        return self.call("GET", "/api/v5/account/positions-history", {"instType": inst_type(inst), "instId": inst})



# ── Bitget: портфель элитного трейдера (копи-трейдинг, API v3) ───────────────
# Правила владельца: 14.12.2026 — «торговля на Bitget через API для
# копитрейдинга» (потом друзья переходят на Bitget, OKX закрывается);
# 15.12.2026 — «хочу создать аккаунт элитного трейдера на Bitget и через API
# торговать нашим ботом там», «для Bitget нужно только копитрейдинг, обычная
# фьючерсная торговля не нужна». Подписчики Bitget повторяют сделки бота.
# Портфель элитного трейдера — отдельный счёт со своим ключом («Elite Trading
# API Key»), вызовы — единого счёта (UTA, API v3), и у него через API: только
# кросс-маржа, только двусторонний режим позиций, только «элитные» бумаги
# (/api/v3/copy/futures/trading-pairs), без демо-счёта. Стоп-лосса на бирже
# нет (решение владельца 15.12.2026: «без стопа» — как у трейдера на
# Hyperliquid, держим до его выхода); стоп-кран кросс-копий службы (_brake) —
# как на OKX. Вызовы — тот же набор, что у Okx, ответы — в форме OKX (имя
# бумаги «BTC-USDT-SWAP», объём в контрактах — у Bitget в монетах: контракт
# = 1 монета; отказ — код OKX, по которому служба уже решает): логика
# торговли одна на обе биржи.
BITGET_API = "https://api.bitget.com"
BITGET_PRODUCT, BITGET_COIN = "USDT-FUTURES", "USDT"
BITGET_ORDER_STATE = {"new": "live", "cancelled": "canceled"}   # состояние ордера v3 → OKX (прочие — те же)

def bitget_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> Any:
    """Запрос к Bitget — только на его адрес, напрямую (как http_transport у OKX)."""
    if not url.startswith(BITGET_API + "/"):
        raise OkxError("host", "адрес не Bitget — запрос не отправлен", "Bitget")
    req = urllib.request.Request(url, data=body, method=method, headers={**headers, "Accept-Encoding": "identity"})
    try:
        with _OPENER.open(req, timeout=15) as r:
            return _read_json(r, MAX_REPLY)
    except urllib.error.HTTPError as e:
        try:
            return {"_http": e.code, **(_read_json(e, 1 << 20) or {})}
        except (OkxError, TypeError):
            raise OkxError(str(e.code), "HTTP", "Bitget") from None
    except (OSError, http.client.HTTPException) as e:
        raise OkxError("net", f"сеть: {type(e).__name__}: {e}"[:200], "Bitget") from None


def bitget_code(code: str, msg: str, http_status: int = 0) -> str:
    """Отказ Bitget → код OKX, по которому решает служба (коды Bitget в
    документации не описаны — по тексту отказа; проверка на демо-счёте):
    частота — 50011 (повтор), сбой сервера (5xx) — 50026 (неясно, принят ли
    ордер: ищем по метке), ордера нет — 51603, бумаги нет — 51001 (бумага —
    вон на неделю), маржи не хватает — 51008, права ключа — 50120, IP — 50110,
    ключ, подпись, Passphrase — 50111, 50113, 50105; прочее — его код (отказ)."""
    m = msg.lower()
    if http_status == 429 or code == "429" or "too many" in m or "too frequent" in m:
        return "50011"
    if http_status >= 500:
        return "50026"
    if ("not exist" in m or "not found" in m or "cannot be found" in m) and "parameter" not in m:
        return "51603" if "order" in m else "51001"
    for words, okx in ((("insufficient", "not enough"), "51008"), (("permission", "authority"), "50120"),
                       (("whitelist", " ip "), "50110"), (("passphrase",), "50105"), (("sign",), "50113"),
                       (("apikey", "api key", "access_key"), "50111")):
        if any(w in f" {m} " for w in words):
            return okx
    return code if code.isdigit() and len(code) == 5 else "51000"


def _bitget_rows(v: object) -> list[dict[str, Any]]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


class Bitget:
    """Подписанный REST Bitget v3 для портфеля элитного трейдера — для
    трейдера как Okx: те же вызовы, ответы в форме OKX. Секреты — только в
    памяти этого объекта."""

    name = "Bitget"
    simulated = False    # демо-счёта у портфеля элитного трейдера нет
    cross_only = True    # изолированной маржи у портфеля нет
    lever_mirror = True  # плечо на бирже — его (правило владельца 15.12.2026); размер — по правилам

    def __init__(self, key: str, secret: str, passphrase: str, transport: Transport | None = None,
                 base: str = BITGET_API, clock: Callable[[], float] = time.time) -> None:
        self._key, self._secret, self._pass = key, secret, passphrase
        self._t = transport or bitget_transport
        self.base = base.rstrip("/")
        self._clock = clock
        self.product, self.coin = BITGET_PRODUCT, BITGET_COIN
        self._sym: dict[str, str] = {}     # бумага «BTC-USDT-SWAP» → символ Bitget
        self._lever: dict[str, int] = {}   # символ → наибольшее плечо копи-трейдинга по бумаге

    def call(self, method: str, path: str, params: dict[str, Any] | None = None,
             body: dict[str, Any] | None = None, private: bool = True) -> Any:
        """Ответ Bitget — data как есть; отказ — OkxError с кодом OKX (bitget_code)."""
        q = "?" + urllib.parse.urlencode(sorted(params.items())) if params else ""
        raw = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json", "User-Agent": "wt-autotrade", "locale": "en-US"}
        if private:
            ts = str(int(self._clock() * 1000))
            mac = hmac.new(self._secret.encode(), (ts + method + path + q + raw).encode(), hashlib.sha256)
            headers.update({"ACCESS-KEY": self._key, "ACCESS-SIGN": base64.b64encode(mac.digest()).decode(),
                            "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": self._pass})
        got = self._t(method, self.base + path + q, headers, raw.encode() if body is not None else None)
        if not isinstance(got, dict):
            raise OkxError("?", "ответ не JSON-объект", "Bitget")
        if str(got.get("code")) != "00000":
            code, msg = str(got.get("code") or ""), str(got.get("msg") or got.get("message") or "")[:200]
            st = got.get("_http")
            raise OkxError(bitget_code(code, msg, st if isinstance(st, int) else 0), f"{msg} [{code} {method} {path}]", "Bitget")
        return got.get("data")

    def symbol(self, inst: str) -> str:
        """Символ Bitget бумаги «BTC-USDT-SWAP» (из каталога; нет — BTC + USDT)."""
        return self._sym.get(inst) or inst.split("-", 1)[0] + self.coin

    def detect(self, first: str = "") -> str:
        """Ключ проверяется запросом счёта (адрес у Bitget один); отказ — наружу."""
        self.equity()
        return self.base

    def instruments(self, inst_type: str = "SWAP") -> list[dict[str, Any]]:
        """Каталог в форме OKX — только бумаги копи-трейдинга (элитные): по
        ним подписчики повторяют сделки, прочие портфелю закрыты. Контракт —
        1 монета, шаг — quantityMultiplier, минимум — minOrderQty, шаг цены —
        priceMultiplier, предел рыночного — maxMarketOrderQty; торгуется
        (online) — live."""
        if inst_type != "SWAP":
            return []
        lever = {}
        for r in _bitget_rows(self.call("GET", "/api/v3/copy/futures/trading-pairs")):
            if r.get("symbol"):
                lever[str(r["symbol"])] = int(num(r.get("leverage")))
        out = []
        for r in _bitget_rows(self.call("GET", "/api/v3/market/instruments", {"category": self.product}, private=False)):
            sym, base = str(r.get("symbol") or ""), str(r.get("baseCoin") or "")
            if r.get("type") != "perpetual" or sym not in lever or not base:
                continue
            step, lot = dec(r.get("priceMultiplier")), dec(r.get("quantityMultiplier"))
            if step is None or lot is None:
                continue
            least = dec(r.get("minOrderQty")) or lot
            inst = f"{base}-USDT-SWAP"
            self._sym[inst], self._lever[sym] = sym, lever[sym]
            out.append({"instId": inst, "state": "live" if r.get("status") == "online" else "suspend", "ctVal": "1", "ctMult": "1",
                        "lotSz": fmt_dec(lot), "minSz": fmt_dec(max(least, lot)), "tickSz": fmt_dec(step), "ctValCcy": base,
                        **({"maxMktSz": str(r["maxMarketOrderQty"])} if dec(r.get("maxMarketOrderQty")) else {})})
        return out

    def _ticker(self, inst: str) -> dict[str, Any]:
        rows = _bitget_rows(self.call("GET", "/api/v3/market/tickers", {"category": self.product, "symbol": self.symbol(inst)},
                                      private=False))
        return rows[0] if rows else {}

    def ticker(self, inst: str) -> float:
        return self.quote(inst)[0]

    def book(self, inst: str) -> tuple[float, float]:
        r = self._ticker(inst)
        return max(0.0, num(r.get("bid1Price"))), max(0.0, num(r.get("ask1Price")))

    def quote(self, inst: str) -> tuple[float, float]:
        """Цена и оборот за 24 часа в $ (turnover24h)."""
        r = self._ticker(inst)
        return max(0.0, num(r.get("lastPrice"))), max(0.0, num(r.get("turnover24h")))

    def config(self) -> dict[str, Any]:
        """Настройки в форме OKX: режим — всегда двусторонний (другого у
        портфеля нет), uid, IP и права ключа, trader — элитный ли трейдер."""
        info = self.call("GET", "/api/v3/account/info")
        info = info if isinstance(info, dict) else {}
        perm = info.get("permissions")
        return {"posMode": "long_short_mode", "acctLv": "2", "uid": str(info.get("userId") or ""), "ip": str(info.get("ips") or ""),
                "perm": ",".join(str(x) for x in perm) if isinstance(perm, list) else "", "trader": info.get("traderType") == "trader"}

    def equity(self) -> float:
        """Капитал портфеля в USDT (usdtEquity). Ключу без права на счёт —
        свободное (max-transferable) плюс маржа и итог позиций копи-трейдинга."""
        try:
            d = self.call("GET", "/api/v3/account/assets")
        except OkxError as e:
            if e.code != "50120":
                raise
            free = self.call("GET", "/api/v3/copy/futures/max-transferable", {"coin": self.coin})
            pos = _bitget_rows(self.call("GET", "/api/v3/copy/futures/position-summary"))
            return max(0.0, num(free.get("available") if isinstance(free, dict) else 0)
                       + sum(num(p.get("margin")) + num(p.get("unrealizedPnl")) for p in pos))
        return max(0.0, num(d.get("usdtEquity"))) if isinstance(d, dict) else 0.0

    def positions(self) -> list[dict[str, Any]]:
        """Позиции портфеля в форме OKX: двусторонний режим — long/short,
        кросс — маржа в imr."""
        out = []
        inst_of = {v: k for k, v in self._sym.items()}
        d = self.call("GET", "/api/v3/position/current-position", {"category": self.product})
        for p in _bitget_rows(d.get("list")) if isinstance(d, dict) else []:
            sym, side, size = str(p.get("symbol") or ""), p.get("posSide"), num(p.get("total"))
            if not sym or side not in ("long", "short") or size <= 0:
                continue
            out.append({"instId": inst_of.get(sym) or (sym.removesuffix(self.coin) + "-USDT-SWAP"), "instType": "SWAP",
                        "posSide": str(side), "pos": str(size), "avgPx": str(p.get("avgPrice") or ""), "mgnMode": "cross",
                        "margin": "", "imr": str(p.get("positionBalance") or ""), "upl": str(p.get("unrealisedPnl") or ""),
                        "lever": str(p.get("leverage") or ""), "liqPx": str(p.get("liquidationPrice") or ""),
                        "cTime": str(p.get("createdTime") or ""), "uTime": str(p.get("updatedTime") or "")})
        return out

    def set_leverage(self, inst: str, lever: int, pos_side: str = "", mode: str = "isolated") -> None:
        """Плечо кросса по бумаге — не выше предела копи-трейдинга. Ключу без
        права менять плечо — не ошибка: у кросса плечо задаёт лишь начальную
        маржу, размер позиции — в ордере."""
        sym = self.symbol(inst)
        cap = self._lever.get(sym, 0)
        try:
            self.call("POST", "/api/v3/account/set-leverage",
                      body={"category": self.product, "symbol": sym, "leverage": str(min(lever, cap) if cap > 0 else lever),
                            "marginMode": "crossed"})
        except OkxError as e:
            if e.code != "50120":
                raise

    def add_margin(self, inst: str, pos_side: str, amt: float) -> None:
        raise OkxError("51000", "кросс-маржа: доложить маржу в позицию нельзя", "Bitget")

    def order(self, body: dict[str, Any]) -> str:
        """Ордер OKX → Bitget v3: side и posSide — те же, что у OKX
        (двусторонний режим), sz — qty (контракт = монета), ordType market /
        post_only / limit — orderType и timeInForce, кросс."""
        kind = str(body.get("ordType") or "market")
        b = {"category": self.product, "symbol": self.symbol(str(body.get("instId") or "")), "qty": str(body.get("sz") or ""),
             "side": str(body.get("side") or ""), "orderType": "market" if kind == "market" else "limit", "marginMode": "crossed",
             **({"posSide": str(body["posSide"])} if body.get("posSide") in ("long", "short") else {}),
             **({"price": str(body.get("px") or ""), "timeInForce": "post_only" if kind == "post_only" else "gtc"} if kind != "market" else {}),
             **({"clientOid": str(body["clOrdId"])} if body.get("clOrdId") else {})}
        d = self.call("POST", "/api/v3/trade/place-order", body=b)
        return str(d.get("orderId") or "") if isinstance(d, dict) else ""

    def _order_row(self, o: dict[str, Any], state: object) -> dict[str, Any]:
        """Ордер v3 в форме OKX: комиссия — сумма feeDetail, расход со знаком минус."""
        kind = "market" if o.get("orderType") == "market" else "post_only" if o.get("timeInForce") == "post_only" else "limit"
        fee = sum(num(f.get("fee")) for f in _bitget_rows(o.get("feeDetail")))
        st = str(state or "")
        return {"ordId": str(o.get("orderId") or ""), "clOrdId": str(o.get("clientOid") or ""), "state": BITGET_ORDER_STATE.get(st, st),
                "accFillSz": str(o.get("cumExecQty") or "0"), "avgPx": str(o.get("avgPrice") or ""), "fee": str(-abs(fee)),
                "sz": str(o.get("qty") or ""), "px": str(o.get("price") or ""), "side": str(o.get("side") or ""), "ordType": kind,
                "cTime": str(o.get("createdTime") or ""), "uTime": str(o.get("updatedTime") or "")}

    def get_order(self, inst: str, ord_id: str = "", cl_id: str = "") -> dict[str, Any]:
        d = self.call("GET", "/api/v3/trade/order-info", {"orderId": ord_id} if ord_id else {"clientOid": cl_id})
        return self._order_row(d, d.get("orderStatus")) if isinstance(d, dict) else {}

    def cancel(self, inst: str, ord_id: str) -> None:
        self.call("POST", "/api/v3/trade/cancel-order", body={"category": self.product, "orderId": ord_id})

    def history(self, inst: str, pages: int = 4) -> list[dict[str, Any]]:
        """Последние ордера по бумаге: до pages страниц по 100 (дальше — по cursor)."""
        out: list[dict[str, Any]] = []
        after = ""
        while True:
            d = self.call("GET", "/api/v3/trade/history-orders",
                          {"category": self.product, "symbol": self.symbol(inst), "limit": "100", **({"cursor": after} if after else {})})
            d = d if isinstance(d, dict) else {}
            got = _bitget_rows(d.get("list"))
            out += [self._order_row(o, o.get("orderStatus")) for o in got]
            pages -= 1
            after = str(d.get("cursor") or "") if len(got) == 100 else ""
            if not after or pages <= 0:
                return out

    def closed(self, inst: str) -> list[dict[str, Any]]:
        """Закрытые позиции по бумаге в форме OKX: итог с комиссиями и
        фандингом — netProfit; комиссии v3 — уже расход со знаком минус."""
        d = self.call("GET", "/api/v3/position/history-position", {"category": self.product, "symbol": self.symbol(inst), "limit": "100"})
        rows = _bitget_rows(d.get("list")) if isinstance(d, dict) else []
        return [{"instId": inst, "type": "2", "posSide": str(h.get("posSide") or ""), "realizedPnl": str(h.get("netProfit") or ""),
                 "pnl": str(h.get("cumRealisedPnl") or ""), "fee": str(num(h.get("openFeeTotal")) + num(h.get("closeFeeTotal"))),
                 "fundingFee": str(h.get("totalFunding") or "0"), "openAvgPx": str(h.get("openPriceAvg") or ""),
                 "closeAvgPx": str(h.get("closePriceAvg") or ""), "cTime": str(h.get("createdTime") or ""),
                 "uTime": str(h.get("updatedTime") or "")}
                for h in rows]



Exchange = Okx | Bitget   # биржа для трейдера: вызовы и ответы — в форме OKX


def inst_type(inst: str) -> str:
    """Вид контракта OKX по имени: «…-SWAP» — SWAP, остальное (в т. ч.
    европейский бессрочный «BTC-USD_UM_XPERP-310815») — FUTURES."""
    return "SWAP" if inst.endswith("-SWAP") else "FUTURES"


# ── округление под правила бумаги ────────────────────────────────────────────

def contract_usd(ins: dict[str, Any], px: float) -> Decimal | None:
    """Стоимость одного контракта, $: размер контракта (в монете или уже в
    долларах — ctValCcy) × цена. Параметры — мусор или стоимость
    неправдоподобна (вне CONTRACT_USD_MIN…CONTRACT_USD_MAX: испорченный
    каталог — «ctVal 1e-30» дал бы ордер на 10^30 контрактов) — None."""
    ct_val, ct_mult = dec(ins.get("ctVal")), dec(ins.get("ctMult") or "1")
    if ct_val is None or ct_mult is None or not (math.isfinite(px) and px > 0):
        return None
    in_usd = str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT")
    one = ct_val * ct_mult * (1 if in_usd else Decimal(repr(px)))
    return one if CONTRACT_USD_MIN <= one <= CONTRACT_USD_MAX else None


def contract_size(ins: dict[str, Any], notional: float, px: float) -> Decimal:
    """Объём в контрактах на notional $ по цене px — как ордер: десятичными
    (10 000 / (10 000 000 × 0,00001) — ровно 100, а не 99,999…), вниз по шагу
    бумаги, не больше предела рыночного ордера бумаги (maxMktSz, если есть).
    Параметры бумаги — мусор, стоимость контракта неправдоподобна, или меньше
    минимального ордера — 0."""
    one = contract_usd(ins, px)
    step, min_sz = dec(ins.get("lotSz")), dec(ins.get("minSz"))
    if one is None or step is None or min_sz is None or not (math.isfinite(notional) and notional > 0):
        return Decimal(0)
    qty = Decimal(repr(round(notional, 6))) / one
    cap = dec(ins.get("maxMktSz"))
    if cap is not None:
        qty = min(qty, cap)
    sz = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    return sz if sz >= min_sz else Decimal(0)


def fmt_dec(x: Decimal) -> str:
    s = format(x.normalize(), "f")
    return s if s not in ("-0", "") else "0"


def round_step(value: float | Decimal, step: Any, mode: str) -> Decimal:
    """Округлить до шага бумаги. Шаг или значение — мусор (не конечное
    положительное) — 0: вызывающий такое не отправляет. Decimal (размер
    позиции) — без потери точности; float — до 12 значащих цифр."""
    st = step if isinstance(step, Decimal) and step.is_finite() and step > 0 else dec(step)
    if isinstance(value, Decimal):
        if st is None or not value.is_finite() or value <= 0:
            return Decimal(0)
        return (value / st).to_integral_value(rounding=mode) * st
    if st is None or not math.isfinite(value) or value <= 0:
        return Decimal(0)
    # 12 значащих цифр: хвост двоичной дроби (49.99999999999 вместо 50) не
    # должен срезать шаг объёма.
    return (Decimal(f"{value:.12g}") / st).to_integral_value(rounding=mode) * st


# ── сигналы: сделки трейдеров из базы бота (только чтение) ───────────────────

# Сделки кошельков для отбора трейдеров — по кошельку, бумаге и времени
# (индекс бота wallet, coin, ts); забаненные боты — нет (их таблицы может не быть).
LEADER_SQL = ("SELECT f.wallet, f.coin, f.ts, f.dir_code, f.flat, f.closed_pnl_nanos, f.start_pos_nanos, f.sz, f.side, "
              "f.px, f.account_value_nanos "
              "FROM hl_fills f WHERE f.ts >= ? AND f.ts < ? ORDER BY f.wallet, f.coin, f.ts, f.tid")
LEADER_SQL_BAN = LEADER_SQL.replace(" ORDER BY", " AND NOT EXISTS (SELECT 1 FROM hl_banned b WHERE b.wallet = f.wallet) ORDER BY")
# Второй проход — один кошелёк (дневной доход — только тем, у кого считаем умение).
WALLET_SQL = LEADER_SQL.replace("f.ts >= ? AND f.ts < ?", "f.wallet = ? AND f.ts >= ? AND f.ts < ?")


class Pending(OSError):
    """Отбор на сутки ещё считается в фоне (Signals, background): пока —
    прежний список кандидатов; торговля не ждёт."""


LEADER_RETRY_SEC = 300   # фоновый отбор не вышел (нет базы) — снова не раньше чем через 5 минут


class Signals:
    """Сделки кошельков из базы бота (только чтение) — только для отбора
    трейдеров на сутки; входы и ведение копий — с Hyperliquid. Соединение —
    на запрос (бот мог пересоздать базу). background — отбор за
    core.LEADER_DAYS дней считается в своём потоке (служба: полгода базы —
    не на шаге торговли); без него — сразу (проверки)."""

    def __init__(self, db: str, background: bool = False) -> None:
        self.db = db
        self.background = background
        # Отбор на сутки — один на все счета (свой и друзей): тот же отрезок —
        # из памяти (LEADER_CACHE_SEC), а не полгода базы заново на каждый счёт.
        self._leaders: tuple[tuple[int, int], float, dict[str, list[float]]] | None = None
        self._daily: dict[str, dict[int, float]] = {}   # дневной доход кошельков того же отрезка (core.score)
        self._btc: dict[int, tuple[int, float]] = {}     # цена BTC на конец суток того же отрезка
        # Замок данных отбора (готовые итоги, отобранные, планка, цена BTC) — только на
        # чтение и запись готового, на доли секунды. Проход по базе (минуты на
        # полугодии) — под своим замком _db: торговые шаги (свой счёт и потоки
        # друзей) его не ждут (проверка на сервере 12.12.2026: в полночь шаги
        # стояли, пока считался отбор, — без выходов вслед за трейдерами).
        self._lock = threading.Lock()
        self._db = threading.Lock()   # проход по базе — один на все счета, остальные ждут его итога
        # Отобранные, отбор по шагам и близнецы — тоже один раз на все счета (500
        # счетов не пересчитывают правила по всем кошелькам каждый в полночь).
        self._picked: tuple[dict[str, list[float]], int,
                            tuple[dict[str, list[float]], dict[str, list[list[Any]]], dict[str, str]]] | None = None
        self._job: threading.Thread | None = None
        self._fail: tuple[int, str, float] | None = None   # фоновый отбор: сутки, сбой, когда
        self._bar: tuple[int, float] = (-1, 0.0)           # планка умения: сутки отбора, планка
        self._near: tuple[int, dict[str, str]] = (-1, {})   # пограничные: сутки отбора, {кошелёк: правило}

    def leader_results(self, since: int, until: int) -> dict[str, list[float]]:
        """Итоги кошельков за [since, until) — для отбора трейдеров
        (core.trader_results): все их сделки (и закрытия, и открытия — для
        длительности позиций), забаненные боты — нет; строки — потоком. Нет
        базы — OSError: ошибка шага, а не выход службы. Проход по базе — под
        замком _db (не под _lock: данные отбора тем временем читаются)."""
        with self._db:
            with self._lock:
                hit = self._leaders
            if hit is not None and hit[0] == (since, until) and time.monotonic() - hit[1] < LEADER_CACHE_SEC:
                return hit[2]
            got, daily, btc = self._leader_results(since, until)
            with self._lock:
                self._leaders = ((since, until), time.monotonic(), got)
                self._daily, self._btc = daily, btc
            return got

    def bar(self, start: int) -> float:
        """Планка умения отбора на сутки start; отбора ещё нет — 0."""
        with self._lock:
            if self._picked is None or self._picked[1] != start:
                return 0.0
            if self._bar[0] != start:
                self._bar = (start, core.skill_bar(self._picked[0], start))
            return self._bar[1]

    def near(self, start: int) -> dict[str, str]:
        """Пограничные отбора на сутки start (core.near_miss): {кошелёк:
        правило, которое он не прошёл по базе бота}; отбора нет — пусто."""
        with self._lock:
            if self._picked is None or self._picked[1] != start:
                return {}
            if self._near[0] != start:
                self._near = (start, core.near_miss(self._picked[0], start))
            return dict(self._near[1])

    def twins(self, start: int) -> dict[str, str]:
        """Близнецы отбора на сутки start (core.score): {кошелёк: на кого из
        стоящих выше похож}; отбора ещё нет — пусто."""
        with self._lock:
            return dict(self._picked[2][2]) if self._picked is not None and self._picked[1] == start else {}

    def leaders(self, start: int) -> tuple[dict[str, list[float]], dict[str, list[list[Any]]], int]:
        """Отбор на сутки с началом start: (отобранные core.pick_traders, отбор
        по шагам core.trader_funnel, сколько кошельков с закрытиями — без одних
        открытий) — один на все счета: те же итоги — из памяти. Отобранные —
        только для чтения. В фоне (background): готов — из памяти; нет —
        запустить и Pending (прежний список — у вызывающего); фон не вышел —
        его OSError (не чаще раза в LEADER_RETRY_SEC — снова)."""
        if not self.background:
            return self._leaders_now(start)
        with self._lock:
            if self._picked is not None and self._picked[1] == start:
                res, _, (picked, funnel, _tw) = self._picked
                return picked, funnel, sum(1 for r in res.values() if r[0] > 0)
            if self._fail is not None and self._fail[0] == start and time.monotonic() - self._fail[2] < LEADER_RETRY_SEC:
                raise OSError(self._fail[1])
            if self._job is None or not self._job.is_alive():
                self._job = threading.Thread(target=self._leaders_job, args=(start,), name="leaders", daemon=True)
                self._job.start()
        raise Pending(f"отбор за {core.LEADER_DAYS} дней считается в фоне — пока прежний список")

    def _leaders_job(self, start: int) -> None:
        try:
            self._leaders_now(start)
        except Exception as e:  # noqa: BLE001 — любой сбой фона: в журнал (через leaders) и повтор не раньше LEADER_RETRY_SEC
            with self._lock:
                self._fail = (start, f"{type(e).__name__}: {e}"[:300] if not isinstance(e, (OSError, sqlite3.Error))
                              else str(e)[:300], time.monotonic())

    def _leaders_now(self, start: int) -> tuple[dict[str, list[float]], dict[str, list[list[Any]]], int]:
        res = self.leader_results(start - core.LEADER_DAYS * core.DAY_MS, start)
        with self._lock:
            if self._picked is None or self._picked[0] is not res or self._picked[1] != start:
                twins = core.score(res, self._daily, self._btc, start)
                self._picked = (res, start, (core.pick_traders(res, start), core.trader_funnel(res, start), twins))
            picked, funnel, _tw = self._picked[2]
        return picked, funnel, sum(1 for r in res.values() if r[0] > 0)

    def _leader_results(self, since: int, until: int) -> tuple[dict[str, list[float]], dict[str, dict[int, float]],
                                                               dict[int, tuple[int, float]]]:
        """Проход по базе (под замком _db): итоги, дневной доход и цена BTC."""
        con = core.open_ro(self.db)
        daily: dict[str, dict[int, float]] = {}
        btc: dict[int, tuple[int, float]] = {}
        try:
            bots = con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hl_banned'").fetchone()
            sql = LEADER_SQL_BAN if bots else LEADER_SQL
            got = core.trader_results(con.execute(sql, (since, until)), until, since, None, btc)
            # Дневной доход — вторым проходом, только тем, у кого score считает умение
            # (полгода дневного дохода всех кошельков разом — лишняя память службы).
            for w in core.skill_pool(got, until):
                core.trader_results(con.execute(WALLET_SQL, (w, since, until)), until, since, daily)
        finally:
            con.close()
        return got, daily, btc


# ── сохранённые трейдеры ─────────────────────────────────────────────────────

# Сохранённые — только те, кого владелец добавил из отобранных (правило
# владельца 06.12.2026: «я только сохраняю тех, кто мне подходит, других
# правил быть не должно»; прежнее «больше 3 сделок в плюс — сохраняем сами»
# снято). Забаненные (kept_banned.json) — не кандидаты, не опрашиваем, не
# сохранены: при смене фильтров снова не появляются.
KEPT_SEC = 60              # список — пересчёт не чаще раза в минуту (и только когда сделки изменились)
WALLET = re.compile(r"0x[0-9a-fA-F]{40}")
ADDED = re.compile(r"0x[0-9A-Za-z]{1,64}")   # кошелёк, добавленный владельцем (kept_added.json пишет API)
# Сделки удалённого счёта друга — сюда (<счёт>-<мс>.jsonl), а не в корзину:
# сохранённый по ним трейдер остаётся навсегда (убрать — только владелец).
KEPT_HISTORY = "kept_history"


def archive_trades(data_dir: str, home: str, acc: str, now: float) -> None:
    """Перед удалением каталога счёта: его сделки — в KEPT_HISTORY."""
    src = os.path.join(home, "live", "trades.jsonl")
    with contextlib.suppress(OSError):
        if os.path.getsize(src) > 0:
            dst = os.path.join(data_dir, KEPT_HISTORY)
            os.makedirs(dst, mode=0o700, exist_ok=True)
            os.replace(src, os.path.join(dst, f"{acc}-{int(now * 1000)}.jsonl"))


def trade_files(data_dir: str) -> list[str]:
    """Файлы сделок всех счетов: свой, друзей и удалённых друзей."""
    paths = [os.path.join(data_dir, "live", "trades.jsonl"), os.path.join(data_dir, BITGET_DIR, "live", "trades.jsonl")]
    with contextlib.suppress(OSError):
        paths += sorted(os.path.join(e.path, "live", "trades.jsonl") for e in os.scandir(os.path.join(data_dir, "accounts"))
                        if e.is_dir(follow_symlinks=False) and ACCOUNT_ID.fullmatch(e.name))
    with contextlib.suppress(OSError):
        paths += sorted(e.path for e in os.scandir(os.path.join(data_dir, KEPT_HISTORY))
                        if e.is_file(follow_symlinks=False) and e.name.endswith(".jsonl"))
    return paths


def _fin(v: object) -> float | None:
    """Число из своего файла — как у вкладки (wt_autotrade._f): конечное int/float; строка, bool, NaN — None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    x = float(v)
    return x if math.isfinite(x) else None


def _whole(v: object) -> int:
    """Целое из своего файла — как у вкладки (wt_autotrade._i): мусор — 0."""
    x = _fin(v)
    return int(x) if x is not None and abs(x) < 1e15 else 0


def perp_rate(p: object, h: object) -> tuple[float, float, float, bool] | None:
    """Фьючерсы трейдера за всё время — для номера сохранённого, ровно как
    вкладка (wt_autotrade._perp_stats; общие случаи — tests/fixtures/
    kept_order_cases.json): (винрейт %, ROI % — нет: −∞, профит-фактор —
    минусов нет: +∞, в чистом убытке ли — ROI ниже 0 или PF ниже 1).
    Истории нет, закрытий нет, порча — None (без номера)."""
    if not isinstance(h, dict) or _whole(h.get("at")) <= 0:
        return None
    closes, wins, plus, minus = (_fin(h.get(k)) for k in ("closes", "wins", "plus", "minus"))
    if closes is None or wins is None or plus is None or minus is None or closes <= 0 or not 0 <= wins <= closes \
            or plus < 0 or minus < 0:
        return None
    port = p.get("portfolio") if isinstance(p, dict) and _whole(p.get("v")) >= 3 else None
    every = port.get("perpAllTime") if isinstance(port, dict) else None
    every = every if isinstance(every, dict) else {}
    pnl, avg = _fin(every.get("pnl")), _fin(every.get("avg"))
    roi = round(100 * pnl / avg, 1) if pnl is not None and avg is not None and avg > 0 else None
    pf = round(plus / minus, 2) if minus > 0 else None
    return (round(100 * wins / closes, 1), -math.inf if roi is None else roi, math.inf if pf is None else pf,
            (roi is not None and roi < 0) or (pf is not None and pf < 1))


def kept_order(rows: dict[str, dict[str, Any]], profiles: dict[str, Any], hist: dict[str, Any]) -> list[str]:
    """Сохранённые по номеру во вкладке (#1, #2…; wt_autotrade._rate; правило
    владельца 15.12.2026: «по номеру 1 2 3 4»): место по каждому из трёх —
    винрейт, ROI, профит-фактор (больше — выше, равные — одно место), итог —
    по среднему из трёх мест (при равном — выше винрейт, потом ROI); в чистом
    убытке — после прибыльных; без истории (номера нет) — после всех, по
    нашему итогу с ним (порядок kept.json)."""
    base = [r["wallet"] for r in sorted(rows.values(), key=lambda r: -num(r.get("pnl")))]
    rate = {w: perp_rate(profiles.get(w), hist.get(w)) for w in base}

    def rank(ws: list[str]) -> list[str]:
        val = {w: r[:3] for w in ws if (r := rate[w]) is not None}
        score = {w: sum(1 + sum(o[j] > v[j] for o in val.values()) for j in range(3)) / 3 for w, v in val.items()}
        return sorted(ws, key=lambda w: (score[w], -val[w][0], -val[w][1]))
    good = [w for w in base if (r := rate[w]) is not None and not r[3]]
    bad = [w for w in base if (r := rate[w]) is not None and r[3]]
    return [*rank(good), *rank(bad), *[w for w in base if rate[w] is None]]


def kept_rows(data_dir: str) -> dict[str, dict[str, Any]]:
    """Сохранённые трейдеры — добавленные владельцем из отобранных
    (kept_added.json: {кошелёк: когда мс}, пишет API) после последнего
    удаления или бана (kept_removed.json, kept_banned.json — тоже API):
    {кошелёк: {trades, wins, pnl $, accounts, since мс}}. Статистика —
    наши сделки с ним на всех счетах (свой — live/trades.jsonl, друзей —
    accounts/<id>/live/trades.jsonl, удалённых друзей — kept_history/*.jsonl),
    открытые после удаления."""
    removed, added, ban = (stamps(os.path.join(data_dir, n)) for n in ("kept_removed.json", "kept_added.json", "kept_banned.json"))
    removed = {w: max(removed.get(w, -1.0), ban.get(w, -1.0)) for w in {*removed, *ban}}
    keep = {w: t for w, t in added.items() if ADDED.fullmatch(w) and t > removed.get(w, -1.0)}
    total: dict[str, dict[str, Any]] = {}
    for path in trade_files(data_dir) if keep else []:
        mine: dict[str, list[float]] = {}   # кошелёк → [сделок, в плюс, итог, первая]
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        t = json.loads(line)
                    except ValueError:
                        continue
                    w = t.get("wallet") if isinstance(t, dict) else None
                    if not (isinstance(w, str) and w in keep) or num(t.get("opened")) <= removed.get(w, -1.0):
                        continue
                    r = mine.setdefault(w, [0, 0, 0.0, math.inf])
                    pnl = num(t.get("pnl"))
                    r[0], r[1], r[2], r[3] = r[0] + 1, r[1] + (pnl > 0), r[2] + pnl, min(r[3], num(t.get("opened")))
        except OSError:
            continue
        for w, r in mine.items():
            row = total.setdefault(w, {"wallet": w, "trades": 0, "wins": 0, "pnl": 0.0, "accounts": 0, "since": r[3]})
            row.update(trades=row["trades"] + int(r[0]), wins=row["wins"] + int(r[1]), pnl=row["pnl"] + r[2],
                       accounts=row["accounts"] + 1, since=min(row["since"], r[3]))
    out: dict[str, dict[str, Any]] = {}
    for w, t in keep.items():
        row = total.get(w) or {"wallet": w, "trades": 0, "wins": 0, "pnl": 0.0, "accounts": 0, "since": t}
        out[w] = {**row, "pnl": round(row["pnl"], 2), "since": int(row["since"])}
    return out


def banned(data_dir: str) -> frozenset[str]:
    """Забаненные владельцем кандидаты (kept_banned.json: {кошелёк: когда мс},
    пишет API; разбан — API убирает кошелёк из файла): не в отборе, не
    опрашиваем, профиль не снимаем."""
    return frozenset(stamps(os.path.join(data_dir, "kept_banned.json")))


def stamps(path: str) -> dict[str, float]:
    """Файл {кошелёк: когда мс} (kept_removed.json, kept_added.json, kept_banned.json — пишет API); нет или порча — пусто."""
    try:
        with open(path, encoding="utf-8") as f:
            got = json.load(f)
    except (OSError, ValueError):
        return {}
    return {str(w): num(t) for w, t in got.items()} if isinstance(got, dict) else {}


class Kept:
    """Сохранённые трейдеры для всех счетов службы (kept_rows): один расчёт
    на всех, не чаще KEPT_SEC и только когда сделки или удалённые
    изменились; итог — в kept.json (его читает вкладка)."""

    def __init__(self, data_dir: str, clock: Callable[[], float] = time.time) -> None:
        self.dir, self.clock = data_dir, clock
        self._lock = threading.Lock()
        self._at = -math.inf
        self._sig: object = None
        self._rows: dict[str, dict[str, Any]] = {}
        self._banned: frozenset[str] = frozenset()
        self._skills: dict[str, float] = {}
        self._skills_at = -math.inf

    def _signature(self) -> object:
        def stamp(p: str) -> tuple[str, int, int] | None:
            try:
                st = os.stat(p)
            except OSError:
                return None
            return (p, st.st_mtime_ns, st.st_size)
        return tuple(stamp(p) for p in [*(os.path.join(self.dir, n) for n in ("kept_removed.json", "kept_added.json", "kept_banned.json")),
                                        *trade_files(self.dir)])

    def get(self) -> dict[str, dict[str, Any]]:
        """Сохранённые трейдеры сейчас (только для чтения)."""
        with self._lock:
            now = self.clock()
            if now - self._at < KEPT_SEC:
                return self._rows
            self._at = now
            sig = self._signature()
            if sig == self._sig:
                return self._rows
            self._sig, self._rows, self._banned = sig, kept_rows(self.dir), banned(self.dir)
            with contextlib.suppress(OSError):
                write_private(os.path.join(self.dir, "kept.json"), json.dumps(
                    {"at": int(now * 1000), "kept": sorted(self._rows.values(), key=lambda r: -r["pnl"])},
                    ensure_ascii=False).encode())
            return self._rows

    def banned(self) -> frozenset[str]:
        """Забаненные кандидаты сейчас (banned; пересчёт — вместе с get)."""
        self.get()
        return self._banned

    def skills(self) -> dict[str, float]:
        """Умение трейдеров по их полным сделкам с Hyperliquid (kept_cards.json —
        карточки пишет свой счёт, Trader.cards_step; читают и счета друзей):
        {кошелёк: умение %}; файл — не чаще раза в KEPT_SEC; карточка прежнего
        вида или без умения — без строки; нет файла или порча — пусто."""
        with self._lock:
            now = self.clock()
            if now - self._skills_at >= KEPT_SEC:
                self._skills_at = now
                try:
                    with open(os.path.join(self.dir, CARDS_FILE), encoding="utf-8") as f:
                        got = json.load(f)
                except (OSError, ValueError):
                    got = None
                raw = got.get("traders") if isinstance(got, dict) else None
                self._skills = {w: float(c["dsr"]) for w, c in (raw.items() if isinstance(raw, dict) else ())
                                if isinstance(w, str) and isinstance(c, dict) and c.get("v") == CARD_V
                                and isinstance(c.get("dsr"), (int, float)) and not isinstance(c.get("dsr"), bool)
                                and math.isfinite(c["dsr"])}
            return self._skills


# ── автоочистка: память и диск не растут ─────────────────────────────────────

CLEAN_SEC = 600                    # раз в 10 минут
LOG_MAX_BYTES = 5 << 20            # live.log больше — в live.log.1 (одна старая копия)
FRIEND_LOG_MAX_BYTES = 1 << 20     # журнал счёта друга (их до 500) — 1 МБ и одна старая копия: до 1 ГБ на всех, а не 5
OLD_LOG_DAYS = 30                  # старая копия журнала (live.log.1) — не старше
TMP_MAX_SEC = 3600                 # *.tmp старше часа — обрывок записи после сбоя (служба или API упали посреди)
ORPHAN_SEC = 3600                  # каталог счёта, которого нет в списке, — стереть, если час не менялся
# Файлы с ключом OKX (открытым или зашифрованным): перед удалением — затереть.
KEY_FILES = ("key.inbox", "key.inbox.tmp", "key.next", "key.next.tmp", "key.vault", "key.vault.tmp")
RSS_MAX_MB = 550                   # служба (с 500 счетами друзей) больше — перезапуск через systemd (MemoryMax 768)


def rss_mb() -> float:
    """Сколько памяти занимает этот процесс (RSS), МБ; неизвестно — 0."""
    try:
        with open("/proc/self/statm", encoding="utf-8") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, IndexError):
        return 0.0


def shred(path: str) -> None:
    """Файл с ключом — затереть нулями и удалить (нет — ничего)."""
    with contextlib.suppress(OSError):
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.write(b"\0" * size)
    with contextlib.suppress(OSError):
        os.remove(path)


class Janitor:
    """Раз в 10 минут: истёкшие запреты бумаг — убрать; журнал — с ротацией
    (старая копия — не старше OLD_LOG_DAYS); обрывки записи (*.tmp старше
    часа) — убрать; сборка мусора. Сделки (trades.jsonl) не
    трогаются — это история счёта. Если служба всё равно разрослась
    больше RSS_MAX_MB — выход: systemd поднимет её заново (позиция — на
    бирже, состояние — в файле, ничего не теряется)."""

    def __init__(self, data_dir: str, rss: Callable[[], float] = rss_mb) -> None:
        self.dir = data_dir
        self.rss = rss
        self.last = 0.0

    def due(self, now: float) -> bool:
        return now - self.last >= CLEAN_SEC

    def run(self, tr: Trader | None, now: float) -> bool:
        """Очистка; True — пора перезапуститься (память не вернулась). Своего
        счёта может не быть (ключ не принят) — служба ведёт счета друзей."""
        self.last = now
        if tr is not None:
            self.tidy(tr, now)
        else:
            self.prune(os.path.join(self.dir, "live"), now)   # своего трейдера нет — его каталог всё равно чистим
        self.prune(self.dir, now)
        gc.collect()
        mb = self.rss()
        if tr is not None:
            tr.st["janitor"] = {"at": int(now * 1000), "rss_mb": round(mb, 1)}
        return mb > RSS_MAX_MB and (tr is None or "entering" not in tr.st)

    def tidy(self, tr: Trader, now: float, log_max: int = LOG_MAX_BYTES) -> None:
        """Счёт (свой и каждого друга): истёкшие запреты бумаг и паузы — убрать,
        журнал — с ротацией (log_max: у друга — меньше), обрывки записи и старые
        копии журнала — убрать."""
        # Истёкшие запреты бумаг (15 минут — сбой, неделя — OKX не даёт) — убрать.
        blocked = tr.st.get("blocked")
        ms = int(now * 1000)
        tr.st["blocked"] = {i: b for i, b in blocked.items() if isinstance(b, dict)
                            and ms - num(b.get("at")) < (BLOCK_MS if b.get("permanent") else FAIL_PAUSE_MS)} \
            if isinstance(blocked, dict) else {}
        mb = tr.st.get("market_block")
        tr.st["market_block"] = {k: v for k, v in mb.items() if isinstance(v, dict) and ms - num(v.get("at")) < MARKET_PAUSE_MS} \
            if isinstance(mb, dict) else {}
        self.rotate(os.path.join(tr.dir, "live.log"), log_max)
        self.prune(tr.dir, now)

    @staticmethod
    def rotate(path: str, limit: int = LOG_MAX_BYTES) -> None:
        try:
            if os.path.getsize(path) > limit:
                os.replace(path, path + ".1")
        except OSError:
            pass

    @staticmethod
    def prune(folder: str, now: float) -> int:
        """Файлы каталога (без подкаталогов): обрывки записи *.tmp старше
        TMP_MAX_SEC (с ключом — затереть), старая копия журнала (*.log.1)
        старше OLD_LOG_DAYS. Сколько удалено."""
        try:
            files = [e for e in os.scandir(folder) if e.is_file(follow_symlinks=False)]
        except OSError:
            return 0
        gone = 0
        for e in files:
            try:
                age = now - e.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if (e.name.endswith(".tmp") and age > TMP_MAX_SEC) \
                    or (e.name.endswith(".log.1") and age > OLD_LOG_DAYS * 86400):
                if e.name in KEY_FILES:
                    shred(e.path)
                else:
                    with contextlib.suppress(OSError):
                        os.remove(e.path)
                gone += 1
        return gone


# ── хранилище ключей друзей ──────────────────────────────────────────────────

VAULT_ENV = "AUTOTRADE_VAULT_KEY"   # 64 шестнадцатеричных знака в /etc/whale-autotrade.env (только у службы)


def vault_key(env: dict[str, str] | os._Environ[str]) -> bytes | None:
    """Ключ хранилища из окружения службы: 32 байта и больше (hex); нет или
    мусор — None (ключи друзей тогда не принимаются)."""
    raw = str(env.get(VAULT_ENV, "")).strip()
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        return None
    return key if len(key) >= 32 else None


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    """Поток для шифра: HMAC-SHA256(ключ, nonce ‖ номер блока) — PRF в режиме счётчика."""
    return b"".join(hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
                    for i in range((n + 31) // 32))[:n]


def seal(key: bytes, plain: bytes) -> bytes:
    """Зашифровать и подписать (encrypt-then-MAC: поток HMAC-SHA256 в режиме
    счётчика и HMAC-SHA256 над nonce и шифротекстом; ключи шифра и подписи —
    свои, из ключа хранилища): nonce 16 ‖ шифротекст ‖ подпись 32."""
    ek, mk = (hmac.new(key, tag, hashlib.sha256).digest() for tag in (b"wt-vault-enc", b"wt-vault-mac"))
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(plain, _stream(ek, nonce, len(plain)), strict=True))
    return nonce + ct + hmac.new(mk, nonce + ct, hashlib.sha256).digest()


def unseal(key: bytes, blob: bytes) -> bytes | None:
    """Расшифровать seal; подпись не сошлась (другой ключ, порча) — None."""
    if len(blob) < 48:
        return None
    ek, mk = (hmac.new(key, tag, hashlib.sha256).digest() for tag in (b"wt-vault-enc", b"wt-vault-mac"))
    nonce, ct, sig = blob[:16], blob[16:-32], blob[-32:]
    if not hmac.compare_digest(sig, hmac.new(mk, nonce + ct, hashlib.sha256).digest()):
        return None
    return bytes(a ^ b for a, b in zip(ct, _stream(ek, nonce, len(ct)), strict=True))


def write_private(path: str, data: bytes) -> None:
    """Файл только для владельца службы (600), атомарно."""
    tmp = path + ".tmp"
    with contextlib.suppress(FileNotFoundError):
        os.remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


EVENT_REPEAT_SEC = 600   # та же строка журнала счёта — не чаще раза в 10 минут
SAVE_BEAT_MS = 60_000    # state.json без изменений — переписать не реже (сигнал жизни для вкладки)


def repeated(events: object, text: str) -> bool:
    """Последняя строка журнала (вида «YYYY-MM-DD HH:MM:SS текст») — тот же
    текст и моложе EVENT_REPEAT_SEC."""
    if not (isinstance(events, list) and events and isinstance(events[-1], str)):
        return False
    last = events[-1]
    if last[20:] != text:
        return False
    try:
        at = datetime.strptime(last[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return False
    return 0 <= time.time() - at < EVENT_REPEAT_SEC


def note_error(live: str, msg: str, at: int) -> None:
    """Ошибка счёта, у которого нет трейдера (ключ не принят), — во вкладку:
    в его state.json — ошибка, сигнал жизни службы и строка журнала; всё
    прочее (записи позиций, «входим», uid счёта OKX, опрос по кругу) — как
    было. Затереть их нельзя: с ключом снова бот не узнал бы свои позиции
    (принятые без записи он не ведёт вслед за трейдером) и не заметил бы
    ключ от другого счёта."""
    os.makedirs(live, exist_ok=True)
    path = os.path.join(live, "state.json")
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = None
    if not isinstance(st, dict):
        st = {"opens": []}
    ev = st.get("events")
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    st.update(error=msg, heartbeat=at)
    if not repeated(ev, msg):   # ключ не принят и при повторе — одна строка, а не по строке в минуту
        st["events"] = [*(e for e in ev[-49:] if isinstance(e, str)), line] if isinstance(ev, list) else [line]
    write_private(path, json.dumps(st, ensure_ascii=False).encode())


# ── трейдер ──────────────────────────────────────────────────────────────────

OPEN_KEYS = ("coin", "inst", "side", "opened", "px", "size", "notional")  # поля записи своей позиции


class Trader:
    snap = False   # снимки опроса трейдеров во вкладку (st["hl_snap"]) — только свой счёт (owner_trader)

    def __init__(self, okx: Exchange, signals: Signals, data_dir: str, clock: Callable[[], int] = now_ms,
                 log: Callable[[str], None] | None = None, hl: Callable[[dict[str, Any]], Any] = hl_info) -> None:
        self.okx, self.sig, self.clock, self.hl = okx, signals, clock, hl
        # Подтверждение «закрыл» / «пропала» — мимо общей памяти ответов (Shared.hl_fresh).
        self.hl_fresh: Callable[[dict[str, Any]], Any] = hl
        # По звонку WebSocket — ответ не старше сделки (Shared.hl_after); свой счёт без общих — просто запрос.
        self.hl_after: Callable[[dict[str, Any], float], Any] = lambda p, _t: hl(p)
        self.ws: HlWatch | None = None       # звонок «трейдер торговал» (Shared.ws)
        self.ws_seen: dict[str, int] = {}    # кошелёк → последняя разобранная его сделка (счётчик HlWatch)
        self.ws_at: dict[str, float] = {}    # кошелёк → когда его позиция взята по звонку (clock HlWatch)
        self.ws_wait: dict[str, float] = {}  # кошелёк → когда увидена его неразобранная сделка (серия — не дольше WS_SETTLE_MAX)
        # Трейдеры с открытыми копиями — по всем счетам (Shared.hot); свой счёт без общих — свой список.
        self.hot = Hot()
        self.last_trade = LastTrade()   # последняя сделка трейдера (опрос); общий — Shared.last
        self.hot_at: dict[str, int] = {}     # трейдер с копиями → когда опрошен (мс)
        # Последний ответ опроса по трейдеру (мс, позиции обеих площадок): сопровождение
        # копий берёт его, а не спрашивает само.
        self.hl_seen: dict[str, tuple[int, dict[str, tuple[Decimal, float, float, float, bool, float]]]] = {}
        self.dir = os.path.join(data_dir, "live")
        self.switch = os.path.join(data_dir, "switch.json")
        os.makedirs(self.dir, exist_ok=True)
        self._log = log or (lambda s: print(s, flush=True))
        self.st = self._load()
        self.instr: dict[str, dict[str, Any]] = {}
        self.instr_at = 0.0
        self.xperp: dict[str, str] = {}   # бумага → европейский бессрочный (XPERP), где он есть
        self.pos_mode = ""
        self.lever_set: dict[str, int] = {}   # бумага → плечо, уже выставленное на OKX
        self.positions: list[dict[str, Any]] = []
        self.equity = 0.0
        self.last_sync = 0.0
        self.unverified: set[str] = set()   # позиции, которые не удалось проверить по истории ордеров
        self._checked: dict[str, float] = {}
        self.skip_code = "other"
        self._skip_seen: set[tuple[str, int, str, int]] = set()
        # Ждущие сигналы (до COPY_WAIT_MS) — по бумаге, стороне и трейдеру: у
        # каждого своя точка входа; цена проверяется на каждом шаге.
        self.watch: dict[tuple[str, int, str], dict[str, Any]] = {}
        self.miss_wait: dict[tuple[str, int, str], int] = {}   # ордер входа не исполнился — до этого времени не повторять
        self.scan_m = -1                     # опрос по кругу: минута последнего (по часам)
        # Кошелёк → его позиции с прошлого опроса (в state.json: перезапуск не
        # теряет позиции, открытые между опросами).
        self.scan_pos: dict[str, dict[str, Decimal]] = {
            w: {c: Decimal(v) for c, v in p.items()} for w, p in self.st["scan_pos"].items()}
        self.scan_out: list[tuple[str, int, str]] = []       # ждущие сигналы, чей трейдер уже вышел (снять)
        # Сохранённые трейдеры — торгуем только с ними: кошелёк → [сделок, в плюс, итог…]
        # (его итоги отбора за 180 дней, если он в отборе; иначе — наши сделки с ним).
        self.leaders: dict[str, list[float]] = {}
        self.leaders_day = -1                       # сутки (UTC), на которые отобраны
        self.picked: dict[str, list[float]] = {}    # отобранные фильтрами на эти сутки
        self.near: dict[str, str] = {}   # пограничные по базе (core.near_miss): {кошелёк: правило} — перепроверка по Hyperliquid
        self.kept: Kept | None = None               # сохранённые трейдеры (общие на все счета службы)
        self._kept_keys: frozenset[str] = frozenset()
        self._ban: frozenset[str] = frozenset()     # забаненные владельцем (Kept.banned) — не кандидаты
        self._pick: tuple[int, dict[str, list[float]], dict[str, list[list[Any]]], int] | None = None   # отбор суток: начало, отобранные, шаги, кошельков
        self._logged: dict[str, float] = {}         # повторяющийся сбой → когда последний раз в журнал службы
        self._cl_n = 0                              # номер ордера процесса — в метке (cl_id)
        self.hl_down_at = 0                         # Hyperliquid не отвечает с (мс; 0 — отвечает)
        self.hl_down_said = False                   # и об этом уже сказано во вкладке
        # Снимки опроса трейдеров для вкладки (st["hl_snap"]: капитал и позиции
        # сохранённых с Hyperliquid — из того же ответа, без своих запросов) —
        # только свой счёт (owner_trader): вкладка показывает его отбор.
        self.hl_more: dict[tuple[str, str], tuple[float, dict[str, tuple[float, float, float]]]] = {}
        self._profiles: dict[str, Any] | None = None   # профили трейдеров (profiles.json), загрузка — при первом
        self._prof_at = -math.inf                      # последний профиль — когда (мс)
        self._prof_fail: dict[tuple[str, int], int] = {}   # (трейдер, сутки) → сколько раз не ответил
        self._hist: dict[str, Any] | None = None       # история фьючерсов сохранённых (perp_history.json)
        self._hist_at = -math.inf                      # последняя страница истории — когда (мс)
        self._hist_fail: dict[tuple[str, int], int] = {}
        self._cards: dict[str, Any] | None = None      # карточки отбора сохранённых (kept_cards.json)
        self._card_at = -math.inf                      # последняя страница сделок для карточки — когда (мс)
        self._btc_hl: tuple[int, dict[int, tuple[int, float]]] | None = None   # свечи BTC с Hyperliquid: сутки отбора, цены
        self._card_fail: dict[tuple[str, int], int] = {}
        self._card_hl: dict[str, dict[str, Any]] = {}  # сделки с Hyperliquid по страницам: кошелёк → next, edge, fills, pages
        self._saved: tuple[str, float] = ("", -math.inf)   # что и когда записано в state.json (без сигнала жизни)

    # состояние
    def _load(self) -> dict[str, Any]:
        st: dict[str, Any] = {}
        try:
            with open(os.path.join(self.dir, "state.json"), encoding="utf-8") as f:
                got = json.load(f)
                st = got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            pass
        # Файл пишет сама служба, но правка руками или порча не должны ронять
        # каждый шаг: поля — своих типов, иначе пустые.
        for k, kind in (("events", list), ("blocked", dict), ("own_unknown", dict),
                        ("market_block", dict), ("skips", dict), ("closed_ids", list)):
            if not isinstance(st.get(k), kind):
                st[k] = kind()
        st["events"] = [e for e in st["events"] if isinstance(e, str)]
        raw: list[Any] = st["opens"] if isinstance(st.get("opens"), list) else []
        opens: list[dict[str, Any]] = []
        for op in raw:
            if not (isinstance(op, dict) and all(k in op for k in OPEN_KEYS)
                    and op["side"] in (1, -1) and isinstance(op["inst"], str)
                    and num(op["px"]) > 0 and num(op["size"]) > 0) \
                    or any(o["inst"] == op["inst"] for o in opens):
                # Запись позиции испорчена (или повтор бумаги): забыть её — find_own
                # узнает свою позицию по метке ордера.
                self._log(f"[AUTO-LIVE] запись позиции в state.json испорчена — сверка по счёту: {str(op)[:200]}")
                continue
            if not isinstance(op.get("exit", {}), dict):
                op.pop("exit")   # испорченная запись выхода — решит следующая сверка
            opens.append(op)
        # Записи своих позиций — все (до OPENS_KEEP): MAX_OPEN ограничивает новые
        # входы, а не уже открытые — их бот ведёт до выхода.
        st["opens"] = opens[:OPENS_KEEP]
        # Стойло каждой: номер — целый и свой; нет или повтор (запись прежней
        # версии, порча) — первый свободный.
        used: set[int] = set()
        for op in st["opens"]:
            sl = op.get("slot")
            if isinstance(sl, int) and not isinstance(sl, bool) and 0 <= sl < OPENS_KEEP and sl not in used:
                used.add(sl)
            else:
                op.pop("slot", None)
        for op in st["opens"]:
            if "slot" not in op:
                op["slot"] = min(i for i in range(OPENS_KEEP + 1) if i not in used)
                used.add(op["slot"])
        if not isinstance(st.get("entering"), dict):
            st.pop("entering", None)
        st["scan_pos"] = scan_base(st.get("scan_pos"))
        st["error"] = st["error"] if isinstance(st.get("error"), str) else ""
        return st

    def save(self) -> None:
        # Во вкладку (wt_autotrade.live): счёт, позиции на нём и сигнал жизни.
        self.st["scan_pos"] = {w: {c: str(v) for c, v in p.items()} for w, p in self.scan_pos.items()}
        self.st.update(simulated=self.okx.simulated, equity=self.equity,
                       positions=[{k: p.get(k) for k in ("instId", "upl")} for p in self.positions])
        # Ничего не изменилось — файл не переписываем, пока сигнал жизни не
        # старше SAVE_BEAT_MS (вкладка считает службу живой 2 минуты): шаг —
        # раз в 5 с, а 500 счетов × файл на каждом шаге — сотни ГБ записи в сутки.
        body = json.dumps({k: v for k, v in self.st.items() if k != "heartbeat"}, ensure_ascii=False, sort_keys=True)
        now = self.clock()
        if body == self._saved[0] and now - self._saved[1] < SAVE_BEAT_MS:
            return
        self.st["heartbeat"] = now
        tmp = os.path.join(self.dir, "state.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.st, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(self.dir, "state.json"))
        self._saved = (body, now)

    def event(self, text: str) -> None:
        """Строка в журнал счёта (вкладка, live.log) и службы. Та же строка,
        что последняя, моложе EVENT_REPEAT_SEC, — не повторяется: сбой,
        который держится (OKX не отдаёт каталог, ключ не принят), не
        вытесняет из 50 строк журнала входы и выходы."""
        if repeated(self.st.get("events"), text):
            return
        line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} {text}"
        self._log(f"[AUTO-LIVE] {text}")
        self.st["events"] = [*self.st.get("events", [])[-49:], line]
        try:
            with open(os.path.join(self.dir, "live.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _log_once(self, kind: str, text: str) -> None:
        """Сбой, который повторяется на каждом шаге (Hyperliquid или база не
        отвечают), — в журнал службы не чаще раза в EVENT_REPEAT_SEC на счёт
        (500 счетов × шаг раз в 5 с затопили бы журнал)."""
        now = time.time()
        if now - self._logged.get(kind, -math.inf) >= EVENT_REPEAT_SEC:
            self._logged[kind] = now
            self._log(text)

    def is_on(self) -> bool:
        try:
            with open(self.switch, encoding="utf-8") as f:
                got = json.load(f)
        except (OSError, ValueError):
            return False
        return isinstance(got, dict) and got.get("on") is True

    # каталог и счёт
    def instruments(self) -> dict[str, dict[str, Any]]:
        """Каталог бессрочных контрактов. Глобальный OKX — «BTC-USDT-SWAP»;
        европейский OKX (EEA) торгует бессрочными как FUTURES вида
        «BTC-USD_UM_XPERP-310815», а SWAP в каталоге видны, но торговать ими
        нельзя (50124). Где есть XPERP — берём его."""
        if not self.instr or time.time() - self.instr_at > INSTR_TTL:
            got: dict[str, dict[str, Any]] = {}
            try:
                rows = self.okx.instruments("SWAP")
            except OkxError:
                if not self.instr:
                    raise
                # Каталог не обновился — прежний (бумаги меняются редко), снова
                # через минуту: сбой каталога не должен останавливать выходы.
                self.instr_at = time.time() - INSTR_TTL + 60
                return self.instr
            for r in rows:
                if r.get("state") == "live" and str(r.get("instId", "")).endswith("-USDT-SWAP"):
                    got[r["instId"]] = r
            try:
                futs = self.okx.instruments("FUTURES")
            except OkxError:
                futs = []
            for r in futs:
                if r.get("state") == "live" and "_XPERP" in str(r.get("instId", "")):
                    got[r["instId"]] = r
            if got:
                # Стоимость контракта бумаги на OKX не меняется: обновлённый каталог
                # с другим размером контракта — порча ответа, а не новость (иначе
                # объём ордера разошёлся бы с деньгами в разы) — прежний.
                for i, r in got.items():
                    old = self.instr.get(i)
                    if old is not None and any(r.get(k) != old.get(k) for k in CONTRACT_KEYS):
                        got[i] = {**r, **{k: old.get(k) for k in CONTRACT_KEYS}}
                        self.event(f"{i}: каталог OKX прислал другой размер контракта ({r.get('ctVal')} × {r.get('ctMult')} "
                                   f"{r.get('ctValCcy', '')}) — оставлен прежний ({old.get('ctVal')})")
                self.instr, self.instr_at = got, time.time()
                xperp: dict[str, str] = {}
                for i in sorted(got, key=lambda x: ("_UM_XPERP" not in x, x)):  # USD-маржинальные — первыми
                    if "_XPERP" in i:
                        xperp.setdefault(i.split("-", 1)[0], i)
                self.xperp = xperp
        return self.instr

    def inst_for(self, base: str) -> str:
        """Контракт для бумаги: европейский бессрочный (XPERP), если есть, иначе USDT-SWAP."""
        self.instruments()
        return self.xperp.get(base) or f"{base}-USDT-SWAP"

    def sync(self) -> None:
        if not self.pos_mode:
            cfg = self.okx.config()
            self.pos_mode = str(cfg.get("posMode") or "net_mode")
        self.positions = self.okx.positions()
        self.equity = self.okx.equity()
        self.last_sync = time.time()
        try:
            self.instruments()   # каталог (XPERP европейского счёта)
        except OkxError as e:
            self.event(f"каталог бумаг OKX недоступен — {e}")
        held = {str(p.get("instId")) for p in self.positions}
        if self.st.get("own_unknown"):
            self.st["own_unknown"] = {k: v for k, v in self.st["own_unknown"].items() if k in held}
        self.resolve_entering()
        self.find_own()
        self._track_open()
        self.follow_traders()

    def resolve_entering(self) -> None:
        """Вход начат (ордер, возможно, ушёл), но не записан: сбой между
        ордером и записью сделки. Пока не ясно, исполнился ли он, — новых
        входов нет (иначе второй ордер); решает _resolve_entry по метке
        ордера. Запись без метки или цены (порча) — снять: свою позицию
        find_own узнает по метке ордера."""
        e = self.st.get("entering")
        if not isinstance(e, dict) or not e.get("cl") or not num(e.get("last")) > 0 or any(o["inst"] == e.get("inst") for o in self.st["opens"]):
            self.st.pop("entering", None)
            return
        self._resolve_entry(e)

    def available(self) -> float:
        """Доступная маржа: капитал минус маржа открытых позиций счёта
        (изолированная — margin, кросс — imr); новая копия — от неё."""
        used = sum(max(0.0, num(p.get("margin")) or num(p.get("imr"))) for p in self.positions)
        return max(0.0, self.equity - used)

    def free_slot(self) -> int:
        """Первое свободное стойло (номер)."""
        used = {o.get("slot") for o in self.st["opens"]}
        return min(i for i in range(OPENS_KEEP + 1) if i not in used)

    def op_margin(self, op: dict[str, Any]) -> float:
        """Маржа нашей позиции сейчас: с биржи (изолированная — margin, кросс —
        imr); позиции на бирже ещё нет — объём / плечо. Плечо на бирже — его
        (Bitget, lever_mirror): маржа стойла — объём / плечо по правилам, как
        было: его плечо не меняет ни размер, ни место в стойле."""
        if self.okx.lever_mirror:
            return num(op.get("notional")) / max(1.0, num(op.get("lev"), LEVERAGE))
        live = [p for p in self.positions if p.get("instId") == op["inst"] and self._side_of(p) == op["side"]]
        # Владелец мог доложить руками в ту же позицию — его маржа не занимает стойло бота.
        return max(0.0, num(live[0].get("margin")) or num(live[0].get("imr"))) * self.share(op, live[0]) if live \
            else num(op.get("notional")) / max(1.0, num(op.get("lev"), LEVERAGE))

    def slot_used(self, slot: object) -> float:
        """Маржа всех позиций стойла (у трейдера их может быть несколько)."""
        return sum(self.op_margin(o) for o in self.st["opens"] if o.get("slot") == slot)

    def slot_room(self, op: dict[str, Any]) -> float:
        """Маржа на долив в стойле позиции: до core.copy_add_max её стойла
        (трети капитала на входе; и у кросса, и у изолированной — до
        половины) минус маржа позиции сейчас, и всё стойло (все позиции
        трейдера в нём) — не больше самого стойла; дальше не усредняем (0);
        и не больше доступной маржи счёта."""
        cap = num(op.get("slot_cap")) or self.equity / MAX_OPEN
        own = core.copy_add_max(op.get("td") == "cross") * cap - self.op_margin(op)
        return max(0.0, min(own, cap - self.slot_used(op.get("slot")), self.available()))

    def _track_open(self) -> None:
        """Наши позиции: есть — цена и итог сейчас; нет — закрылась (руками
        или ликвидация): записать сделку по истории позиций."""
        for op in list(self.st["opens"]):
            try:
                self._track_one(op)
            except OkxError as e:
                # Сбой по одной позиции не держит остальные (их выходы, сверку).
                self.event(f"{op['inst']}: позиция не сверена — {e}; повтор на следующей сверке")

    def _track_one(self, op: dict[str, Any]) -> None:
        # Своя позиция — та же бумага и та же сторона (в режиме long/short на
        # бумаге может быть и встречная ручная позиция владельца).
        live = [p for p in self.positions if p.get("instId") == op["inst"] and self._side_of(p) == op["side"]]
        if live:
            op.update(mark=num(live[0].get("markPx")), upl=num(live[0].get("upl")))
            # Цена ликвидации по оценке OKX (во вкладку: где ликвидация позиции).
            # Нет (пусто: риска ликвидации нет или кросс без оценки) — не пишем.
            liq = num(live[0].get("liqPx"))
            if liq > 0:
                op["liq"] = liq
            else:
                op.pop("liq", None)
            self._shrink(op, size_of(live[0].get("pos")))
            return
        if self.clock() - num(op.get("opened")) < 60_000:
            return  # биржа ещё не показала только что открытую позицию
        hist = self._history(op)
        if not hist and self.clock() - num(op.get("gone_at"), self.clock()) < 300_000:
            op.setdefault("gone_at", self.clock())  # позиции нет, а истории ещё нет — подождать до 5 минут
            return
        if hist:
            self._record_close(op, hist[0])
            return
        # Истории нет и через 5 минут: были наши ордера выхода — итог по ним.
        calc = self._exit_fills(op) if isinstance(op.get("exit"), dict) and op["exit"].get("ids") else None
        self._record_close(op, calc[1] if calc is not None else {})

    def _shrink(self, op: dict[str, Any], pos: Decimal) -> None:
        """Позиция на бирже меньше записи бота дольше SHORT_CONFIRM_MS (частичная
        ликвидация, ADL, часть закрыта руками; не задержка биржи после нашего
        ордера) — объём бота = позиции: иначе убавка вслед за трейдером просила
        бы закрыть больше, чем есть (отказ биржи раз за разом), а итог считался
        бы от несуществующего объёма. Идёт подстройка или выход — не трогаем
        (их исполнение учитывается само)."""
        cur = size_of(op.get("size"))
        cp = op["copy"] if isinstance(op.get("copy"), dict) else {}
        lot = dec(self.instruments().get(op["inst"], {}).get("lotSz"))
        if lot is not None:
            pos = round_step(pos, lot, ROUND_DOWN)   # объём записи — по шагу бумаги
        if not (0 < pos < cur) or op.get("exit") or isinstance(cp.get("pending"), dict):
            op.pop("short_at", None)
            return
        now = self.clock()
        if now - num(op.setdefault("short_at", now), now) < SHORT_CONFIRM_MS:
            return
        op.pop("short_at")
        self.event(f"{op['inst']}: на бирже позиция меньше записи бота ({fmt_dec(pos)} < {fmt_dec(cur)}) — частичная "
                   f"ликвидация, ADL или часть закрыта руками; объём бота теперь {fmt_dec(pos)}")
        op["notional"] = round(num(op["notional"]) * float(pos / cur), 2)
        op["size"] = float(pos)
        if cp:
            cp["our_prev"] = float(pos)   # дальше — в пропорции к трейдеру от нового объёма
        self.save()

    def _history(self, op: dict[str, Any]) -> list[dict[str, Any]]:
        """История позиции OKX после нашего входа — сначала полные закрытия
        (2 — закрыта, 3 — ликвидация, 5 — ADL): у них итог всей позиции."""
        hist = [h for h in self.okx.closed(op["inst"]) if num(h.get("uTime")) >= num(op.get("opened"))]
        return sorted(hist, key=lambda h: str(h.get("type")) not in ("2", "3", "5"))

    def _close_done(self, op: dict[str, Any], calc: dict[str, Any]) -> None:
        """Наш выход исполнен целиком: итог — из истории позиций OKX (с
        комиссиями и фандингом, как считает биржа); её ещё нет — ждём до 5
        минут, потом — по нашим ордерам (комиссии — да, фандинга — нет). На
        бумаге осталась ручная часть владельца (позиция общая) — история
        смешала бы её с нашей: итог — по нашим ордерам сразу."""
        try:
            shared = any(p.get("instId") == op["inst"] and self._side_of(p) == op["side"] for p in self.okx.positions())
            hist = [] if shared else self._history(op)
        except OkxError:
            shared, hist = False, []
        if shared:
            self._record_close(op, calc)
            return
        if hist:
            self._record_close(op, hist[0])
            return
        ex = op["exit"]
        ex.setdefault("filled", self.clock())
        if self.clock() - num(ex["filled"]) >= 300_000:
            self._record_close(op, calc)
        else:
            self.save()

    def _record_close(self, op: dict[str, Any], h: dict[str, Any]) -> None:
        """Сделка закрыта: запись в trades.jsonl — один раз (позиция сразу
        убрана из состояния)."""
        pnl = num(h.get("realizedPnl"), num(h.get("pnl")))   # с комиссиями и фандингом
        trade: dict[str, Any] = {"coin": op["coin"], "inst": op["inst"], "side": op["side"], "opened": op["opened"],
                 "closed": int(num(h.get("uTime"), self.clock())) or self.clock(), "px_in": op["px"],
                 "px_out": num(h.get("closeAvgPx")), "size": op["size"], "pnl": round(pnl, 4), "fee": num(h.get("fee")),
                 "funding": num(h.get("fundingFee")), "notional": op["notional"],
                 # OKX ликвидировал (история позиций: type 3 — ликвидация, 4 — частичная)
                 # — «ликвидация»; вышли вслед за трейдером — «трейдер вышел»;
                 # позиция пропала сама (закрыта руками) — «закрыта».
                 "why": "ликвидация" if str(h.get("type")) in ("3", "4")
                 else "трейдер вышел" if isinstance(op.get("exit"), dict) else "закрыта",
                 **({"wallet": op["wallet"]} if isinstance(op.get("wallet"), str) and op["wallet"] else {})}
        with open(os.path.join(self.dir, "trades.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(trade, ensure_ascii=False) + "\n")
        self.st["opens"] = [o for o in self.st["opens"] if (o["inst"], o["side"]) != (op["inst"], op["side"])]
        # Вход этой сделки — уже закрыт: позицию на той же бумаге (докупленную
        # владельцем руками) find_own не примет за свою по метке этого ордера.
        self.st["closed_ids"] = [*self.st.get("closed_ids", [])[-99:], str(op.get("in_id") or "")]
        self.event(f"закрыта {op['inst']} {'лонг' if op['side'] > 0 else 'шорт'}: {trade['why']}, PnL {pnl:+.2f} $")
        self.save()

    # выход по рынку — вслед за трейдером
    def follow_traders(self) -> None:
        """Трейдер закрыл, развернул или закрыл 90 % позиции — закрыть свою
        рыночным ордером только на закрытие; иначе — наш объём вслед за ним
        (_copy_follow). Не вышло (сбой, отказ) — запись «выходим» остаётся,
        попытка — раз в минуту."""
        for op in list(self.st["opens"]):
            try:
                self._follow_one(op)
            except OkxError as e:
                # Сбой по одной позиции не держит выходы остальных.
                self.event(f"{op['inst']}: сопровождение не удалось — {e}; повтор на следующей сверке")

    def _follow_one(self, op: dict[str, Any]) -> None:
        now = self.clock()
        if not op.get("exit"):
            # подхвачена без трейдера (запись потеряна) — вести некого: закроет владелец
            if not isinstance(op.get("copy"), dict):
                return
            brake = self._brake(op)
            why = brake or self._copy_follow(op)
            if not why:
                return
            op["exit"] = {"at": now, "tried": 0, "why": why}
            # Копия в плюсе (он забирает прибыль, цена спокойная) — сначала лимит
            # мейкера; в минусе (его стоп, ликвидация) и стоп-кран — сразу рынок.
            maker = not brake and self._in_profit(op)
            if maker:
                op["exit"]["maker"] = {"until": now + MAKER_WAIT_MS}
            self.event(f"{op['inst']}: {why} — закрываю позицию бота "
                       + ("лимитом мейкера (копия в плюсе), не исполнится за "
                          f"{MAKER_WAIT_MS // 1000} с — по рынку" if maker else "по рынку"))
        cp = op.get("copy")
        mk = op["exit"].get("maker")
        if isinstance(mk, dict) and not mk.get("done"):
            if isinstance(cp, dict) and isinstance(cp.get("pending"), dict) and not self._resize_pending(op, force=True):
                return   # лимит подстройки ещё не снят — выход после
            try:
                if not self._exit_maker(op, mk):
                    return
            except OkxError as e:
                # Лимит мог дойти до биржи — сначала узнать его итог и снять (иначе
                # он висел бы под рыночным выходом): повтор на следующем шаге.
                self.event(f"{op['inst']}: выход лимитом — сбой ({e}); повтор на следующем шаге")
                return
        if now - num(op["exit"].get("tried")) < 60_000:
            return
        op["exit"]["tried"] = now
        self.save()
        if isinstance(cp, dict) and isinstance(cp.get("pending"), dict) and not self._resize_pending(op, force=True):
            return   # лимит подстройки ещё не снят — выход после (иначе он исполнился бы потом)
        try:
            # Сначала — сколько уже закрыто прежними ордерами выхода (ответ мог
            # не дойти, исполнение — частичным): повтор закрывает только
            # остаток своего объёма, а не ручную докупку владельца.
            got = self._exit_fills(op)
            if got is None:
                return  # прежний ордер выхода ещё исполняется
            remaining = size_of(op.get("size")) - got[0]
            if remaining <= 0:
                self._close_done(op, got[1])
                return
            live = [p for p in self.positions if p.get("instId") == op["inst"] and self._side_of(p) == op["side"]]
            if not live:
                return  # позиции уже нет — закрытие запишет _track_open по истории
            ins = self.instruments().get(op["inst"], {})
            sz = round_step(min(size_of(live[0].get("pos")), remaining), ins.get("lotSz", "1"), ROUND_DOWN)
            if sz <= 0:
                return
            cl = self.cl_id("ex", now)
            body = {"instId": op["inst"], "tdMode": td_of(op), "side": "sell" if op["side"] > 0 else "buy",
                    "ordType": "market", "sz": fmt_dec(sz), "clOrdId": cl, **self._ps(op["side"])}
            if self.pos_mode != "long_short_mode":
                body["reduceOnly"] = True  # только закрытие: не перевернуть позицию
            # Метка ордера — в запись ДО отправки: ответ не дошёл — ордер всё
            # равно найдётся по метке, и повтор не закроет лишнего.
            op["exit"].setdefault("ids", []).append(cl)
            op["exit"].setdefault("sz", {})[cl] = fmt_dec(sz)   # заказано — исполнение не больше
            self.save()
            self.okx.order(body)
            for _ in range(10):
                if self.okx.get_order(op["inst"], cl_id=cl).get("state") in ("filled", "canceled", "mmp_canceled"):
                    break
                time.sleep(0.5)
            got = self._exit_fills(op)
        except OkxError as e:
            self.event(f"{op['inst']}: закрыть по рынку не вышло — {e}; повтор через минуту")
            return
        if got is not None and got[0] >= size_of(op.get("size")):
            self._close_done(op, got[1])

    def _in_profit(self, op: dict[str, Any]) -> bool:
        """Наша копия сейчас в плюсе: нереализованный итог позиции OKX (доля
        бота) больше нуля. Позиции нет или итог неизвестен — нет."""
        return any(num(p.get("upl")) * self.share(op, p) > 0 for p in self.positions
                   if p.get("instId") == op["inst"] and self._side_of(p) == op["side"])

    def _exit_maker(self, op: dict[str, Any], mk: dict[str, Any]) -> bool:
        """Выход копии в плюсе — сначала лимитом мейкера (post_only, только на
        закрытие) по своей стороне стакана: продажа — по лучшей цене продавца,
        покупка — покупателя; комиссия меньше. Ордер — один, его метка — в
        запись выхода ДО отправки (exit.ids, как у рыночных: исполненное
        учтёт _exit_fills). Исполнился целиком или прошло MAKER_WAIT_MS —
        снять (если висит) и дальше рынком остаток: True. Ждём — False."""
        now, inst = self.clock(), op["inst"]
        ex = op["exit"]
        cl = mk.get("cl")
        if not isinstance(cl, str):
            live = [p for p in self.positions if p.get("instId") == inst and self._side_of(p) == op["side"]]
            ins = self.instruments().get(inst, {})
            sz = round_step(min(size_of(live[0].get("pos")), size_of(op.get("size"))), ins.get("lotSz", "1"),
                            ROUND_DOWN) if live else Decimal(0)
            bid, ask = self.okx.book(inst) if sz > 0 else (0.0, 0.0)
            px = ask if op["side"] > 0 else bid   # закрытие лонга — продажа по цене продавца
            if sz <= 0 or px <= 0 or now >= num(mk.get("until")):
                mk["done"] = True
                self.save()
                return True
            cl = self.cl_id("xm", now)
            body: dict[str, Any] = {"instId": inst, "tdMode": td_of(op), "side": "sell" if op["side"] > 0 else "buy",
                                    "ordType": "post_only", "px": fmt_dec(Decimal(repr(px))), "sz": fmt_dec(sz),
                                    "clOrdId": cl, **self._ps(op["side"])}
            if self.pos_mode != "long_short_mode":
                body["reduceOnly"] = True
            mk["cl"] = cl
            ex.setdefault("ids", []).append(cl)
            ex.setdefault("sz", {})[cl] = fmt_dec(sz)
            self.save()
            try:
                self.okx.order(body)
            except OkxError as e:
                if not okx_answered(e):
                    raise   # ответ не от биржи — ордер мог встать: итог — на следующем шаге
                self.event(f"{inst}: биржа не приняла выход лимитом — {e}; дальше по рынку")
                mk["done"] = True   # биржа отказала — ордера нет
                self.save()
                return True
        try:
            o = self.okx.get_order(inst, cl_id=cl)
        except OkxError as e:
            if e.code != "51603":
                raise
            o = {}   # до биржи не дошёл — исполнения нет
        state = o.get("state")
        if state in ("live", "partially_filled"):
            if now < num(mk.get("until")):
                return False
            with contextlib.suppress(OkxError):   # уже исполнен или снят — решит повторный запрос
                self.okx.cancel(inst, str(o.get("ordId")))
            if self.okx.get_order(inst, cl_id=cl).get("state") in ("live", "partially_filled"):
                return False
        elif not state and now < num(mk.get("until")):
            return False
        mk["done"] = True
        self.save()
        return True

    def _brake(self, op: dict[str, Any]) -> str:
        """Стоп-кран (правило владельца 05.12.2026): убыток всех наших
        кросс-копий трейдера (upl позиций OKX) больше его полной ликвидации —
        половины стойла (core.brake_limit, с допуском) — причина выхода: зеркало
        сломано. На выход — сразу все его кросс-копии (закрытие первой
        уменьшило бы сумму, и остальные остались бы). Изолированная — без
        этого: её убыток не больше маржи."""
        if td_of(op) != "cross":
            return ""
        w, slot = op["copy"].get("wallet"), op.get("slot")
        his = [o for o in self.st["opens"] if td_of(o) == "cross" and isinstance(o.get("copy"), dict)
               and o["copy"].get("wallet") == w and o.get("slot") == slot]
        loss = -sum(num(p.get("upl")) * self.share(o, p) for o in his for p in self.positions
                    if p.get("instId") == o["inst"] and self._side_of(p) == o["side"])
        limit = core.brake_limit(num(op.get("slot_cap")) or self.equity / MAX_OPEN)
        if not loss > limit:
            return ""
        why = (f"стоп-кран: убыток копий трейдера {str(w)[:10]}… {loss:.2f} $ больше его полной ликвидации "
               f"({limit:.2f} $: половина стойла + {core.BRAKE_TOL * 100:g} %) — зеркало сломано, выходим")
        for o in his:
            if o is not op and not o.get("exit"):
                o["exit"] = {"at": self.clock(), "tried": 0, "why": why}
                self.event(f"{o['inst']}: {why} — закрываю позицию бота по рынку")
        return why

    @staticmethod
    def share(op: dict[str, Any], p: dict[str, Any]) -> float:
        """Доля позиции OKX, которая — бота: владелец мог доложить руками в ту же
        позицию (режим net), и её итог — не итог копии."""
        pos = abs(num(p.get("pos")))
        return min(1.0, max(0.0, num(op.get("size"))) / pos) if pos > 0 else 1.0

    @staticmethod
    def wkey(s: dict[str, Any]) -> tuple[str, int, str]:
        """Ключ ждущего сигнала: бумага, сторона и трейдер (у каждого своя точка входа)."""
        return (s["coin"], s["side"], s.get("wallet", ""))

    def _copy_follow(self, op: dict[str, Any]) -> str:
        """Повтор за трейдером: его позиция сейчас — с Hyperliquid (раз в
        COPY_POLL_SEC; база бота — нет); закрыл, развернул или закрыл
        COPY_CLOSE_PCT % — причина выхода (закроем всё); своего выхода по времени нет;
        иначе — наш объём вслед за ним в его пропорции: долил — доливаем (сколько
        хватит доступной маржи), закрыл часть — та же доля нашего (_copy_resize)."""
        cp = op["copy"]
        why = self._copy_hl(op)
        if why:
            return why
        prev, his = num(cp.get("his_prev")) or num(cp.get("his0")), num(cp.get("his_now"))
        peak = cp["his_max"] = int(max(num(cp.get("his_max")), num(cp.get("his0")), his))
        if his > 0 and core.copy_closed(int(his), peak):
            return (f"трейдер {cp['wallet'][:10]}… закрыл {core.COPY_CLOSE_PCT} % {op['coin']} и больше — "
                    "закрываем всё вместе с ним")
        if prev > 0 and his > 0 and his != prev:
            # Цель — от нашего объёма, когда подстроились в последний раз (our_prev):
            # лимит мог исполниться частями — цель от этого не сдвигается.
            base = num(cp.get("our_prev")) or num(op.get("size"))
            got = self._copy_resize(op, base * his / prev)
            if got == "done" or (got == "small" and abs(num(op.get("size")) - base) > 1e-12):
                cp["his_prev"], cp["our_prev"] = his, num(op.get("size"))
        return ""

    def _copy_hl(self, op: dict[str, Any]) -> str:
        """Позиция трейдера по бумаге прямо с Hyperliquid — раз в
        COPY_POLL_SEC: 0 или разворот — причина выхода; иначе — его позиция
        сейчас (наш объём подстроит _copy_resize). Не ответил или ответ не
        похож на состояние счёта — как было (позицию не закрываем по сбою)."""
        cp, now = op["copy"], self.clock()
        coin = str(op["coin"])
        seen = self.hl_seen.get(str(cp["wallet"]))
        if seen is not None and now - seen[0] < COPY_POLL_SEC * 1000:
            # Трейдер с открытыми копиями — в опросе каждые COPY_POLL_SEC (scan,
            # обе площадки): его ответ — и сюда, своего запроса нет; тот же ответ — один раз.
            if seen[0] <= num(cp.get("hl_at")):
                return ""
            cp["hl_at"] = seen[0]
            p = seen[1].get(coin)
            hl: tuple[Decimal, float, float, float, bool, float] | None = \
                (p[0], p[2], p[3], p[5], p[4], p[1]) if p is not None else (Decimal(0), 0.0, 0.0, 0.0, False, 0.0)
        else:
            if now - num(cp.get("hl_at")) < COPY_POLL_SEC * 1000:
                return ""
            cp["hl_at"] = now
            hl = self._hl_pos(str(cp["wallet"]), coin)
        if hl is None:
            return ""
        szi = hl[0]
        if szi == 0 or (szi > 0) != (op["side"] > 0):
            # Один ответ «закрыл» — не повод закрывать: неполный ответ Hyperliquid
            # закрыл бы позицию зря. Повторный запрос сразу; не ответил — проверим
            # на следующем опросе; позиция есть — не выходим.
            again = self._hl_pos(str(cp["wallet"]), coin, fresh=True)
            if again is None:
                return ""
            if again[0] != 0 and (again[0] > 0) == (op["side"] > 0):
                self.event(f"{op['inst']}: Hyperliquid ответил, что трейдер {'закрыл' if szi == 0 else 'развернул'} {coin}, "
                           "а повторный запрос — позиция есть: не выходим")
                hl = again
            else:
                szi = again[0]
                return (f"трейдер {cp['wallet'][:10]}… {'закрыл' if szi == 0 else 'развернул'} {coin} (по Hyperliquid) — "
                        "выходим вместе с ним")
            szi = hl[0]
        cp["his_now"] = int(abs(szi) * core.NANOS)
        if td_of(op) == "isolated" and not hl[4] and hl[2] > 0 and hl[5] > 0:
            self._copy_margin(op, hl[2] / (float(abs(szi)) * hl[5]))
        return ""

    def _copy_margin(self, op: dict[str, Any], his_ratio: float) -> None:
        """Изолированная: он доложил маржу в позицию (правило владельца
        30.11.2026: «повторяем») — его маржа сейчас his_ratio от его позиции
        (по его цене входа); у нас меньше этой доли от нашей — докладываем
        разницу (запрос OKX margin-balance), пока маржа позиции меньше половины
        её стойла (slot_room); разница меньше MARGIN_ADD_MIN_USD и
        COPY_MIN_STEP нашей маржи — не гоняем. Сбой — в журнал, повтор на
        следующем опросе."""
        live = [p for p in self.positions if p.get("instId") == op["inst"] and self._side_of(p) == op["side"]]
        if not live or not math.isfinite(his_ratio) or his_ratio <= 0:
            return
        p = live[0]
        ins = self.instruments().get(op["inst"], {})
        ct = num(ins.get("ctVal")) * num(ins.get("ctMult"), 1.0)
        px = num(p.get("avgPx"))
        ours = abs(num(p.get("pos"))) * ct * (1.0 if str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT") else px)
        have = max(0.0, num(p.get("margin")))
        add = min(his_ratio * ours - have, self.slot_room(op))
        if not (add >= MARGIN_ADD_MIN_USD and add >= have * COPY_MIN_STEP):
            return
        try:
            self.okx.add_margin(op["inst"], self._ps(op["side"]).get("posSide", "net"), add)
        except OkxError as e:
            self.event(f"{op['inst']}: доложить маржу не вышло — {e}; повтор на следующем опросе")
            return
        p["margin"] = str(have + add)
        self.event(f"{op['inst']}: трейдер {op['copy']['wallet'][:10]}… доложил маржу в позицию — докладываем и мы "
                   f"{add:.2f} $ (его маржа — {his_ratio * 100:.1f} % позиции)")

    def _hl_state(self, wallet: str, dex: str = "", fresh: bool = False,
                  after: float | None = None) -> tuple[dict[str, tuple[Decimal, float, float, float, bool]], float] | None:
        """Позиции кошелька прямо с Hyperliquid (основная площадка или HIP-3
        dex): {бумага: (размер со знаком, его средняя цена входа, плечо, маржа
        позиции $, кросс ли)} и капитал $ (0 — чего-то нет). Не ответил, ответ не похож
        на состояние счёта или размер — мусор — None (как было: по сбою ни
        позицию не закрываем, ни входим). after — звонок WebSocket: ответ не старше его."""
        payload = {"type": "clearinghouseState", "user": wallet, **({"dex": dex} if dex else {})}
        try:
            got = self.hl_fresh(payload) if fresh else self.hl(payload) if after is None else self.hl_after(payload, after)
        except (OkxError, OSError, ValueError) as e:
            self._log_once("hl", f"[AUTO-LIVE] позиция трейдера не получена — {e}; повтор позже")
            self._hl_down()
            return None
        if not (isinstance(got, dict) and isinstance(got.get("marginSummary"), dict)
                and isinstance(got.get("assetPositions"), list)):
            self._hl_down()
            return None
        if self.hl_down_at and self.hl_down_said:
            self.event(f"Hyperliquid снова отвечает (не отвечал {(self.clock() - self.hl_down_at) // 60_000} мин) — "
                       "сигналы и выходы вслед за трейдерами — как обычно")
        self.hl_down_at, self.hl_down_said = 0, False
        out: dict[str, tuple[Decimal, float, float, float, bool]] = {}
        more: dict[str, tuple[float, float, float]] = {}   # его итог позиции, цена ликвидации, стоимость
        for ap in got["assetPositions"]:
            pos = ap.get("position") if isinstance(ap, dict) else None
            if not (isinstance(pos, dict) and isinstance(pos.get("coin"), str)):
                continue
            try:
                szi = Decimal(str(pos.get("szi")))
            except ArithmeticError:
                return None   # размер — мусор: как было
            if not szi.is_finite() or szi.copy_abs() > DEC_MAX:   # copy_abs: огромное — мусор, не Overflow
                return None   # бесконечность или абсурд (больше 10^15 монет) — мусор
            lv_ = pos.get("leverage")
            entry = max(0.0, num(pos.get("entryPx")))
            margin = max(0.0, num(pos.get("marginUsed")))
            if isinstance(lv_, dict) and lv_.get("type") == "isolated" and lv_.get("rawUsd") is not None:
                # Изолированная: внесённая маржа — rawUsd + szi × вход (без текущего
                # итога позиции; marginUsed — вместе с ним, гуляет с ценой).
                margin = max(0.0, num(lv_.get("rawUsd")) + float(szi) * entry)
            out[pos["coin"]] = (szi, entry, max(0.0, num(lv_.get("value"))) if isinstance(lv_, dict) else 0.0,
                                margin, isinstance(lv_, dict) and lv_.get("type") == "cross")
            more[pos["coin"]] = (num(pos.get("unrealizedPnl")), max(0.0, num(pos.get("liquidationPx"))),
                                 max(0.0, num(pos.get("positionValue"))))
        acct = max(0.0, num(got["marginSummary"].get("accountValue")))
        if self.snap:
            self.hl_more[(wallet, dex)] = (acct, more)
        return out, acct

    def _hl_down(self) -> None:
        """Hyperliquid не ответил: молчит дольше HL_DOWN_ALERT_MS — одна строка
        во вкладку (сигналов нет, выходы вслед за трейдерами ждут; позиции
        держим), ответил снова — строка «снова отвечает»."""
        now = self.clock()
        self.hl_down_at = self.hl_down_at or now
        if not self.hl_down_said and now - self.hl_down_at >= HL_DOWN_ALERT_MS:
            self.hl_down_said = True
            self.event(f"Hyperliquid не отвечает {HL_DOWN_ALERT_MS // 60_000} мин — новых сигналов нет, выходы вслед за "
                       "трейдерами ждут его ответа; позиции держим (по сбою не закрываем)")

    def _hl_pos(self, wallet: str, coin: str, fresh: bool = False) -> tuple[Decimal, float, float, float, bool, float] | None:
        """Позиция кошелька по бумаге прямо с Hyperliquid: (размер со знаком,
        плечо, маржа позиции $, капитал $ — 0, если чего-то нет, кросс ли,
        его средняя цена входа); сбой — None."""
        got = self._hl_state(wallet, coin.split(":", 1)[0] if ":" in coin else "", fresh)
        if got is None:
            return None
        p = got[0].get(coin)
        return (p[0], p[2], p[3], got[1], p[4], p[1]) if p is not None else (Decimal(0), 0.0, 0.0, got[1], False, 0.0)

    def scan(self) -> list[dict[str, Any]]:
        """Сохранённые трейдеры — прямо с Hyperliquid по кругу: один кошелёк
        раз в SCAN_SEC (пять в минуту — правило владельца 05.12.2026), по
        порядку (круг — N × SCAN_SEC секунд, без ускорения); по часам: в
        отрезок m (SCAN_SEC секунд) — сохранённый номер m mod N (перезапуск не сдвигает круг). Это единственный источник
        входов: база бота — только для отбора. Кошелёк — основная
        площадка и HIP-3 (SCAN_DEXES: акции, золото… — xyz:…). Позиция, которой
        с его прошлого опроса не было (или она развернулась), — сигнал: точка
        входа — его средняя цена на Hyperliquid. Первый опрос кошелька — только
        запомнить позиции (когда открыты — неизвестно). Сбой ответа — круг
        дальше, позиции кошелька — как были. Трейдеры с открытыми копиями (на
        любом счёте службы) — не в круге, а каждые COPY_POLL_SEC (05.12.2026);
        свои копии ушедших из сохранённых — тоже (вести копию; новых входов по ним нет)."""
        now = self.clock()
        # Трейдеры с открытыми копиями (у этого счёта или любого другого) — каждые
        # COPY_POLL_SEC, мимо круга (правило владельца 05.12.2026): их новые
        # позиции видны за полминуты, а круг по остальным — короче. Свои копии —
        # и ушедших из сохранённых: копию ведём до конца (новых входов — нет, candidates).
        mine = self.copy_wallets()
        self.hot.put(self.dir, mine, now)
        hot = (self.hot.all(now) & set(self.leaders)) | mine
        for k in [k for k in self.scan_pos if k not in self.leaders]:
            del self.scan_pos[k]   # не сохранён — его позиции не нужны (новых входов по нему нет; копию ведёт hl_seen)
        self.hot_at = {w: t for w, t in self.hot_at.items() if w in hot}
        self.hl_seen = {w: v for w, v in self.hl_seen.items() if w in hot}
        if self.hl_more:   # ответы мимо опроса (вход, сопровождение) — снимка не дают: не копить
            self.hl_more = {k: v for k, v in self.hl_more.items() if k[0] in self.leaders}
        out = self._ws_scan(hot, now)
        # На связи WebSocket — круг только по тем, на ком подписки нет (11-й и дальше по номеру; правило
        # владельца 15.12.2026); нет связи — по всем, как раньше.
        covered = self.ws.covered() if self.ws is not None else frozenset()
        for w in sorted(hot):
            if now - self.hot_at.get(w, -COPY_POLL_SEC * 1000) >= COPY_POLL_SEC * 1000:
                self.hot_at[w] = now
                out += self._scan_wallet(w, now) or []
        wallets = sorted(set(self.leaders) - hot - covered)
        m = now // (SCAN_SEC * 1000) if SCAN_SEC > 0 else self.scan_m + 1   # 0 — на каждом вызове (сценарии тестов)
        if m == self.scan_m:
            return out
        self.scan_m = m
        ws = {"ws": self.ws.status()} if self.ws is not None else {}
        if not wallets:   # все сохранённые — с открытыми копиями или на WebSocket: круга нет
            self.st["scan"] = {"at": now, "wallet": "", "wallets": 0, "hot": len(hot), "ok": True, **ws}
            return out
        w = wallets[m % len(wallets)]
        got = self._scan_wallet(w, now)
        self.st["scan"] = {"at": now, "wallet": w, "wallets": len(wallets), "hot": len(hot), "ok": got is not None, **ws}
        return out + (got or [])

    def _ws_scan(self, hot: frozenset[str], now: int) -> list[dict[str, Any]]:
        """Звонок WebSocket (правило владельца 15.12.2026): слушать — сохранённых
        по номеру во вкладке (#1, #2…: kept_order; первые HL_WS_USERS) — задаёт
        свой счёт (у него история трейдеров), остальные счета слушают то же; у
        кого с прошлого разбора была сделка — его позиция сразу (не раньше
        WS_SETTLE_SEC после сделки и не чаще WS_GAP_SEC), тем же разбором, что
        опрос, ответ — не старше сделки. Нет наблюдателя — ничего."""
        ws = self.ws
        if ws is None:
            return []
        if self.snap:
            ws.want(kept_order(self.kept.get() if self.kept is not None else {}, self._profiles or {}, self._hist or {}))
        t = ws.clock()
        self.ws_seen = {w: n for w, n in self.ws_seen.items() if w in hot or w in self.leaders}
        self.ws_at = {w: a for w, a in self.ws_at.items() if w in hot or w in self.leaders}
        self.ws_wait = {w: a for w, a in self.ws_wait.items() if w in hot or w in self.leaders}
        out: list[dict[str, Any]] = []
        for w, (n, at) in sorted(ws.events().items()):
            if n <= self.ws_seen.get(w, 0) or (w not in hot and w not in self.leaders):
                continue
            first = self.ws_wait.setdefault(w, t)   # когда этот счёт увидел неразобранную сделку
            if (t - at < WS_SETTLE_SEC and t - first < WS_SETTLE_MAX) or t - self.ws_at.get(w, -math.inf) < WS_GAP_SEC:
                continue   # серия исполнений ещё идёт (не дольше WS_SETTLE_MAX) или позицию брали только что
            self.ws_at[w] = t
            if w in hot:
                self.hot_at[w] = now   # копии ведём по этому ответу — опрос «раз в 30 с» отсчитывает от него
            got = self._scan_wallet(w, now, after=at)
            if got is None:
                continue   # Hyperliquid не ответил — звонок не разобран: снова через WS_GAP_SEC
            self.ws_seen[w] = n
            self.ws_wait.pop(w, None)
            out += got
        return out

    def cl_id(self, kind: str, now: int) -> str:
        """Метка ордера (clOrdId, до 32 знаков): приставка, вид (in — вход, ad/rd —
        долив/убавка, ex — выход по рынку, xm — выход лимитом), миллисекунды и номер ордера процесса: два
        ордера в одну миллисекунду (выход по двум копиям сразу) — разные метки,
        иначе проверка исполнения второго нашла бы первый."""
        self._cl_n = (self._cl_n + 1) % 1000
        return f"{TAG}{kind}{now % 10**12}{self._cl_n:03d}"

    def copy_wallets(self) -> frozenset[str]:
        """Трейдеры открытых копий этого счёта."""
        return frozenset(str(o["copy"]["wallet"]) for o in self.st["opens"]
                         if isinstance(o.get("copy"), dict) and o["copy"].get("wallet"))

    def _scan_wallet(self, w: str, now: int, after: float | None = None) -> list[dict[str, Any]] | None:
        """Опрос кошелька (обе площадки): новые с прошлого опроса позиции —
        сигналы; ждущие его сигналы, которых больше нет, — снять (scan_out).
        Позиция пропала — повторный запрос мимо общей памяти. Не ответил — None
        (позиции — как были). after — звонок WebSocket: ответ не старше сделки."""
        prev = self.scan_pos.get(w)
        pos = self._scan_fetch(w, after=after)
        if pos is not None and prev and any(v != 0 and (c not in pos or pos[c][0] == 0) for c, v in prev.items()):
            # Позиция пропала — повторный запрос: неполный ответ Hyperliquid иначе
            # стёр бы её, а следующий опрос выдал бы старую позицию за новый сигнал.
            pos = self._scan_fetch(w, fresh=True)
        if pos is None:
            return None
        self.hl_seen[w] = (now, pos)
        # Ждущие сигналы этого трейдера: позиции уже нет, развернул или закрыл
        # COPY_CLOSE_PCT % — сигнал снять (step), а не ждать цену впустую.
        for wk, sg in self.watch.items():
            cur = pos[wk[0]][0] if wk[0] in pos else Decimal(0)
            his = int(abs(cur) * NANOS)
            if wk[2] == w and (cur == 0 or (cur > 0) != (wk[1] > 0)
                               or core.copy_closed(his, max(his, int(num(sg["copy"].get("his0")))))):
                self.scan_out.append(wk)
        if prev is not None and {c: p[0] for c, p in pos.items() if p[0] != 0} != {c: v for c, v in prev.items() if v != 0}:
            self.last_trade.put(w, now)   # позиция изменилась с прошлого опроса — он торговал
        self.scan_pos[w] = {c: p[0] for c, p in pos.items()}
        if self.snap:
            self._snapshot(w, now, pos)
        out: list[dict[str, Any]] = []
        for coin, (szi, px, lev, _margin, cross, acct) in pos.items() if prev is not None else ():
            was = prev.get(coin, Decimal(0)) if prev is not None else Decimal(0)
            if szi == 0 or not px > 0 or not scanned(coin) or (was != 0 and (was > 0) == (szi > 0)):
                continue
            his = int(abs(szi) * NANOS)
            out.append({"coin": coin, "side": 1 if szi > 0 else -1, "ts": now, "wallet": w, "ref_px": px,
                        "copy": {"wallet": w, "his0": his, "his_now": his, "ts": now, "lev": int(lev),
                                 "acct": int(acct * NANOS), "px": px, "cross": cross}})
        return out

    def profiles_step(self) -> None:
        """Профиль одного трейдера (hl_profile; сохранённые и отобранные) —
        раз в PROFILE_GAP_SEC, пока у кого-то нет профиля за эти сутки (UTC),
        у сохранённого он снят при другом фильтре или профиль прежнего вида
        (PROFILE_V); не ответил — повтор, до
        PROFILE_TRIES раз за сутки. Файл —
        profiles.json (600): {"traders": {кошелёк: профиль}} — до PROFILE_KEEP свежих."""
        now = self.clock()
        if now - self._prof_at < PROFILE_GAP_SEC * 1000:
            return
        path = os.path.join(os.path.dirname(self.dir), PROFILE_FILE)
        profiles = self._profiles
        if profiles is None:
            try:
                with open(path, encoding="utf-8") as f:
                    got = json.load(f)
            except (OSError, ValueError):
                got = None
            raw = got.get("traders") if isinstance(got, dict) else None
            profiles = self._profiles = {w: p for w, p in raw.items() if isinstance(w, str) and isinstance(p, dict)} \
                if isinstance(raw, dict) else {}
        day = now // core.DAY_MS * core.DAY_MS
        if self._pick is not None and (gone := [w for w in profiles if w not in self.leaders and w not in self.picked
                                                and w not in self.near]):
            # Профили — только сохранённых и кандидатов: забаненных и выбывших — вон
            # (о забаненных с Hyperliquid не берём и не храним — правило владельца 06.12.2026).
            for w in gone:
                del profiles[w]
            with contextlib.suppress(OSError):
                write_private(path, json.dumps({"at": now, "traders": profiles}, ensure_ascii=False).encode())
        rules = "; ".join(name for name, _, _ in core.trader_rules(day))
        # Правило владельца 06.12.2026: изменился фильтр — профиль снова у всех
        # сохранённых и у тех, кто появился из-за него (у них профиля за эти
        # сутки нет); у прежних кандидатов — как обычно, раз в сутки. Сохранённые —
        # первыми; профиль прежнего вида (PROFILE_V) — снова.
        # Забаненных здесь нет (picked — без них): с Hyperliquid о них не берём.
        # Кандидатам и пограничным профиль — только до их сверки (капитал на сделку; сверка —
        # один раз, 14.12.2026): сверен — его профиль не снимаем каждые сутки.
        todo = [w for w in [*sorted(self.leaders), *sorted(set(self.picked) - set(self.leaders)),
                            *sorted(set(self.near) - set(self.leaders))]
                if (num(profiles.get(w, {}).get("at")) < day or (w in self.leaders and profiles.get(w, {}).get("rules") != rules)
                    or profiles.get(w, {}).get("v") != PROFILE_V)
                and (w in self.leaders or self._hl_card(w) is None)
                and self._prof_fail.get((w, day), 0) < PROFILE_TRIES]
        if not todo:
            return
        w = todo[0]
        self._prof_at = now
        try:
            profiles[w] = {**hl_profile(self.hl, w, now), "rules": rules}
        except (OkxError, OSError, ValueError) as e:
            if not (isinstance(e, OkxError) and e.code == "hl_budget"):   # бюджет выбран — не неответ: просто позже
                self._prof_fail = {k: v for k, v in self._prof_fail.items() if k[1] == day}
                self._prof_fail[(w, day)] = self._prof_fail.get((w, day), 0) + 1
            self._log_once("profile", f"[AUTO-LIVE] профиль трейдера {w[:10]}… не получен — {e}; повтор позже")
            return
        self._profiles = profiles = dict(sorted(profiles.items(), key=lambda kv: -num(kv[1].get("at")))[:PROFILE_KEEP])
        with contextlib.suppress(OSError):
            write_private(path, json.dumps({"at": now, "traders": profiles}, ensure_ascii=False).encode())

    def history_step(self) -> None:
        """История фьючерсов сохранённых за весь период (hist_page; правило
        владельца 06.12.2026: «рейтинг за весь период его торгов»): одна
        страница userFillsByTime раз в PROFILE_GAP_SEC — тому, у кого история
        не догнана или не обновлена за эти сутки (UTC); только сохранённые —
        удалённых и забаненных не подтягиваем, их записи — вон. Не ответил —
        повтор, до PROFILE_TRIES раз за сутки. Файл — perp_history.json (600)."""
        now = self.clock()
        if now - self._hist_at < PROFILE_GAP_SEC * 1000:
            return
        path = os.path.join(os.path.dirname(self.dir), HIST_FILE)
        if self._hist is None:
            try:
                with open(path, encoding="utf-8") as f:
                    got = json.load(f)
            except (OSError, ValueError):
                got = None
            raw = got.get("traders") if isinstance(got, dict) else None
            self._hist = {w: h for w, h in raw.items() if isinstance(w, str) and isinstance(h, dict)} if isinstance(raw, dict) else {}
        hist = {w: h for w, h in self._hist.items() if w in self.leaders}
        if len(hist) != len(self._hist):   # удалённых и забаненных — вон из файла сразу, не со следующей страницей
            with contextlib.suppress(OSError):   # (проверка на сервере 13.12.2026: «лишние в истории — 2»)
                write_private(path, json.dumps({"at": now, "traders": hist}, ensure_ascii=False).encode())
        day = now // core.DAY_MS * core.DAY_MS
        todo = [w for w in sorted(self.leaders)
                if (hist.get(w, {}).get("done") is not True or num(hist.get(w, {}).get("at")) < day)
                and self._hist_fail.get((w, day), 0) < PROFILE_TRIES]
        self._hist = hist
        if not todo:
            return
        w = todo[0]
        self._hist_at = now
        try:
            got = self.hl({"type": "userFillsByTime", "user": w, "startTime": int(num(hist.get(w, {}).get("next")))})
        except (OkxError, OSError, ValueError) as e:
            self._hist_fail = {k: v for k, v in self._hist_fail.items() if k[1] == day}
            self._hist_fail[(w, day)] = self._hist_fail.get((w, day), 0) + 1
            self._log_once("history", f"[AUTO-LIVE] история трейдера {w[:10]}… не получена — {e}; повтор позже")
            return
        hist[w] = hist_page(hist.get(w), got, now)
        with contextlib.suppress(OSError):
            write_private(path, json.dumps({"at": now, "traders": hist}, ensure_ascii=False).encode())

    def cards_step(self) -> None:
        """Карточка отбора у каждого сохранённого (правила владельца
        11.12.2026: «всю информацию хочу видеть и у сохранённых, и у
        добавленных вручную»; данные — с Hyperliquid): те же итоги за
        core.LEADER_DAYS, умение и какие правила он не прошёл бы — на сутки
        отбора. Его сделки — userFillsByTime от новых к старым (card_page:
        окнами назад от начала суток отбора, страница раз в PROFILE_GAP_SEC,
        не больше CARD_PAGES страниц и CARD_KEEP сделок — Hyperliquid хранит
        последние 10 000): у частых окно короче — сплошное «с from до
        сегодня» (capped), свежие сделки не теряются (проверка на сервере
        12.12.2026: листали от начала окна — терялись последние месяцы).
        Капитал — нынешний из профиля, нет — средний за всё время фьючерсов
        (portfolio); нет и его — ROI, худшая позиция и оборот не посчитать.
        Умение — с бетой к BTC и планкой сегодняшнего отбора, если сделки есть
        хотя бы за CARD_MIN_DAYS суток. Чего по неполному окну или без
        капитала не проверить — не в fails, а в unsure (trader_box). Не
        ответил — повтор, до PROFILE_TRIES раз за сутки (бюджет Hyperliquid
        сервера выбран — не неответ: просто позже). Сверка — один раз (правило
        владельца 14.12.2026: «сверка с Hyperliquid один раз — этого достаточно,
        чтобы понять, нужен он или нет»): карточка нынешнего вида (CARD_V) —
        окончательная, хранится и у выбывших (вернётся в кандидаты — не
        заново); заново — только карточка прежнего вида (изменилась логика).
        Страница — раз в CARD_GAP_SEC. Файл — kept_cards.json (600):
        {"traders": {кошелёк: карточка}}, до CARDS_KEEP свежих; забаненных — вон."""
        if self._pick is None:
            return   # отбора ещё нет: ни окна, ни планки
        start = self._pick[0]
        path = os.path.join(os.path.dirname(self.dir), CARDS_FILE)
        if self._cards is None:
            try:
                with open(path, encoding="utf-8") as f:
                    got = json.load(f)
            except (OSError, ValueError):
                got = None
            raw = got.get("traders") if isinstance(got, dict) else None
            self._cards = {w: c for w, c in raw.items() if isinstance(w, str) and isinstance(c, dict)} if isinstance(raw, dict) else {}
            self._leaders_view(self._kept_keys)   # перепроверка кандидатов — из файла, после перезапуска
        keep = {*self.leaders, *self.picked, *self.near}
        # Карточки — и у выбывших (сверка один раз), кроме забаненных (о них не храним); больше
        # CARDS_KEEP — нынешние и свежие.
        cards = dict(sorted(((w, c) for w, c in self._cards.items() if w not in self._ban),
                            key=lambda wc: (wc[0] not in keep, -num(wc[1].get("day")), wc[0]))[:CARDS_KEEP])
        self._card_hl = {w: v for w, v in self._card_hl.items() if w in keep}
        if len(cards) != len(self._cards):
            self._cards = cards
            self._write_cards(path)
        # Кандидаты — первыми (их перепроверка решает, показывать ли их), затем сохранённые
        # (по их карточкам — порядок входов, skill_of; проверка на сервере 13.12.2026: после
        # смены вида карточки сохранённые ждали за 20 пограничными), затем пограничные
        # (вдруг по полным сделкам проходят); только когда у него есть свежий профиль
        # (капитал на сделку) или профиль не дался. Сверка — один раз: карточки нынешнего
        # вида нет — сверяем.
        todo = [w for w in [*sorted(set(self.picked) - set(self.leaders)), *sorted(self.leaders),
                            *[w for w in self.near if w not in self.leaders]]
                if cards.get(w, {}).get("v") != CARD_V and self._card_fail.get((w, start), 0) < PROFILE_TRIES
                and self._prof_ready(w, start)]
        now = self.clock()
        if not todo or now - self._card_at < CARD_GAP_SEC * 1000:
            return
        w = todo[0]
        self._card_at = now
        since = start - core.LEADER_DAYS * core.DAY_MS
        page = self._card_hl.get(w)
        if page is None or page.get("day") != start:   # недолистанное прошлых суток — заново (ревизия 13.12.2026)
            page = card_window({"hi": start, "fills": [], "pages": 0, "n": 0, "day": start, "old": start}, since, core.DAY_MS)
        led = page.get("led")   # сделки собраны — пополнения счёта (ledger), страницами
        try:
            got = self.hl({"type": "userNonFundingLedgerUpdates", "user": w, "startTime": int(page["led_next"]), "endTime": start - 1}
                          if isinstance(led, list) else
                          {"type": "userFillsByTime", "user": w, "startTime": int(page["tail_next"])} if "tail" in page else
                          {"type": "userFillsByTime", "user": w, "startTime": int(page["next"]), "endTime": int(page["hi"]) - 1})
        except (OkxError, OSError, ValueError) as e:
            if not (isinstance(e, OkxError) and e.code == "hl_budget"):   # бюджет выбран — не неответ: просто позже
                self._card_fail = {k: v for k, v in self._card_fail.items() if k[1] == start}
                self._card_fail[(w, start)] = self._card_fail.get((w, start), 0) + 1
            self._log_once("cards", f"[AUTO-LIVE] сделки трейдера {w[:10]}… для карточки не получены — {e}; повтор позже")
            return
        if not isinstance(led, list):
            if "tail" in page:
                page, done = card_tail(page, _rows(got))
            else:
                page, done = card_page(page, _rows(got), since)
                if done and int(page["hi"]) <= since and int(page["old"]) > since + core.DAY_MS and int(page["n"]) >= HIST_PAGE:
                    # Дошли до начала окна, а в его начале сделок нет: пусто на самом деле или
                    # Hyperliquid больше не отдаёт (хранит последние CARD_KEEP, и сегодняшние
                    # тоже)? Считаем сегодняшние (card_tail) — проверка на сервере 13.12.2026.
                    # Сделок в окне меньше страницы — не нужно: иначе за одни сутки — больше
                    # CARD_KEEP − HIST_PAGE сделок.
                    page, done = {**page, "tail": 0, "tail_next": start, "tail_edge": [], "tail_pages": 0}, False
            # Сделки — все, что можно: дальше — его пополнения счёта с начала окна сделок.
            self._card_hl[w] = page if not done else {**page, "led": [], "led_next": int(page["hi"]), "led_pages": 0}
            return
        rows = _rows(got)
        page = {**page, "led": [*led, *ledger_deposits(w, rows)], "led_pages": int(page["led_pages"]) + 1,
                "led_next": max((int(num(x.get("time"))) for x in rows), default=int(page["led_next"])) + 1}
        # Сколько записей Hyperliquid отдаёт за раз — не полагаемся: листаем, пока не придёт пустая
        # страница (сверка строгая); страниц больше LEDGER_PAGES — пополнения «не проверить».
        full = bool(rows)
        if full and page["led_pages"] < LEDGER_PAGES:
            self._card_hl[w] = page   # дальше — следующей страницей
            return
        try:   # цена BTC (бета умения) — тоже с Hyperliquid, не из базы (правило владельца 14.12.2026)
            btc_all = self._btc_day(start)
        except (OkxError, OSError, ValueError) as e:   # сверка ждёт: последняя страница пополнений — снова (итог тот же)
            if not (isinstance(e, OkxError) and e.code == "hl_budget"):
                self._card_fail[(w, start)] = self._card_fail.get((w, start), 0) + 1
            self._log_once("cards", f"[AUTO-LIVE] свечи BTC с Hyperliquid для сверки не получены — {e}; повтор позже")
            return
        self._card_hl.pop(w, None)
        cover = int(page["hi"])   # сделки — сплошь с cover до начала суток отбора
        prof = (self._profiles or {}).get(w)
        daily: dict[str, dict[int, float]] = {}   # дневной доход — доля его капитала на сделку, как в базе (core.score)
        res = core.trader_results(core.hl_rows(w, page["fills"], card_capital(prof)), start, cover, daily,
                                  ledger={w: page["led"]})
        r = res.get(w) or [0, 0, 0.0, 0, 0, 0, 0, 0.0, 0.0, 0, 0.0, 0, 0, 0, 0, 0.0, 0, 0.0, 0, 0.0, 0.0, -1.0, 0.0]
        r[19] *= core.LEADER_DAYS * core.DAY_MS / max(1, start - cover)   # оборот — за сутки, что есть, а не за 180
        r[17] = max(r[17], open_loss(prof))   # открытая в минусе — тоже убыток позиции (сидит в убытке — факт)
        # Возраст счёта — из профиля Hyperliquid, не из окна сделок (правило владельца 14.12.2026: у частого
        # окно — сутки, и «торгует от 60 дней» было «не проверить» при счёте 214 дней): первая фьючерсная сделка.
        first = int(num(prof.get("first"))) if isinstance(prof, dict) else 0
        if first > 0:
            r[4] = min(r[4], first) if r[4] > 0 else first
        r[20], r[21] = 0.0, -1.0
        # Умение — по суткам, за которые есть его сделки, и только с капиталом: доход — доля
        # капитала, как у планки базы (было — в $: пополнения раздували поздние сутки).
        if start - cover >= CARD_MIN_DAYS * core.DAY_MS and r[10] > 0:
            btc = {d: v for d, v in btc_all.items() if d >= cover // core.DAY_MS}
            sr, se, _e = core.skill_one(daily.get(w, {}), core._skill_base(btc, start))
            r[20], r[21] = sr, core.dsr_of(sr, se, self.sig.bar(start))
        box = trader_box(r, start, cover > since, start - cover < core.TRADER_ACTIVE_DAYS * core.DAY_MS, aged=first > 0)
        # Сверка строгая (правило владельца 13.12.2026): что по Hyperliquid не проверено целиком —
        # тоже «не проверить» (не подтверждён), даже если по части данных правило проходит.
        box["unsure"] = [*box["unsure"],
                         *([f"сделки Hyperliquid не за все {core.LEADER_DAYS} дней (сплошь — с "
                            f"{datetime.fromtimestamp(cover / 1000, timezone.utc).strftime('%d.%m.%Y')})"] if cover > since else []),
                         *(["пополнения счёта — Hyperliquid отдал не все"] if full else [])]
        cards[w] = {**box, "v": CARD_V, "from": cover, "deposits": len(page["led"]),
                    **({"capped": True} if cover > since else {})}
        self._cards = cards
        self._write_cards(path)
        if w in self.picked or w in self.near:
            self._leaders_view(self._kept_keys)

    def _btc_day(self, start: int) -> dict[int, tuple[int, float]]:
        """Цена BTC на конец суток за окно отбора — с Hyperliquid (candleSnapshot,
        дневные свечи; правило владельца 14.12.2026: «после сита все данные
        проверяем именно с Hyperliquid»; было — из базы бота): один запрос на
        сутки отбора. Свечей нет — ValueError (сверка подождёт)."""
        if self._btc_hl is None or self._btc_hl[0] != start:
            got = hl_btc(self.hl({"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1d",
                                                                   "startTime": start - (core.LEADER_DAYS + 1) * core.DAY_MS,
                                                                   "endTime": start - 1}}))
            if not got:
                raise ValueError("Hyperliquid не отдал свечи BTC")
            self._btc_hl = (start, got)
        return self._btc_hl[1]

    def _prof_ready(self, w: str, day: int) -> bool:
        """Профиль трейдера за сутки day нынешнего вида есть (капитал на
        начало окна — из его истории счёта) или за эти сутки не дался."""
        p = (self._profiles or {}).get(w)
        fresh = isinstance(p, dict) and num(p.get("at")) >= day and p.get("v") == PROFILE_V
        return fresh or self._prof_fail.get((w, day), 0) >= PROFILE_TRIES

    def _write_cards(self, path: str) -> None:
        with contextlib.suppress(OSError):
            write_private(path, json.dumps({"at": self.clock(), "traders": self._cards}, ensure_ascii=False).encode())

    def _snapshot(self, w: str, now: int, pos: dict[str, tuple[Decimal, float, float, float, bool, float]]) -> None:
        """Снимок трейдера для вкладки (разворот трейдера): когда опрошен,
        капитал (все площадки опроса) и позиции — размер со знаком, его вход,
        плечо, маржа, кросс ли, итог позиции, цена ликвидации, стоимость.
        Только сохранённые сейчас (их опрашиваем); не больше SNAP_MAX кошельков и SNAP_POS
        позиций у каждого."""
        acct, rows = 0.0, list[list[Any]]()
        for dex in SCAN_DEXES:
            a, more = self.hl_more.pop((w, dex), (0.0, {}))
            acct += a
            for coin, (upl, liq, value) in more.items():
                p = pos.get(coin)
                if p is not None and p[0] != 0:
                    rows.append([coin, float(p[0]), p[1], p[2], round(p[3], 2), p[4], round(upl, 2), liq, round(value, 2)])
        snaps = self.st.setdefault("hl_snap", {})
        snaps[w] = {"at": now, "acct": round(acct, 2),
                    "pos": sorted(rows, key=lambda r: -abs(float(r[8])))[:SNAP_POS]}
        keep = [k for k in snaps if k in self.leaders]
        self.st["hl_snap"] = {k: snaps[k] for k in sorted(keep, key=lambda k: -snaps[k]["at"])[:SNAP_MAX]}

    def _scan_fetch(self, w: str, fresh: bool = False,
                    after: float | None = None) -> dict[str, tuple[Decimal, float, float, float, bool, float]] | None:
        """Позиции кошелька на всех площадках опроса (SCAN_DEXES): {бумага:
        (размер, вход, плечо, маржа, кросс ли, капитал площадки)}; какая-то не
        ответила — None."""
        pos: dict[str, tuple[Decimal, float, float, float, bool, float]] = {}
        for dex in SCAN_DEXES:
            got = self._hl_state(w, dex, fresh, after)
            if got is None:
                return None
            for coin, p in got[0].items():
                pos[coin] = (*p, got[1])   # капитал — той площадки, где позиция
        return pos

    def _copy_resize(self, op: dict[str, Any], target: float) -> str:
        """Наш объём — к target контрактов (на шаге бумаги) лимитным ордером
        мейкера (post_only) по своей стороне стакана: покупка — по лучшей цене
        покупателя, продажа — продавца (убавка — только на закрытие). Долив —
        пока маржа позиции меньше core.copy_add_max её стойла (slot_room).
        Исполнился сразу — 'done'; висит — 'wait' (не исполнится за
        MAKER_WAIT_MS — _resize_pending снимет его, учтёт исполненное, и
        следующая подстройка поставит остаток по новой цене). Разница меньше
        COPY_MIN_STEP позиции или шага бумаги (или маржи на долив нет) —
        'small'. Метка ордера — в запись ДО отправки (copy.pending): ответ не
        дошёл или служба упала — следующая подстройка сначала узнаёт итог этого
        ордера, а не доливает второй раз."""
        cp, now = op["copy"], self.clock()
        if isinstance(cp.get("pending"), dict) and not self._resize_pending(op):
            return "wait"
        ins = self.instruments().get(op["inst"], {})
        lot, min_sz = dec(ins.get("lotSz")), dec(ins.get("minSz"))
        cur = size_of(op.get("size"))
        if lot is None or min_sz is None or cur <= 0:
            return "wait"
        # И цель, и нынешний объём — по шагу бумаги: ордер — всегда кратный шагу (запись
        # могла сойти с шага — объём, взятый с биржи, мусор в ответе).
        diff = round_step(target, lot, ROUND_DOWN) - round_step(cur, lot, ROUND_DOWN)
        if abs(diff) < max(lot, min_sz) or abs(diff) < cur * Decimal(repr(COPY_MIN_STEP)):
            return "small"
        if now - num(cp.get("tried")) < MAKER_WAIT_MS:
            return "wait"
        cp["tried"] = now
        add = diff > 0
        buy = (op["side"] > 0) == add
        try:
            bid, ask = self.okx.book(op["inst"])
        except OkxError as e:
            self.event(f"{op['inst']}: стакан OKX недоступен — {e}; подстройка позже")
            return "wait"
        px = bid if buy else ask   # своя сторона стакана — лимит мейкера, комиссия меньше
        if px <= 0:
            return "wait"
        if add:
            # Долив — пока маржа позиции меньше половины её стойла (slot_room), при плече позиции.
            diff = min(diff, contract_size(ins, self.slot_room(op) * num(op.get("lev"), LEVERAGE), px))
            if diff < max(lot, min_sz):
                return "small"
        cl = self.cl_id("ad" if add else "rd", now)
        body: dict[str, Any] = {"instId": op["inst"], "tdMode": td_of(op), "sz": fmt_dec(abs(diff)), "clOrdId": cl,
                                "side": "buy" if buy else "sell", "ordType": "post_only", "px": fmt_dec(Decimal(repr(px))),
                                **self._ps(op["side"])}
        if not add and self.pos_mode != "long_short_mode":
            body["reduceOnly"] = True
        cp["pending"] = {"cl": cl, "add": add, "at": now, "sz": fmt_dec(abs(diff))}
        self.save()
        try:
            try:
                self.okx.order(body)
            except OkxError as e:
                if okx_answered(e):
                    cp.pop("pending", None)   # биржа отказала (цена ушла — лимит взял бы с рынка) — ордера нет
                raise
            o = self.okx.get_order(op["inst"], cl_id=cl)
        except OkxError as e:
            self.event(f"{op['inst']}: {'долить' if add else 'убавить'} вслед за трейдером не вышло — {e}; повтор позже")
            self.save()
            return "wait"
        if o.get("state") != "filled":
            return "wait"   # висит — итог узнает следующая подстройка (copy.pending)
        cp.pop("pending", None)
        return "done" if self._resize_fill(op, o, add, abs(diff)) else "wait"

    def _resize_pending(self, op: dict[str, Any], force: bool = False) -> bool:
        """Ордер подстройки (лимит мейкера) ещё не учтён: висит дольше
        MAKER_WAIT_MS (или force — перед выходом) — снять; исполненное — в
        позицию; запись снята — True. Висит меньше, снять не вышло, не
        проверен или не найден меньше 10 минут — False (ждём)."""
        cp = op["copy"]
        p = cp["pending"]
        cl, inst = str(p.get("cl")), op["inst"]
        try:
            o = self.okx.get_order(inst, cl_id=cl)
        except OkxError as e:
            if e.code != "51603":   # 51603 «ордера нет» — как не найден
                return False
            o = {}
        if o.get("state") in ("live", "partially_filled"):
            if not force and self.clock() - num(p.get("at")) < MAKER_WAIT_MS:
                return False
            with contextlib.suppress(OkxError):   # уже исполнен или снят — решит повторный запрос
                self.okx.cancel(inst, str(o.get("ordId")))
            try:
                o = self.okx.get_order(inst, cl_id=cl)
            except OkxError:
                return False
            if o.get("state") in ("live", "partially_filled"):
                return False
        elif not o.get("state") and self.clock() - num(p.get("at")) < 600_000:
            return False
        cp.pop("pending", None)
        self._resize_fill(op, o, bool(p.get("add")), size_of(p.get("sz")))
        self.save()
        return True

    def _resize_fill(self, op: dict[str, Any], o: dict[str, Any], add: bool, ordered: Decimal) -> bool:
        """Исполнение ордера подстройки — в нашу позицию: объём, средняя цена
        (долив), итог и комиссии части (убавка). Ничего не исполнено — False."""
        cp = op["copy"]
        cur = size_of(op.get("size"))
        # Исполнено — не больше заказанного (ответ мог быть испорчен: «1e20»
        # раздул бы запись позиции); заказ неизвестен (запись прежней версии) — как есть.
        q = min(size_of(o.get("accFillSz")), ordered) if ordered > 0 else size_of(o.get("accFillSz"))
        if q <= 0 or cur <= 0 or (not add and q >= cur):
            # Убавка на весь объём (или больше — порча ответа): позиция закрыта —
            # запись с объёмом 0 загрузка отбросила бы как порчу; закрытие и итог
            # запишет сверка по бирже (_track_one: позиции нет — история OKX).
            return False
        px = num(o.get("avgPx")) or num(op.get("px"))
        size = float(cur + q if add else cur - q)
        if add:
            op["px"] = (float(cur) * num(op["px"]) + float(q) * px) / size
        else:
            cp["realized"] = num(cp.get("realized")) + num(o.get("pnl"))
        cp["fees"] = num(cp.get("fees")) + num(o.get("fee"))   # у OKX минус — плата; и доливы, и убавки
        op["notional"] = round(num(op["notional"]) * size / float(cur), 2)
        op["size"] = size
        self.event(f"{op['inst']}: вслед за трейдером {'долили' if add else 'закрыли часть'} {fmt_dec(q)} по {px:.6g} — "
                   f"теперь {fmt_dec(Decimal(repr(size)))}")
        self.save()
        return True

    def _exit_fills(self, op: dict[str, Any]) -> tuple[Decimal, dict[str, Any]] | None:
        """Ордера выхода (лимит мейкера и рыночные): сколько исполнено и итог для записи
        (средняя цена; PnL — с комиссиями входа, подстроек и выхода, без
        фандинга). Какой-то ещё исполняется — None."""
        done, val, pnl, fee, last = Decimal(0), 0.0, 0.0, 0.0, 0.0
        for cl in op["exit"].get("ids", []):
            try:
                o = self.okx.get_order(op["inst"], cl_id=str(cl))
            except OkxError as e:
                if e.code != "51603":
                    raise
                o = {}  # 51603 «ордера нет» — до биржи не дошёл, исполнения нет
            if o.get("state") in ("live", "partially_filled"):
                return None
            q = size_of(o.get("accFillSz"))
            asked = size_of((op["exit"].get("sz") or {}).get(cl)) if isinstance(op["exit"].get("sz"), dict) else Decimal(0)
            q = min(q, asked) if asked > 0 else q   # не больше заказанного (порча ответа)
            done += q
            val += float(q) * num(o.get("avgPx"))
            pnl += num(o.get("pnl"))
            fee += num(o.get("fee"))
            last = max(last, num(o.get("fillTime")) or num(o.get("uTime")))
        cp: dict[str, Any] = op["copy"] if isinstance(op.get("copy"), dict) else {}
        fees = fee + num(cp.get("fees")) + num(op.get("fee_in"))   # у OKX минус — плата
        return done, {"uTime": last or None, "closeAvgPx": val / float(done) if done > 0 else 0.0,
                      # частичные закрытия вслед за трейдером — в итог сделки
                      "realizedPnl": pnl + num(cp.get("realized")) + fees, "fee": fees}

    # вход
    def _ps(self, side: int) -> dict[str, Any]:
        return {"posSide": "long" if side > 0 else "short"} if self.pos_mode == "long_short_mode" else {}

    def skill_of(self, w: str) -> float:
        """Умение трейдера для порядка входов (правило владельца 11.12.2026:
        «порядок — по умению»; ревизия 12.12.2026: входы шли по винрейту): по
        его полным сделкам с Hyperliquid (Kept.skills), нет — из отбора по базе
        (дефлированный Шарп, %), нет и там — −1 (последним)."""
        got = self.kept.skills().get(w) if self.kept is not None else None
        if got is not None:
            return got
        r = self.picked.get(w)
        return 100 * r[21] if r is not None and len(r) > 21 and r[21] >= 0 else -1.0

    def candidates(self, sigs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Ждущие сигналы сохранённых трейдеров, не старше COPY_WAIT_MS: по ключу
        (wkey) — один, свежий; выше умение трейдера (skill_of) — раньше, при
        равном — свежий сигнал раньше."""
        now = self.clock()
        # Только сохранённые (правило владельца 06.12.2026). Прежнее «выпал из
        # отбора, копия открыта — его новые позиции в то же стойло» (05.12) снято:
        # из сохранённых трейдер уходит только по решению владельца (удалил или
        # забанил) — новых входов по нему нет; открытую копию ведём до конца.
        seen: set[tuple[str, int, str]] = set()
        out = []
        for s in reversed(sigs):
            key = self.wkey(s)
            if key in seen or now - s["ts"] > COPY_WAIT_MS or s.get("wallet") not in self.leaders:
                continue
            seen.add(key)
            out.append(s)
        out.sort(key=lambda s: -self.skill_of(s["wallet"]))
        return out

    def refresh_leaders(self) -> None:
        """Трейдеры: отобранные на сутки — раз в сутки (UTC), по их сделкам за
        core.LEADER_DAYS до начала суток (core.pick_traders) — кандидаты (во
        вкладку, до TOP_MAX, с профилем), кроме забаненных владельцем (их не
        опрашиваем и не показываем — правило владельца 06.12.2026); торгуем —
        только с сохранёнными (Kept: добавленные владельцем из отобранных) —
        как только список сохранённых или бан изменился. База не ответила —
        прежний отбор, повтор на следующем шаге."""
        now = self.clock()
        day = now // core.DAY_MS
        kept = self.kept.get() if self.kept is not None else {}
        ban = self.kept.banned() if self.kept is not None else frozenset()
        keys = frozenset(kept)
        if day == self.leaders_day and keys == self._kept_keys and ban == self._ban:
            return
        if day != self.leaders_day:
            start = day * core.DAY_MS
            try:
                picked, funnel, wallets = self.sig.leaders(start)
            except (OSError, sqlite3.Error) as e:
                self._log_once("leaders", f"[AUTO-LIVE] {e}" if isinstance(e, Pending)
                               else f"[AUTO-LIVE] трейдеры не отобраны — {e}; повтор")
                if keys == self._kept_keys and ban == self._ban:
                    return
            else:
                self._pick, self.leaders_day = (start, picked, funnel, wallets), day
                self.event(f"трейдеры на сутки: {len(picked)} из {wallets} кошельков (за {core.LEADER_DAYS} дней: "
                           + "; ".join(name for name, _, _ in core.trader_rules(start)) + ")")
                self.event("отбор по шагам: " + " → ".join(f"{n} {k}" for n, k in funnel["steps"])
                           + "; если снять одно правило «залётных»: "
                           + ", ".join(f"без «{n}» — {k}" for n, k in funnel["without"]))
        if self._pick is not None:
            self.picked = {w: r for w, r in self._pick[1].items() if w not in ban}
            self.near = {w: n for w, n in self.sig.near(self._pick[0]).items() if w not in ban and w not in self.picked}
            self._leaders_view(keys)
        if ban != self._ban:
            self.event(f"в бане владельца: {len(ban)} — не кандидаты, не опрашиваем")
        if keys != self._kept_keys:
            self.event("сохранённые трейдеры — торгуем только с ними: "
                       + (", ".join(f"{w[:10]}…" for w in sorted(keys)) or "нет — бот не входит, добавьте из отобранных"))
        self._kept_keys, self._ban = keys, ban
        # Торгуем только с сохранёнными (правило владельца 06.12.2026): отобранные
        # фильтром — кандидаты, владелец сохраняет лучших вручную. Порядок
        # сигналов — по умению (skill_of).
        self.leaders = {w: self.picked.get(w) or [float(r["trades"]), float(r["wins"]), r["pnl"], 0.0] for w, r in kept.items()}

    def _hl_card(self, w: str) -> dict[str, Any] | None:
        """Карточка трейдера по его полным сделкам с Hyperliquid (cards_step,
        нынешнего вида CARD_V; сверка — один раз, 14.12.2026: и прошлых суток); нет — None."""
        c = (self._cards or {}).get(w)
        ok = self._pick is not None and isinstance(c, dict) and c.get("v") == CARD_V
        return c if ok and isinstance(c, dict) else None

    def _leaders_view(self, keys: frozenset[str]) -> None:
        """Отбор на сутки — во вкладку (st["leaders"]). Кандидаты — до TOP_MAX
        без сохранённых; сохранённые из отбора — сверх (их карточка — в
        развороте; во вкладке — своим списком, 06.12.2026). Перепроверка по
        полным сделкам Hyperliquid (правила владельца 12.12.2026: в базе бота
        сделок трейдера бывает меньше, чем на самом деле; «доведи до
        идеала»): база — сито, Hyperliquid — правда. Отобранный по базе, чья
        карточка (cards_step) не прошла хоть одно правило, — не в кандидатах, а
        в hl_out с причинами; прошёл — кандидат с цифрами карточки (hl «ok»);
        карточки ещё нет — цифры базы, hl «wait». Пограничный по базе
        (core.near_miss), чья карточка прошла все правила и проверить можно
        всё, — кандидат с цифрами карточки и near — правило, которое он не
        прошёл по базе. Порядок — по умению (правило владельца 11.12.2026)."""
        if self._pick is None:
            return
        start, picked, funnel, wallets = self._pick
        twins = self.sig.twins(start)
        out: dict[str, list[str]] = {}
        rows: list[tuple[tuple[float, float, str], dict[str, Any]]] = []
        for w, r in self.picked.items():
            c = self._hl_card(w)
            # Сверка строгая (правило владельца 13.12.2026): подтверждён — всё по Hyperliquid
            # проверено и пройдено; не прошёл или не проверить — не в кандидатах, с причиной.
            fails, unsure = (c.get("fails"), c.get("unsure")) if c is not None else ([], [])
            bad = [*(fails if isinstance(fails, list) else ["карточка испорчена"]),
                   *(f"не проверить: {u}" for u in (unsure if isinstance(unsure, list) else []))]
            if bad:
                out[w] = [str(x)[:120] for x in bad[:16]]
            elif c is not None:
                rows.append(card_row(w, c, {"hl": "ok", **({"twin": twins[w]} if w in twins else {})}))
            else:
                rows.append(((-100 * r[21], -r[20], w), {
                    "wallet": w, "trades": int(r[0]), "wins": int(r[1]), "pnl": round(r[2], 2),
                    "hold_h": round(r[3] / core.HOUR_MS, 1), **trader_card(r),
                    **({"twin": twins[w]} if w in twins else {}), "hl": "wait"}))
        near = 0
        near_out: dict[str, tuple[str, list[str]]] = {}   # пограничные, не прошедшие сверку: {кошелёк: (правило базы, причины)}
        for w, rule in self.near.items():
            c = self._hl_card(w)
            if c is None:
                continue
            nf, nu = c.get("fails"), c.get("unsure")
            bad = [*(nf if isinstance(nf, list) else ["карточка испорчена"]),
                   *(f"не проверить: {u}" for u in (nu if isinstance(nu, list) else []))]
            if bad:   # не прошёл сверку — во вкладку с причинами (ревизия 13.12.2026: видно было только «из 20 прошли N»)
                near_out[w] = (rule, [str(x)[:120] for x in bad[:16]])
            else:
                rows.append(card_row(w, c, {"hl": "ok", "near": rule}))
                near += 1
        order = [e for _, e in sorted(rows, key=lambda x: x[0])]
        top = [e for e in order if e["wallet"] not in keys][:TOP_MAX] + [e for e in order if e["wallet"] in keys]
        wait = sum(1 for _, e in rows if e["hl"] == "wait")
        self.st["leaders"] = {"day": start, "count": len(self.picked), "banned": len(picked) - len(self.picked),
                              "wallets": wallets, "funnel": funnel, "kept": len(keys),
                              "hl_ok": len(self.picked) - len(out) - wait, "hl_wait": wait,
                              "hl_out": [{"wallet": w, "fails": f} for w, f in sorted(out.items())],
                              "hl_near": near, "near_total": len(self.near),
                              "near_out": [{"wallet": w, "rule": r_, "fails": f} for w, (r_, f) in sorted(near_out.items())],
                              "near_wait": sum(1 for w in self.near if self._hl_card(w) is None), "top": top}

    def _skip(self, code: str, why: str) -> str:
        """Причина пропуска: текст — вкладке, код — в счётчик за сутки."""
        self.skip_code = code
        return why

    def count_skip(self, s: dict[str, Any], code: str) -> None:
        """Счётчик пропусков по причинам — по часам, 24 часа. Один сигнал
        (бумага и сторона) с одной причиной за час — один раз: ожидание цены
        на каждом шаге не раздувает счёт."""
        hour = self.clock() // 3_600_000 * 3_600_000
        key = (s["coin"], s["side"], code, hour)
        if key in self._skip_seen:
            return
        self._skip_seen = {k for k in self._skip_seen if k[3] == hour} | {key}
        skips = {h: v for h, v in self.st["skips"].items() if isinstance(v, dict) and num(h) > hour - 24 * 3_600_000}
        bucket = skips.setdefault(str(hour), {})
        bucket[code] = int(num(bucket.get(code))) + 1
        self.st["skips"] = skips

    def try_enter(self, s: dict[str, Any]) -> str:
        """Вход по сигналу копирования; возвращает причину пропуска ('' — вошли)."""
        now = self.clock()
        mine = {o["inst"] for o in self.st["opens"]}
        # Одно стойло на трейдера (правило владельца 03.12.2026): у него уже есть
        # наша открытая копия — новая его позиция в том же стойле; нет — нужно
        # свободное стойло.
        his = next((o for o in self.st["opens"] if s.get("wallet") and o.get("wallet") == s.get("wallet")
                    and isinstance(o.get("slot"), int)), None)
        slots = {o.get("slot") for o in self.st["opens"]}
        if (his is None and len(slots) >= MAX_OPEN) or len(self.st["opens"]) >= OPENS_KEEP:
            return self._skip("own_open", f"все {MAX_OPEN} стойла заняты ({', '.join(sorted(mine))}) — "
                                          "новый трейдер — когда одно освободится")
        if self.st.get("entering"):
            return self._skip("entering", "прошлый ордер входа ещё не исполнен — по одному")
        if self.unverified:
            return self._skip("unverified", f"не удалось проверить позиции ({', '.join(sorted(self.unverified))}) — свои они или ваши")
        unknown = [str(p.get("instId")) for p in self.positions if str(p.get("instId")) in self.st.get("own_unknown", {})]
        if unknown:
            return self._skip("own_unknown", f"своя позиция без записи ({', '.join(unknown)}) — проверьте её в OKX; пока она есть, бот не входит")
        base, scale = core.okx_candidate(s["coin"])
        inst = self.inst_for(base)
        blocked = self.st.setdefault("blocked", {})
        b = blocked.get(inst)
        if isinstance(b, dict) and now - num(b.get("at")) < (BLOCK_MS if b.get("permanent") else FAIL_PAUSE_MS):
            return self._skip("blocked", f"{inst}: OKX не даёт торговать ({b.get('why', '')})")
        mb = self.st["market_block"].get(inst_type(inst))
        if isinstance(mb, dict) and now - num(mb.get("at")) < MARKET_PAUSE_MS:
            left = int((MARKET_PAUSE_MS - (now - num(mb.get("at")))) // 60_000) + 1
            return self._skip("market", f"ключу OKX закрыт рынок {inst_type(inst)} — проверка снова через {left} мин "
                                        f"({mb.get('why', '')})")
        if inst in mine:
            return self._skip("own_same", f"на {inst} уже позиция бота — по одной на бумагу")
        if inst in {str(p.get("instId")) for p in self.positions}:
            # Позиция на счёте, а не своя — владельца (руками): своя сделка бота
            # на той же бумаге смешалась бы с ручной (в режиме net — вычлась бы из неё).
            return self._skip("manual_same", f"на {inst} уже ваша позиция — бот на эту бумагу не входит")
        ins = self.instruments().get(inst)
        if not ins:
            return self._skip("no_inst", f"{inst} нет на OKX")
        cp: dict[str, Any] = s["copy"]
        last, vol = self.okx.quote(inst)
        if last <= 0:
            return self._skip("no_price", "нет цены OKX")
        if abs(last * scale / s["ref_px"] - 1) > MATCH_TOL:
            return self._skip("other_asset", f"{inst} — другой актив (цена {last} против {s['ref_px'] / scale:.6g})")
        # Неликвидная крипта — не входим (правило владельца 04.12.2026): оборот
        # монеты на OKX за 24 часа меньше core.MIN_VOLUME_USD. Европейский
        # контракт (XPERP) — по обороту монеты на основном USDT-SWAP, если он
        # больше: ликвидность — свойство монеты.
        if core.is_crypto(s["coin"]):
            swap = f"{base}-USDT-SWAP"
            if inst != swap:
                with contextlib.suppress(OkxError):
                    vol = max(vol, self.okx.quote(swap)[1])
            if vol < core.MIN_VOLUME_USD:
                return self._skip("illiquid", f"{inst}: неликвидная монета — оборот OKX за 24 часа {vol / 1e6:.1f} млн $ "
                                              f"(нужно от {core.MIN_VOLUME_USD / 1e6:g} млн $)")
        # Не хуже COPY_CHASE от его входа (лонг — не выше, шорт — не ниже);
        # хуже — сигнал ждёт цену до COPY_WAIT_MS.
        ref = s["ref_px"] / scale
        if s["side"] * (last * scale / s["ref_px"] - 1) > COPY_CHASE + PX_EPS:
            return self._skip("chase", f"цена {last:.6g} хуже входа трейдера {ref:.6g} больше чем на {COPY_CHASE * 100:g} % — "
                                       f"ждём (до {COPY_WAIT_MS // 60_000} минут от его сделки)")
        avail = self.available()
        if avail <= 0:
            return self._skip("no_equity", "доступной маржи нет" if self.equity > 0 else "капитал счёта 0")
        # Размер (core.copy_size): стойло — треть капитала, для сигнала это весь
        # депозит; у него изолированная — его доля капитала в этой позиции от
        # стойла, но не больше половины, плечо — его (не выше 5×); кросс — его капитал — половина
        # стойла (кросс на OKX, плечо 10); его маржа, плечо, режим и капитал — с
        # Hyperliquid сейчас, не ответил — из опроса по кругу; он уже вышел (или
        # закрыл 90 %) — не входим; его данных нет — 5 % стойла × 5×; не больше
        # доступной маржи счёта.
        hl = self._hl_pos(str(cp["wallet"]), s["coin"])
        his_hl = int(abs(hl[0]) * NANOS) if hl is not None else 0
        if hl is not None and (core.copy_closed(his_hl, max(his_hl, int(cp["his0"]))) or (hl[0] > 0) != (s["side"] > 0)):
            return self._skip("whale_out", f"трейдер {s['wallet'][:10]}… уже закрыл {s['coin']} — не входим")
        cp = {**cp, "hl_at": now if hl is not None else 0, "his_max": max(his_hl, int(cp["his0"]))}
        if hl is not None:
            cp["his_now"] = cp["his_prev"] = his_hl
        his_n = (his_hl or int(cp["his0"])) / NANOS * num(cp.get("px"))
        slot, cap = (int(his["slot"]), num(his.get("slot_cap")) or self.equity / MAX_OPEN) if his is not None \
            else (self.free_slot(), self.equity / MAX_OPEN)
        if hl is not None and hl[1] > 0 and hl[2] > 0 and hl[3] > 0:   # с Hyperliquid — всё сразу
            cross, his_lev = hl[4], hl[1]
            margin, lev = core.copy_size(cap, his_n, hl[1], hl[3], hl[2], cross=cross)
        else:
            cross, his_lev = cp.get("cross") is True, num(cp.get("lev"))
            margin, lev = core.copy_size(cap, his_n, his_lev, num(cp.get("acct")) / NANOS, cross=cross)
        if margin <= 0:
            margin, lev, cross = cap * MARGIN_FRAC, core.ISO_MAX_LEV, False
        # Плечо на бирже: Bitget — его (правило владельца 15.12.2026: «только плечи зеркалим»;
        # выше предела бумаги — предел, set_leverage), размер — по правилам (маржа × lev).
        lev_x = int(his_lev) if self.okx.lever_mirror and his_lev >= 1 else lev   # his_lev — из num: конечное
        td = "cross" if cross else "isolated"   # как у трейдера: кросс — его капитал — половина стойла
        if self.okx.cross_only:
            # Изолированной нет (портфель элитного трейдера Bitget): размер — как у
            # изолированной, маржа — кросс; убыток держит стоп-кран (_brake) — до половины стойла.
            td = "cross"
        if his is not None:
            # Его стойло: все его позиции вместе — не больше самого стойла.
            room = cap - self.slot_used(slot)
            if room <= 0:
                return self._skip("slot_full", f"стойло {slot + 1} трейдера {s['wallet'][:10]}… занято его позициями целиком")
            margin = min(margin, room)
        margin = min(margin, avail)
        # Вход по рынку на крипте — не больше доли её суточного оборота (06.12.2026):
        # на тонкой монете наш рыночный ордер не двигает цену против нас.
        thin = core.is_crypto(s["coin"]) and margin * lev > core.volume_cap(vol)
        if thin:
            margin = core.volume_cap(vol) / lev
        frac = margin / self.equity
        notional = margin * lev
        # Параметры бумаги из каталога — только конечные положительные: мусор
        # в каталоге не должен дать ордер неверного размера.
        if contract_usd(ins, last) is None or dec(ins.get("lotSz")) is None or dec(ins.get("minSz")) is None:
            return self._skip("bad_params", f"{inst}: неверные параметры бумаги в каталоге OKX")
        sz = contract_size(ins, notional, last)
        if sz <= 0:
            return self._skip("min_size", f"позиция {notional:.0f} $ меньше минимальной на OKX")
        cl = self.cl_id("in", now)
        try:
            ps = str(self._ps(s["side"]).get("posSide", ""))
            if self.lever_set.get(f"{inst}:{ps}:{td}") != lev_x:
                self.okx.set_leverage(inst, lev_x, ps, td)
                self.lever_set[f"{inst}:{ps}:{td}"] = lev_x
            # Сначала — запись «входим» (если служба упадёт посреди, при старте
            # ордер найдётся по clOrdId, а не будет повторён).
            self.st["entering"] = {"inst": inst, "cl": cl, "at": now, "coin": s["coin"], "side": s["side"],
                                   "ref_px": ref, "last": last, "ordered": fmt_dec(sz), "wallet": s["wallet"], "margin_frac": frac,
                                   "lev": lev, "td": td, "slot": slot, "slot_cap": round(cap, 4),
                                   "copy": cp}
            self.save()
            self.okx.order({"instId": inst, "tdMode": td, "side": "buy" if s["side"] > 0 else "sell",
                            "ordType": "market", "sz": fmt_dec(sz), "clOrdId": cl, **self._ps(s["side"])})
        except OkxError as e:
            if self.st.get("entering") and not okx_answered(e):
                # Ответ не от биржи (ошибка шлюза, обрыв, порча ответа): ордер
                # мог уйти. Запись «входим» остаётся — сверка найдёт его по метке
                # и примет исполнение или снимет; до тех пор новых входов нет.
                self.event(f"{inst}: ответ на ордер не получен — {e}; сверка по счёту")
                self.save()
                return self._skip("unconfirmed", f"{inst}: ответ на ордер не получен — сверка")
            # Ордер не принят биржей (или не ушёл: сеть на плече) — позиции нет.
            self.st.pop("entering", None)
            why = str(e).split(" [")[0][:400]
            if not okx_answered(e) or e.code in TRANSIENT_CODES:
                # Сеть до ордера или OKX перегружен — бумага ни при чём: без паузы
                # по ней, сигнал ждёт (до COPY_WAIT_MS), повтор на следующем шаге.
                self.event(f"{inst}: OKX не ответил — {why}; сигнал ждёт, повтор")
                return self._skip("net", f"{inst}: OKX не ответил ({e.code}) — повтор")
            if e.code in MARKET_CODES:
                # Закрыто ключу, а не бумаге: пауза всего рынка, бумаги не исключаются.
                self.st["market_block"][inst_type(inst)] = {"at": now, "why": why}
                # Во вкладку — пока ордер на этом рынке не пройдёт (пауза рынка короче).
                self.st["key_problem"] = {"at": now, "why": why, "market": inst_type(inst)}
                self.event(f"{inst}: ордер не принят — {why}. Бумаги не исключаются: бот проверит рынок снова "
                           f"через {MARKET_PAUSE_MS // 60_000} минут")
                return self._skip("market", f"{inst}: ключу OKX закрыт рынок ({e.code})")
            # По самой бумаге — в исключённые на неделю, иначе — на 15 минут; сигналы — дальше.
            permanent = e.code in BLOCK_CODES
            blocked[inst] = {"at": now, "why": why, "permanent": permanent}
            self.event(f"{inst}: ордер не принят — {e}; "
                       + ("бумага исключена на 7 дней" if permanent else "пауза по бумаге 15 минут"))
            return self._skip("rejected", f"{inst}: ордер не принят ({e.code})")
        if (self.st.get("key_problem") or {}).get("market") == inst_type(inst):
            self.st.pop("key_problem", None)  # ордер на этом рынке принят — ключ в порядке
        self.event(f"вход {inst} {'лонг' if s['side'] > 0 else 'шорт'} по рынку {fmt_dec(sz)}, цена {last:.6g} "
                   f"(не хуже {COPY_CHASE * 100:g} % от входа трейдера; стойло {slot + 1}: "
                   f"{'кросс (его капитал — половина стойла), начальная маржа' if cross else 'изолированная маржа'} {margin:.2f} $ — "
                   f"{frac * 100:.3g} % капитала, плечо {lev}×" + (f", на бирже — его {lev_x}×" if lev_x != lev else "")
                   + (f"; урезано до {core.MAX_VOLUME_SHARE * 100:g} % суточного оборота монеты {vol / 1e6:.1f} млн $"
                      if thin else "") + ")")
        self.save()
        # Исполнился (обычно сразу) — позиция сейчас; иначе — на сверке.
        if self._resolve_entry(self.st["entering"]) == "miss":
            return self._skip("limit_miss", f"{inst}: рыночный ордер не исполнился (биржа сняла без сделки)")
        return ""

    def _resolve_entry(self, e: dict[str, Any]) -> str:
        """Ордер входа (рыночный): исполнен (или снят биржей с частью) —
        позиция ('open'); ещё исполняется — 'wait'; снят без исполнения —
        входа нет ('miss'). Ордера не найти дольше 10 минут — запись снята
        ('miss')."""
        inst, cl = str(e.get("inst")), str(e.get("cl"))
        try:
            o = self.okx.get_order(inst, cl_id=cl)
        except OkxError as err:
            if err.code != "51603":   # 51603 «ордера нет» — как не найден
                self.event(f"{inst}: ордер входа не проверен — {err}; повтор на сверке")
                return "wait"
            o = {}
        state = o.get("state")   # висит (live, partially_filled) — ниже ничего не подходит: ждём
        if state in ("filled", "canceled", "mmp_canceled") and size_of(o.get("accFillSz")) > 0:
            self._open_from_fill(e, o)
            return "open"
        if state in ("canceled", "mmp_canceled") or (not state and self.clock() - num(e.get("at")) > 600_000):
            self.event(f"{inst}: ордер входа не исполнился ({state or 'ордера нет'}) — входа нет")
            self.st.pop("entering", None)
            return "miss"
        return "wait"

    def _open_from_fill(self, e: dict[str, Any], o: dict[str, Any]) -> None:
        """Ордер входа исполнен: запись позиции (цена и объём — с биржи, не
        больше заказанного; цена дальше 5 % от цены сделки на решении — порча:
        цена сделки)."""
        inst, side = str(e["inst"]), 1 if num(e.get("side")) > 0 else -1
        ins = self.instruments().get(inst, {})
        ref = num(e.get("last"))
        avg = num(o.get("avgPx"))
        fill_px = avg if avg > 0 and abs(avg / ref - 1) <= FILL_TOL else ref
        ordered = size_of(e.get("ordered"))
        got = min(size_of(o.get("accFillSz")), ordered) if ordered > 0 else size_of(o.get("accFillSz"))
        in_usd = str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT")
        ct = num(ins.get("ctVal")) * num(ins.get("ctMult"), 1.0)
        op = {"coin": e.get("coin") or inst.split("-", 1)[0], "inst": inst, "side": side,
              "opened": int(num(o.get("fillTime")) or num(o.get("uTime")) or self.clock()), "px": fill_px, "size": float(got),
              "notional": round(float(got) * ct * (1 if in_usd else fill_px), 2),
              "in_id": str(o.get("ordId") or ""), "margin_pct": round(num(e.get("margin_frac"), MARGIN_FRAC) * 100, 2),
              "lev": int(num(e.get("lev"), LEVERAGE)) or LEVERAGE, "td": "cross" if e.get("td") == "cross" else "isolated",
              "fee_in": num(o.get("fee")),
              "slot": int(num(e.get("slot"), -1)) if num(e.get("slot"), -1) >= 0 else self.free_slot(),
              "slot_cap": num(e.get("slot_cap")) or self.equity / MAX_OPEN,
              **({"copy": {**e["copy"], "our_prev": float(got)}} if isinstance(e.get("copy"), dict) else {}),
              **({"wallet": e["wallet"]} if isinstance(e.get("wallet"), str) and e["wallet"] else {})}
        self.st["opens"] = [*(x for x in self.st["opens"] if x["inst"] != inst), op]
        self.st.pop("entering", None)
        skill = self.skill_of(str(op.get("wallet", "")))
        self.event(f"вход {inst} {'лонг' if side > 0 else 'шорт'} {fmt_dec(got)} по {fill_px} "
                   f"(≈{op['notional']:.0f} $, маржа {op['margin_pct']:g} %, вход трейдера {num(e.get('ref_px')):.6g}), "
                   f"выход — вместе с трейдером {str(op.get('wallet', ''))[:10]}…"
                   + (f" (его умение {skill:.0f} %)" if skill >= 0 else ""))
        self.save()

    def _side_of(self, p: dict[str, Any]) -> int:
        ps = str(p.get("posSide") or "net")
        if ps in ("long", "short"):
            return 1 if ps == "long" else -1
        return 1 if num(p.get("pos")) > 0 else -1

    def adopt(self, p: dict[str, Any], order: dict[str, Any]) -> bool:
        """Позиция открыта нашим ордером, но не записана, и записи «входим»
        тоже нет (потерян state.json): принять как свою. Трейдер неизвестен —
        вслед за ним её не ведём (владелец закрывает сам). Запись «входим»
        есть — её разбирает _resolve_entry по метке ордера, с копией."""
        inst = str(p["instId"])
        side = self._side_of(p)
        ins = self.instruments().get(inst, {})
        px = num(p.get("avgPx")) or num(order.get("avgPx"))
        mark = num(p.get("markPx")) or self.okx.ticker(inst)
        size = float(size_of(p.get("pos")))
        if not (px > 0 and mark > 0 and abs(px / mark - 1) <= ADOPT_TOL and size > 0):
            # Объём — мусор (запись с объёмом 0 загрузка отбросила бы) — тоже не принимаем.
            self.event(f"{inst}: своя позиция без записи, но цена входа {px} не сходится с рынком {mark} "
                       f"или объём {p.get('pos')!s:.30} — не принимаю, проверьте позицию в OKX")
            # Своя, но не принята: пока она есть — новых входов нет (иначе у бота
            # было бы две позиции, а эту он считал бы ручной).
            self.st.setdefault("own_unknown", {})[inst] = self.clock()
            return False
        in_usd = str(ins.get("ctValCcy", "")).upper() in ("USD", "USDC", "USDT")
        ct = num(ins.get("ctVal")) * num(ins.get("ctMult"), 1.0)
        opened = int(num(order.get("fillTime")) or num(order.get("cTime")) or self.clock())
        op: dict[str, Any] = {"coin": inst.split("-", 1)[0], "inst": inst, "side": side, "opened": opened, "px": px,
                              "size": size, "notional": round(size * ct * (1 if in_usd else px), 2),
                              "in_id": str(order.get("ordId") or ""),
                              "td": "isolated" if p.get("mgnMode") == "isolated" else "cross",
                              "lev": int(num(p.get("lever"), LEVERAGE)) or LEVERAGE,
                              "slot": self.free_slot(), "slot_cap": self.equity / MAX_OPEN}
        self.st["opens"] = [*(o for o in self.st["opens"] if o["inst"] != inst), op]
        self.event(f"найдена своя позиция без записи: {inst} {'лонг' if side > 0 else 'шорт'} {fmt_dec(Decimal(str(size)))} "
                   f"по {px} — принята; трейдер неизвестен — закройте её в OKX, когда сочтёте нужным")
        self.save()
        return True

    def find_own(self) -> None:
        """Позиции на счёте, которые бот не ведёт: открыты нашим рыночным
        ордером (метка clOrdId «wtin…» за последние 7 дней) — свои,
        принять. Нет такой метки — чужие (владельца): не трогать. Каждую
        бумагу — не чаще раза в час."""
        if len(self.st["opens"]) >= OPENS_KEEP:
            return   # больше своих быть не может: остальные — владельца
        e = self.st.get("entering")
        waiting = str(e.get("inst")) if isinstance(e, dict) else ""
        checked = self._checked
        held = {str(p.get("instId") or "") for p in self.positions}
        mine = {o["inst"] for o in self.st["opens"]}
        self.unverified &= held
        for p in self.positions:
            inst = str(p.get("instId") or "")
            # Бумага висящего ордера входа — его решит _resolve_entry (позиция
            # частью исполненного ордера — ещё не вся: принять её рано); своя
            # записанная позиция — уже ведётся.
            if not inst or inst == waiting or inst in mine or time.time() - checked.get(inst, 0) < 3600:
                continue
            side = self._side_of(p)
            try:
                hist = self.okx.history(inst)
            except OkxError as e:
                # Не проверено — не «ручная»: пока не проверим, новых входов нет
                # (иначе своя непринятая позиция стала бы второй позицией бота).
                self.unverified.add(inst)
                self.event(f"{inst}: история ордеров недоступна — {e}")
                continue
            checked[inst] = time.time()
            self.unverified.discard(inst)
            tagged = [o for o in hist
                      if str(o.get("clOrdId", "")).startswith(f"{TAG}in") and o.get("state") in ("filled", "partially_filled")
                      and (1 if o.get("side") == "buy" else -1) == side
                      and self.clock() - num(o.get("cTime")) < 7 * 86_400_000
                      and str(o.get("ordId") or "") not in self.st["closed_ids"]]
            if tagged:
                try:
                    self.adopt(p, tagged[0])
                except OkxError as e:
                    # Своя, но не принята (OKX не дал цену): пока не примем — новых входов нет.
                    self.unverified.add(inst)
                    self.event(f"{inst}: своя позиция не принята — {e}; повтор")
                return

    def _maker_due(self) -> bool:
        """Выход лимитом: его MAKER_WAIT_MS прошли — снять и добить рынком на
        этом шаге, а не на следующей сверке (раз в SYNC_SEC)."""
        now = self.clock()
        return any(isinstance(o.get("exit"), dict) and isinstance(o["exit"].get("maker"), dict)
                   and not o["exit"]["maker"].get("done") and now >= num(o["exit"]["maker"].get("until"))
                   for o in self.st["opens"])

    def step(self) -> None:
        if time.time() - self.last_sync >= SYNC_SEC or self._maker_due():
            self.sync()
        now = self.clock()
        self.watch = {k: s for k, s in self.watch.items() if now - s["ts"] <= COPY_WAIT_MS}
        self.miss_wait = {k: t for k, t in self.miss_wait.items() if t > now}
        # Кандидаты, бан и профили — и при «Стопе» (правило владельца 06.12.2026:
        # сохранённых он отбирает из кандидатов, пока бот не торгует).
        self.refresh_leaders()
        if self.snap:
            self.profiles_step()
            self.history_step()
            self.cards_step()
        if not self.is_on():
            self.save()
            return
        new = self.scan()
        for k in self.scan_out:
            gone = self.watch.pop(k, None)
            if gone is not None:   # трейдер вышел, пока ждали цену, — сигнал снят
                self.st["last_skip"] = {"coin": gone["coin"], "side": gone["side"], "at": now, "code": "whale_out",
                                        "why": f"трейдер {gone['wallet'][:10]}… закрыл {gone['coin']}, пока ждали цену, — сигнал снят"}
                self.count_skip(gone, "whale_out")
        self.scan_out = []
        for s in new:
            # Ждущие сигналы — до COPY_WAIT_MS с тех пор, как бот увидел позицию;
            # новый того же ключа (бумага, сторона, трейдер) заменяет прежний.
            self.watch[self.wkey(s)] = s
        if new:
            self.sync()   # перед входом — свежие позиции и капитал счёта
        for s in self.candidates(list(self.watch.values())):
            key = self.wkey(s)
            if key in self.miss_wait:
                continue   # ордер входа только что не исполнился — не долбить ордерами каждые 5 с
            self.skip_code = "other"
            try:
                why = self.try_enter(s)
            except OkxError as e:
                # OKX не ответил до ордера (цена, каталог) — сигнал ждёт, остальные —
                # дальше, шаг не падает (его пауза задержала бы и выходы).
                self.skip_code = "net"
                why = f"OKX не ответил — {str(e)[:200]}; сигнал ждёт, повтор"
            if not why:
                # Вошли — этот сигнал снят, остальные ждут свободного стойла (их MAX_OPEN);
                # следующий вход — после сверки счёта (доступная маржа уже меньше).
                self.watch.pop(key, None)
                self.last_sync = 0
                break
            if self.skip_code == "whale_out":
                self.watch.pop(key, None)   # трейдер вышел, пока ждали, — его сигнал снят
            if self.skip_code == "limit_miss":
                self.miss_wait[key] = now + MISS_WAIT_MS
            self.st["last_skip"] = {"coin": s["coin"], "side": s["side"], "why": why, "at": self.clock(),
                                    "code": self.skip_code}
            self.count_skip(s, self.skip_code)
        self.save()


class Accounts:
    """Счета друзей (правило владельца 01.12.2026: «добавлять друзей, чтобы им
    клонировало всё»): список — accounts.json (пишет API: id и имя, без
    ключей); ключ — из входящего accounts/<id>/key.inbox (пишет API) сразу
    зашифрованным в accounts/<id>/key.next (seal ключом хранилища), входящий
    стирается; принят OKX — key.next становится key.vault. Новый ключ не
    принят (опечатка, ключ другого счёта) — прежний трейдер работает дальше
    по прежнему ключу (позиции друга не остаются без присмотра), ошибка — во
    вкладку. На каждый счёт — свой Trader (те же правила и сигналы, от
    капитала этого счёта; свой «Старт»/«Стоп» — accounts/<id>/switch.json;
    состояние — accounts/<id>/live). Ключ с правом вывода — не принимается.
    Работа по счёту (приём ключа, шаг) — в пуле потоков, по одной на счёт;
    главный цикл её не ждёт: свой счёт владельца не тормозят ни 500 друзей,
    ни медленный ответ OKX одному из них. Сбой счёта друга не трогает ни
    свой счёт, ни других: пауза только ему."""

    def __init__(self, data_dir: str, signals: Signals, vault: bytes | None, simulated: bool = False,
                 clock: Callable[[], int] = now_ms, log: Callable[[str], None] | None = None,
                 hl: Callable[[dict[str, Any]], Any] = hl_info, transport: Transport | None = None,
                 shared: Shared | None = None, workers: int = 1, kept: Kept | None = None) -> None:
        self.dir, self.sig, self.vault, self.simulated = data_dir, signals, vault, simulated
        self.kept = kept   # сохранённые трейдеры — общие со своим счётом
        self.clock, self.transport, self.shared = clock, transport, shared
        self.hl = shared.hl if shared is not None else hl   # позиции трейдеров — одни на все счета
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="friend") if workers > 1 else None
        self._log = log or (lambda s: print(s, flush=True))
        # traders, uids, owner_uid, paused, key_error — меняют и потоки пула:
        # только под _lock. busy и retry_at — только главный поток (и работа
        # самого счёта, пока его другой работы нет).
        self._lock = threading.Lock()
        self.traders: dict[str, Trader] = {}
        self.busy: dict[str, Future[None]] = {}   # счёт → его работа в пуле (вторую не ставим)
        self.retry_at: dict[str, float] = {}      # счёт → не раньше этого снова принимать ключ
        self.paused: dict[str, float] = {}        # счёт → до какого времени пауза после сбоя шага
        self.key_error: dict[str, str] = {}       # новый ключ не принят — ошибка во вкладку, работает прежний
        # Один счёт OKX — один трейдер: свой (owner_uid) и друзей (uids) — по
        # uid счёта OKX; второй трейдер на том же счёте считал бы позиции
        # первого своими (метка ордеров одна) — путаница и двойные сделки.
        self.owner_uid = ""
        self.uids: dict[str, str] = {}

    def registry(self) -> dict[str, str]:
        """Счета друзей из accounts.json: {id: имя}; порча, чужие id — без них."""
        try:
            with open(os.path.join(self.dir, "accounts.json"), encoding="utf-8") as f:
                got = json.load(f)
        except (OSError, ValueError):
            return {}
        rows = got.get("accounts") if isinstance(got, dict) else None
        out: dict[str, str] = {}
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and isinstance(r.get("id"), str) and ACCOUNT_ID.fullmatch(r["id"]) \
                    and len(out) < ACCOUNTS_MAX:
                out[r["id"]] = str(r.get("name") or "")[:40]
        return out

    def home(self, acc: str) -> str:
        return os.path.join(self.dir, "accounts", acc)

    def _log_acc(self, acc: str, text: str) -> None:
        self._log(text.replace("[AUTO-LIVE] ", f"[AUTO-LIVE] счёт {acc}: ", 1))

    def _fail(self, acc: str, msg: str) -> None:
        """Ключ счёта друга не принят — во вкладку и в журнал службы: трейдер
        есть (новый ключ не подошёл) — в его ошибку, он работает дальше по
        прежнему; нет — в state.json (записи позиций не трогая, note_error)."""
        with self._lock:
            has = acc in self.traders
            if has:
                self.key_error[acc] = f"новый ключ не принят: {msg} — работает прежний"[:300]
        if not has:
            note_error(os.path.join(self.home(acc), "live"), msg[:300], self.clock())
        self._log(f"[AUTO-LIVE] счёт {acc}: {msg}")

    def _take_inbox(self, acc: str, inbox: str) -> bool:
        """Входящий ключ — сразу зашифрованным в key.next; входящий — стереть
        всегда. Не принят (порча, нет ключа хранилища) — False."""
        try:
            with open(inbox, encoding="utf-8") as f:
                got = json.load(f)
        except (OSError, ValueError):
            got = None
        finally:
            with contextlib.suppress(OSError):
                size = os.path.getsize(inbox)
                with open(inbox, "r+b") as f:   # сначала затереть, потом удалить
                    f.write(b"\0" * size)
                os.remove(inbox)
        fields = ("key", "secret", "passphrase")
        if not (isinstance(got, dict) and all(isinstance(got.get(k), str) and 0 < len(got[k]) <= 128
                                              and got[k].isascii() and got[k].strip() == got[k] for k in fields)):
            self._fail(acc, "ключ OKX друга испорчен — впишите его заново")
            return False
        if self.vault is None:
            self._fail(acc, f"нет {VAULT_ENV} в /etc/whale-autotrade.env — ключ друга не сохранён "
                            "(sudo bash /home/vadymdota2/WhaleScanner/tools/autotrade-install.sh создаст его), впишите ключ заново")
            return False
        write_private(os.path.join(self.home(acc), "key.next"),
                      seal(self.vault, json.dumps({k: got[k] for k in fields}).encode()))
        self._log(f"[AUTO-LIVE] счёт {acc}: новый ключ OKX — в хранилище, проверка")
        return True

    def _build(self, acc: str, now: float) -> None:
        """Трейдер счёта друга; неожиданный сбой — во вкладку друга, повтор позже."""
        try:
            self._build_one(acc, now)
        except Exception as e:  # noqa: BLE001 — один счёт не должен ронять приём других
            self._fail(acc, f"счёт не запущен: {e}"[:300])

    def _build_one(self, acc: str, now: float) -> None:
        """Трейдер счёта друга: ключ из хранилища (новый — key.next, иначе
        key.vault), адрес OKX, права ключа, свой ли это счёт OKX (не владельца
        и не другого друга). Новый ключ принят — он становится key.vault и
        трейдер заменяет прежний; не принят — см. refuse (сбой сети — не
        отказ: key.next ждёт, повтор через ACCOUNT_NET_RETRY_SEC)."""
        nxt = os.path.join(self.home(acc), "key.next")
        fresh = os.path.exists(nxt)
        path = nxt if fresh else os.path.join(self.home(acc), "key.vault")
        if not os.path.exists(path):
            self._fail(acc, "ключ OKX не задан")
            return
        if self.vault is None:
            self._fail(acc, f"нет {VAULT_ENV} в /etc/whale-autotrade.env — ключ друга не прочитать")
            return
        with open(path, "rb") as f:
            raw = unseal(self.vault, f.read())
        try:
            k = json.loads(raw) if raw is not None else None
        except ValueError:
            k = None

        def refuse(msg: str) -> None:
            # Новый ключ не принят: прежний работает — новый стереть; прежнего
            # нет — новый остаётся ключом счёта (повтор раз в ACCOUNT_RETRY_SEC:
            # право вывода и IP правят на OKX, не вписывая ключ заново).
            if fresh:
                with self._lock:
                    has = acc in self.traders
                with contextlib.suppress(OSError):
                    if has:
                        os.remove(nxt)
                    else:
                        os.replace(nxt, os.path.join(self.home(acc), "key.vault"))
            self._fail(acc, msg)
        if not isinstance(k, dict):
            refuse("ключ друга не расшифровать (сменился ключ хранилища?) — впишите его заново")
            return
        okx = Okx(str(k.get("key")), str(k.get("secret")), str(k.get("passphrase")), self.simulated,
                  transport=self.transport, shared=self.shared)
        del k, raw
        # Строки журнала службы — с номером счёта: иначе входы и сбои 500 друзей
        # и свои смешались бы без подписи.
        tr = Trader(okx, self.sig, self.home(acc), self.clock, functools.partial(self._log_acc, acc), self.hl)
        if self.shared is not None:   # трейдеры с копиями и подтверждения — общие на все счета
            tr.hot, tr.hl_fresh, tr.last_trade = self.shared.hot, self.shared.hl_fresh, self.shared.last
            tr.hl_after, tr.ws = self.shared.hl_after, self.shared.ws   # звонок WebSocket — общий
        tr.kept = self.kept
        try:
            base = okx.detect(str(tr.st.get("base") or ""))
            cfg = okx.config()
            perm, uid = str(cfg.get("perm") or ""), str(cfg.get("uid") or "")
        except (OkxError, OSError) as e:
            if isinstance(e, OSError) or not e.code.startswith("501"):
                # Сеть или сбой OKX, а не ключ: ключ не стираем, повтор скоро
                # (позиции друга без трейдера — не дольше минуты).
                self.retry_at[acc] = now + ACCOUNT_NET_RETRY_SEC
                self._fail(acc, f"OKX не ответил при проверке ключа: {e}; повтор через минуту"[:300])
                return
            refuse(f"ключ OKX друга не принят: {e}")
            return
        if "withdraw" in perm:
            refuse("у ключа есть право вывода — бот такой не берёт: создайте ключ только с правом «Торговля»")
            return
        prev = str(tr.st.get("uid") or "")
        if prev and uid and prev != uid and tr.st["opens"]:
            refuse("ключ — от другого счёта OKX, а на прежнем у бота есть позиции: верните прежний ключ "
                   "или закройте их там сами")
            return
        with self._lock:
            if uid and (uid == self.owner_uid or uid in {u for a, u in self.uids.items() if a != acc}):
                busy = True
            else:
                busy = False
                if uid:
                    self.uids[acc] = uid
        if busy:
            refuse("этот счёт OKX уже подключён (ваш или другого друга) — два трейдера на одном счёте "
                   "путали бы позиции; нужен ключ его собственного счёта")
            return
        if fresh:
            os.replace(nxt, os.path.join(self.home(acc), "key.vault"))
        tr.st.update(base=base, uid=uid, error="")
        tr.event(f"ключ OKX друга принят: {base}; права: {perm or '?'}")
        if not str(cfg.get("ip") or "").strip():
            tr.event("внимание: ключ без привязки к IP — привяжите его к IP сервера (без привязки ключ "
                     "с правом торговли OKX отключает через 14 дней простоя)")
        tr.save()
        with self._lock:
            self.traders[acc] = tr
            self.key_error.pop(acc, None)

    def _free(self, acc: str) -> bool:
        """Работы по счёту в пуле нет (прошлая закончилась)."""
        f = self.busy.get(acc)
        if f is not None and not f.done():
            return False
        self.busy.pop(acc, None)
        return True

    def _submit(self, acc: str, fn: Callable[[str], None]) -> None:
        """Работа по счёту: с пулом — в фоне (главный цикл не ждёт), без — сразу."""
        if self.pool is None:
            fn(acc)
        else:
            self.busy[acc] = self.pool.submit(fn, acc)

    def refresh(self, now: float) -> None:
        """Список счетов из accounts.json: удалённые — больше не ведём;
        новый ключ во входящем — в хранилище и проверка (принят — трейдер
        заново); нет трейдера — принять ключ (не чаще ACCOUNT_RETRY_SEC).
        Счёт, по которому идёт работа, — на следующем круге."""
        reg = self.registry()
        with self._lock:
            gone = [a for a in self.traders if a not in reg]
        for acc in gone:
            if not self._free(acc):
                continue
            with self._lock:
                self.traders.pop(acc, None)
                self.uids.pop(acc, None)
                self.key_error.pop(acc, None)
            self._log(f"[AUTO-LIVE] счёт {acc} удалён владельцем — бот его больше не ведёт")
        for acc in reg:
            if not self._free(acc):
                continue
            inbox = os.path.join(self.home(acc), "key.inbox")
            if os.path.exists(inbox):
                self.retry_at[acc] = now + ACCOUNT_RETRY_SEC
                if self._take_inbox(acc, inbox):
                    self._submit(acc, lambda a: self._build(a, now))
                continue
            with self._lock:
                has = acc in self.traders
            if (has and not os.path.exists(os.path.join(self.home(acc), "key.next"))) \
                    or now < self.retry_at.get(acc, -math.inf):
                continue
            self.retry_at[acc] = now + ACCOUNT_RETRY_SEC
            self._submit(acc, lambda a: self._build(a, now))

    def step(self, now: float, tidy: Callable[[Trader], None] | None = None) -> None:
        """Шаг каждого счёта друга (в пуле; идёт прежний — этот круг без
        него); сбой — в его журнал и пауза только ему. tidy — очистка
        (Janitor) в том же шаге: состояние счёта трогает один поток."""
        def one(acc: str) -> None:
            with self._lock:
                tr = self.traders.get(acc)
                err = self.key_error.get(acc, "")
            if tr is None:
                return
            try:
                if tidy is not None:
                    tidy(tr)
                tr.st["error"] = err
                tr.step()
            except Exception as e:  # noqa: BLE001 — счёт друга не должен ронять службу и другие счета
                with self._lock:
                    self.paused[acc] = now + ACCOUNT_FAIL_PAUSE_SEC
                tr.st["error"] = str(e)[:300]
                tr.event(f"сбой: {e}")
                with contextlib.suppress(OSError):
                    tr.save()
        with self._lock:
            todo = [a for a in self.traders if now >= self.paused.get(a, 0.0)]
        for acc in todo:
            if self._free(acc):
                self._submit(acc, one)

    def purge(self, now: float) -> None:
        """Автоочистка счетов друзей (раз в 10 минут, вместе с Janitor):
        каталог счёта, которого нет в списке (удалён, а каталог остался:
        API упал посреди удаления или добавления), — стереть, если он час не
        менялся (ключи — затереть); каталоги счетов из списка — обрывки
        записи (*.tmp, в т. ч. входящего ключа). Список не прочитать — ничего
        не стираем (порча файла не должна стереть всех друзей); у
        «удалённого» счёта есть позиции бота — не стираем, а пишем в журнал;
        его сделки — в KEPT_HISTORY (сохранённые трейдеры — навсегда)."""
        try:
            with open(os.path.join(self.dir, "accounts.json"), encoding="utf-8") as f:
                got = json.load(f)
        except (OSError, ValueError):
            return
        rows = got.get("accounts") if isinstance(got, dict) else None
        if not isinstance(rows, list):
            return
        listed = {str(r.get("id")) for r in rows if isinstance(r, dict)}
        root = os.path.join(self.dir, "accounts")
        try:
            homes = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False) and ACCOUNT_ID.fullmatch(e.name)]
        except OSError:
            return
        for e in homes:
            acc = e.name
            if acc in listed:
                Janitor.prune(e.path, now)
                continue
            with self._lock:
                running = acc in self.traders
            if running or not self._free(acc) or not self._idle(e.path, now):
                continue
            try:
                with open(os.path.join(e.path, "live", "state.json"), encoding="utf-8") as f:
                    st = json.load(f)
            except (OSError, ValueError):
                st = {}
            if isinstance(st, dict) and (st.get("opens") or st.get("entering")):
                self._log(f"[AUTO-LIVE] счёт {acc}: нет в списке, но у бота на нём позиции — каталог не стёрт")
                continue
            archive_trades(self.dir, e.path, acc, now)   # сохранённые по его сделкам трейдеры — остаются
            for k in KEY_FILES:
                shred(os.path.join(e.path, k))
            shutil.rmtree(e.path, ignore_errors=True)
            self.retry_at.pop(acc, None)
            with self._lock:
                self.paused.pop(acc, None)
            self._log(f"[AUTO-LIVE] счёт {acc}: каталог удалённого счёта стёрт (ключи затёрты)")

    @staticmethod
    def _idle(path: str, now: float) -> bool:
        """Каталог (с подкаталогами) не менялся дольше ORPHAN_SEC."""
        for top, dirs, files in os.walk(path):
            for n in (top, *(os.path.join(top, x) for x in (*dirs, *files))):
                with contextlib.suppress(OSError):
                    if now - os.path.getmtime(n) < ORPHAN_SEC:
                        return False
        return True

    def close(self) -> None:
        """Выход службы: новую работу — отменить, идущую — дождаться (ордер
        друга не обрывается на полпути)."""
        if self.pool is not None:
            self.pool.shutdown(wait=True, cancel_futures=True)
        self.busy.clear()


# ── профиль трейдера раз в сутки ─────────────────────────────────────────────
# Правило владельца 06.12.2026: «раз в сутки брать полностью, как на HL: его
# деньги, спот, винрейт, позиции — всё, что нам отдадут». По каждому
# отобранному — все публичные ответы Hyperliquid о кошельке: фьючерсы
# (основная площадка и xyz), спот, история капитала и итога (portfolio),
# последние сделки (userFills, до 2000) — винрейт и прочее по ним, открытые
# ордера и стопы (frontendOpenOrders), стейкинг (delegatorSummary). Один
# трейдер раз в PROFILE_GAP_SEC (≈ 190 веса — бюджет сервера не страдает);
# итог — profiles.json в каталоге модуля (его читает вкладка). Только свой
# счёт (Trader.snap); и при «Стопе» — кандидатов владелец смотрит до «Старта».
PROFILE_GAP_SEC = 60
PROFILE_FILE = "profiles.json"
PROFILE_KEEP = 200         # трейдеров в файле — свежие (отобранные до TOP_MAX и сохранённые)
PROFILE_TRIES = 3          # не ответил — снова через PROFILE_GAP_SEC, не больше раз за сутки
PROFILE_ROWS = 30          # позиций, балансов спота, ордеров — не больше
PERIOD = re.compile(r"[A-Za-z]{1,20}")
# Вид профиля: другой — профиль снова сразу, а не через сутки (2 — сделки
# только фьючерсные, плюсы и минусы, капитал на начало периода; 3 — средний
# капитал периода, для ROI за всё время; 06.12.2026).
PROFILE_HIST = 400   # точек истории капитала perpAllTime в профиле — не больше
PROFILE_V = 4   # 4 — история капитала фьючерсов за всё время (portfolio perpAllTime hist): капитал карточки на начало окна
# История фьючерсов сохранённых за весь период (правило владельца 06.12.2026:
# «рейтинг за весь период его торгов»): userFillsByTime по страницам вперёд
# от самой ранней сделки, что отдаёт Hyperliquid (он хранит последние 10 000
# сделок кошелька), — одна страница раз в PROFILE_GAP_SEC; догнали — раз в
# сутки только новые; копится, не теряется. Итог — perp_history.json.
HIST_FILE = "perp_history.json"
HIST_PAGE = 2000   # сделок в ответе userFillsByTime — не больше


def _rows(v: object) -> list[dict[str, Any]]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _txt(v: object, n: int = 24) -> str:
    return v[:n] if isinstance(v, str) else ""


def profile_perp(st: object) -> dict[str, Any] | None:
    """Счёт фьючерсов площадки (clearinghouseState): капитал, позиции на
    сумму, маржа, можно вывести; позиции — [бумага, размер со знаком, вход,
    стоимость, итог, доходность маржи, ликвидация, кросс ли, плечо, маржа,
    фандинг с открытия]. Не похоже на ответ — None."""
    if not (isinstance(st, dict) and isinstance(st.get("marginSummary"), dict)):
        return None
    ms = st["marginSummary"]
    pos = []
    for ap in _rows(st.get("assetPositions")):
        p = ap.get("position")
        if not (isinstance(p, dict) and isinstance(p.get("coin"), str)):
            continue
        lv_, fd_ = p.get("leverage"), p.get("cumFunding")
        lev: dict[str, Any] = lv_ if isinstance(lv_, dict) else {}
        fund: dict[str, Any] = fd_ if isinstance(fd_, dict) else {}
        pos.append([p["coin"][:24], num(p.get("szi")), num(p.get("entryPx")), round(num(p.get("positionValue")), 2),
                    round(num(p.get("unrealizedPnl")), 2), round(num(p.get("returnOnEquity")) * 100, 2),
                    max(0.0, num(p.get("liquidationPx"))), lev.get("type") == "cross", num(lev.get("value")),
                    round(num(p.get("marginUsed")), 2), round(num(fund.get("sinceOpen")), 2)])
    pos.sort(key=lambda r: -abs(r[3]))
    return {"acct": round(num(ms.get("accountValue")), 2), "ntl": round(num(ms.get("totalNtlPos")), 2),
            "margin": round(num(ms.get("totalMarginUsed")), 2), "withdrawable": round(num(st.get("withdrawable")), 2),
            "pos": pos[:PROFILE_ROWS]}


def profile_spot(st: object) -> list[list[Any]]:
    """Спот (spotClearinghouseState): [монета, всего, в ордерах, вложено $] — ненулевые, крупные первыми."""
    out = [[b["coin"][:24], num(b.get("total")), num(b.get("hold")), round(num(b.get("entryNtl")), 2)]
           for b in _rows(st.get("balances") if isinstance(st, dict) else None)
           if isinstance(b.get("coin"), str) and num(b.get("total")) != 0]
    return sorted(out, key=lambda r: -abs(r[3]))[:PROFILE_ROWS]


def profile_portfolio(rows: object) -> dict[str, dict[str, Any]]:
    """История счёта (portfolio): по периодам (day, week, month, allTime и
    только фьючерсы — perp…) — капитал на конец, итог за период, средний
    капитал (для ROI за всё время), оборот."""
    def last(d: dict[str, Any], key: str) -> float:
        h = d.get(key)
        return num(h[-1][1]) if isinstance(h, list) and h and isinstance(h[-1], list) and len(h[-1]) == 2 else 0.0
    ok = [r for r in (rows if isinstance(rows, list) else [])
          if isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and PERIOD.fullmatch(r[0]) and isinstance(r[1], dict)]

    def avg(d: dict[str, Any]) -> float:
        h = d.get("accountValueHistory")
        xs = [num(x[1]) for x in (h if isinstance(h, list) else []) if isinstance(x, list) and len(x) == 2 and num(x[1]) > 0]
        return sum(xs) / len(xs) if xs else 0.0
    def hist(d: dict[str, Any]) -> list[list[float]]:
        h = d.get("accountValueHistory")
        return [[int(num(x[0])), round(num(x[1]), 2)] for x in (h if isinstance(h, list) else [])
                if isinstance(x, list) and len(x) == 2 and num(x[0]) > 0][-PROFILE_HIST:]
    return {r[0]: {"acct": round(last(r[1], "accountValueHistory"), 2), "pnl": round(last(r[1], "pnlHistory"), 2),
                   "avg": round(avg(r[1]), 2),   # средний капитал периода (точки с деньгами) — для ROI за всё время
                   "vlm": round(num(r[1].get("vlm")), 2),
                   # история капитала за всё время — капитал карточки на каждую сделку (card_capital)
                   **({"hist": hist(r[1])} if r[0] == "perpAllTime" else {})} for r in ok[:12]}


def perp_fill(f: dict[str, Any]) -> bool:
    """Фьючерсная сделка (core.is_perp: основная площадка и xyz; спот — «@…»
    и «…/…» — нет; правило владельца 06.12.2026: «спот не интересует»)."""
    return core.is_perp(_txt(f.get("coin"), 40))


def perp_fills(rows: object) -> list[dict[str, Any]]:
    """Фьючерсные сделки из ответа userFills/userFillsByTime."""
    return [f for f in _rows(rows) if perp_fill(f)]


def profile_fills(rows: object) -> dict[str, Any]:
    """Последние фьючерсные сделки (из userFills — до 2000 вместе со спотом;
    спот не в счёт): сколько, с какого по какое время, закрытий, в плюс,
    винрейт %, итог закрытий $, сумма плюсов и минусов $ (профит-фактор),
    комиссии $, оборот $, ликвидаций; бумаги — самые частые (сделок и итог)."""
    fills = perp_fills(rows)
    closes = [num(f.get("closedPnl")) for f in fills if num(f.get("closedPnl")) != 0]
    wins = sum(x > 0 for x in closes)
    coins: dict[str, list[float]] = {}
    for f in fills:
        c = coins.setdefault(_txt(f.get("coin")), [0, 0.0])
        c[0] += 1
        c[1] += num(f.get("closedPnl"))
    times = [num(f.get("time")) for f in fills if num(f.get("time")) > 0]
    top = sorted(((k, int(v[0]), round(v[1], 2)) for k, v in coins.items() if k), key=lambda x: -x[1])[:10]
    return {"n": len(fills), "from": int(min(times, default=0)), "to": int(max(times, default=0)),
            "closes": len(closes), "wins": wins, "win_pct": round(100 * wins / len(closes), 1) if closes else 0.0,
            "pnl": round(sum(closes), 2), "plus": round(sum(x for x in closes if x > 0), 2),
            "minus": round(-sum(x for x in closes if x < 0), 2), "fees": round(sum(num(f.get("fee")) for f in fills), 2),
            "volume": round(sum(abs(num(f.get("px")) * num(f.get("sz"))) for f in fills), 2),
            "liq": sum("Liquidat" in _txt(f.get("dir"), 40) for f in fills), "coins": [list(t) for t in top]}


CARDS_FILE = "kept_cards.json"
# Вид карточки: другой — посчитать заново в те же сутки (2 — сделки от новых к
# старым, unsure; 3 — капитал на каждую сделку из истории, доли по горстке
# позиций и «торговал за 14 дней» по окну короче — «не проверить»; 12.12.2026;
# 4 — см. ниже).
# 4 — «Settlement» и прочее — не ликвидация, рынки событий «#…» — не фьючерсы;
# 5 — пополнения — настоящие (ledger), сверка строгая: неполное — «не проверить» (13.12.2026).
CARD_V = 9
CARD_GAP_SEC = 20   # страница сверки — раз в 20 с (было — в минуту: на трейдера — 4–8 страниц, 14.12.2026)
CARDS_KEEP = 1000   # карточек в файле — нынешние и свежие (сверка один раз: хранится и у выбывших)
LEDGER_PAGES = 5   # страниц пополнений счёта на карточку — не больше (больше — «не проверить»)
CARD_MIN_ACCT = 10.0   # капитал меньше — «нет данных», а не делитель (0,01 $ давал ROI в миллиарды %)
CARD_PAGES = 10   # страниц по HIST_PAGE сделок на карточку — не больше (страница в минуту)
CARD_KEEP = 10_000   # Hyperliquid хранит последние 10 000 сделок кошелька: набрали столько — старее не верим
CARD_MIN_DAYS = 30   # умение — если его сделки есть хотя бы за столько суток
CARD_MIN_SPAN_MS = 3_600_000   # окно назад — не короче часа


def card_window(page: dict[str, Any], since: int, span: float) -> dict[str, Any]:
    """Следующее окно назад: [hi − span, hi) (не раньше since), страницы в
    нём — вперёд с его начала (next, edge), его сделки — в win."""
    lo = max(since, int(page["hi"]) - max(CARD_MIN_SPAN_MS, int(span)))
    return {**page, "lo": lo, "next": lo, "edge": [], "win": [], "raw": 0}


def card_page(page: dict[str, Any], rows: list[dict[str, Any]], since: int) -> tuple[dict[str, Any], bool]:
    """Страница сделок для карточки сохранённого (от новых к старым): окно
    [lo, hi) листаем вперёд (page_walk); кончилось — его сделки (только
    фьючерсы) — к прежним, hi = lo, следующее окно назад — такой длины,
    чтобы в нём было около 0,8 страницы (по частоте сделок в этом). →
    (страница, всё ли): всё — дошли до since, кончились страницы
    (CARD_PAGES) или набрали CARD_KEEP сделок; недолистанное окно — вон:
    сделки в fills всегда сплошь с hi до начала суток."""
    new, nxt, edge = page_walk(int(page["next"]), set(page["edge"]), rows)
    p = {**page, "next": nxt, "edge": sorted(edge), "win": [*page["win"], *new], "raw": int(page["raw"]) + len(new),
         "pages": int(page["pages"]) + 1, "old": min([int(page["old"]), *(int(num(f.get("time"))) for f in new)])}
    if len(rows) >= HIST_PAGE:   # окно не кончилось
        return p, p["pages"] >= CARD_PAGES
    span = int(p["hi"]) - int(p["lo"])
    p = {**p, "hi": p["lo"], "fills": [*(f for f in p["win"] if perp_fill(f)), *p["fills"]], "n": int(p["n"]) + int(p["raw"])}
    if int(p["hi"]) <= since or p["pages"] >= CARD_PAGES or p["n"] >= CARD_KEEP:
        return p, True
    return card_window(p, since, span * HIST_PAGE * 0.8 / max(1, int(p["raw"]))), False


def card_tail(page: dict[str, Any], rows: list[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
    """Сегодняшние сделки трейдера (с начала суток отбора до сейчас) —
    страница userFillsByTime (page_walk): Hyperliquid хранит последние
    CARD_KEEP сделок вместе с сегодняшними, и у частого к вечеру до начала
    суток их уже меньше — старее его самой ранней (old) пусто не потому, что
    не торговал (проверка на сервере 13.12.2026: окно «полное», а в нём две
    позиции). Вместе с окном набралось CARD_KEEP или не досчитали — окно
    сплошь только с old (hi = old: «не всё окно»). → (страница, всё ли)."""
    new, nxt, edge = page_walk(int(page["tail_next"]), set(page["tail_edge"]), rows)
    p = {**page, "tail": int(page["tail"]) + len(new), "tail_next": nxt, "tail_edge": sorted(edge),
         "tail_pages": int(page["tail_pages"]) + 1}
    full = len(rows) >= HIST_PAGE
    if full and int(p["n"]) + p["tail"] < CARD_KEEP and p["tail_pages"] < CARD_PAGES:
        return p, False
    if full or int(p["n"]) + p["tail"] >= CARD_KEEP:
        p["hi"] = int(p["old"])
    return p, True


def ledger_deposits(user: str, rows: list[dict[str, Any]]) -> list[tuple[int, float]]:
    """Пополнения счёта трейдера из его истории (userNonFundingLedgerUpdates,
    правило владельца 13.12.2026: «пополнял в убытке» — по настоящим
    пополнениям): ввод (deposit), перевод со спота на фьючерсы
    (accountClassTransfer toPerp) и входящие переводы от других
    (internalTransfer, subAccountTransfer, send, spotTransfer — ему, не от
    него), вывод из хранилища на свой счёт (vaultWithdraw, ревизия
    13.12.2026); → [(время мс, $)]. Выводы, исходящие и мусор — мимо."""
    me = user.lower()
    out: list[tuple[int, float]] = []
    for x in rows:
        d, t = x.get("delta"), int(num(x.get("time")))
        if not isinstance(d, dict) or t <= 0:
            continue
        kind = d.get("type")
        if kind == "deposit":
            amt = num(d.get("usdc"))
        elif kind == "accountClassTransfer":
            amt = num(d.get("usdc")) if d.get("toPerp") is True else 0.0
        elif kind == "vaultWithdraw" and str(d.get("user") or "").lower() == me:
            amt = num(d.get("netWithdrawnUsd"))   # из хранилища (vault) — на свой счёт
        elif kind in ("internalTransfer", "subAccountTransfer", "send", "spotTransfer") \
                and str(d.get("destination") or "").lower() == me and str(d.get("user") or "").lower() != me:
            amt = num(d.get("usdcValue") or d.get("usdc") or d.get("amount"))
        else:
            amt = 0.0
        if amt > 0:
            out.append((t, amt))
    return out


def hl_btc(rows: object) -> dict[int, tuple[int, float]]:
    """Дневные свечи BTC с Hyperliquid (candleSnapshot: t — открытие, T —
    закрытие, c — цена закрытия) → {сутки: (закрытие мс, цена)}, как у отбора
    по базе (core._skill_base); мусор — мимо."""
    out: dict[int, tuple[int, float]] = {}
    for c in _rows(rows):
        t, px = int(num(c.get("t"))), num(c.get("c"))
        if t > 0 and px > 0:
            out[t // core.DAY_MS] = (int(num(c.get("T"))) or t, px)
    return out


def open_loss(prof: object) -> float:
    """Наибольший нынешний убыток открытой позиции трейдера — доля его
    капитала до этого убытка (капитал всех площадок фьючерсов минус её итог)
    по профилю (clearinghouseState): правило «убыток позиции не больше 25 %
    капитала» смотрело только на закрытые — сидящий в открытом минусе −40 %
    проходил (ревизия 13.12.2026). Профиля нет — 0."""
    perp = prof.get("perp") if isinstance(prof, dict) else None
    books = [p for p in perp.values() if isinstance(p, dict)] if isinstance(perp, dict) else []
    total = sum(num(p.get("acct")) for p in books)
    worst = 0.0
    for p in books:
        rows = p.get("pos")
        for row in rows if isinstance(rows, list) else ():
            upl = num(row[4]) if isinstance(row, list) and len(row) > 4 else 0.0
            if total - upl > 0:   # в плюсе — доля меньше нуля, мимо
                worst = max(worst, -upl / (total - upl))
    return worst


def card_capital(prof: object) -> Callable[[int], float]:
    """Капитал трейдера на время каждой сделки — для карточки, как в базе бота
    (проверка на сервере 12.12.2026: один капитал на все сделки — ROI от
    другого капитала, пополнения в убытке не видны, а 0,01 $ давал ROI в
    миллиарды %): из истории капитала фьючерсов за всё время (portfolio
    perpAllTime, hist — точки с деньгами), между точками — по прямой, раньше
    первой — первая, позже последней — последняя; истории нет — нынешний на
    фьючерсах, нет — средний за всё время. Меньше CARD_MIN_ACCT — 0 (нет
    данных: ROI, убыток позиции, оборот — не посчитать)."""
    p = prof if isinstance(prof, dict) else {}
    perp, port = p.get("perp"), p.get("portfolio")
    every = port.get("perpAllTime") if isinstance(port, dict) else None
    every = every if isinstance(every, dict) else {}
    hist = every.get("hist")
    pts = sorted((num(x[0]), num(x[1])) for x in (hist if isinstance(hist, list) else [])
                 if isinstance(x, list) and len(x) == 2 and num(x[1]) > 0)
    now = sum(num(v.get("acct")) for v in perp.values() if isinstance(v, dict)) if isinstance(perp, dict) else 0.0
    flat = now if now > 0 else max(0.0, num(every.get("avg")))

    def floor(v: float) -> float:
        return v if v >= CARD_MIN_ACCT else 0.0

    times = [x[0] for x in pts]

    def at(t: int) -> float:
        if not pts:
            return floor(flat)
        i = bisect.bisect_left(times, t)   # первая точка не раньше t
        if i == 0:
            return floor(pts[0][1])
        if i == len(pts):
            return floor(pts[-1][1])
        (t0, v0), (t1, v1) = pts[i - 1], pts[i]
        return floor(v0 + (v1 - v0) * (t - t0) / (t1 - t0))
    return at


def page_walk(nxt: int, edge: set[str], rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, set[str]]:
    """Страница userFillsByTime с startTime = nxt (по возрастанию времени, до
    HIST_PAGE сделок) → (новые сделки, время последней, номера сделок в эту
    миллисекунду). Без времени, раньше начала и уже учтённые на nxt (прошлая
    страница) — мимо; вся полная страница в одну миллисекунду — дальше со
    следующей."""
    new, new_next, new_edge = list[dict[str, Any]](), nxt, set(edge)
    for f in rows:
        t, tid = int(num(f.get("time"))), str(f.get("tid"))
        if t <= 0 or t < nxt or (t == nxt and tid in edge):
            continue   # без времени, раньше начала или уже учтена (прошлая страница)
        if t > new_next:
            new_next, new_edge = t, set()
        if t == new_next:
            new_edge.add(tid)
        new.append(f)
    if len(rows) >= HIST_PAGE and new_next == nxt:   # вся страница — в одну миллисекунду: дальше — со следующей
        new_next, new_edge = nxt + 1, set()
    return new, new_next, new_edge


# Правила отбора (core.trader_rules), которых по карточке не проверить: по
# неполному окну — число позиций за 180 дней и «торгует от 60 дней» (не
# прошёл по части — по всему окну мог бы); без капитала — убыток позиции и
# оборот; без умения (мало суток) — само умение; окно короче 14 дней — и
# «торговал за последние 14 дней» (RULE_ACTIVE: у кого 10 000 последних сделок —
# спот, фьючерсных в окне нет вовсе); окно неполное и позиций в нём
# меньше 25 — доли по позициям (скальпер, запас на опоздание, доливы, профит-
# фактор): по двум позициям за сутки ничего не доказать (проверка на сервере
# 12.12.2026). Факты (ликвидация, убыток позиции, пополнения, торговал за 14
# дней) — и по части окна факты.
RULES_WINDOW, RULES_ACCT, RULE_SKILL, RULES_SAMPLE, RULE_ACTIVE, RULE_AGE = (0, 1), (6, 9), 11, (3, 4, 7, 10), 2, 1


CARD_ROW = ("trades", "wins", "pnl", "hold_h", "first", "days", "entries", "liq", "plus", "minus", "deps", "acct", "roi",
            "last", "short", "edge", "worst", "down", "turn", "sr", "dsr")


def card_row(w: str, c: dict[str, Any], extra: dict[str, Any]) -> tuple[tuple[float, float, str], dict[str, Any]]:
    """Строка кандидата во вкладку — по карточке его полных сделок с
    Hyperliquid (числа, как у отбора по базе, — trader_card), и ключ
    порядка: умение %, Шарп (умения нет — в конец)."""
    row = {k: c[k] for k in CARD_ROW if isinstance(c.get(k), (int, float)) and not isinstance(c.get(k), bool)}
    return (-num(c.get("dsr") if c.get("dsr") is not None else -1), -num(c.get("sr")), w), {"wallet": w, **row, **extra}


def trader_box(r: list[float], start: int, part: bool = False, short: bool = False, aged: bool = False) -> dict[str, Any]:
    """Карточка отбора сохранённого: как у кандидата (сделок, в плюс, итог,
    самая долгая позиция, trader_card), какие правила он не прошёл бы
    (fails) и каких не проверить (unsure: окно неполное — part, короче 14
    дней — short, капитала нет, умение не посчитано), на какие сутки. Капитала нет — ROI, худшей
    позиции и оборота нет (None), а не 0. aged — первая сделка (r[4]) — из профиля Hyperliquid
    (возраст счёта): «торгует от 60 дней» — факт и по неполному окну."""
    names = [n for n, _, _ in core.trader_rules(start)]
    skip = {*((i for i in RULES_WINDOW if not (aged and i == RULE_AGE)) if part else ()), *(RULES_ACCT if r[10] <= 0 else ()), *((RULE_SKILL,) if r[21] < 0 else ()),
            *(RULES_SAMPLE if part and r[12] < core.TRADER_MIN_POSITIONS else ()), *((RULE_ACTIVE,) if part and short else ())}
    fails = core.trader_fails(r, start)
    card = trader_card(r)
    if r[10] <= 0:
        card.update(roi=None, worst=None, turn=None)
    return {"trades": int(r[0]), "wins": int(r[1]), "pnl": round(r[2], 2), "hold_h": round(r[3] / core.HOUR_MS, 1),
            **card, "fails": [n for n in fails if names.index(n) not in skip],
            "unsure": [n for n in fails if names.index(n) in skip], "day": start}


def hist_page(h: object, fills: object, now: int) -> dict[str, Any]:
    """История фьючерсов трейдера за весь период: к записи h ({next мс —
    откуда следующая страница, edge — номера сделок (tid) на next, уже
    учтённые, closes, wins, plus $, minus $, from мс — первая фьючерсная
    сделка в истории, at мс — когда догнали, done}) — страница
    userFillsByTime с startTime = next (по возрастанию времени, до
    HIST_PAGE сделок). Учтённые на next — не повторно; спот — не в счёт.
    Страница неполная — история догнала сегодняшний день (done, at = now);
    полная — дальше со следующей."""
    h = h if isinstance(h, dict) else {}
    nxt = int(num(h.get("next")))
    raw = h.get("edge")
    edge = {str(t) for t in raw if isinstance(t, (str, int))} if isinstance(raw, list) else set()
    closes, wins, plus, minus, first = (int(num(h.get("closes"))), int(num(h.get("wins"))), num(h.get("plus")),
                                        num(h.get("minus")), int(num(h.get("from"))))
    rows = _rows(fills)
    new, new_next, new_edge = page_walk(nxt, edge, rows)
    for f in new:
        if not perp_fill(f):
            continue   # спот — время двигает, в историю не идёт
        t = int(num(f.get("time")))
        first = min(first, t) if first > 0 else t
        c = num(f.get("closedPnl"))
        if c != 0:
            closes, wins = closes + 1, wins + (c > 0)
            plus, minus = (plus + c, minus) if c > 0 else (plus, minus - c)
    full = len(rows) >= HIST_PAGE
    return {"next": new_next, "edge": sorted(new_edge)[:HIST_PAGE], "closes": closes, "wins": wins,
            "plus": round(plus, 2), "minus": round(minus, 2), "from": first,
            "at": int(num(h.get("at"))) if full else now, "done": not full}


def profile_first(port: object, fills: object) -> int:
    """Первая фьючерсная сделка трейдера, мс (правило владельца 06.12.2026:
    «сколько дней счёту от первой фьючерсной сделки») — раньшее из двух:
    точка истории perpAllTime (portfolio), где итог фьючерсов впервые не
    ноль (история — около 60 точек на всю жизнь счёта: у старого счёта
    точность — до двух недель, позже настоящей), и самая ранняя фьючерсная
    из последних сделок (userFills; спот — «@…» и «…/…» — не в счёт): у
    трейдера, у которого сделок меньше 2000, — точно. Ничего — 0."""
    times = [num(f.get("time")) for f in perp_fills(fills) if num(f.get("time")) > 0]
    for r in port if isinstance(port, list) else ():
        if isinstance(r, list) and len(r) == 2 and r[0] == "perpAllTime" and isinstance(r[1], dict):
            h = r[1].get("pnlHistory")
            times += [num(x[0]) for x in (h if isinstance(h, list) else [])
                      if isinstance(x, list) and len(x) == 2 and num(x[1]) != 0 and num(x[0]) > 0][:1]
    return int(min(times, default=0))


def profile_orders(rows: object) -> list[list[Any]]:
    """Открытые ордера и стопы (frontendOpenOrders): [бумага, сторона,
    размер, цена, цена срабатывания, вид, только на закрытие]."""
    return [[_txt(o.get("coin")), "buy" if o.get("side") == "B" else "sell", num(o.get("sz")), num(o.get("limitPx")),
             num(o.get("triggerPx")), _txt(o.get("orderType"), 30), o.get("reduceOnly") is True]
            for o in _rows(rows)][:PROFILE_ROWS]


def hl_profile(hl: Callable[[dict[str, Any]], Any], wallet: str, now: int) -> dict[str, Any]:
    """Всё о трейдере с Hyperliquid (раз в сутки). Сбой запроса — наружу (повтор позже)."""
    q = {"user": wallet}
    perp = {dex or "main": profile_perp(hl({"type": "clearinghouseState", **q, **({"dex": dex} if dex else {})}))
            for dex in SCAN_DEXES}
    stake = hl({"type": "delegatorSummary", **q})
    spot = profile_spot(hl({"type": "spotClearinghouseState", **q}))
    port, fills = hl({"type": "portfolio", **q}), hl({"type": "userFills", **q})
    return {"at": now, "perp": perp, "spot": spot, "portfolio": profile_portfolio(port),
            "fills": profile_fills(fills), "first": profile_first(port, fills), "v": PROFILE_V,
            "orders": profile_orders(hl({"type": "frontendOpenOrders", **q})),
            "stake": {k: round(num(stake.get(k)), 4) for k in ("delegated", "undelegated", "totalPendingWithdrawal")}
            if isinstance(stake, dict) else {}}


def trader_card(r: list[float]) -> dict[str, Any]:
    """Всё о трейдере из отбора (core.trader_results за core.LEADER_DAYS) —
    для разворота во вкладке: первая и последняя сделка окна, суток с
    полными закрытиями, полностью закрытых позиций, ликвидаций, сумма плюсов
    и минусов $, позиций с пополнением в убытке, капитал на первой сделке
    окна $, ROI % (каждая сделка — от его капитала на неё), доля коротких позиций %, средний ход в его пользу %,
    наибольший убыток позиции % капитала, позиций с доливом в убыток, оборот
    в капиталах за сутки, коэффициент Шарпа (дневной) и дефлированный %."""
    known = r[16] > 0
    return {"first": int(r[4]), "days": int(r[5]), "entries": int(r[12]), "liq": int(r[6]),
            "plus": round(r[7], 2), "minus": round(r[8], 2), "deps": int(r[9]), "acct": round(r[10], 2),
            "roi": round(100 * r[22], 1),
            "last": int(r[13]), "short": round(100 * r[14] / r[12], 1) if r[12] > 0 else 0.0,
            "edge": round(100 * r[15] / r[16], 2) if known else 0.0, "worst": round(100 * r[17], 1),
            "down": int(r[18]), "turn": round(r[19] / core.LEADER_DAYS, 1),
            "sr": round(r[20], 3), "dsr": round(100 * r[21], 1) if r[21] >= 0 else None}


def scan_base(raw: object) -> dict[str, dict[str, str]]:
    """Позиции сохранённых с прошлого опроса из state.json: {кошелёк: {бумага:
    размер}}; порча (не те типы, размер не число или абсурд) — без неё."""
    out: dict[str, dict[str, str]] = {}
    for w, p in raw.items() if isinstance(raw, dict) else ():
        if not (isinstance(w, str) and isinstance(p, dict)):
            continue
        ok: dict[str, str] = {}
        for c, v in p.items():
            try:
                d = Decimal(v) if isinstance(c, str) and isinstance(v, str) else None
            except ArithmeticError:
                d = None
            if d is not None and d.is_finite() and d.copy_abs() <= DEC_MAX:
                ok[c] = str(d)
        out[w] = ok
    return out


def glob_switches(data_dir: str) -> list[str]:
    """«Старт»/«Стоп» счетов друзей: accounts/<id>/switch.json."""
    try:
        return sorted(os.path.join(e.path, "switch.json") for e in os.scandir(os.path.join(data_dir, "accounts"))
                      if e.is_dir(follow_symlinks=False) and ACCOUNT_ID.fullmatch(e.name))
    except OSError:
        return []


def mtimes(paths: list[str]) -> list[float]:
    return [os.path.getmtime(p) if os.path.exists(p) else 0.0 for p in paths]


def code_updated(me: list[str], stamp: list[float], tr: Trader | None) -> bool:
    """Код обновился (автодеплой) — True: выйти, systemd поднимет с новым."""
    if mtimes(me) == stamp:
        return False
    if tr is not None:
        tr.event("код обновился — перезапуск")
        tr.save()
    return True


def owner_trader(data_dir: str, sig: Signals, shared: Shared, friends: Accounts | None = None) -> Trader | None:
    """Свой счёт (ключ из окружения службы): трейдер или None — ключа нет или
    он не принят (ошибка — во вкладку). Тот же счёт OKX уже подключён как
    счёт друга — свой не запускаем (два трейдера на одном счёте)."""
    key, secret, pw = (os.environ.get(k, "") for k in ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"))
    os.makedirs(os.path.join(data_dir, "live"), exist_ok=True)
    if not (key and secret and pw):
        msg = "нет ключа OKX (OKX_API_KEY, OKX_API_SECRET, OKX_API_PASSPHRASE в /etc/whale-autotrade.env)"
        note_error(os.path.join(data_dir, "live"), msg, now_ms())
        print(f"[AUTO-LIVE] {msg}", flush=True)
        return None
    okx = Okx(key, secret, pw, os.environ.get("OKX_SIMULATED") == "1", shared=shared)
    del key, secret, pw
    tr = Trader(okx, sig, data_dir, hl=shared.hl)
    tr.hot, tr.hl_fresh, tr.last_trade = shared.hot, shared.hl_fresh, shared.last   # общие со счетами друзей
    tr.hl_after, tr.ws = shared.hl_after, shared.ws   # звонок WebSocket — один на все счета
    tr.snap = True   # снимки опроса трейдеров — во вкладку (свой счёт)
    try:
        base = okx.detect(os.environ.get("OKX_API_BASE", "") or str(tr.st.get("base") or ""))
        tr.st["base"] = base
        tr.event(f"ключ OKX принят: {base}")
        cfg = okx.config()
        lv_ = str(cfg.get("acctLv") or "?")
        modes = {"1": "Простой (Spot) — фьючерсы по API недоступны", "2": "Спот и фьючерсы",
                 "3": "Мультивалютная маржа", "4": "Портфельная маржа"}
        tr.event(f"счёт OKX: режим {lv_} — {modes.get(lv_, 'неизвестный')}; позиции: {cfg.get('posMode')}; "
                 f"уровень доступа: {cfg.get('level') or '?'}; права ключа: {cfg.get('perm') or '?'}")
        held = okx.positions()
        tr.event("открытые позиции на счёте: " + (", ".join(f"{p.get('instId')} ({p.get('instType', '?')})"
                                                            for p in held) or "нет"))
    except (OkxError, OSError) as e:
        tr.st["error"] = str(e)[:300]
        tr.event(f"ключ OKX не принят: {e}")
        tr.save()
        return None
    uid = str(cfg.get("uid") or "")
    if friends is not None:
        with friends._lock:
            if uid and uid in friends.uids.values():
                tr.st["error"] = "этот счёт OKX уже подключён как счёт друга — свой счёт не запущен (два трейдера на одном счёте)"
                tr.event(tr.st["error"])
                tr.save()
                return None
            friends.owner_uid = uid
    tr.st["uid"] = uid
    tr.event(f"старт ({'демо-счёт' if okx.simulated else 'РЕАЛЬНЫЙ счёт'})")
    return tr


BITGET_DIR = "bitget_elite"   # портфель элитного трейдера Bitget в каталоге модуля (свои live/ и switch.json)


def bitget_trader(data_dir: str, sig: Signals, shared: Shared, kept: Kept | None = None,
                  env: dict[str, str] | None = None, transport: Transport | None = None) -> Trader | None:
    """Портфель элитного трейдера Bitget (правила владельца 14–15.12.2026:
    параллельно со своим OKX, на Bitget — только копи-трейдинг): ключ — только
    из окружения службы (BITGET_ELITE_API_KEY, BITGET_ELITE_API_SECRET,
    BITGET_ELITE_API_PASSPHRASE в /etc/whale-autotrade.env). Ключа нет — None,
    без записи (Bitget не подключали). Не принят — ошибка во вкладку, None
    (служба пробует снова). Каталог — BITGET_DIR: свои позиции, сделки,
    «Старт»/«Стоп»; та же логика торговли и те же сохранённые."""
    e = env if env is not None else os.environ
    names = ("BITGET_ELITE_API_KEY", "BITGET_ELITE_API_SECRET", "BITGET_ELITE_API_PASSPHRASE")
    key, secret, pw = (e.get(k, "") for k in names)
    if not (key or secret or pw):
        return None
    home = os.path.join(data_dir, BITGET_DIR)
    os.makedirs(os.path.join(home, "live"), mode=0o700, exist_ok=True)
    if not (key and secret and pw):
        note_error(os.path.join(home, "live"), f"ключ Bitget неполный (нужны {', '.join(names)} в /etc/whale-autotrade.env)", now_ms())
        return None
    bg = Bitget(key, secret, pw, transport=transport)
    del key, secret, pw
    tr = Trader(bg, sig, home, hl=shared.hl)
    tr.hot, tr.hl_fresh, tr.last_trade, tr.kept = shared.hot, shared.hl_fresh, shared.last, kept
    tr.hl_after, tr.ws = shared.hl_after, shared.ws
    tr.st["venue"] = "Bitget"
    try:
        bg.detect()
        tr.instruments()
        cfg = bg.config()
        tr.event(f"ключ Bitget принят (портфель элитного трейдера); позиции: {cfg.get('posMode')}; "
                 f"права ключа: {cfg.get('perm') or '?'}; бумаг в каталоге: {len(tr.instr)}")
        if not cfg.get("ip"):
            tr.event("внимание: ключ Bitget без привязки к IP — привяжите его к IP сервера")
        if not cfg.get("trader"):
            tr.event("внимание: Bitget не считает счёт элитным трейдером — подписчики сделки бота не увидят")
    except (OkxError, OSError) as err:
        tr.st["error"] = str(err)[:300]
        tr.event(f"ключ Bitget не принят: {err}")
        tr.save()
        return None
    tr.st["error"] = ""
    tr.event("старт Bitget (портфель элитного трейдера, РЕАЛЬНЫЙ счёт)")
    return tr


class BitgetSlot:
    """Портфель Bitget в цикле службы: трейдер (None — ключа нет или не
    принят), время попытки ключа, сбои подряд и пауза после сбоя."""

    def __init__(self, tr: Trader | None, at: float) -> None:
        self.tr, self.at, self.fails, self.pause = tr, at, 0, 0.0


def write_beat(data_dir: str, friends: Accounts) -> None:
    """Сигнал жизни службы для API (service.json): жива ли и есть ли ключ
    хранилища — без них API ключ друга не принимает (не лежать ему открытым
    во входящем, пока службы нет)."""
    with contextlib.suppress(OSError):
        write_private(os.path.join(data_dir, "service.json"),
                      json.dumps({"at": now_ms(), "vault": friends.vault is not None}).encode())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Копирование трейдеров Hyperliquid — реальная торговля на OKX")
    ap.add_argument("--db", default=os.environ.get("WHALE_HL_DB_FILE", "hyperliquid.db"), help="база бота (только чтение)")
    ap.add_argument("--dir", default=os.environ.get("WT_AUTOTRADE_DIR")
                    or os.path.expanduser("~/WalletTracker/autotrade_data"), help="каталог модуля")
    a = ap.parse_args(argv)
    os.umask(0o077)  # состояние и журнал — только владельцу службы (позиции, капитал)
    live_dir = os.path.join(a.dir, "live")
    with contextlib.suppress(OSError):  # каталоги модуля — только владельцу (ставились 755 прежней установкой)
        os.chmod(a.dir, 0o700)
        os.chmod(live_dir, 0o700)
    with contextlib.suppress(OSError):  # каталог счетов друзей (API создавал его 755) — тоже
        os.chmod(os.path.join(a.dir, "accounts"), 0o700)
    # «Старт»/«Стоп» свой и друзей (прежняя запись — 644): только владельцу.
    for sw in [os.path.join(a.dir, "switch.json"), *glob_switches(a.dir)]:
        with contextlib.suppress(OSError):
            os.chmod(sw, 0o600)
    with contextlib.suppress(OSError):  # созданные до umask — тоже только владельцу
        for e in os.scandir(live_dir):
            if e.is_file(follow_symlinks=False):
                os.chmod(e.path, 0o600)
    # Общий бюджет Hyperliquid на сервер: служба — в первую очередь (файл
    # учёта — в каталоге модуля, его читают бот и API Wallet-Tracker).
    global hl_budget_path  # noqa: PLW0603 — путь один на процесс, известен только из аргументов
    hl_budget_path = os.path.join(a.dir, HL_BUDGET_FILE)
    # И публичных запросов OKX с адреса сервера: торговля — в первую очередь.
    okx_budget = core.okx_budget_path = os.path.join(a.dir, core.OKX_BUDGET_FILE)
    shared = Shared()   # Hyperliquid и публичный OKX — один запрос на все счета
    shared.last.load(os.path.join(a.dir, LAST_FILE))
    # Звонок «трейдер торговал» — WebSocket Hyperliquid в своём потоке (правило владельца 15.12.2026).
    ws = shared.ws = HlWatch(hl_ws_open)
    stop = threading.Event()
    threading.Thread(target=ws.run, args=(stop,), name="hl-ws", daemon=True).start()
    sig = Signals(a.db, background=True)   # один на все счета: отбор на сутки — общий, в своём потоке
    kept = Kept(a.dir)    # сохранённые трейдеры — одни на все счета
    friends = Accounts(a.dir, sig, vault_key(os.environ), os.environ.get("OKX_SIMULATED") == "1",
                       shared=shared, workers=ACCOUNT_WORKERS, kept=kept)
    tr = owner_trader(a.dir, sig, shared, friends)
    if tr is not None:
        tr.kept = kept
    # Портфель элитного трейдера Bitget — параллельно со своим OKX (ключа нет — нет).
    b = BitgetSlot(bitget_trader(a.dir, sig, shared, kept), time.time())
    if tr is None and b.tr is None and not friends.registry():
        time.sleep(300)  # служба перезапустится и попробует снова
        return 1
    # Свой ключ не принят, а друзья есть — служба ведёт их (их позиции не
    # бросаем), свой счёт пробует снова раз в ACCOUNT_NET_RETRY_SEC (чаще
    # нельзя, реже — сбой сети при старте оставил бы свои позиции без
    # присмотра на минуты).
    owner_at = time.time()
    # Код обновился — перезапуск службы.
    me = [os.path.abspath(__file__), core.__file__]
    stamp = mtimes(me)
    # Вход, начатый до перезапуска и не записанный, разберёт первая сверка шага
    # (resolve_entering; своя позиция без записи — find_own по метке ордера).
    jan = Janitor(a.dir)
    fails, pause_until = 0, 0.0

    def note(text: str) -> None:
        if tr is not None:
            tr.event(text)
        else:
            print(f"[AUTO-LIVE] {text}", flush=True)
    try:
        while True:
            now = time.time()
            # Признак жизни службы в общем учёте: пока он свежий, бот и API
            # оставляют ей резерв Hyperliquid (даже когда запросов нет).
            hl_take(hl_budget_path, 0, now_ms())
            core.okx_take(okx_budget, "")   # и в учёте OKX (пустой путь — без записи запроса)
            if tr is None and now - owner_at >= ACCOUNT_NET_RETRY_SEC:
                owner_at = now
                tr = owner_trader(a.dir, sig, shared, friends)
                if tr is not None:
                    tr.kept = kept
            if b.tr is None and now - b.at >= ACCOUNT_NET_RETRY_SEC:
                b.at = now
                b.tr = bitget_trader(a.dir, sig, shared, kept)
            tidy = jan.due(now)
            if tidy:
                try:
                    if jan.run(tr, now):
                        note(f"служба заняла больше {RSS_MAX_MB} МБ — перезапуск")
                        if tr is not None:
                            tr.save()
                        return 0
                except Exception as e:  # noqa: BLE001 — очистка не должна ронять торговлю
                    note(f"очистка: {e}")
            if tr is not None and now >= pause_until:
                try:
                    tr.step()
                    tr.st["error"] = ""
                    fails = 0
                except Exception as e:  # noqa: BLE001 — шаг не должен ронять службу: сбой — в журнал и пауза
                    fails += 1
                    tr.st["error"] = str(e)[:300]
                    tr.event(f"сбой: {e}")
                    with contextlib.suppress(OSError):
                        tr.save()
                    # Пауза — только своему счёту: счета друзей идут дальше.
                    pause_until = now + min(300, 5 * 2 ** min(fails, 6))
            bt = b.tr
            if bt is not None and now >= b.pause:
                try:
                    bt.step()
                    bt.st["error"] = ""
                    b.fails = 0
                    if tidy:
                        jan.tidy(bt, now)
                except Exception as e:  # noqa: BLE001 — Bitget не должен ронять службу: сбой — в журнал и пауза
                    b.fails += 1
                    bt.st["error"] = str(e)[:300]
                    bt.event(f"сбой: {e}")
                    with contextlib.suppress(OSError):
                        bt.save()
                    b.pause = now + min(300, 5 * 2 ** min(b.fails, 6))
            try:
                # Счета друзей — в пуле, цикл их не ждёт (свой счёт — каждые POLL_SEC при любом их числе).
                friends.refresh(time.time())
                friends.step(time.time(), functools.partial(jan.tidy, now=now, log_max=FRIEND_LOG_MAX_BYTES) if tidy else None)
                if tidy:
                    friends.purge(time.time())
            except Exception as e:  # noqa: BLE001 — счета друзей не должны ронять свой счёт
                note(f"счета друзей: {e}")
            write_beat(a.dir, friends)
            shared.last.save(os.path.join(a.dir, LAST_FILE))   # последние сделки трейдеров — во вкладку
            if code_updated(me, stamp, tr):
                return 0
            ws.nap(POLL_SEC)   # на связи — до звонка о сделке трейдера, не дольше POLL_SEC
    finally:
        # Выход (обновление кода, память): работа счетов друзей в пуле — дождаться
        # (ордер друга не обрывается на полпути), новую — не начинать.
        stop.set()
        friends.close()


if __name__ == "__main__":  # pragma: no cover — запуск службы из командной строки
    sys.exit(main())
