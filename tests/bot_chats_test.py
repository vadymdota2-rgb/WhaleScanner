"""Бот пишет только в личные чаты (bash tests/run.sh).

Правило владельца 31.12.2026: «в комьюнити он тоже не будет писать и в
канал?». Бот — админ сообщества (проверяет подписку для бонуса) и видит там
каждое сообщение; отвечать туда он не должен. Каналы бот не слушает вовсе
(channel_post нет в allowed_updates). Проверка — по тексту main.cpp: в
разборе входящих сообщений answersChat(cid) стоит раньше любого ответа.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(name: str) -> str:
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


class BotChatsTest(unittest.TestCase):
    def test_group_messages_are_skipped_before_any_reply(self):
        src = read("main.cpp")
        start = src.index('const std::string cid=std::to_string(m["chat"]["id"].get<long>());')
        loop = src[start:src.index("int main() {")]
        guard = loop.index("if (!answersChat(cid)) continue;")
        for call in ("handleSuccessfulPayment(cid", "handleOwnerCommand(cid", "ensureUser(cid", "sendOpenApp(cid", "sendMsg(cid"):
            self.assertLess(guard, loop.index(call), call)

    def test_channels_are_not_listened_to(self):
        src = read("main.cpp")
        allowed = re.search(r"allowed_updates=([^\"&]+)", src).group(1)
        self.assertNotIn("channel_post", allowed)
        self.assertNotIn("my_chat_member", allowed)

    def test_rule_is_in_the_header(self):
        self.assertIn("inline bool answersChat(const std::string& chatId)", read("telegram.h"))
        self.assertIn("Правило владельца 31.12.2026", read("telegram.h"))


if __name__ == "__main__":
    unittest.main()
