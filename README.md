# WhaleScanner — бот Wallet Tracker

Telegram-бот приложения Wallet Tracker: следит за кошельками в блокчейнах,
шлёт алерты, принимает оплату Премиума. Меню, кнопок и диалогов в чате нет —
всё в приложении (репозиторий Wallet-Tracker); бот отвечает кнопкой
«Открыть приложение», рассылает алерты и отвечает владельцу на служебные
команды.

## Сборка и запуск

```
./build.sh                                  # все .cpp каталога → whale_bot
sudo systemctl restart whalescanner.service
```

На сервере это делает автовыкат: новый коммит в `main` — сборка и
перезапуск. Нужны g++ (C++20), libcurl, SQLite, Boost (заголовки).

## Проверки

```
bash tests/run.sh                  # без сети: несколько минут
SANITIZE=1 bash tests/run.sh       # под ASan и UBSan (так в CI)
CXX=clang++ SANITIZE=1 bash tests/run.sh
FULL=1 bash tests/run.sh           # ещё clang-tidy, фаззинг, покрытие 100 %, миллион человек
python3 tools/mutate.py            # мутационная проверка оплаты (~30 минут)
python3 tests/ws_heads_live_test.py   # номер блока по WebSocket вживую (нужен libcurl с WSS — Debian 13)
python3 tools/mutate-ws-heads.py   # мутации ws_heads (живая часть — тоже Debian 13)
```

CI (`.github/workflows/tests.yml`) гоняет всё это на каждый push: сборку
всего бота двумя компиляторами с предупреждениями-ошибками, проверки под
санитайзерами, clang-tidy, фаззинг, покрытие и мутации.

## Модули после ревизии

| Модуль | Спецификация |
|---|---|
| Оплата Премиума: звёзды Telegram и USD₮ в сети TON, выдача и окончание срока, ручная выдача `/grant` | [`docs/premium.md`](docs/premium.md) |
| Номер свежего блока BSC по WebSocket (`ws_heads`): узлы, проверки узла, переход на запасной | [`docs/ws-heads.md`](docs/ws-heads.md) |

Остальные файлы проходят ревизию по очереди, тем же порядком.

## Автокопирование китов (закрытое, только для владельца)

Реальная торговля на OKX — служба [`tools/autotrade_live.py`](tools/autotrade_live.py):
копирует трейдеров Hyperliquid, которых владелец сохранил во вкладке — из
кандидатов отбора (полгода истории, запас на опоздание копии, без «бомб» и
усреднения убытков, умение — дефлированный коэффициент Шарпа за вычетом
движения BTC) или вручную по адресу; забаненных кандидатов не показывает и
не опрашивает. Правила — [`tools/autotrade_core.py`](tools/autotrade_core.py).
База бота — только чтение. Бэктеста нет (удалён 06.12.2026).
Устройство — [`docs/autotrade-how-it-works.md`](docs/autotrade-how-it-works.md),
проверка на сервере — [`docs/check-autotrade-server.md`](docs/check-autotrade-server.md).

## Авторские права

Wallet Tracker, все права защищены — [`LICENSE`](LICENSE). Сторонний код —
под своими лицензиями, тексты — в [`LICENSES/`](LICENSES).
