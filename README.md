# Global Job Hunter Telegram Bot 🌍

A personal, role-agnostic Telegram bot that aggregates global and regional job postings on demand—without browser automation (no Playwright/Selenium).

It queries **12 sources** concurrently over HTTP/JSON APIs, filters by keywords, exclude words, and locations, deduplicates across sources, tracks previously seen jobs in SQLite (`is_new` & `first_seen_at`), and sends back a **summary + `.json` file** right in Telegram.

## Supported Sources

### Direct ATS & Corporate Career APIs
* **Workday (`workday`)** — direct queries to Workday's internal CXS JSON API (`POST /wday/cxs/<tenant>/<site>/jobs`) with pagination, relative date normalization, and URL auto-discovery (`/add_company workday <url>`).
* **Microsoft (`microsoft`)** — Microsoft Careers PCSX JSON search API (`apply.careers.microsoft.com/api/pcsx/search`).
* **Amazon / AWS (`amazon`)** — Amazon Jobs JSON API (`amazon.jobs/en/search.json`) with automatic country-code mapping.
* **Greenhouse (`greenhouse`)** — public Greenhouse Boards JSON API (`boards-api.greenhouse.io`).
* **Lever (`lever`)** — public Lever Postings JSON API (`api.lever.co`).
* **SmartRecruiters (`smartrecruiters`)** — public SmartRecruiters Postings API (`api.smartrecruiters.com`) with country-code filtering.
* **Ashby (`ashby`)** — public Ashby Job Board API (`api.ashbyhq.com`).

### Global & Remote Job Boards
* **Startup.jobs (`startup_jobs`)** — uses `curl_cffi` TLS impersonation with HTML parsing fallback.
* **Remotive (`remotive`)** — remote tech jobs API.
* **Arbeitnow (`arbeitnow`)** — European & remote job board API.
* **RemoteOK (`remoteok`)** — global remote jobs JSON feed.
* **Himalayas (`himalayas`)** — global remote jobs API.

---

## Project Structure

* [`bot.py`](bot.py) — Telegram bot (`python-telegram-bot`) with interactive preset editor, YAML upload/export, and JSON delivery.
* [`providers.py`](providers.py) — async connectors for all 12 sources + filtering & Workday URL validator.
* [`config.yaml`](config.yaml) — pre-populated company boards (Workday, Greenhouse, Lever, SmartRecruiters, Ashby) and search presets.
* [`config_manager.py`](config_manager.py) — YAML config manager (with backup/validation), cross-source deduplication, and SQLite seen-jobs tracker (`seen_jobs.db`).
* [`models.py`](models.py) — `JobItem` and `SearchPreset` dataclasses.
* [`cli_test.py`](cli_test.py) — standalone CLI script to test aggregation and generate JSON output without Telegram.

---

## Quick Start

### 1. Install dependencies
```powershell
git clone https://github.com/LaserPewPew/job-hunter-bot.git
cd job-hunter-bot
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure `.env`
1. Message `@BotFather` on Telegram → `/newbot` and copy your bot token.
2. Copy `.env.example` to `.env`:
   ```powershell
   copy .env.example .env
   ```
3. Set your token in `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=123456789:ABCDEF...
   ALLOWED_USER_IDS=
   ```
   *(Optional: send `/id` to the bot after starting it and put your numerical Telegram User ID into `ALLOWED_USER_IDS` to lock access to yourself.)*

### 3. Run the bot
```powershell
python bot.py
```

### Optional: Run from CLI without Telegram
```powershell
python cli_test.py --preset czechia_corps --out output.json
```

---

## Telegram Commands

### Search & Interactive Preset Editor
* `/start` or `/presets` — list all presets with **🚀 Run** and **✏️ Edit** inline buttons (plus **➕ New preset** and **📥 config.yaml**).
* `/edit <preset_name>` — open the interactive preset editor (keywords, exclude words, locations, source toggles, `remote_only`, `only_new`, clone, and delete).
* `/run <preset_name>` — run search using a saved preset (e.g. `/run czechia_corps` or `/run remote_worldwide`).
* `/search` — run a one-off ad-hoc search:
  ```text
  /search keywords="python, backend" exclude="senior, php" locations="remote, europe, prague" remote_only=true
  ```

### Bulk Editing via YAML File
* `/export_config` — download the current `config.yaml` in chat. Edit it in any editor and **upload the `.yaml` file back to the bot** to validate and apply changes (previous version is saved as `config.yaml.bak`).
* `/restore_config` — roll back `config.yaml` from `config.yaml.bak`.

### CLI-style Preset Commands
* `/set_preset` — create or update a preset in one message:
  ```text
  /set_preset qa_auto keywords="qa, automation, playwright" exclude="manual, intern" locations="remote, czech, europe" remote_only=false only_new=true
  ```
* `/del_preset <name>` — delete a preset.

### Managing Company Boards
* `/companies` — view all tracked companies across Workday, Greenhouse, Lever, SmartRecruiters, and Ashby.
* `/add_company workday <url> [Name]` — add a Workday board by URL with automatic CXS API verification (e.g. `/add_company workday https://redhat.wd5.myworkdayjobs.com/en-US/Jobs Red Hat`).
* `/add_company greenhouse|lever|smartrecruiters|ashby <slug>` — add a company slug.
* `/remove_company workday|greenhouse|... <name_or_slug>` — remove a company.

### Utilities
* `/clear_seen` — reset the SQLite seen-jobs history.
* `/cancel` — cancel the current text input prompt.
* `/id` — print your Telegram User ID.

---

## License

[MIT](LICENSE)
