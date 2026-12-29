"""
Direct job feeds: read a hiring platform's own job data instead of scraping the
page and asking the AI to find the jobs in it.

Each adapter returns rows in the dict format filter_jobs() expects
(title, company, location, description, qualifications, date_posted, url).
fetch_feed_jobs() returns None when a URL is not a recognised feed or the feed
fails, so the caller can fall back to scraping.

This module holds no company names or URLs; company-specific feeds come from the
local, git-ignored local_config.json.
"""

import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

try:  # browser-like TLS handshake: gets past some 403/520 answers without a browser
    from curl_cffi import requests as curl_requests
except ImportError:  # optional; plain requests is used without it
    curl_requests = None

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36")
TIMEOUT = 20
FIELD_LIMIT = 1000          # characters kept per description/qualifications cell
WORKDAY_MAX_JOBS = 400      # list entries read per Workday site
SMARTRECRUITERS_MAX = 400
WORKDAY_PAUSE = 1.5         # seconds between requests to a board read "newest only"
FEED_RETRY_WAIT = 5         # seconds before the one retry of a feed that failed


def http_get(url: str, timeout: int = TIMEOUT, accept_json: bool = False, **kw):
    """GET through curl_cffi (Chrome fingerprint) when installed, else requests."""
    accept = "application/json" if accept_json else "text/html,application/xhtml+xml,*/*;q=0.8"
    headers = {"Accept": accept, "Accept-Language": "en-US,en;q=0.9,he;q=0.8"}
    if curl_requests is not None:
        return curl_requests.get(url, headers=headers, timeout=timeout, impersonate="chrome", **kw)
    return requests.get(url, headers={**headers, "User-Agent": USER_AGENT}, timeout=timeout, **kw)


def http_post_json(url: str, body: dict, timeout: int = TIMEOUT):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if curl_requests is not None:
        return curl_requests.post(url, json=body, headers=headers, timeout=timeout, impersonate="chrome")
    return requests.post(url, json=body, headers={**headers, "User-Agent": USER_AGENT}, timeout=timeout)


# -- text helpers --------------------------------------------------------------

# Heading on its own line ("Requirements", ":Requirements", "דרישות המשרה:"), or inline "Requirements: ..."
REQUIREMENTS_HEADING_RE = re.compile(
    r"^[ :]*(requirements?|(?:required )?qualifications|what we[’']re looking for|what you[’']ll bring|what we need to see"
    r"|דרישות(?: המשרה| התפקיד)?)[ :]*$"
    r"|(?:requirements|qualifications|דרישות(?: המשרה| התפקיד)?)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


def html_to_text(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<br\s*/?>|</(div|p|li|h\d)>", "\n", s, flags=re.IGNORECASE)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\s*\n\s*", "\n", s).strip()


def split_requirements(text: str) -> tuple:
    """Split posting text into (description, requirements) at a requirements heading."""
    text = re.sub(r"^We are looking for\s*\n", "", text or "", flags=re.IGNORECASE)
    m = REQUIREMENTS_HEADING_RE.search(text)
    if not m:
        return text.strip(), ""
    return text[:m.start()].strip(), text[m.end():].strip()


def _row(title, company, location, description, qualifications, date_posted, url) -> dict:
    return {
        "title":          str(title or "").strip(),
        "company":        str(company or "").strip(),
        "location":       str(location or "").strip() or "N/A",
        "description":    (description or "").strip()[:FIELD_LIMIT] or "N/A",
        "qualifications": (qualifications or "").strip()[:FIELD_LIMIT] or "N/A",
        "date_posted":    (date_posted or "")[:10] or "N/A",
        "url":            str(url or "").strip(),
    }


def _place(city: str, country: str) -> str:
    """'Haifa' + 'IL' -> 'Haifa, Israel'."""
    city = (city or "").strip()
    country = (country or "").strip()
    if country.upper() in ("IL", "ISR", "ISRAEL"):
        country = "Israel"
    return ", ".join(p for p in (city, country) if p) or "N/A"


# -- Comeet ----------------------------------------------------------------------
# A company's hosted Comeet page (comeet.com/jobs/<name>/<uid>) carries every open
# position as JSON in the page itself. Both the name and the uid are needed.

COMEET_UID = r"[0-9A-F]{2}\.[0-9A-F]{3}"
_COMEET_HOSTED_RE = re.compile(rf"comeet\.com?/jobs/([A-Za-z0-9_.-]+)/({COMEET_UID})")
# Only explicit markers: a bare "XX.XXX" string also matches SVG numbers and version strings.
_COMEET_UID_MARKERS = [
    re.compile(rf"comeet_uid\W{{1,4}}({COMEET_UID})"),
    re.compile(rf"company[-_]uid\W{{1,4}}({COMEET_UID})", re.IGNORECASE),
    re.compile(rf"careers-api/2\.0/company/({COMEET_UID})"),
]


def comeet_jobs(name: str, uid: str, page_domain: str = None) -> list:
    """page_domain: when the uid came from a company's own page, the company must list
    that domain, so a page linking to another company's board isn't read as its own."""
    page = http_get(f"https://www.comeet.com/jobs/{name}/{uid}").text
    positions = re.search(r"COMPANY_POSITIONS_DATA\s*=\s*(\[.*?\]);", page, re.S)
    company = re.search(r"COMPANY_DATA\s*=\s*(\{.*?\});", page, re.S)
    company_data = json.loads(company.group(1)) if company else {}
    if not positions or company_data.get("company_uid") != uid:
        raise ValueError(f"not a Comeet page for {uid}")
    if page_domain and not any(page_domain.endswith(d) for d in company_data.get("company_domain_set") or []):
        raise ValueError(f"Comeet board {uid} belongs to another company")
    rows = []
    for p in json.loads(positions.group(1)):
        details = {d.get("name", "").lower(): html_to_text(d.get("value"))
                   for d in (p.get("custom_fields") or {}).get("details") or []}
        description = details.get("description", "")
        requirements = details.get("requirements", "")
        if not requirements:
            description, requirements = split_requirements(description)
        loc = p.get("location") or {}
        rows.append(_row(p.get("name"), p.get("company_name") or company_data.get("name"),
                         _place(loc.get("city") or loc.get("name"), loc.get("country")),
                         description, requirements, p.get("time_updated"),
                         p.get("url_comeet_hosted_page") or p.get("url_recruit_hosted_page")))
    return rows


# -- Workday ---------------------------------------------------------------------
# Public JSON behind every *.myworkdayjobs.com site: POST .../wday/cxs/<tenant>/<site>/jobs.

_WORKDAY_RE = re.compile(
    r"https?://(?P<tenant>[a-z0-9-]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[A-Za-z0-9_-]+)")
# Same API on the shared host: wdN.myworkdaysite.com/recruiting/<tenant>/<site>
_WORKDAY_SITE_RE = re.compile(
    r"https?://(?P<wd>wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/(?P<tenant>[A-Za-z0-9_-]+)/(?P<site>[A-Za-z0-9_-]+)")
_WORKDAY_NOT_SITE = {"wday", "job", "jobs", "login"}


def _json(resp):
    """The response's JSON; when it isn't JSON, an error that says what came back instead."""
    try:
        return resp.json()
    except ValueError:
        start = " ".join(str(getattr(resp, "text", ""))[:80].split())
        raise ValueError(f"HTTP {getattr(resp, 'status_code', '?')}, not JSON: {start!r}") from None


def workday_jobs(host: str, tenant: str, site: str, facets: dict, title_ok,
                 newest: int = None, seen: set = None) -> list:
    """newest: read only that many of the latest jobs (Workday lists newest first when the
    saved URL has filters; a plain text search is not in date order), with a pause between
    requests, for big boards that answer "too many requests".
    seen: postings opened by earlier runs. They aren't opened again, and the set is
    updated to the ones opened so far that are still among the jobs read."""
    if newest:
        return _newest_workday_jobs(host, tenant, site, facets, title_ok, newest, seen if seen is not None else set())
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    body = {"limit": 20, "offset": 0, "searchText": "" if facets else "Israel", "appliedFacets": facets}
    listed = []
    while body["offset"] < WORKDAY_MAX_JOBS:
        page = _json(http_post_json(base + "/jobs", body))
        postings = page.get("jobPostings") or []
        listed += postings
        if not postings or body["offset"] + len(postings) >= page.get("total", 0):
            break
        body["offset"] += len(postings)
    # only fetch full postings for roles that can pass the filters
    return [_workday_posting(host, tenant, site, p) for p in listed if title_ok(p.get("title", ""))]


def _workday_posting(host: str, tenant: str, site: str, p: dict) -> dict:
    """The full posting behind one entry of a Workday job list."""
    info = _json(http_get(f"https://{host}/wday/cxs/{tenant}/{site}{p['externalPath']}",
                          accept_json=True)).get("jobPostingInfo", {})
    description, requirements = split_requirements(html_to_text(info.get("jobDescription")))
    return _row(info.get("title") or p.get("title"), tenant.title(),
                info.get("location") or p.get("locationsText"), description, requirements,
                info.get("startDate") or p.get("postedOn"),
                info.get("externalUrl") or f"https://{host}/{site}{p['externalPath']}")


def _newest_workday_jobs(host: str, tenant: str, site: str, facets: dict, title_ok, newest: int, seen: set) -> list:
    log = logging.getLogger("job_scraper")
    body = {"limit": 20, "offset": 0, "searchText": "" if facets else "Israel", "appliedFacets": facets}
    listed = []
    while len(listed) < newest:
        if listed:
            time.sleep(WORKDAY_PAUSE)
        body["offset"] = len(listed)
        # the page's "total" is no guide here: it is 0 on every page but the first
        postings = _json(http_post_json(f"https://{host}/wday/cxs/{tenant}/{site}/jobs", body)).get("jobPostings") or []
        listed += postings
        if len(postings) < body["limit"]:
            break
    listed = listed[:newest]
    rows, opened = [], set()
    for p in listed:
        if p["externalPath"] in seen or not title_ok(p.get("title", "")):
            continue
        time.sleep(WORKDAY_PAUSE)
        try:
            rows.append(_workday_posting(host, tenant, site, p))
        except Exception as e:   # most likely "too many requests": keep what was read, leave the rest for the next run
            log.info("[feed] Stopped opening postings (%s) -- the next run opens the rest", str(e)[:100])
            break
        opened.add(p["externalPath"])
    current = {p["externalPath"] for p in listed}
    log.info("[feed] Newest %d jobs: opened %d, %d opened by earlier runs", len(listed), len(opened), len(current & seen))
    seen.intersection_update(current)
    seen.update(opened)
    return rows


def _workday_facets(query: str) -> dict:
    skip = {"q", "source", "redirect"}
    return {k: v for k, v in parse_qs(query).items() if k not in skip}


# -- Ashby, Greenhouse, Lever, SmartRecruiters (documented public job boards) ----

def ashby_jobs(org: str) -> list:
    data = http_get(f"https://api.ashbyhq.com/posting-api/job-board/{org}", accept_json=True).json()
    rows = []
    for j in data.get("jobs") or []:
        if j.get("isListed") is False:
            continue
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        description, requirements = split_requirements(j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")))
        rows.append(_row(j.get("title"), org.replace("-", " ").title(),
                         _place(j.get("location"), addr.get("addressCountry")),
                         description, requirements, j.get("publishedAt"), j.get("jobUrl")))
    return rows


def greenhouse_jobs(token: str) -> list:
    data = http_get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true", accept_json=True).json()
    rows = []
    for j in data.get("jobs") or []:
        description, requirements = split_requirements(html_to_text(j.get("content")))
        rows.append(_row(j.get("title"), j.get("company_name") or token.title(),
                         (j.get("location") or {}).get("name"), description, requirements,
                         j.get("first_published") or j.get("updated_at"), j.get("absolute_url")))
    return rows


def lever_jobs(company: str, region: str = "") -> list:
    """region "eu." for boards hosted on jobs.eu.lever.co."""
    data = http_get(f"https://api.{region}lever.co/v0/postings/{company}?mode=json", accept_json=True).json()
    rows = []
    for j in data if isinstance(data, list) else []:
        lists = {(x.get("text") or "").lower(): html_to_text(x.get("content")) for x in j.get("lists") or []}
        requirements = next((v for k, v in lists.items() if re.search(r"require|qualif|looking for|bring", k)), "")
        created = j.get("createdAt")
        date = datetime.fromtimestamp(created / 1000, tz=timezone.utc).strftime("%Y-%m-%d") if created else ""
        cats = j.get("categories") or {}
        rows.append(_row(j.get("text"), company.replace("-", " ").title(),
                         _place(cats.get("location"), j.get("country")),
                         j.get("descriptionPlain") or "", requirements, date, j.get("hostedUrl")))
    return rows


def smartrecruiters_jobs(company_id: str, title_ok) -> list:
    base = f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings"
    rows, offset = [], 0
    while offset < SMARTRECRUITERS_MAX:
        page = http_get(f"{base}?limit=100&offset={offset}", accept_json=True).json()
        content = page.get("content") or []
        for p in content:
            loc = p.get("location") or {}
            if (loc.get("country") or "").lower() != "il" or not title_ok(p.get("name", "")):
                continue
            d = http_get(p["ref"], accept_json=True).json()
            sections = (d.get("jobAd") or {}).get("sections") or {}
            rows.append(_row(p.get("name"), (d.get("company") or {}).get("name") or company_id,
                             _place(loc.get("city"), loc.get("country")),
                             html_to_text((sections.get("jobDescription") or {}).get("text")),
                             html_to_text((sections.get("qualifications") or {}).get("text")),
                             p.get("releasedDate"), d.get("postingUrl") or d.get("applyUrl")))
        offset += len(content)
        if not content or offset >= page.get("totalFound", 0):
            break
    return rows


# -- JSON job feeds configured in local_config.json -------------------------------
# For career sites that load all their jobs from one JSON file (fields jobId,
# jobTitle, description, requirements, openDate, area, categoryIds and a
# "Cities" property holding city codes).

def _feed_categories(job: dict) -> set:
    v = job.get("categoryIds") or []
    if isinstance(v, str):
        v = re.findall(r"\d+", v)
    return {int(x) for x in v}


def json_feed_row(job: dict, cfg: dict) -> dict:
    cities = {int(k): v for k, v in (cfg.get("city_codes") or {}).items()}
    location = f"{job.get('area') or 'N/A'}, Israel"
    for p in job.get("extendedProperties") or []:
        if p.get("PropertyName") == "Cities":
            code = next((int(c) for c in re.findall(r"\d+", str(p.get("Value"))) if int(c) in cities), None)
            if code is not None:
                location = f"{cities[code]}, Israel"
                break
    description, requirements = split_requirements(html_to_text(job.get("description")))
    requirements = html_to_text(job.get("requirements")) or requirements
    return _row(job.get("jobTitle"), cfg.get("company"), location, description, requirements,
                str(job.get("openDate") or ""), cfg["job_url"].format(**job))


def json_feed_jobs(cfg: dict, log: logging.Logger) -> list:
    feed = http_get(cfg["feed_url"], timeout=60, accept_json=True).json()
    areas = set(cfg.get("areas") or [])
    categories = set(cfg.get("categories") or [])
    rows = [json_feed_row(j, cfg) for j in feed
            if (not areas or j.get("area") in areas)
            and (not categories or _feed_categories(j) & categories)]
    log.info("[feed] %s: %d of %d jobs in the configured areas/categories", cfg.get("company"), len(rows), len(feed))
    return rows


# -- job cards in a listing page, configured in local_config.json ------------------
# For career sites whose page holds every job in its own HTML, one block ("card")
# each. Reading the cards gives each job's exact title and link, with no AI step.

def _labelled(card, label: str) -> str:
    """The value of a "label : value" line in the card, or ""."""
    node = card.find(string=re.compile(rf"^\s*{re.escape(label)}\s*:")) if label else None
    return node.split(":", 1)[1].strip() if node else ""


def card_rows(page: str, cfg: dict) -> list:
    rows = []
    for card in BeautifulSoup(page, "html.parser").select(cfg["card"]):
        title, link = card.select_one(cfg["title"]), card.select_one(cfg["link"])
        url = link.get(cfg.get("link_attr", "href")) if link else None
        if not title or not url:
            continue
        body = card.select_one(cfg["description"])
        description, requirements = split_requirements(html_to_text(str(body or "")))
        date = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})$", _labelled(card, cfg.get("date_label")))
        rows.append(_row(title.get_text(" ", strip=True), cfg.get("company"),
                         _place(_labelled(card, cfg.get("location_label")), cfg.get("country")),
                         description, requirements,
                         f"{date[3]}-{int(date[2]):02}-{int(date[1]):02}" if date else "",   # day/month/year
                         urljoin(cfg["page_url"], url)))
    return rows


def card_feed_jobs(cfg: dict, log: logging.Logger) -> list:
    """The page's jobs. Raises after one retry when it can't be read or holds no cards,
    so a changed layout shows up as a failure and not as "no jobs"."""
    for attempt in (1, 2):
        try:
            resp = http_get(cfg["page_url"], timeout=60)
            rows = card_rows(resp.text, cfg) if resp.status_code < 400 else []
            if rows:
                log.info("[feed] %s: %d job(s) read from the page", cfg.get("company"), len(rows))
                return rows
            error = f"HTTP {resp.status_code}, no job cards found"
        except Exception as e:
            error = str(e)[:100]
        if attempt == 1:
            log.info("[feed] %s failed (%s) -- retrying once", cfg.get("company"), error)
            time.sleep(FEED_RETRY_WAIT)
    raise ValueError(error)


# -- detection ---------------------------------------------------------------------

def detect_feed(url: str, page_html: str = None):
    """Return (kind, params) for a URL whose jobs can be read from a platform feed, else None.
    Checks the URL first; page_html (the page's raw HTML) is searched for embedded widgets."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    target = url if page_html is None else url + "\n" + page_html

    m = _COMEET_HOSTED_RE.search(url)
    if m:
        return "comeet", {"name": m.group(1), "uid": m.group(2), "page_domain": None}
    m = _WORKDAY_RE.search(url) or _WORKDAY_SITE_RE.search(url)
    if m and m.group("site") not in _WORKDAY_NOT_SITE:
        return "workday", {"host": host, "tenant": m.group("tenant"), "site": m.group("site"),
                           "facets": _workday_facets(parsed.query)}
    for kind, pattern in (
        ("ashby", r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"),
        ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
        ("lever", r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_-]+)"),
        ("smartrecruiters", r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9]+)|api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9]+)"),
    ):
        m = re.search(pattern, target)
        if m:
            ident = next(g for g in m.groups() if g)
            if ident.lower() not in ("embed", "v1", "api"):
                return kind, {"id": ident}
    if page_html:
        page_domain = host.removeprefix("www.")
        m = _COMEET_HOSTED_RE.search(page_html)
        if m:
            return "comeet", {"name": m.group(1), "uid": m.group(2), "page_domain": page_domain}
        m = _WORKDAY_RE.search(page_html)
        if m and m.group("site") not in _WORKDAY_NOT_SITE:
            return "workday", {"host": f"{m.group('tenant')}.{m.group('wd')}.myworkdayjobs.com",
                               "tenant": m.group("tenant"), "site": m.group("site"), "facets": {}}
        for marker in _COMEET_UID_MARKERS:
            m = marker.search(page_html)
            if m:
                # The hosted page also needs the company's short name, which embeds
                # rarely include; the site's own domain name is the usual one.
                guess = host.removeprefix("www.").split(".")[0]
                if host.count(".") >= 2 and not host.startswith("www."):
                    guess = host.split(".")[-2]
                return "comeet", {"name": guess, "uid": m.group(1), "page_domain": page_domain}
    return None


# Links that name one company's board on a platform.
_BOARD_LINK_RES = (
    re.compile(r"comeet\.com?/jobs/([A-Za-z0-9_.-]+/[0-9A-F]{2}\.[0-9A-F]{3})", re.I),
    re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"),
    re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_-]+)"),
    re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_-]+)"),
    re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9]+)"),
)


def links_many_boards(page_html: str) -> bool:
    """True when the page links to several companies' boards: a job board or directory,
    not one company's career page, so none of those boards stands for the page."""
    boards = {(i, ident.lower()) for i, pattern in enumerate(_BOARD_LINK_RES)
              for ident in pattern.findall(page_html)
              if ident.lower() not in ("embed", "v1", "api")}
    return len(boards) > 2


def fetch_feed_jobs(url: str, log: logging.Logger, title_ok=lambda t: True, job_board: bool = False,
                    newest: int = None, seen: set = None):
    """Jobs for url read straight from its hiring platform, or None to fall back to scraping.
    job_board: the page lists other companies' jobs, so a platform it links to isn't its own.
    newest, seen: see workday_jobs(); other platforms ignore them."""
    try:
        found = detect_feed(url)
        if found is None and job_board:
            return None
        if found is None:
            resp = http_get(url, timeout=15)
            if resp.status_code >= 400:
                return None
            if links_many_boards(resp.text):
                log.info("[feed] Page links to several companies' boards -- scraping the page itself")
                return None
            found = detect_feed(url, resp.text)
        if found is None:
            return None
        kind, p = found
        try:
            rows = _read_feed(kind, p, url, title_ok, newest, seen)
        except Exception as e:
            # Some platforms now and then answer with an error page instead of their
            # data; scraping the page instead can pick up things that aren't jobs.
            log.info("[feed] %s feed failed (%s) -- retrying once", kind.title(), str(e)[:100])
            time.sleep(FEED_RETRY_WAIT)
            rows = _read_feed(kind, p, url, title_ok, newest, seen)
        log.info("[feed] %s feed: %d job(s)", kind.title(), len(rows))
        return rows
    except Exception as e:
        log.info("[feed] No usable feed (%s) -- scraping the page instead", str(e)[:100])
        return None


def _read_feed(kind: str, p: dict, url: str, title_ok, newest: int = None, seen: set = None) -> list:
    if kind == "comeet":
        return comeet_jobs(p["name"], p["uid"], p["page_domain"])
    if kind == "workday":
        return workday_jobs(p["host"], p["tenant"], p["site"], p["facets"], title_ok, newest, seen)
    if kind == "ashby":
        return ashby_jobs(p["id"])
    if kind == "greenhouse":
        return greenhouse_jobs(p["id"])
    if kind == "lever":
        return lever_jobs(p["id"], "eu." if "eu.lever.co" in url else "")
    return smartrecruiters_jobs(p["id"], title_ok)
