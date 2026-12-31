#pragma once

/*
 * Что осталось от бота в Telegram. Меню, кнопок и диалогов в чате больше
 * нет — всё это в приложении. Бот отвечает на любое сообщение в личном
 * чате кнопкой «Открыть приложение» (в группах и каналах молчит),
 * принимает оплату звёздами, рассылает алерты и отвечает владельцу на
 * служебные команды.
 */

#include <cstddef>
#include <cstdint>
#include <string>
#include "ru.h"

// Без Премиума приложение закрыто, а алерты в Telegram идут только с основного кошелька
// (порядок — основной, потом по дате добавления).
constexpr size_t FREE_ALERT_WALLETS = 1;

// Порог алерта новому человеку; дальше его меняют в приложении.
constexpr uint64_t DEFAULT_THRESHOLD_NANOS = 100ULL * 1000000000ULL;

// Полный адрес метода Bot API (WHALE_TG_API, по умолчанию api.telegram.org).
std::string tgApi(const std::string& method);

struct SendResult { bool ok; bool deadUser; int retryAfterSec; };

// Кнопка web_app («Открыть приложение») разрешена только в личном чате с
// ботом: в группе и канале (их номер начинается с «-») Telegram отклоняет
// всё сообщение с ошибкой BUTTON_TYPE_INVALID — и человек не получает ничего.
// Туда сообщение уходит без такой клавиатуры; остальные кнопки — как есть.
inline std::string markupForChat(const std::string& chatId, const std::string& markup) {
    if (!chatId.empty() && chatId[0] == '-' && markup.find("\"web_app\"") != std::string::npos) return "";
    return markup;
}
// Правило владельца 31.12.2026: «в комьюнити он тоже не будет писать и в
// канал?» — бот отвечает только в личном чате. Группы и каналы (номер с «-»):
// бот — админ сообщества (чтобы проверять подписку для бонуса) и потому видит
// там каждое сообщение; раньше на каждое отвечал «Открыть приложение» прямо в
// группу. Теперь такие сообщения пропускаются целиком — без ответа и без
// записи группы в пользователи.
inline bool answersChat(const std::string& chatId) {
    return !chatId.empty() && chatId[0] != '-';
}
SendResult sendMsg(const std::string& chatId, const std::string& text,
                   const std::string& reply_markup = "");

// Клавиатура из одной кнопки, открывающей приложение (WHALE_MINIAPP_URL).
// Пустая строка, если адрес приложения не задан. `go` — куда приложению
// открыться сразу («premium-intro»: экран Премиума, пришли за скидкой);
// `btn` — ключ подписи кнопки. Письмо про скидку должно вести к скидке, а
// не на главный экран, где её ещё надо искать.
std::string openAppKeyboard(Lang lang, const std::string& go = "", const char* btn = "menu_open_app");

std::string getUserLanguage(const std::string& chatId);
void ensureUser(const std::string& chatId, const std::string& tgLangCode = "");
void refreshWatchers();
