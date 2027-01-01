// © 2026 Wallet Tracker. Все права защищены — см. LICENSE.
#pragma once

#include <cstdint>
#include <string>

/*
 * Номер свежего блока BSC по WebSocket (подписка newHeads): основной цикл
 * main.cpp берёт его вместо запроса eth_blockNumber, пока узел жив. Нет
 * живого узла — wsHeadsOk() ложно, и бот спрашивает номер по HTTP.
 *
 * Узлы по умолчанию — в ws_heads_logic.h (DEFAULT_URLS);
 * WHALE_WS_URL=url1,url2 — свой список (только wss://), пусто — выключено.
 * Устройство — docs/ws-heads.md.
 */

void startWsBsc() noexcept;  // поток слежения; повторный вызов при живом потоке ничего не делает; сбой — в журнал, бот живёт
void stopWsBsc();   // остановить и дождаться потока (не дольше ~1 с); выход без неё (std::exit) тоже останавливает поток

bool wsHeadsOk() noexcept;         // узел подтверждён и свежий блок был не позже 15 с назад
int64_t wsHeadsLatest() noexcept;  // лучший принятый номер блока (0 — ещё не было)
std::string wsHeadsActiveLabel();  // сервер узла последней сессии, без пути («—» — ещё не было); нынешний — если wsHeadsOk()
std::string wsHeadsLastFailure();  // «узел: причина (N с назад)» — последний отказ; пусто — не было. Текст узла — экранировать для HTML
