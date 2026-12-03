import datetime
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import yaml

from models import DEFAULT_SOURCES, JobItem, SearchPreset

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / "config.yaml"
BACKUP_PATH = BASE_DIR / "config.yaml.bak"
DB_PATH = BASE_DIR / "seen_jobs.db"

SLUG_PROVIDERS = ("greenhouse", "lever", "smartrecruiters", "ashby")
ALL_COMPANY_PROVIDERS = ("workday",) + SLUG_PROVIDERS


def parse_workday_url(raw: str, custom_name: Optional[str] = None) -> Optional[Dict[str, str]]:
    """
    Parses a Workday board URL like:
      https://redhat.wd5.myworkdayjobs.com/en-US/Jobs
      https://pwc.wd3.myworkdayjobs.com/Global_Experienced_Careers
      redhat.wd5.myworkdayjobs.com/Jobs
      redhat.wd5.myworkdayjobs.com  (site will be empty for auto-discovery)
    """
    text = raw.strip()
    if not text.startswith(("http://", "https://")):
        text = "https://" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if "myworkdayjobs.com" not in host:
        return None
    tenant = host.split(".")[0]
    path_parts = [p for p in parsed.path.split("/") if p]

    site = ""
    # Strip optional locale prefix like en-US, cs-CZ, de-DE
    if path_parts and re.match(r"^[a-z]{2}-[A-Z]{2}$", path_parts[0]):
        path_parts = path_parts[1:]
    # Handle if someone pasted full /wday/cxs/<tenant>/<site>/jobs URL
    if len(path_parts) >= 4 and path_parts[0] == "wday" and path_parts[1] == "cxs":
        tenant = path_parts[2]
        site = path_parts[3]
    elif path_parts:
        site = path_parts[0]

    name = custom_name.strip() if custom_name else tenant.capitalize()
    return {
        "name": name,
        "host": host,
        "tenant": tenant,
        "site": site,
    }


def _normalize_dedup_key(company: str, title: str) -> Tuple[str, str]:
    c = re.sub(r"[^a-z0-9]+", "", (company or "").lower())
    t = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return c, t


def deduplicate_jobs(jobs: List[JobItem]) -> List[JobItem]:
    """
    Deduplicates cross-source jobs by normalized (company, title).
    Keeps the primary job (preferring direct ATS sources over aggregators)
    and records extra sources in `also_found_in`.
    """
    source_priority = {
        "workday": 0,
        "microsoft": 1,
        "amazon": 1,
        "greenhouse": 2,
        "lever": 3,
        "ashby": 4,
        "smartrecruiters": 5,
        "startup_jobs": 6,
        "arbeitnow": 7,
        "remotive": 8,
        "himalayas": 9,
        "remoteok": 10,
    }
    ordered = sorted(
        jobs,
        key=lambda j: (source_priority.get(j.source, 99), -(1 if j.description_snippet else 0)),
    )
    by_key: Dict[Tuple[str, str], JobItem] = {}
    by_url: Dict[str, JobItem] = {}
    result: List[JobItem] = []

    for job in ordered:
        url_key = (job.url or "").split("?")[0].rstrip("/").lower()
        key = _normalize_dedup_key(job.company, job.title)

        existing = None
        if url_key and url_key in by_url:
            existing = by_url[url_key]
        elif key[0] and key[1] and key in by_key:
            existing = by_key[key]

        if existing is not None:
            if job.source != existing.source and job.source not in existing.also_found_in:
                existing.also_found_in.append(job.source)
            if not existing.description_snippet and job.description_snippet:
                existing.description_snippet = job.description_snippet
            continue

        by_key[key] = job
        if url_key:
            by_url[url_key] = job
        result.append(job)

    return result


class ConfigManager:
    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self.backup_path = path.parent / f"{path.name}.bak"
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_jobs (
                    job_id TEXT PRIMARY KEY,
                    source TEXT,
                    company TEXT,
                    title TEXT,
                    url TEXT,
                    first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()

    def load(self) -> dict:
        if not self.path.exists():
            return {
                "default_preset": "default",
                "enabled_sources": list(DEFAULT_SOURCES),
                "companies": {p: [] for p in ALL_COMPANY_PROVIDERS},
                "presets": {},
            }
        with open(self.path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    def save(self, data: dict) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                data,
                f,
                allow_unicode=True,
                default_flow_style=False,
                sort_keys=False,
            )

    def get_companies(self) -> Dict[str, List[Any]]:
        data = self.load()
        companies = data.get("companies", {})
        return {
            "workday": list(companies.get("workday", [])),
            "greenhouse": list(companies.get("greenhouse", [])),
            "lever": list(companies.get("lever", [])),
            "smartrecruiters": list(companies.get("smartrecruiters", [])),
            "ashby": list(companies.get("ashby", [])),
        }

    def add_company(self, provider: str, slug: str) -> Tuple[bool, str]:
        provider = provider.lower().strip()
        # Preserve case for SmartRecruiters (e.g., ServiceNow, BoschGroup)
        clean_slug = slug.strip() if provider == "smartrecruiters" else slug.lower().strip()
        if provider not in SLUG_PROVIDERS:
            return (
                False,
                "Провайдер должен быть `workday`, `greenhouse`, `lever`, `smartrecruiters` или `ashby`.",
            )
        data = self.load()
        companies = data.setdefault("companies", {})
        board_list = companies.setdefault(provider, [])
        if any(x.lower() == clean_slug.lower() for x in board_list):
            return False, f"Компания `{clean_slug}` уже есть в списке `{provider}`."
        board_list.append(clean_slug)
        self.save(data)
        return True, f"Компания `{clean_slug}` добавлена в `{provider}`."

    def add_workday_company(self, entry: Dict[str, str]) -> Tuple[bool, str]:
        data = self.load()
        companies = data.setdefault("companies", {})
        wd_list = companies.setdefault("workday", [])
        for existing in wd_list:
            if (
                existing.get("host", "").lower() == entry["host"].lower()
                and existing.get("site", "").lower() == entry["site"].lower()
            ):
                return (
                    False,
                    f"Борд Workday `{entry['host']}/{entry['site']}` уже есть в списке ({existing.get('name')}).",
                )
        wd_list.append(entry)
        self.save(data)
        return (
            True,
            f"Workday-компания `{entry['name']}` ({entry['host']}/{entry['site']}) добавлена.",
        )

    def remove_company(self, provider: str, identifier: str) -> Tuple[bool, str]:
        provider = provider.lower().strip()
        ident_low = identifier.lower().strip()
        if provider not in ALL_COMPANY_PROVIDERS:
            return (
                False,
                "Провайдер должен быть `workday`, `greenhouse`, `lever`, `smartrecruiters` или `ashby`.",
            )
        data = self.load()
        companies = data.setdefault("companies", {})
        board_list = companies.setdefault(provider, [])

        if provider == "workday":
            for i, item in enumerate(board_list):
                if ident_low in (
                    str(item.get("name", "")).lower(),
                    str(item.get("tenant", "")).lower(),
                    str(item.get("host", "")).lower(),
                ):
                    removed = board_list.pop(i)
                    self.save(data)
                    return True, f"Workday-компания `{removed.get('name')}` удалена."
            return False, f"Workday-компания `{identifier}` не найдена."

        for i, slug in enumerate(board_list):
            if str(slug).lower() == ident_low:
                removed = board_list.pop(i)
                self.save(data)
                return True, f"Компания `{removed}` удалена из `{provider}`."
        return False, f"Компания `{identifier}` не найдена в списке `{provider}`."

    def get_presets(self) -> Dict[str, SearchPreset]:
        data = self.load()
        enabled_sources = data.get("enabled_sources", list(DEFAULT_SOURCES))
        raw_presets = data.get("presets", {})
        result: Dict[str, SearchPreset] = {}
        for name, cfg in raw_presets.items():
            result[name] = SearchPreset(
                name=name,
                keywords=list(cfg.get("keywords", [])),
                exclude=list(cfg.get("exclude", [])),
                locations=list(cfg.get("locations", [])),
                remote_only=bool(cfg.get("remote_only", False)),
                sources=list(cfg.get("sources", enabled_sources)),
                only_new=bool(cfg.get("only_new", False)),
            )
        return result

    def get_preset(self, name: Optional[str] = None) -> Optional[SearchPreset]:
        data = self.load()
        target = name or data.get("default_preset", "default")
        presets = self.get_presets()
        return presets.get(target)

    def save_preset(self, preset: SearchPreset) -> None:
        data = self.load()
        presets = data.setdefault("presets", {})
        presets[preset.name] = {
            "keywords": preset.keywords,
            "exclude": preset.exclude,
            "locations": preset.locations,
            "remote_only": preset.remote_only,
            "sources": preset.sources,
            "only_new": preset.only_new,
        }
        self.save(data)

    def delete_preset(self, name: str) -> bool:
        data = self.load()
        presets = data.get("presets", {})
        if name not in presets:
            return False
        del presets[name]
        self.save(data)
        return True

    def read_raw_yaml(self) -> str:
        if not self.path.exists():
            return ""
        return self.path.read_text(encoding="utf-8")

    def validate_and_import_yaml(self, raw_text: str) -> Tuple[bool, str]:
        """
        Validates uploaded YAML text, saves a backup of the current config.yaml,
        and writes the new config.yaml if valid.
        """
        try:
            parsed = yaml.safe_load(raw_text)
        except yaml.YAMLError as e:
            return False, f"Ошибка синтаксиса YAML:\n{e}"

        if not isinstance(parsed, dict):
            return False, "Корень config.yaml должен быть YAML-словарём (mapping)."

        if "presets" in parsed:
            if not isinstance(parsed["presets"], dict):
                return False, "Поле `presets` должно быть словарём."
            for pname, pcfg in parsed["presets"].items():
                if not isinstance(pcfg, dict):
                    return False, f"Пресет `{pname}` должен быть словарём параметров."
                for list_key in ("keywords", "exclude", "locations", "sources"):
                    if list_key in pcfg and pcfg[list_key] is not None and not isinstance(pcfg[list_key], list):
                        return False, f"В пресете `{pname}` поле `{list_key}` должно быть списком."

        if "companies" in parsed:
            if not isinstance(parsed["companies"], dict):
                return False, "Поле `companies` должно быть словарём."
            wd_list = parsed["companies"].get("workday", [])
            if wd_list is not None:
                if not isinstance(wd_list, list):
                    return False, "Поле `companies.workday` должно быть списком."
                for idx, item in enumerate(wd_list):
                    if not isinstance(item, dict) or not all(k in item for k in ("host", "tenant", "site")):
                        return (
                            False,
                            f"Элемент #{idx + 1} в `companies.workday` должен содержать поля `host`, `tenant` и `site`.",
                        )

        # Save backup of current config before overwriting
        if self.path.exists():
            self.backup_path.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")

        self.path.write_text(raw_text, encoding="utf-8")

        presets_cnt = len(parsed.get("presets") or {})
        comps = parsed.get("companies") or {}
        wd_cnt = len(comps.get("workday") or [])
        gh_cnt = len(comps.get("greenhouse") or [])
        lv_cnt = len(comps.get("lever") or [])
        sr_cnt = len(comps.get("smartrecruiters") or [])
        ab_cnt = len(comps.get("ashby") or [])

        return (
            True,
            f"Конфиг проверен и применён (предыдущий сохранён в config.yaml.bak).\n"
            f"• Пресетов: {presets_cnt}\n"
            f"• Компаний: Workday {wd_cnt}, Greenhouse {gh_cnt}, Lever {lv_cnt}, "
            f"SmartRecruiters {sr_cnt}, Ashby {ab_cnt}",
        )

    def restore_backup(self) -> Tuple[bool, str]:
        if not self.backup_path.exists():
            return False, "Файл бэкапа `config.yaml.bak` не найден."
        backup_text = self.backup_path.read_text(encoding="utf-8")
        try:
            parsed = yaml.safe_load(backup_text)
            if not isinstance(parsed, dict):
                return False, "Бэкап повреждён."
        except yaml.YAMLError as e:
            return False, f"Бэкап повреждён: {e}"
        self.path.write_text(backup_text, encoding="utf-8")
        return True, "Предыдущий `config.yaml` восстановлен из `config.yaml.bak`."

    def filter_and_mark_seen(
        self, jobs: List[JobItem], only_new: bool = False
    ) -> Tuple[List[JobItem], int]:
        """
        Annotates each job with `is_new` and `first_seen_at`, stores newly discovered
        jobs in SQLite, and returns (filtered_jobs, newly_discovered_count).
        """
        if not jobs:
            return [], 0

        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        existing_map: Dict[str, str] = {}

        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.cursor()
            # Chunk IN queries to stay safely below SQLite's 999 parameter limit
            job_ids = [j.id for j in jobs]
            for i in range(0, len(job_ids), 500):
                chunk = job_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cursor.execute(
                    f"SELECT job_id, first_seen_at FROM seen_jobs WHERE job_id IN ({placeholders})",
                    chunk,
                )
                for jid, seen_ts in cursor.fetchall():
                    existing_map[jid] = seen_ts

            new_jobs: List[JobItem] = []
            for j in jobs:
                if j.id in existing_map:
                    j.is_new = False
                    j.first_seen_at = existing_map[j.id]
                else:
                    j.is_new = True
                    j.first_seen_at = now_iso
                    new_jobs.append(j)
                    cursor.execute(
                        """
                        INSERT OR IGNORE INTO seen_jobs (job_id, source, company, title, url, first_seen_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (j.id, j.source, j.company, j.title, j.url, now_iso),
                    )
            conn.commit()

        if only_new:
            return new_jobs, len(new_jobs)
        return jobs, len(new_jobs)

    def clear_seen(self) -> int:
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM seen_jobs")
            count = cursor.fetchone()[0]
            cursor.execute("DELETE FROM seen_jobs")
            conn.commit()
            return count
