---
name: bot-release
description: Выпуск изменений C++ бота WhaleScanner (*.cpp, *.h, build.sh, tests/*.cpp, tests/run.sh, tools/coverage.sh, tools/mutate.py, ws_heads и его проверки) — проверки как в CI (два компилятора с -Werror, ASan и UBSan, строгая сборка оплаты, clang-tidy, фаззинг, покрытие 100 %), коммит и пуш (автовыкат собирает и перезапускает бота). Использовать перед каждым коммитом, который трогает C++ код бота, и когда CI build-and-test или premium-* красный.
---

# Выпуск C++ бота — WhaleScanner

Пуш в `main` — автовыкат: сервер собирает бота в `whale_bot.new`, подменяет
и перезапускает `whalescanner`. Не собрался или не поднялся — откат, и этот
коммит больше не выкатывается: следующая правка выйдет только новым коммитом.

Оплата Премиума (`premium.cpp`, `premium_logic.h`, `safe_http.*`) — ещё и
навык `premium-payments`. Автоторговля (Python) — навык `autotrade-release`.

## Зависимости

g++ (C++20), clang и `libclang-rt-*-dev`, clang-tidy, llvm, `libcurl4-openssl-dev`,
`libsqlite3-dev`, `libboost-dev`. Нет заголовков curl — `apt-get install -y libcurl4-openssl-dev`
(в облачной сессии можно; на боевом сервере ничего не ставить — там только чтение).

## Проверки — как в CI

Из корня `WhaleScanner`:

```bash
# 1. Весь бот — двумя компиляторами, предупреждения — ошибки (CI: build-and-test)
for cxx in g++ clang++; do
  $cxx -std=c++20 -O1 -pthread -Wall -Wextra -Werror ./*.cpp -lcurl -lsqlite3 -o "$(mktemp -d)/whale_bot" || echo "ПРОВАЛ: $cxx"
done

# 2. Проверки без сети под ASan + UBSan — обоими компиляторами (несколько минут)
SANITIZE=1 bash tests/run.sh
CXX=clang++ SANITIZE=1 bash tests/run.sh

# 3. Трогали оплату, safe_http или ws_heads — полный набор (CI: premium-quality):
#    clang-tidy, фаззинг, покрытие 100 % (строки, ветвления, функции, области), миллион человек
FULL=1 FUZZ_SECONDS=60 bash tests/run.sh

# 4. Трогали ws_heads (номер блока по WebSocket, docs/ws-heads.md) — ещё вживую
#    (CI: ws-heads-debian). Нужен libcurl с WebSocket: в Debian 13 есть, в Ubuntu
#    24.04 нет — собрать свой (curl 8.14: ./configure --with-openssl) и указать:
CURL_CONFIG=/путь/curl-config SANITIZE=1 python3 tests/ws_heads_live_test.py
CURL_CONFIG=/путь/curl-config bash tools/coverage-ws-heads.sh
```

`tests/run.sh` сам строже всего собирает файлы оплаты (`-Wconversion`,
`-Wshadow`, `-Wold-style-cast`… и clang `-Weverything`) и в конце гоняет
тесты автоторговли — их провал тоже провал выпуска.

Мутации оплаты (`tools/mutate.py`, ~20–30 минут) и ws_heads
(`tools/mutate-ws-heads.py`) целиком — в CI (`premium-mutation`,
`ws-heads-mutation`). Локально — только свои строки:
`python3 tools/mutate.py -k <текст из строки>` (исходники не трогает:
собирает мутанта из копии во временном каталоге). Список — `--list`.

## Правила кода бота

- Новый `.cpp` подхватывается сам (`build.sh` и CI берут все `*.cpp` каталога).
  Файл, который не должен попасть в бота, — не в корень.
- Всё, что пришло извне (Telegram, обозреватели, RPC, базы), — проверять до
  использования, в журнал — только через `logSafe` (без управляющих знаков,
  до 300 байт).
- Запросы к чужим серверам — через `safe_http` (только https, свой предел
  размера и времени, без перенаправлений); его защиты не снимать.
- Тексты для людей — на 16 языках (`ru.cpp`, `translations.cpp`), не английский
  на месте перевода.
- Меню и диалогов в чате нет — всё в приложении; бот шлёт алерты, принимает
  оплату и отвечает владельцу на служебные команды.

## Коммит и пуш

```bash
git add <свои файлы>
git commit -m "<Модуль>: <что сделано>

<почему>

<подпись, как требует сессия>"
for i in 1 2 3 4; do git push -q -u origin <рабочая ветка> && git push -q origin HEAD:main && break; sleep $((2**i)); done
```

После пуша — CI (`gh api repos/vadymdota2-rgb/WhaleScanner/commits/<sha>/check-runs`,
логи — `…/actions/jobs/<id>/logs`), ждать в фоне. Красное — чинить причину,
не перезапускать вслепую; выживший мутант — слабый тест.
