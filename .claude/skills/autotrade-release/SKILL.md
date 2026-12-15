---
name: autotrade-release
description: Выпуск изменений торгового модуля WhaleScanner (tools/autotrade_*.py, tests/autotrade_*_test.py, tools/mutate-autotrade.py, docs/autotrade-*.md, CI автоторговли) — все проверки как в CI, документация, коммит и пуш в ветку и main (автодеплой на сервер). Использовать перед каждым коммитом, который трогает автоторговлю, и когда CI автоторговли красный.
---

# Выпуск автоторговли — WhaleScanner

Модуль торгует реальными деньгами (OKX, портфель элитного трейдера Bitget).
Пуш в `main` — автодеплой на сервер: непроверенный код сразу торгует.
Поэтому коммит — только когда **все** проверки ниже зелёные.

Вкладка и API модуля — в репозитории Wallet-Tracker, у него свой навык
`autotrade-release` (`.claude/skills/autotrade-release/` там). Изменение,
задевшее оба репозитория, проходит оба навыка.

## Правила, которые не нарушать

- Ключи бирж и токены (OKX, Bitget, `API_KEY`, `CMC_API_KEY`, `BOT_TOKEN`) —
  никогда в репозитории, в выводе, в тестах. Ключи, вставленные в чат, не
  сохранять и не использовать. Ключи Bitget читаются только в `bitget_trader`.
- Чтобы проверить мутанта, **не править код службы**. Можно подменять функцию
  внутри процесса теста (monkeypatch) — файлы не трогать.
- **Не запускать** весь `tools/mutate-autotrade.py` локально: это CI (три
  параллельные части, `MUTATE_SHARD`). Один мутант — можно:
  `MUTATE_ONLY="часть имени" python3 tools/mutate-autotrade.py`.
- Тестовый файл запускается и как скрипт: блок `if __name__ == "__main__": unittest.main()`
  — последним в файле (это проверяет `autotrade_policy_test.py`). Тесты после
  него не запускаются, и мутанты выживают — так уже было (CI 13.12.2026).
- История не переписывается: без `rebase`, `amend`, `push --force`. Пулл-реквесты не создавать.
- В коммитах, комментариях и документах не упоминать модель ассистента.

## 1. Каждое правило владельца — в коде, тесте, мутанте и документе

Новое или изменённое правило владельца:
1. Код — с комментарием, откуда правило: `# правило владельца ДД.ММ.ГГГГ: «…»`.
2. Тест, который падает, если правило убрать.
3. Мутант в `tools/mutate-autotrade.py`, который это правило ломает, и тест его убивает.
   Исходный текст мутации — ровно один раз в своём файле, имя — без повторов.
4. Раздел в `docs/autotrade-how-it-works.md` (новый номер раздела) и, если
   меняется то, что видно на сервере, шаг в `docs/check-autotrade-server.md`.

## 2. Проверки — все, в этом порядке

Из корня `WhaleScanner`:

```bash
export PYTHONDONTWRITEBYTECODE=1
export COVERAGE_FILE="$(mktemp -d)/.coverage"   # данные покрытия — не в репозиторий
# Синтаксис без устаревших конструкций (CI: Python 3.10–3.13)
python3 -W error::SyntaxWarning -W error::DeprecationWarning -m py_compile tools/autotrade_live.py tools/autotrade_core.py

# Строгие типы
(cd tools && uv tool run mypy==1.11.2 --strict --python-version 3.10 autotrade_live.py autotrade_core.py)

# Анализатор
uv tool run ruff@0.15.8 check --target-version py310 \
  --select E,F,W,B,UP,SIM,PL,RUF,S,BLE,I \
  --ignore E501,PLR2004,RUF001,RUF002,RUF003,S310,S603,S607,PLR0911,PLR0912,PLR0913,PLR0915,PLR0917 \
  --per-file-ignores 'tests/*:PLC0415' --per-file-ignores 'tests/*:S311' \
  tools/autotrade_live.py tools/autotrade_core.py tools/mutate-autotrade.py tests/autotrade_*.py

# Каждый тест — как скрипт (так их запускает CI и мутационная проверка)
for t in tests/autotrade_*_test.py; do python3 "$t" >/dev/null 2>&1 || echo "ПАДАЕТ: $t"; done

# Покрытие строк и ветвлений — 100 %
uv tool run --python 3.12 --from coverage==7.6.1 coverage run --branch --include='*/tools/autotrade_*.py' \
  -m unittest discover -s tests -p 'autotrade_*_test.py'
uv tool run --python 3.12 --from coverage==7.6.1 coverage report -m --fail-under=100

# Списки мутантов: каждый текст — ровно один раз, имена без повторов
python3 -B .claude/skills/autotrade-release/scripts/check_mutants.py .   # ждём «bad 0 … dup []»
```

Новый мутант проверить, что он убит, — подменой в процессе теста, не правкой
файла службы. Например: импортировать модуль в коротком скрипте, заменить
функцию на испорченную и запустить нужный тест — он должен упасть.

## 3. Коммит и пуш

```bash
git add <только свои файлы>        # не git add -A вслепую
git commit -m "Автоторговля: <что сделано>

<почему: правило владельца и дата, если есть>

Co-Authored-By: <как требует сессия>"
for i in 1 2 3 4; do git push -q -u origin <рабочая ветка> && git push -q origin HEAD:main && break; sleep $((2**i)); done
```

Рабочую ветку и подпись коммита задаёт сессия. Пуш в `main` — это выпуск на сервер.

## 4. После пуша — CI до зелёного

Проверки CI на коммите: `gh api repos/vadymdota2-rgb/WhaleScanner/commits/<sha>/check-runs`
(лог задания: `gh api repos/vadymdota2-rgb/WhaleScanner/actions/jobs/<id>/logs`).

- Ждать в фоне (Bash `run_in_background` с циклом), не короткими опросами.
- `autotrade-mutation (0|1|2)` — строка `ВЫЖИЛА  <имя>` значит, что тест слабый
  или правило не проверено. Чинить тест (или код, если это настоящая ошибка),
  не удалять мутанта.
- `cancelled` по времени — посмотреть в логе, сколько мутантов успело пройти и
  были ли выжившие, а не перезапускать вслепую.
- Отчитаться владельцу: что красное, почему, что исправлено, итог по зелёному.
