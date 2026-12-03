# Global Job Hunter Telegram Bot 🌍

Персональный универсальный Telegram-бот для сбора вакансий со всего мира по запросу.
Никаких `.ru`-ресурсов: бот опрашивает напрямую **Workday (CXS JSON API)**, **Greenhouse**, **Lever**, **SmartRecruiters**, **Ashby**, **Startup.jobs**, **Remotive**, **Arbeitnow**, **RemoteOK** и **Himalayas**, фильтрует по ключевым словам, стоп-словам и локациям, помечает `is_new` / `first_seen_at`, убирает дубли между источниками и присылает в чат **сводку + готовый `.json`-файл**.

## Структура проекта

* [`bot.py`](bot.py) — Telegram-бот (на базе `aiogram 3`), команды, кнопки и выгрузка `.json` в чат.
* [`providers.py`](providers.py) — асинхронные коннекторы к Greenhouse, Lever, Startup.jobs, Remotive, Arbeitnow, RemoteOK и Himalayas + универсальный фильтр.
* [`config.yaml`](config.yaml) — предзаполненный список компаний для Greenhouse и Lever, а также универсальные пресеты поиска (редактируется как вручную, так и командами прямо из Telegram).
* [`config_manager.py`](config_manager.py) — чтение/сохранение `config.yaml` и локальная база `seen_jobs.db` (SQLite) для учёта уже просмотренных вакансий.
* [`models.py`](models.py) — модели данных `JobItem` и `SearchPreset`.
* [`cli_test.py`](cli_test.py) — скрипт для локальной проверки и выгрузки JSON из терминала без запуска Telegram.

---

## Быстрый старт (за 2 минуты)

### 1. Установите зависимости
```powershell
cd job-hunter-bot
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Создайте `.env` с токеном бота
1. Напишите в Telegram `@BotFather` -> `/newbot` и скопируйте токен.
2. Скопируйте `.env.example` в `.env`:
   ```powershell
   copy .env.example .env
   ```
3. Вставьте ваш токен в `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=123456789:ABCDEF...
   ALLOWED_USER_IDS=
   ```
   *(Необязательно: чтобы бот отвечал только вам, отправьте ему `/id` после запуска и впишите ваш числовой ID в `ALLOWED_USER_IDS`)*.

### 3. Запустите бота
```powershell
python bot.py
```

---

## Команды в Telegram

* `/start` или `/presets` — показать все пресеты с кнопками **🚀 запуска** и **✏️ интерактивной настройки** (плюс кнопки **➕ Новый пресет** и **📥 config.yaml**).
* `/edit <preset_name>` — открыть интерактивный редактор пресета (ключевые слова, стоп-слова, локации, чекбоксы источников, `remote_only`, `only_new`, дублирование и удаление).
* `/export_config` — скачать текущий `config.yaml` в чат. Чтобы применить правки, просто отправьте отредактированный `.yaml` файл обратно боту (предыдущая версия сохранится в `config.yaml.bak`).
* `/restore_config` — откатить `config.yaml` из последнего бэкапа.
* `/run <preset_name>` — запустить поиск по пресету (например, `/run czechia_corps` или `/run europe_reloc_or_remote`).
* `/search` — разовый поиск с любыми параметрами на лету:
  ```text
  /search keywords="python, backend" exclude="senior, php" locations="remote, europe, prague" remote_only=true
  ```
* `/set_preset` — создать новый или обновить существующий пресет прямо из чата (сохраняется в `config.yaml`):
  ```text
  /set_preset qa_auto keywords="qa, automation, playwright" exclude="manual, intern" locations="remote, czech, europe" remote_only=false only_new=true
  ```
* `/del_preset <name>` — удалить пресет.
* `/companies` — посмотреть текущий список компаний (**Workday**, **Greenhouse**, **Lever**, **SmartRecruiters**, **Ashby**).
* `/add_company workday <url> [Имя]` — добавить Workday-портал по ссылке с автоматической проверкой CXS API (например, `/add_company workday https://redhat.wd5.myworkdayjobs.com/en-US/Jobs Red Hat`).
* `/add_company greenhouse|lever|smartrecruiters|ashby <slug>` — добавить компанию в мониторинг.
* `/remove_company workday|greenhouse|... <имя_или_slug>` — удалить компанию из списка.
* `/clear_seen` — очистить SQLite-историю просмотренных вакансий.
