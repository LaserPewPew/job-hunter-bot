import asyncio
import datetime
import html
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from config_manager import deduplicate_jobs
from models import JobItem, SearchPreset

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html, application/xhtml+xml, */*",
}

WORKDAY_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/json",
    "Content-Type": "application/json",
}


def _clean_html(raw: str, max_len: int = 350) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    text = re.sub(r"<[^>]+>", " ", unescaped)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len] + ("..." if len(text) > max_len else "")


def _is_remote_text(text: str) -> bool:
    t = (text or "").lower()
    return any(
        w in t
        for w in (
            "remote",
            "anywhere",
            "worldwide",
            "global",
            "work from home",
            "wfh",
            "distributed",
            "home office",
        )
    )


def _parse_workday_date(posted_on: str) -> str:
    """Converts Workday relative strings ('Posted Today', 'Posted 8 Days Ago', 'Posted 30+ Days Ago') to YYYY-MM-DD."""
    today = datetime.date.today()
    text = (posted_on or "").strip().lower()
    if not text:
        return ""
    if "today" in text:
        return today.isoformat()
    if "yesterday" in text:
        return (today - datetime.timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)\+?\s+day", text)
    if m:
        days = int(m.group(1))
        return (today - datetime.timedelta(days=days)).isoformat()
    return posted_on


def _extract_workday_location(locations_text: str, external_path: str) -> str:
    """
    Workday often sets locationsText='2 Locations' for multi-location roles while
    embedding the primary city/office in externalPath (/job/Brno---Tech-Park-Brno/...).
    """
    loc = (locations_text or "").strip()
    path_loc = ""
    if external_path:
        m = re.match(r"^/job/([^/]+)/", external_path)
        if m:
            raw_slug = m.group(1)
            path_loc = re.sub(r"-{2,}", " - ", raw_slug).replace("-", " ").strip()
            path_loc = re.sub(r"\s+", " ", path_loc)

    if not loc or re.match(r"^\d+\s+locations?$", loc, re.IGNORECASE):
        if path_loc:
            return f"{path_loc} ({loc})" if loc else path_loc
        return loc or "Unknown"
    return loc


def _build_search_queries_for_enterprise(preset: SearchPreset, max_queries: int = 4) -> List[str]:
    """
    Chooses selective searchText queries for giant enterprise boards (Workday / SmartRecruiters)
    so we don't paginate through 5,000 global postings when the user wants Prague/Brno/Czechia or specific roles.
    """
    # Prefer specific location terms if provided (skipping very short/noisy tokens like 'eu' or 'uk')
    if preset.locations:
        selective_locs = []
        seen = set()
        for loc in preset.locations:
            tok = loc.strip()
            low = tok.lower()
            if len(low) < 3 or low in ("anywhere", "worldwide", "global", "emea", "europe"):
                continue
            if low not in seen:
                seen.add(low)
                selective_locs.append(tok)
        if selective_locs:
            return selective_locs[:max_queries]

    if preset.keywords:
        return [kw.strip() for kw in preset.keywords if kw.strip()][:max_queries]

    return [""]


async def validate_workday_board(entry: Dict[str, str]) -> Tuple[bool, Dict[str, str], int, str]:
    """
    Verifies a Workday board config and auto-discovers `site` if missing.
    Returns: (ok, resolved_entry, total_jobs, message)
    """
    host = entry["host"].lower().strip()
    tenant = entry["tenant"].lower().strip()
    candidate_sites = [entry["site"]] if entry.get("site") else []
    candidate_sites.extend(["External", "Careers", "Jobs", "External_Career", "SearchJobs"])

    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=10.0) as client:
        if not entry.get("site"):
            try:
                r = await client.get(f"https://{host}/")
                m = re.search(r"myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)", str(r.url))
                if m and m.group(1) not in candidate_sites:
                    candidate_sites.insert(0, m.group(1))
                for match in re.findall(r'siteId["\']?\s*[:=]\s*["\']([^"\']+)["\']', r.text):
                    if match not in candidate_sites:
                        candidate_sites.insert(0, match)
            except Exception:
                pass

        tried = []
        for site in candidate_sites:
            if not site or site in tried:
                continue
            tried.append(site)
            url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
            try:
                resp = await client.post(
                    url,
                    json={"appliedFacets": {}, "limit": 5, "offset": 0, "searchText": ""},
                    headers=WORKDAY_HEADERS,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    total = int(data.get("total", len(data.get("jobPostings", []))))
                    resolved = {
                        "name": entry.get("name") or tenant.capitalize(),
                        "host": host,
                        "tenant": tenant,
                        "site": site,
                    }
                    return True, resolved, total, f"OK ({total} вакансий)"
            except Exception:
                continue

    return False, entry, 0, f"Не удалось достучаться до Workday CXS API на {host} (проверены site: {', '.join(tried[:5])})."


async def fetch_workday_company(
    client: httpx.AsyncClient,
    board: Dict[str, str],
    search_queries: List[str],
    max_pages_per_query: int = 4,
) -> List[JobItem]:
    host = board.get("host", "").strip()
    tenant = board.get("tenant", "").strip()
    site = board.get("site", "").strip()
    company_name = board.get("name") or tenant.capitalize()
    if not (host and tenant and site):
        return []

    api_url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    public_base = f"https://{host}/en-US/{site}"
    seen_paths = set()
    results: List[JobItem] = []

    for query in search_queries:
        for page in range(max_pages_per_query):
            offset = page * 20
            payload = {
                "appliedFacets": {},
                "limit": 20,
                "offset": offset,
                "searchText": query,
            }
            try:
                resp = await client.post(
                    api_url,
                    json=payload,
                    headers=WORKDAY_HEADERS,
                    timeout=10.0,
                )
                if resp.status_code != 200:
                    break
                data = resp.json()
                postings = data.get("jobPostings") or []
                if not postings:
                    break

                for item in postings:
                    ext_path = item.get("externalPath") or ""
                    if not ext_path or ext_path in seen_paths:
                        continue
                    seen_paths.add(ext_path)

                    title = item.get("title") or ""
                    loc_text = _extract_workday_location(item.get("locationsText", ""), ext_path)
                    remote_type = item.get("remoteType") or ""
                    remote = (
                        remote_type.lower() == "remote"
                        or _is_remote_text(loc_text)
                        or _is_remote_text(title)
                    )
                    posted_raw = item.get("postedOn") or ""
                    pub_date = _parse_workday_date(posted_raw)
                    bullets = [str(b) for b in (item.get("bulletFields") or []) if b]
                    req_id = bullets[0] if bullets else ext_path.rsplit("_", 1)[-1]
                    tags = [t for t in [remote_type, posted_raw] if t]

                    full_url = f"{public_base}{ext_path}"
                    results.append(
                        JobItem(
                            id=f"wd_{tenant}_{req_id}",
                            source="workday",
                            company=company_name,
                            title=title,
                            location=loc_text,
                            remote=remote,
                            url=full_url,
                            published_at=pub_date,
                            tags=tags,
                            description_snippet=None,
                        )
                    )

                total = data.get("total")
                if len(postings) < 20 or (isinstance(total, int) and offset + 20 >= total):
                    break
            except Exception as e:
                logger.debug(f"Workday error for {company_name} (q={query}, offset={offset}): {e}")
                break

    return results


async def fetch_all_workday(
    client: httpx.AsyncClient,
    boards: List[Dict[str, str]],
    preset: SearchPreset,
) -> List[JobItem]:
    queries = _build_search_queries_for_enterprise(preset, max_queries=4)
    sem = asyncio.Semaphore(10)

    async def _bounded(board: Dict[str, str]) -> List[JobItem]:
        async with sem:
            return await fetch_workday_company(client, board, queries, max_pages_per_query=4)

    batches = await asyncio.gather(*[_bounded(b) for b in boards])
    return [job for batch in batches for job in batch]


_LOCATION_TO_COUNTRY_CODE = {
    "czech": "cz",
    "czechia": "cz",
    "prague": "cz",
    "praha": "cz",
    "brno": "cz",
    "ostrava": "cz",
    "germany": "de",
    "berlin": "de",
    "munich": "de",
    "netherlands": "nl",
    "amsterdam": "nl",
    "poland": "pl",
    "warsaw": "pl",
    "krakow": "pl",
    "austria": "at",
    "vienna": "at",
    "switzerland": "ch",
    "zurich": "ch",
    "uk": "gb",
    "london": "gb",
    "ireland": "ie",
    "dublin": "ie",
    "spain": "es",
    "france": "fr",
    "slovakia": "sk",
    "bratislava": "sk",
}


async def fetch_smartrecruiters_company(
    client: httpx.AsyncClient,
    slug: str,
    preset: SearchPreset,
) -> List[JobItem]:
    seen_ids = set()
    results: List[JobItem] = []

    country_codes: List[str] = []
    for loc in preset.locations:
        cc = _LOCATION_TO_COUNTRY_CODE.get(loc.strip().lower())
        if cc and cc not in country_codes:
            country_codes.append(cc)

    param_sets: List[Dict[str, Any]] = []
    if country_codes:
        for cc in country_codes[:4]:
            param_sets.append({"country": cc})
    elif preset.keywords:
        for kw in preset.keywords[:3]:
            param_sets.append({"q": kw.strip()})
    else:
        param_sets.append({})

    for base_params in param_sets:
        for page in range(2):
            offset = page * 100
            params = {**base_params, "limit": 100, "offset": offset}
            url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
            try:
                resp = await client.get(url, params=params, timeout=12.0)
                if resp.status_code != 200:
                    break
                data = resp.json()
                content = data.get("content") or []
                if not content:
                    break

                for item in content:
                    pid = str(item.get("id") or "")
                    if not pid or pid in seen_ids:
                        continue
                    seen_ids.add(pid)

                    title = item.get("name") or ""
                    comp_name = (item.get("company") or {}).get("name") or slug
                    loc_obj = item.get("location") or {}
                    country_code = (loc_obj.get("country") or "").upper()
                    loc_str = loc_obj.get("fullLocation") or ", ".join(
                        p for p in [loc_obj.get("city"), country_code] if p
                    ) or "Unknown"
                    if country_code == "CZ" and "czech" not in loc_str.lower():
                        loc_str = f"{loc_str} (Czechia)"
                    remote = bool(loc_obj.get("remote")) or _is_remote_text(loc_str) or _is_remote_text(title)
                    dept = (item.get("department") or {}).get("label") or (item.get("function") or {}).get("label")
                    emp_type = (item.get("typeOfEmployment") or {}).get("label")
                    tags = [t for t in [dept, emp_type, "Hybrid" if loc_obj.get("hybrid") else None] if t]
                    pub_date = (item.get("releasedDate") or "")[:10]

                    results.append(
                        JobItem(
                            id=f"sr_{slug.lower()}_{pid}",
                            source="smartrecruiters",
                            company=comp_name,
                            title=title,
                            location=loc_str,
                            remote=remote,
                            url=f"https://jobs.smartrecruiters.com/{slug}/{pid}",
                            published_at=pub_date,
                            tags=tags,
                            department=dept,
                            description_snippet=None,
                        )
                    )

                total_found = data.get("totalFound", 0)
                if len(content) < 100 or offset + 100 >= total_found:
                    break
            except Exception as e:
                logger.debug(f"SmartRecruiters error for {slug}: {e}")
                break

    return results


async def fetch_all_smartrecruiters(
    client: httpx.AsyncClient,
    companies: List[str],
    preset: SearchPreset,
) -> List[JobItem]:
    sem = asyncio.Semaphore(6)

    async def _bounded(slug: str) -> List[JobItem]:
        async with sem:
            return await fetch_smartrecruiters_company(client, slug, preset)

    batches = await asyncio.gather(*[_bounded(c) for c in companies])
    return [job for batch in batches for job in batch]


async def fetch_ashby_company(
    client: httpx.AsyncClient, company: str
) -> List[JobItem]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{company}"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        jobs_raw = resp.json().get("jobs", [])
        results: List[JobItem] = []
        for item in jobs_raw:
            title = item.get("title", "")
            locs = []
            if item.get("location"):
                locs.append(item["location"])
            postal = (item.get("address") or {}).get("postalAddress") or {}
            if postal.get("addressCountry") and postal["addressCountry"] not in " ".join(locs):
                locs.append(postal["addressCountry"])
            for sec in item.get("secondaryLocations") or []:
                sec_loc = sec.get("location")
                if sec_loc and sec_loc not in locs:
                    locs.append(sec_loc)
            loc_str = ", ".join(locs) if locs else "Unknown"

            workplace = item.get("workplaceType") or ""
            remote = (
                bool(item.get("isRemote"))
                or workplace.lower() == "remote"
                or _is_remote_text(loc_str)
                or _is_remote_text(title)
            )
            dept = item.get("department") or item.get("team")
            emp_type = item.get("employmentType")
            tags = [t for t in [dept, workplace, emp_type] if t]
            desc = item.get("descriptionPlain") or item.get("descriptionHtml") or ""
            pub_date = (item.get("publishedAt") or "")[:10]

            results.append(
                JobItem(
                    id=f"ashby_{company}_{item.get('id')}",
                    source="ashby",
                    company=company.capitalize(),
                    title=title,
                    location=loc_str,
                    remote=remote,
                    url=item.get("jobUrl") or item.get("applyUrl", ""),
                    published_at=pub_date,
                    tags=tags,
                    department=dept,
                    description_snippet=_clean_html(desc, 350),
                )
            )
        return results
    except Exception as e:
        logger.debug(f"Ashby error for {company}: {e}")
        return []


async def fetch_all_ashby(
    client: httpx.AsyncClient, companies: List[str]
) -> List[JobItem]:
    sem = asyncio.Semaphore(8)

    async def _bounded(c: str) -> List[JobItem]:
        async with sem:
            return await fetch_ashby_company(client, c)

    batches = await asyncio.gather(*[_bounded(c) for c in companies])
    return [job for batch in batches for job in batch]


async def fetch_greenhouse_company(
    client: httpx.AsyncClient, company: str
) -> List[JobItem]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{company}/jobs?content=true"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        data = resp.json()
        jobs_raw = data.get("jobs", [])
        results: List[JobItem] = []
        for item in jobs_raw:
            title = item.get("title", "")
            loc = (item.get("location") or {}).get("name", "Unknown")
            depts = [d.get("name", "") for d in item.get("departments", []) if d.get("name")]
            dept_str = ", ".join(depts) if depts else None
            content_raw = item.get("content", "")
            snippet = _clean_html(content_raw, 350)
            remote = _is_remote_text(loc) or _is_remote_text(title)
            updated = item.get("updated_at", "")[:10]
            job_id = f"gh_{company}_{item.get('id')}"
            results.append(
                JobItem(
                    id=job_id,
                    source="greenhouse",
                    company=company.capitalize(),
                    title=title,
                    location=loc,
                    remote=remote,
                    url=item.get("absolute_url", ""),
                    published_at=updated,
                    tags=depts,
                    department=dept_str,
                    description_snippet=snippet,
                )
            )
        return results
    except Exception as e:
        logger.debug(f"Greenhouse error for {company}: {e}")
        return []


async def fetch_all_greenhouse(
    client: httpx.AsyncClient, companies: List[str]
) -> List[JobItem]:
    sem = asyncio.Semaphore(10)

    async def _bounded(c: str) -> List[JobItem]:
        async with sem:
            return await fetch_greenhouse_company(client, c)

    batches = await asyncio.gather(*[_bounded(c) for c in companies])
    return [job for batch in batches for job in batch]


async def fetch_lever_company(
    client: httpx.AsyncClient, company: str
) -> List[JobItem]:
    url = f"https://api.lever.co/v0/postings/{company}?mode=json"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        data = resp.json()
        if not isinstance(data, list):
            return []
        results: List[JobItem] = []
        for item in data:
            title = item.get("text", "")
            cats = item.get("categories") or {}
            loc = cats.get("location") or "Unknown"
            all_locs = cats.get("allLocations") or []
            if all_locs and len(all_locs) > 1:
                loc = ", ".join(all_locs[:4])
            dept = cats.get("department") or cats.get("team")
            commitment = cats.get("commitment")
            workplace = item.get("workplaceType", "")
            remote = (
                workplace.lower() == "remote"
                or _is_remote_text(loc)
                or _is_remote_text(title)
            )
            created_ms = item.get("createdAt")
            pub_date = ""
            if isinstance(created_ms, (int, float)):
                pub_date = datetime.datetime.fromtimestamp(
                    created_ms / 1000.0, tz=datetime.timezone.utc
                ).strftime("%Y-%m-%d")
            desc_plain = item.get("descriptionPlain", "") or item.get("description", "")
            snippet = _clean_html(desc_plain, 350)
            tags = [t for t in [dept, commitment, workplace] if t]
            results.append(
                JobItem(
                    id=f"lever_{company}_{item.get('id')}",
                    source="lever",
                    company=company.capitalize(),
                    title=title,
                    location=loc,
                    remote=remote,
                    url=item.get("hostedUrl", ""),
                    published_at=pub_date,
                    tags=tags,
                    department=dept,
                    description_snippet=snippet,
                )
            )
        return results
    except Exception as e:
        logger.debug(f"Lever error for {company}: {e}")
        return []


async def fetch_all_lever(
    client: httpx.AsyncClient, companies: List[str]
) -> List[JobItem]:
    sem = asyncio.Semaphore(8)

    async def _bounded(c: str) -> List[JobItem]:
        async with sem:
            return await fetch_lever_company(client, c)

    batches = await asyncio.gather(*[_bounded(c) for c in companies])
    return [job for batch in batches for job in batch]


async def fetch_startup_jobs(
    client: httpx.AsyncClient, keywords: List[str]
) -> List[JobItem]:
    results: List[JobItem] = []
    query = " ".join(keywords[:2]) if keywords else ""
    target_url = f"https://startup.jobs/?q={query}" if query else "https://startup.jobs/"

    html_text = ""
    try:
        from curl_cffi.requests import AsyncSession

        async with AsyncSession(impersonate="chrome") as s:
            r = await s.get(target_url, timeout=12)
            if r.status_code == 200:
                html_text = r.text
    except Exception as e:
        logger.debug(f"startup.jobs curl_cffi attempt failed: {e}")

    if not html_text:
        try:
            r = await client.get(target_url, timeout=10.0)
            if r.status_code == 200:
                html_text = r.text
        except Exception:
            pass

    if not html_text:
        return results

    try:
        soup = BeautifulSoup(html_text, "html.parser")
        seen_urls = set()
        for a_tag in soup.select("a[href^='/']"):
            href = a_tag.get("href", "")
            if not re.search(r"-\d{4,}$", href):
                continue
            full_url = f"https://startup.jobs{href}"
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            title = a_tag.get_text(strip=True)
            if not title or len(title) < 3:
                continue

            card = a_tag.find_parent(["div", "article", "li"])
            company = "Startup.jobs"
            location = "Global / Remote"
            if card:
                card_text = card.get_text(" | ", strip=True)
                parts = [p.strip() for p in card_text.split("|") if p.strip()]
                if len(parts) >= 2 and parts[0] == title:
                    company = parts[1]
                if len(parts) >= 3:
                    location = parts[-1]

            job_id = f"startupjobs_{href.strip('/')}"
            results.append(
                JobItem(
                    id=job_id,
                    source="startup_jobs",
                    company=company,
                    title=title,
                    location=location,
                    remote=_is_remote_text(location) or _is_remote_text(title),
                    url=full_url,
                    published_at=datetime.date.today().isoformat(),
                    tags=["startup"],
                )
            )
    except Exception as e:
        logger.debug(f"startup.jobs parse error: {e}")

    return results


async def fetch_remotive(client: httpx.AsyncClient) -> List[JobItem]:
    url = "https://remotive.com/api/remote-jobs?limit=150"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        jobs = resp.json().get("jobs", [])
        results: List[JobItem] = []
        for j in jobs:
            loc = j.get("candidate_required_location", "Worldwide")
            results.append(
                JobItem(
                    id=f"remotive_{j.get('id')}",
                    source="remotive",
                    company=j.get("company_name", "Unknown"),
                    title=j.get("title", ""),
                    location=loc,
                    remote=True,
                    url=j.get("url", ""),
                    published_at=(j.get("publication_date") or "")[:10],
                    tags=j.get("tags", [])[:6],
                    department=j.get("category"),
                    description_snippet=_clean_html(j.get("description", ""), 350),
                )
            )
        return results
    except Exception as e:
        logger.debug(f"Remotive error: {e}")
        return []


async def fetch_arbeitnow(client: httpx.AsyncClient) -> List[JobItem]:
    url = "https://www.arbeitnow.com/api/job-board-api"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        jobs = resp.json().get("data", [])
        results: List[JobItem] = []
        for j in jobs:
            created_at = j.get("created_at")
            pub_date = ""
            if isinstance(created_at, (int, float)):
                pub_date = datetime.datetime.fromtimestamp(
                    created_at, tz=datetime.timezone.utc
                ).strftime("%Y-%m-%d")
            loc = j.get("location", "Europe")
            remote = bool(j.get("remote", False)) or _is_remote_text(loc)
            results.append(
                JobItem(
                    id=f"arbeitnow_{j.get('slug')}",
                    source="arbeitnow",
                    company=j.get("company_name", "Unknown"),
                    title=j.get("title", ""),
                    location=loc,
                    remote=remote,
                    url=j.get("url", ""),
                    published_at=pub_date,
                    tags=j.get("tags", [])[:6],
                    description_snippet=_clean_html(j.get("description", ""), 350),
                )
            )
        return results
    except Exception as e:
        logger.debug(f"Arbeitnow error: {e}")
        return []


async def fetch_remoteok(client: httpx.AsyncClient) -> List[JobItem]:
    url = "https://remoteok.com/api"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        data = resp.json()
        if not isinstance(data, list):
            return []
        results: List[JobItem] = []
        for j in data[1:]:
            if not isinstance(j, dict) or not (j.get("position") or j.get("title")):
                continue
            loc = j.get("location") or "Remote / Worldwide"
            results.append(
                JobItem(
                    id=f"remoteok_{j.get('id')}",
                    source="remoteok",
                    company=j.get("company", "Unknown"),
                    title=j.get("position", "") or j.get("title", ""),
                    location=loc,
                    remote=True,
                    url=j.get("url", ""),
                    published_at=(j.get("date") or "")[:10],
                    tags=j.get("tags", [])[:6],
                    description_snippet=_clean_html(j.get("description", ""), 350),
                )
            )
        return results
    except Exception as e:
        logger.debug(f"RemoteOK error: {e}")
        return []


async def fetch_himalayas(client: httpx.AsyncClient) -> List[JobItem]:
    url = "https://himalayas.app/jobs/api?limit=100"
    try:
        resp = await client.get(url, timeout=12.0)
        if resp.status_code != 200:
            return []
        jobs = resp.json().get("jobs", [])
        results: List[JobItem] = []
        for j in jobs:
            locs = j.get("locationRestrictions") or []
            loc_str = ", ".join(locs) if locs else "Worldwide Remote"
            pub_ts = j.get("pubDate")
            pub_date = ""
            if isinstance(pub_ts, (int, float)):
                pub_date = datetime.datetime.fromtimestamp(
                    pub_ts, tz=datetime.timezone.utc
                ).strftime("%Y-%m-%d")
            results.append(
                JobItem(
                    id=f"himalayas_{j.get('guid') or j.get('title')}",
                    source="himalayas",
                    company=j.get("companyName", "Unknown"),
                    title=j.get("title", ""),
                    location=loc_str,
                    remote=True,
                    url=j.get("applicationLink") or j.get("guid", ""),
                    published_at=pub_date,
                    tags=(j.get("categories") or [])[:6],
                    description_snippet=_clean_html(j.get("excerpt") or j.get("description", ""), 350),
                )
            )
        return results
    except Exception as e:
        logger.debug(f"Himalayas error: {e}")
        return []


def matches_preset(job: JobItem, preset: SearchPreset) -> bool:
    searchable_title_tags = " ".join(
        [
            job.title,
            job.company,
            job.department or "",
            " ".join(job.tags),
        ]
    ).lower()
    full_searchable = (
        searchable_title_tags + " " + (job.description_snippet or "").lower()
    )
    # Include title so Workday roles with "(Czech Republic)" in title match cleanly
    loc_text = f"{job.location} {job.title} {'remote' if job.remote else ''}".lower()

    # 1. Remote only check
    if preset.remote_only and not job.remote and not _is_remote_text(loc_text):
        return False

    # 2. Exclude stop-words check
    for ex in preset.exclude:
        ex_low = ex.lower().strip()
        if not ex_low:
            continue
        if ex_low in searchable_title_tags or ex_low in job.location.lower():
            return False

    # 3. Keywords check (at least one keyword must match if provided)
    if preset.keywords:
        matched_kw = False
        for kw in preset.keywords:
            kw_low = kw.lower().strip()
            if not kw_low:
                continue
            if kw_low in full_searchable:
                matched_kw = True
                break
        if not matched_kw:
            return False

    # 4. Locations check (at least one location token must match if provided)
    if preset.locations:
        matched_loc = False
        for loc_kw in preset.locations:
            loc_low = loc_kw.lower().strip()
            if not loc_low:
                continue
            if loc_low in loc_text or (loc_low == "remote" and job.remote):
                matched_loc = True
                break
        if not matched_loc:
            return False

    return True


_LOCATION_TO_ISO3 = {
    "czech": "CZE",
    "czechia": "CZE",
    "prague": "CZE",
    "praha": "CZE",
    "brno": "CZE",
    "germany": "DEU",
    "berlin": "DEU",
    "munich": "DEU",
    "netherlands": "NLD",
    "amsterdam": "NLD",
    "poland": "POL",
    "warsaw": "POL",
    "austria": "AUT",
    "vienna": "AUT",
    "switzerland": "CHE",
    "uk": "GBR",
    "london": "GBR",
    "ireland": "IRL",
    "dublin": "IRL",
    "spain": "ESP",
    "france": "FRA",
    "slovakia": "SVK",
}


async def fetch_microsoft(
    client: httpx.AsyncClient, preset: SearchPreset
) -> List[JobItem]:
    """Fetches jobs from Microsoft's PCSX (Eightfold) public JSON search API."""
    queries = _build_search_queries_for_enterprise(preset, max_queries=3)
    seen_ids = set()
    results: List[JobItem] = []

    for q in queries:
        for page in range(4):
            start = page * 10
            params = {
                "domain": "microsoft.com",
                "query": q,
                "start": start,
                "sort_by": "timestamp",
            }
            try:
                resp = await client.get(
                    "https://apply.careers.microsoft.com/api/pcsx/search",
                    params=params,
                    timeout=12.0,
                )
                if resp.status_code != 200:
                    break
                data = (resp.json() or {}).get("data") or {}
                positions = data.get("positions") or []
                if not positions:
                    break

                for pos in positions:
                    pid = str(pos.get("id") or "")
                    if not pid or pid in seen_ids:
                        continue
                    seen_ids.add(pid)

                    title = pos.get("name") or ""
                    locs = pos.get("locations") or pos.get("standardizedLocations") or []
                    loc_str = ", ".join(locs[:3]) if locs else "Unknown"
                    work_opt = pos.get("workLocationOption") or ""
                    remote = (
                        work_opt.lower() == "remote"
                        or _is_remote_text(loc_str)
                        or _is_remote_text(title)
                    )
                    posted_ts = pos.get("postedTs") or pos.get("creationTs")
                    pub_date = ""
                    if isinstance(posted_ts, (int, float)):
                        pub_date = datetime.datetime.fromtimestamp(
                            posted_ts, tz=datetime.timezone.utc
                        ).strftime("%Y-%m-%d")
                    dept = pos.get("department")
                    tags = [t for t in [dept, work_opt] if t]
                    pos_url = pos.get("positionUrl") or f"/careers/job/{pid}"
                    full_url = (
                        pos_url
                        if pos_url.startswith("http")
                        else f"https://apply.careers.microsoft.com{pos_url}"
                    )

                    results.append(
                        JobItem(
                            id=f"msft_{pid}",
                            source="microsoft",
                            company="Microsoft",
                            title=title,
                            location=loc_str,
                            remote=remote,
                            url=full_url,
                            published_at=pub_date,
                            tags=tags,
                            department=dept,
                            description_snippet=None,
                        )
                    )

                total = data.get("count", 0)
                if len(positions) < 10 or start + 10 >= total:
                    break
            except Exception as e:
                logger.debug(f"Microsoft API error (q={q}, start={start}): {e}")
                break

    return results


async def fetch_amazon(
    client: httpx.AsyncClient, preset: SearchPreset
) -> List[JobItem]:
    """Fetches jobs from Amazon's public search.json endpoint."""
    seen_ids = set()
    results: List[JobItem] = []

    iso3_codes: List[str] = []
    for loc in preset.locations:
        c3 = _LOCATION_TO_ISO3.get(loc.strip().lower())
        if c3 and c3 not in iso3_codes:
            iso3_codes.append(c3)

    param_sets: List[Dict[str, Any]] = []
    if iso3_codes:
        for c3 in iso3_codes[:3]:
            param_sets.append({"normalized_country_code[]": c3})
    elif preset.keywords:
        for kw in preset.keywords[:2]:
            param_sets.append({"base_query": kw.strip()})
    else:
        param_sets.append({})

    for base_params in param_sets:
        for page in range(3):
            offset = page * 50
            params = {**base_params, "result_limit": 50, "offset": offset, "sort": "recent"}
            try:
                resp = await client.get(
                    "https://www.amazon.jobs/en/search.json",
                    params=params,
                    timeout=12.0,
                )
                if resp.status_code != 200:
                    break
                data = resp.json() or {}
                jobs = data.get("jobs") or []
                if not jobs:
                    break

                for j in jobs:
                    jid = str(j.get("id_icims") or j.get("id") or "")
                    if not jid or jid in seen_ids:
                        continue
                    seen_ids.add(jid)

                    title = j.get("title") or ""
                    loc_str = j.get("normalized_location") or j.get("location") or "Unknown"
                    if j.get("country_code") == "CZE" and "czech" not in loc_str.lower():
                        loc_str = f"{loc_str} (Czechia)"
                    remote = _is_remote_text(loc_str) or _is_remote_text(title)
                    posted_raw = j.get("posted_date") or ""
                    pub_date = posted_raw
                    try:
                        cleaned_dt = re.sub(r"\s+", " ", posted_raw.strip())
                        pub_date = datetime.datetime.strptime(
                            cleaned_dt, "%B %d, %Y"
                        ).strftime("%Y-%m-%d")
                    except Exception:
                        pass

                    cat = j.get("job_category") or j.get("business_category")
                    tags = [t for t in [cat, j.get("job_schedule_type")] if t]
                    job_path = j.get("job_path") or ""
                    full_url = f"https://www.amazon.jobs{job_path}" if job_path else "https://www.amazon.jobs"
                    snippet = _clean_html(j.get("description_short") or j.get("description") or "", 350)

                    results.append(
                        JobItem(
                            id=f"amzn_{jid}",
                            source="amazon",
                            company=j.get("company_name") or "Amazon",
                            title=title,
                            location=loc_str,
                            remote=remote,
                            url=full_url,
                            published_at=pub_date,
                            tags=tags,
                            department=cat,
                            description_snippet=snippet,
                        )
                    )

                hits = data.get("hits", 0)
                if len(jobs) < 50 or offset + 50 >= hits:
                    break
            except Exception as e:
                logger.debug(f"Amazon API error: {e}")
                break

    return results


async def run_aggregation(
    preset: SearchPreset, companies: Dict[str, List[Any]]
) -> Tuple[List[JobItem], Dict[str, int], Dict[str, int]]:
    """
    Fetches from all enabled sources in parallel, applies filtering + cross-source deduplication,
    and returns: (matched_jobs, raw_counts_by_source, matched_counts_by_source)
    """
    enabled = {s.lower() for s in preset.sources}
    tasks = {}

    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True) as client:
        if "workday" in enabled and companies.get("workday"):
            tasks["workday"] = fetch_all_workday(client, companies["workday"], preset)
        if "microsoft" in enabled:
            tasks["microsoft"] = fetch_microsoft(client, preset)
        if "amazon" in enabled:
            tasks["amazon"] = fetch_amazon(client, preset)
        if "greenhouse" in enabled and companies.get("greenhouse"):
            tasks["greenhouse"] = fetch_all_greenhouse(client, companies["greenhouse"])
        if "lever" in enabled and companies.get("lever"):
            tasks["lever"] = fetch_all_lever(client, companies["lever"])
        if "smartrecruiters" in enabled and companies.get("smartrecruiters"):
            tasks["smartrecruiters"] = fetch_all_smartrecruiters(
                client, companies["smartrecruiters"], preset
            )
        if "ashby" in enabled and companies.get("ashby"):
            tasks["ashby"] = fetch_all_ashby(client, companies["ashby"])
        if "startup_jobs" in enabled:
            tasks["startup_jobs"] = fetch_startup_jobs(client, preset.keywords)
        if "remotive" in enabled:
            tasks["remotive"] = fetch_remotive(client)
        if "arbeitnow" in enabled:
            tasks["arbeitnow"] = fetch_arbeitnow(client)
        if "remoteok" in enabled:
            tasks["remoteok"] = fetch_remoteok(client)
        if "himalayas" in enabled:
            tasks["himalayas"] = fetch_himalayas(client)

        keys = list(tasks.keys())
        results = await asyncio.gather(*[tasks[k] for k in keys], return_exceptions=True)

    raw_counts: Dict[str, int] = {}
    matched_counts: Dict[str, int] = {}
    matched_jobs: List[JobItem] = []

    for src, res in zip(keys, results):
        if isinstance(res, Exception) or not isinstance(res, list):
            raw_counts[src] = 0
            matched_counts[src] = 0
            continue
        raw_counts[src] = len(res)
        src_matched = [j for j in res if matches_preset(j, preset)]
        matched_counts[src] = len(src_matched)
        matched_jobs.extend(src_matched)

    deduped = deduplicate_jobs(matched_jobs)
    deduped.sort(key=lambda j: (j.published_at or "", j.source == "workday"), reverse=True)
    return deduped, raw_counts, matched_counts
