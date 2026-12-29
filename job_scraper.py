"""
job_scraper.py -- Automated job listings scraper -> Google Sheets
Reads career page URLs from company_urls.txt, scrapes each for job postings,
filters for Israeli software engineering roles, and saves to Google Sheets.

Tab:
  Junior_Jobs   -- entry, junior, graduate, and unclassified roles. Student, intern
                   and trainee roles are skipped; the old Student_Jobs tab is no
                   longer written or read.

Run manually:   python job_scraper.py
Scheduled:      via a .bat launcher + Windows Task Scheduler
"""

import os
import sys
import json
import time
import html
import re
import hashlib
import socket
import logging
import traceback
import argparse
import subprocess
import signal
import unicodedata
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urldefrag, urljoin, urlparse

import requests
import gspread
from bs4 import BeautifulSoup, Comment, NavigableString

import job_feeds
import title_judge

# -- Optional Selenium --------------------------------------------------------
try:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.common.exceptions import TimeoutException
    SELENIUM_AVAILABLE = True
except ImportError:
    SELENIUM_AVAILABLE = False

# -- Optional undetected-chromedriver -----------------------------------------
try:
    import undetected_chromedriver as uc
    UC_AVAILABLE = True
except ImportError:
    UC_AVAILABLE = False

# -- Optional JobSpy (Indeed integration) -------------------------------------
try:
    from jobspy import scrape_jobs as jobspy_scrape
    JOBSPY_AVAILABLE = True
except ImportError:
    JOBSPY_AVAILABLE = False

# -- Optional rich (live progress bar in the console) ---------------------------
try:
    from rich.console import Console
    from rich.logging import RichHandler
    from rich.progress import (Progress, SpinnerColumn, BarColumn, TextColumn,
                               MofNCompleteColumn, TimeRemainingColumn)
    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False


# =============================================================================
# Logging and the on-screen view
# =============================================================================

def screen_console():
    """A rich Console that draws on this process's console window. The scheduled run
    redirects stdout to logs/scheduler.log and keeps its window hidden, so in that case
    it writes to the window directly (CONOUT$); the window can then be shown on demand.
    Returns None when there is no console or rich isn't installed."""
    if not RICH_AVAILABLE:
        return None
    if sys.stdout.isatty():
        return Console()
    if os.name != "nt":
        return None
    try:
        import ctypes
        import msvcrt
        k32 = ctypes.windll.kernel32
        if not k32.GetConsoleWindow():
            return None
        k32.SetConsoleOutputCP(65001)  # UTF-8, so Hebrew titles display
        out = open("CONOUT$", "w", encoding="utf-8", errors="replace")
        handle = msvcrt.get_osfhandle(out.fileno())
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(handle, ctypes.byref(mode)):
            k32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return Console(file=out, force_terminal=True, legacy_windows=False)
    except Exception:
        return None


def show_console() -> None:
    """Make this process's (hidden) console window visible and bring it to the front."""
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE: shows a hidden or minimised window
            ctypes.windll.user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def make_progress_bar(screen):
    """A progress bar pinned below the scrolling log lines, or None without a screen."""
    if screen is None:
        return None
    # Kept under 80 columns, the width of a default console window.
    return Progress(
        SpinnerColumn(),
        TextColumn("{task.description:<22.22}"),
        BarColumn(bar_width=15),
        MofNCompleteColumn(),
        TextColumn("{task.fields[saved]:>2} new jobs"),
        TimeRemainingColumn(),
        TextColumn("left"),
        console=screen, refresh_per_second=2,
        redirect_stdout=False, redirect_stderr=False,  # print() keeps going to stdout (the log)
    )


def log_path(when: datetime) -> Path:
    """The day's log file. The morning and evening runs share it."""
    return Path("logs") / f"job_scraper_{when.strftime('%Y%m%d')}.log"


def setup_logging(debug: bool = False, screen=None) -> logging.Logger:
    Path("logs").mkdir(exist_ok=True)
    log_file = log_path(datetime.now())

    handlers = [logging.FileHandler(log_file, encoding="utf-8")]
    if screen is not None:
        handlers.append(RichHandler(console=screen, show_path=False, markup=False,
                                    log_time_format="%H:%M:%S"))
    if screen is None or not sys.stdout.isatty():
        handlers.append(logging.StreamHandler())  # plain lines (scheduler.log in scheduled runs)

    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )
    if screen is not None:
        handlers[1].setFormatter(logging.Formatter("%(message)s"))  # RichHandler adds time and level
    for noisy in [
        "urllib3", "selenium", "requests", "gspread", "undetected_chromedriver",
    ]:
        logging.getLogger(noisy).setLevel(logging.ERROR)

    return logging.getLogger("job_scraper")


# Lines matching any of these patterns are stripped from the clean debug file.
_NOISE_PATTERNS = [
    re.compile(r"====== WebDriver manager ======"),
    re.compile(r"Get LATEST chromedriver version"),
    re.compile(r"Driver \[.*\] found in cache"),
    re.compile(r"DevTools listening on ws://"),
    re.compile(r"Exception ignored in:.*Chrome\.__del__"),
    re.compile(r"Traceback \(most recent call last\):"),
    re.compile(r'File ".*undetected_chromedriver.*", line \d+'),
    re.compile(r"self\.quit\(\)"),
    re.compile(r"time\.sleep\(0\.1\)"),
    re.compile(r"OSError: \[WinError 6\]"),
]

def _is_noise(line: str) -> bool:
    s = line.strip()
    return any(p.search(s) for p in _NOISE_PATTERNS)


def write_debug_report(
    debug_path: Path,
    url_results: list,
    log_file: Path,
    run_start: datetime,
    duration,
    sheet_url: str,
    log_offset: int = 0,
):
    """
    Write a clean, human-readable debug report to debug_path. The scrape log in it
    is this run's part of log_file: what was written after log_offset bytes.

    url_results status values:
      FAILED   -- could not scrape at all
      NO_JOBS  -- scraped OK, AI found no jobs
      FILTERED -- AI found jobs but all were filtered (senior/non-IL/duplicate/hollow)
      SAVED    -- at least one job written to the sheet
      SKIPPED  -- not reached: the run ended at its time limit
      RESTING  -- not visited: no jobs found several runs in a row, checked every few days
      REFUSED  -- the site refused its job list ("too many requests"); the next run asks again
    An optional "via" ("feed" or "ai") says how the jobs were read.
    """
    failed   = [r for r in url_results if r["status"] == "FAILED"]
    no_jobs  = [r for r in url_results if r["status"] == "NO_JOBS"]
    filtered = [r for r in url_results if r["status"] == "FILTERED"]
    saved    = [r for r in url_results if r["status"] == "SAVED"]
    skipped  = [r for r in url_results if r["status"] == "SKIPPED"]
    resting  = [r for r in url_results if r["status"] == "RESTING"]
    refused  = [r for r in url_results if r["status"] == "REFUSED"]

    def tag(r):
        return " [feed]" if r.get("via") == "feed" else ""

    lines = []
    sep  = "=" * 70
    sep2 = "-" * 70

    total_jobs_saved = sum(r.get("jobs_saved", 0) for r in url_results)
    total_jobs_found = sum(r.get("jobs_found", 0) for r in url_results)

    lines += [
        sep,
        f"  JOB SCRAPER DEBUG REPORT",
        f"  Run started : {run_start.strftime('%Y-%m-%d %H:%M:%S')}",
        f"  Duration    : {str(duration).split('.')[0]}",
        f"  Sheet       : {sheet_url}",
        sep,
        "",
        "  URL SUMMARY",
        sep2,
        f"  {'JOBS SAVED':<12} {total_jobs_saved:>3}  -- total new jobs written to sheet",
        f"  {'JOBS FOUND':<12} {total_jobs_found:>3}  -- total raw jobs extracted before filtering",
        sep2,
        f"  {'SAVED':<10} {len(saved):>3}  -- URL sources that produced jobs",
        f"  {'FILTERED':<10} {len(filtered):>3}  -- scraped OK, all jobs rejected (senior/non-IL/duplicate)",
        f"  {'NO_JOBS':<10} {len(no_jobs):>3}  -- scraped OK, nothing found, or nothing new on a Workday site",
        f"  {'FAILED':<10} {len(failed):>3}  -- could not scrape (blocked/broken URL)",
        f"  {'SKIPPED':<10} {len(skipped):>3}  -- not reached, run ended at its time limit",
        f"  {'RESTING':<10} {len(resting):>3}  -- not visited, no jobs several runs in a row",
        f"  {'REFUSED':<10} {len(refused):>3}  -- the site refused its job list, asked again next run",
        f"  {'VIA FEED':<10} {sum(r.get('via') == 'feed' for r in url_results):>3}  -- read from a hiring platform's data, no AI",
        sep2,
        "",
    ]

    if skipped:
        lines.append("  >> SKIPPED URLs  (the run ended before reaching these; the next run starts with them)")
        lines.append(sep2)
        for r in skipped:
            lines.append(f"  {r['url']}")
        lines.append("")

    if resting:
        lines.append("  zz RESTING URLs  (no jobs found several runs in a row; checked again every few days)")
        lines.append(sep2)
        for r in resting:
            lines.append(f"  {r['url']}")
        lines.append("")

    if refused:
        lines.append("  xx REFUSED URLs  (the site answered \"too many requests\"; the log below says why, the next run asks again)")
        lines.append(sep2)
        for r in refused:
            lines.append(f"  {r['url']}")
        lines.append("")

    if failed:
        lines.append("  !! FAILED URLs  (check / update these in company_urls.txt)")
        lines.append(sep2)
        for r in failed:
            lines.append(f"  {r['url']}")
        lines.append("")

    if filtered:
        lines.append("  ?? FILTERED URLs  (page scraped, but all jobs were rejected)")
        lines.append("     Possible reasons: only senior roles, non-Israel, duplicates.")
        lines.append(sep2)
        for r in filtered:
            lines.append(f"  {r['url']}  [{r['jobs_found']} raw job(s) found, 0 kept]{tag(r)}")
        lines.append("")

    if no_jobs:
        lines.append("  -- NO_JOBS URLs  (page loaded, no jobs or no new ones)")
        lines.append("     May be a listing page with no matching roles right now,")
        lines.append("     or the URL points to a category/tag page rather than jobs.")
        lines.append(sep2)
        for r in no_jobs:
            lines.append(f"  {r['url']}{tag(r)}")
        lines.append("")

    if saved:
        lines.append("  OK SAVED URLs  (produced at least one new job)")
        lines.append(sep2)
        for r in saved:
            s = r["jobs_saved"]
            lines.append(f"  {r['url']}  [{s} job(s) saved]{tag(r)}")
        lines.append("")

    lines += [
        sep,
        "  SCRAPE LOG  (noise-filtered)",
        sep,
        "",
    ]

    if log_file.exists():
        raw = log_file.read_bytes()[log_offset:].decode("utf-8", errors="replace").splitlines()
        for line in raw:
            if not _is_noise(line):
                lines.append(line)
    else:
        lines.append("  (log file not found)")

    debug_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# =============================================================================
# Constants / defaults
# =============================================================================

# Pinned Chrome for Testing binaries -- see chrome/README.md for setup.
# These are committed alongside the script so the version is fully controlled
# and immune to silent Chrome auto-updates breaking the scraper overnight.
_CHROME_DIR      = Path(__file__).parent / "chrome"
CHROME_EXE       = str(_CHROME_DIR / "chrome-win64"      / "chrome.exe")
CHROMEDRIVER_EXE = str(_CHROME_DIR / "chromedriver-win64" / "chromedriver.exe")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,he;q=0.8",
}

# Minimum visible body text to consider a page successfully loaded
MIN_CONTENT = 500

# Smart-wait settings for Selenium
JS_SMART_WAIT_MAX   = 25   # max seconds to poll
JS_SMART_WAIT_POLL  = 1    # poll interval seconds
JS_STABLE_ROUNDS    = 3    # consecutive stable polls before declaring ready

# Cloudflare challenge markers
CLOUDFLARE_MARKERS = [
    "just a moment",
    "checking your browser",
    "please wait while we check your browser",
    "enable javascript and cookies",
    "cf-browser-verification",
    "_cf_chl",
]

# LinkedIn blocks headless scrapers categorically - skip silently
BLOCKED_DOMAINS = ["linkedin.com"]

# Company-specific settings live in local_config.json (git-ignored; see
# local_config.example.json), so the public code names no target companies.
LOCAL_CONFIG_PATH = Path(__file__).parent / "local_config.json"


def load_local_config(path: Path = LOCAL_CONFIG_PATH) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


LOCAL_CONFIG = load_local_config()

# Domains whose raw HTML is a JS shell -- job content is injected after load.
# These skip straight to Selenium, bypassing the requests tier entirely.
JS_RENDERED_DOMAINS = LOCAL_CONFIG.get("js_rendered_domains", []) + [
    "myworkdayjobs.com",    # Workday (NVIDIA, Broadcom, Cadence, etc.)
    "phenompeople.com",     # Phenom CMS (MSD/Merck career sites)
    "greenhouse.io",        # Greenhouse ATS
    "lever.co",             # Lever ATS
    "smartrecruiters.com",  # SmartRecruiters
    "taleo.net",            # Oracle Taleo
    "oraclecloud.com",      # Oracle HCM
    "icims.com",            # iCIMS
    "jobvite.com",          # Jobvite
    "successfactors.com",   # SAP SuccessFactors
    "eightfold.ai",         # Eightfold AI (AmEx, etc.)
    "comeet.com",           # Comeet (common in Israeli companies)
]

# Sheet tab names
TAB_JUNIOR  = "Junior_Jobs"

# Column order of the sheet
SHEET_COLUMNS = [
    "Date Posted", "Date Added", "Company", "Job Title",
    "Description", "Qualifications", "Location", "URL"
]

# Column widths matching SHEET_COLUMNS order
COL_WIDTHS = [110, 110, 150, 220, 480, 350, 140, 280]

OLLAMA_CONFIG = {
    "base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
    "model":    os.getenv("OLLAMA_MODEL",    "qwen2.5:7b"),
    "timeout":  int(os.getenv("OLLAMA_TIMEOUT", "180")),
}

# Software engineering role keywords (title matching)
SW_KEYWORDS = {
    "member of technical staff", "software engineer", "software architect", "software developer", "developer", "engineer", "programmer",
    "full stack", "fullstack", "frontend", "front-end", "backend", "back-end",
    "web developer", "mobile developer", "ios developer", "android developer",
    "react", "angular", "vue", "node.js", "python developer", "java developer",
    ".net developer", "c# developer", "javascript", "typescript", "golang",
    "kotlin", "swift", "flutter", "react native",
    "cloud", "devops", "sre", "site reliability", "platform engineer",
    "infrastructure engineer", "build engineer", "release engineer",
    "automation engineer", "ci/cd", "qa engineer", "test engineer", "sdet",
    "data engineer", "ml engineer", "machine learning", "ai engineer",
    "data scientist", "research scientist",
    "embedded software", "firmware", "game developer", "security engineer",
    "embedded",
    # Hebrew -- matched as substrings, so attached prefixes (ל/ה/ו) still match
    "תוכנה", "פיתוח", "מפתח", "מהנדס", "אוטומציה", "בדיקות",
}

# Israeli city names for location filtering
ISRAELI_CITIES = {
    "jerusalem", "tel aviv", "tel-aviv", "haifa", "petah tikva", "rishon lezion",
    "netanya", "ashdod", "bnei brak", "beersheba", "beer sheva", "holon",
    "ramat gan", "beit shemesh", "ashkelon", "rehovot", "bat yam", "herzliya",
    "hadera", "kfar saba", "modiin", "modi'in", "lod", "raanana", "givatayim",
    "hod hasharon", "or yehuda", "kiryat", "nazareth", "nahariya", "acre",
    "akko", "tiberias", "eilat", "caesarea", "rosh haayin", "nes ziona",
    "yokneam", "karmiel", "safed", "tzfat", "givat shmuel", "ra'anana",
}

# Short or easily-contained names, so they must stand alone ("omer" isn't in "Somerville")
ISRAELI_PLACE_WORDS = re.compile(
    r"\b(?:isr|omer|elad|hulon|yavne|ramat hasharon|migdal ha'?emek|airport city)\b"
)
# Hebrew names, matched as substrings so attached prefixes (ב/ל) still match
ISRAELI_CITIES_HE = (
    "ירושלים", "תל אביב", "חיפה", "פתח תקו", "ראשון לציון", "נתניה", "אשדוד", "אשקלון", "באר שבע",
    "בני ברק", "חולון", "בת ים", "רמת גן", "רמת השרון", "רחובות", "הרצליה", "הרצלייה", "חדרה", "כפר סבא",
    "מודיעין", "רעננה", "גבעתיים", "הוד השרון", "אור יהודה", "קריית", "קרית", "נצרת", "נהריה", "טבריה",
    "אילת", "קיסריה", "ראש העין", "נס ציונה", "יקנעם", "כרמיאל", "מגדל העמק", "יבנה",
)

# Domains that are Israel-only job boards or career pages.
# Jobs from these sources skip the location check -- the AI often returns N/A
# for location when it isn't displayed inline on the listing page, but for
# these domains we know every posting is Israeli by definition.
ISRAEL_ONLY_DOMAINS = set(LOCAL_CONFIG.get("israel_only_domains", []))
# Big Workday boards: read only their newest N jobs (see job_feeds.workday_jobs).
NEWEST_ONLY = LOCAL_CONFIG.get("newest_only", {})

# Keywords that mark a student/intern role -- skipped
STUDENT_KEYWORDS = re.compile(
    r"\b(intern|internship|student|trainee|apprentice)\b", re.IGNORECASE
)

# Keywords that classify a role as entry/junior
JUNIOR_KEYWORDS = re.compile(
    r"\b(entry|junior|graduate|new.?grad|fresh|associate)\b", re.IGNORECASE
)

# Keywords that identify a senior/leadership role -- excluded from Junior_Jobs
# "Architect" alone isn't senior: some ask for 0-2 years, so the experience check decides.
SENIOR_KEYWORDS = re.compile(
    r"\b(senior|sr\b|principal|(?<!technical )staff|lead|leaders?|ciso|director|manager|head of|vp|chief|distinguished|fellow)\b",
    re.IGNORECASE
)

# Hebrew equivalents. No \b: Hebrew prefixes attach to the word ("לסטודנט").
STUDENT_KEYWORDS_HE = re.compile(r"סטודנט|מתמחה|התמחות")
SENIOR_KEYWORDS_HE  = re.compile(r"בכיר|ראש(?:[./]ת)? צוות|ר\"צ|מוביל(?:[./](?:ה|ת))? צוות|מנהל|ארכיטקט\S* ראשי")
JUNIOR_KEYWORDS_HE  = re.compile(r"ג'וניור|ג׳וניור|זוטר|ללא ניסיון")

# ATS platforms where the hiring company name lives in the URL path, not the domain.
# e.g. comeet.com/jobs/blockaid/... -> company = "Blockaid"
ATS_PATH_DOMAINS = {
    "comeet.com", "greenhouse.io", "lever.co", "jobvite.com",
    "smartrecruiters.com", "icims.com", "eightfold.ai",
}


# =============================================================================
# Text / content helpers
# =============================================================================

def is_cloudflare_page(text: str) -> bool:
    lowered = text.lower()
    return sum(1 for m in CLOUDFLARE_MARKERS if m in lowered) >= 2


# A server or firewall error shown as a normal page (for example Sucuri's "502
# Hosting Server Connect Timeout", served with status 200 to a browser). Without
# this check it reads as a page with no jobs, which can wrongly rest the page.
_ERROR_PAGE_RE = re.compile(
    r"bad gateway|gateway time-?out|service (temporarily )?unavailable|internal server error"
    r"|connect(ion)? timeout|origin server|web server is down|website firewall",
    re.IGNORECASE,
)
ERROR_PAGE_MAX_CHARS = 2000   # real career pages are longer; error pages are short


def is_error_page(text: str) -> bool:
    return len(text) < ERROR_PAGE_MAX_CHARS and bool(_ERROR_PAGE_RE.search(text))


# Fragments that indicate the AI leaked prompt instructions into a field value
_PROMPT_LEAK_RE = re.compile(
    r"(use\s+'?remote'?|n/a\s+if\s+not|if\s+not\s+found|city,\s*country"
    r"|full.?time[,.]?\s*(tel|israel|n/a)|'remote'\s+if\s+remote)",
    re.IGNORECASE,
)

def clean_location(loc: str) -> str:
    """Normalise AI-extracted location strings and strip prompt leakage."""
    if not loc or loc.strip() in ("N/A", ""):
        return "N/A"
    # Strip prompt instructions that leaked into the value
    loc = re.sub(r"\.\s*(Use |'Remote'|N/A\s+if|if\s+remote|if\s+not).*", "", loc, flags=re.IGNORECASE)
    # Normalise "Israel - City" / "Israel – City" → "City, Israel"
    loc = re.sub(r"^Israel\s*[-–]\s*", "", loc)
    # Normalise "City District, Israel" → "City, Israel"
    loc = re.sub(r"\s+District\b", "", loc, flags=re.IGNORECASE)
    loc = loc.strip().strip(".")
    return loc or "N/A"


def clean_field(value: str) -> str:
    """Strip prompt leakage from description / qualifications fields."""
    if not value or value.strip() in ("N/A", ""):
        return "N/A"
    if _PROMPT_LEAK_RE.search(value):
        return "N/A"
    return value.strip() or "N/A"


# Elements that start a new line in the page text. Keeping the lines lets the AI
# tell a job title from the location and date printed next to it; flattened into
# one line, it glued them together ("Software Engineer Karmiel (On-site)").
_BLOCK_TAGS = ["p", "div", "li", "ul", "ol", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
               "section", "article", "br", "dt", "dd", "table", "header", "main", "form", "label", "button"]


def clean_lines(text: str) -> str:
    """Unescape and drop HTML comments; collapse spaces within each line and drop blank lines."""
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    lines = (re.sub(r"[^\S\n]+", " ", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def extract_visible_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "noscript"]):
        tag.decompose()
    for comment in soup.find_all(string=lambda t: isinstance(t, Comment)):
        comment.extract()
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before(NavigableString("\n"))
        tag.insert_after(NavigableString("\n"))
    return clean_lines(soup.get_text(separator=" "))


# Words that only restate the country or work mode. The AI words the same place
# differently from run to run ("Yokneam Ilit, Israel. On-site", "Yokneam Ilit
# (On-site)"), so these are left out of the dedup key.
_LOCATION_NOISE_RE = re.compile(r"\b(israel|il|isr|on site|onsite|hybrid|district)\b|ישראל")


def _norm_words(text: str) -> str:
    """Case- and punctuation-insensitive form of a text, words separated by single spaces."""
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text or "").casefold()).strip()


def location_key(location: str) -> str:
    """The place in a location string, without the country or work-mode words around it."""
    words = _norm_words(location).replace("illit", "ilit")
    return re.sub(r"\s+", "", _LOCATION_NOISE_RE.sub(" ", words))


def create_job_id(title: str, company: str, location: str) -> str:
    """MD5-based dedup key."""
    raw = f"{title}_{company}_{location_key(location)}".lower().strip()
    # \w keeps Hebrew letters; [a-z0-9] used to erase them, so every Hebrew-titled
    # job at the same company+location collapsed into one ID. IDs are recomputed
    # from the sheet each run, so changing this doesn't orphan existing rows.
    raw = re.sub(r"[^\w]", "", raw)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def job_link_id(title: str, url: str) -> str:
    """Second dedup key for jobs with their own link: the same title at the same
    link is the same job, however the AI worded its location."""
    return "link:" + hashlib.md5(f"{_norm_words(title)}|{url.strip().rstrip('/')}".encode("utf-8")).hexdigest()


def extract_company_from_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower()
        # Strip common prefixes iteratively (handles www.careers.philips.com)
        for prefix in ("www.", "careers.", "jobs.", "career.", "apply."):
            if domain.startswith(prefix):
                domain = domain[len(prefix):]
        bare = domain

        # --- ATS platforms: company name is in the URL path, not the domain ---
        if any(ats in bare for ats in ATS_PATH_DOMAINS):
            parts = [p for p in parsed.path.strip("/").split("/") if p]
            # comeet.com/jobs/<company>/...  greenhouse.io/embed/job_board?for=<company>
            candidate = None
            if "for=" in parsed.query:
                m = re.search(r"for=([^&]+)", parsed.query)
                if m:
                    candidate = m.group(1)
            if not candidate and len(parts) >= 2:
                # skip generic path segments like "jobs", "embed", "job_board"
                skip = {"jobs", "embed", "job_board", "careers", "apply", "j", "o"}
                for p in parts:
                    if p.lower() not in skip:
                        candidate = p
                        break
            if candidate:
                return re.sub(r"[-_]", " ", candidate).title()

        # --- Display names for domains, from local_config.json ("company_names") ---
        name = bare.split(".")[0]
        return LOCAL_CONFIG.get("company_names", {}).get(name, name.title())
    except Exception:
        return "Unknown"


# =============================================================================
# Role classification
# =============================================================================

def is_software_role(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in SW_KEYWORDS)


def is_israeli_location(location: str, source_domain: str = "") -> bool:
    # If the source is a known Israel-only domain, skip the location field
    # entirely -- the AI often returns N/A when location isn't shown inline.
    if source_domain and source_domain in ISRAEL_ONLY_DOMAINS:
        return True
    if not location or location.strip() in ("", "N/A"):
        # source_domain is only set for company_urls.txt pages, which are curated
        # Israeli/Israel-filtered pages -- there a missing location means "not shown
        # on the listing", not "abroad". JobSpy results keep the strict check.
        return bool(source_domain)
    loc = location.lower()
    if "israel" in loc or "\u05d9\u05e9\u05e8\u05d0\u05dc" in location:
        return True
    # ", il" / " il" at the end is the ISO-3166-1 alpha-2 code LinkedIn etc. use
    # e.g. "Tel-Aviv, IL" -- safe as a suffix check, won't match "Brazil" etc.
    if loc.endswith(", il") or loc.endswith(" il"):
        return True
    plain = " ".join(loc.replace("-", " ").replace("־", " ").split())   # "Ramat-Gan" = "Ramat Gan"
    return (any(city in loc or city in plain for city in ISRAELI_CITIES)
            or bool(ISRAELI_PLACE_WORDS.search(plain))
            or any(city in plain for city in ISRAELI_CITIES_HE))


def title_can_pass(title: str) -> bool:
    """Cheap title-only check, so feeds skip fetching full postings that filter_jobs would reject."""
    return classify_role(title) is not None and (
        is_software_role(title)
        or title_judge.is_software(title, "", OLLAMA_CONFIG, logging.getLogger("job_scraper")))


def is_student_role(title: str) -> bool:
    return bool(STUDENT_KEYWORDS.search(title) or STUDENT_KEYWORDS_HE.search(title))


def classify_role(title: str) -> str | None:
    """
    Return TAB_JUNIOR, or None to reject.

    Logic:
      - Student/intern keywords → reject (None) -- no longer wanted
      - Senior keywords         → reject (None) -- not a junior role
      - Junior keywords         → TAB_JUNIOR
      - No keywords match       → TAB_JUNIOR (e.g. plain "Software Engineer")
    """
    if is_student_role(title):
        return None
    if SENIOR_KEYWORDS.search(title) or SENIOR_KEYWORDS_HE.search(title):
        return None   # senior/principal/lead/director -- skip
    if JUNIOR_KEYWORDS.search(title) or JUNIOR_KEYWORDS_HE.search(title):
        return TAB_JUNIOR
    # Unclassified: no junior OR senior signal. Keep in Junior_Jobs as a
    # potential entry-level role (e.g. plain "Software Engineer").
    return TAB_JUNIOR


# Experience a posting asks for. A job that wants this many years or more is closed
# to a junior, so it is dropped; up to three years is fine,
# but not a range that starts there ("3-5 years").
MAX_YEARS_ALLOWED = 3

_NUMBER_WORDS = {
    "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "שלוש": 3, "שלושה": 3, "ארבע": 4, "ארבעה": 4, "חמש": 5, "חמישה": 5, "שש": 6, "שישה": 6,
    "שבע": 7, "שבעה": 7, "שמונה": 8, "תשע": 9, "תשעה": 9, "עשר": 10, "עשרה": 10,
}
_NUMBER = r"\d{1,2}|" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))
_YEARS_RE = re.compile(
    rf"(?<![\w.])(?P<over>(?:over|more than|מעל)\s+)?(?P<lo>{_NUMBER})\s*\+?\s*"
    rf"(?:(?:-|to|עד)\s*(?P<hi>{_NUMBER})\s*\+?\s*)?(?:years?|yrs?|שנים|שנות|שנה)(?!\w)", re.IGNORECASE)
_UPPER_LIMIT_RE = re.compile(r"(?:up to|less than|under|at most|maximum|max|עד|פחות מ)\W*$", re.IGNORECASE)
_EXPERIENCE_RE = re.compile(r"experience|ניסיון|hands-on|track record|expertise|background", re.IGNORECASE)
_OPTIONAL_RE = re.compile(r"\b(?:advantage|plus|preferred|preferably|desirable|bonus|nice to have)\b"
                          r"|יתרון|רצוי|עדיף", re.IGNORECASE)
_SEGMENT_RE = re.compile(r"[\n•;]|(?<=[.!?])\s+")
# A requirements field is often one comma-separated list; a decimal comma is left alone.
_ITEM_RE = re.compile(_SEGMENT_RE.pattern + r"|,(?!\d)")


def required_years(text: str, requirements_list: bool = False) -> int | None:
    """The most years of experience the text asks for as a minimum, or None. A range
    counts by its low end ("2-4 years" is 2), except that one starting at the limit wants
    more than the limit ("3-5 years" is 4); "over 2 years" is 3. Skips sentences
    that only call it an advantage, "up to" limits, and numbers over 10 (a company's age),
    unless the requirements list itself asks for them as experience ("12+ years of experience").

    A number counts only next to experience wording, unless requirements_list says the
    text is the job's requirements ("5+ years, Python"). There each comma-separated item
    stands alone, so "Kubernetes an advantage" doesn't excuse the years before it."""
    text = re.sub(r"\\(?=[^\w\s])", "", str(text or ""))   # markdown escapes: 0\-2
    text = re.sub(r"[\u2010-\u2015\u2212~]", "-", text)    # every dash, and ~, as "-"
    wanted = None
    for segment in (_ITEM_RE if requirements_list else _SEGMENT_RE).split(text):
        if not (requirements_list or _EXPERIENCE_RE.search(segment)) or _OPTIONAL_RE.search(segment):
            continue
        for m in _YEARS_RE.finditer(segment):
            low = m["lo"].casefold()
            years = int(low) if low.isdigit() else _NUMBER_WORDS[low]
            is_age = years > 10 and not (requirements_list and years <= 20 and _EXPERIENCE_RE.search(segment))
            if is_age or _UPPER_LIMIT_RE.search(segment[:m.start()]):
                continue
            years += bool(m["over"])
            high = (m["hi"] or "0").casefold()
            if years == MAX_YEARS_ALLOWED and (int(high) if high.isdigit() else _NUMBER_WORDS[high]) > years:
                years += 1
            if wanted is None or years > wanted:
                wanted = years
    return wanted


def normalize_date_posted(raw: str, reference: datetime) -> str:
    """
    Convert date_posted to YYYY-MM-DD. The AI is asked to already return this
    format, but some ATS pages (Workday in particular) only show relative
    text like "Posted Today" / "Posted 3 Days Ago", which the AI sometimes
    echoes back verbatim instead of resolving. `reference` is the date the
    page was scraped -- what that relative text is actually relative to.
    Falls back to "N/A" when there's no exact day count to anchor to
    (e.g. "30+ Days Ago"), rather than writing a misleadingly precise date.
    """
    raw = (raw or "").strip()
    if not raw or raw == "N/A":
        return "N/A"
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw

    low = raw.lower()
    if "today" in low:
        return reference.strftime("%Y-%m-%d")
    if "yesterday" in low:
        return (reference - timedelta(days=1)).strftime("%Y-%m-%d")

    m = re.search(r"(\d+)\s*\+?\s*days?\s+ago", low)
    if m and "+" not in low:
        return (reference - timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")

    return "N/A"


def is_current_year(date_str: str) -> bool:
    """Return True if date_str contains the current year, or is empty/unknown."""
    if not date_str or date_str.strip() in ("", "N/A", "**PDNA**"):
        return True  # no date = don't discard
    year_match = re.search(r"20(\d{2})", date_str)
    if year_match:
        return int(f"20{year_match.group(1)}") >= datetime.now().year
    return True


# =============================================================================
# Scraping
# =============================================================================

def _build_chrome_options() -> Options:
    opts = Options()
    opts.binary_location = CHROME_EXE
    opts.add_argument("--headless=new")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument(f"--user-agent={HEADERS['User-Agent']}")
    opts.add_argument("--disable-logging")
    opts.add_argument("--log-level=3")
    opts.add_argument("--disable-extensions")
    opts.add_argument("--disable-background-networking")
    opts.add_argument("--disable-features=TranslateUI")
    # Note: excludeSwitches/useAutomationExtension are intentionally omitted --
    # useAutomationExtension was removed in Chrome ~111 and passing it causes
    # Chrome 112+ to exit immediately during session creation.
    opts.add_experimental_option("prefs", {
        "profile.managed_default_content_settings.images": 2,
        "profile.default_content_setting_values.notifications": 2,
    })
    return opts


# Single JS call checking all known ATS job content selectors at once.
# Returns innerText of first matching element with >200 chars, or empty string.
_JOB_SELECTORS_JS = """
(function() {
    var s = [
        '[data-automation-id=\"jobPostingDescription\"]',
        '[data-automation-id=\"job-posting-description\"]',
        '.wd-text',
        '.jdp-description-jobDescription',
        '.jd-info-jobDescription',
        '[class*=\"jobDescription\"]',
        '[class*=\"job-description\"]',
        '#content .job-post',
        '.job-post-content',
        '.posting-description',
        '.content-wrapper .section-wrapper',
        '.co-position-description',
        '.job-description',
        '#job-description',
        '#jobDescription',
        '[itemprop=\"description\"]',
        'article.job'
    ];
    for (var i = 0; i < s.length; i++) {
        var el = document.querySelector(s[i]);
        if (el && el.innerText && el.innerText.trim().length > 200) {
            return el.innerText.trim();
        }
    }
    return '';
})();
"""


def _smart_wait(driver, log: logging.Logger) -> int:
    """
    Poll every JS_SMART_WAIT_POLL seconds for two signals:

    Signal 1 -- Known job element appeared (fast path):
      Fires a single JS call checking all known ATS job content selectors.
      Exits immediately when any selector yields >200 chars. Handles Workday,
      Greenhouse, Lever, Phenom, Oracle HCM, Comeet and generic patterns.

    Signal 2 -- Body text volume stable (fallback):
      For sites not covered by known selectors, waits until body.innerText
      reaches MIN_CONTENT chars and hasn't grown for JS_STABLE_ROUNDS polls.

    Returns final char count.
    """
    elapsed = last_len = stable = 0
    while elapsed < JS_SMART_WAIT_MAX:
        time.sleep(JS_SMART_WAIT_POLL)
        elapsed += JS_SMART_WAIT_POLL
        # Signal 1: known job element check (one JS round-trip)
        # driver.execute_script returns None if the script errors inside the browser
        # so we check the return value rather than catching an exception.
        job_text = driver.execute_script(_JOB_SELECTORS_JS)
        if job_text and len(job_text) > 200:
            log.debug("[smart-wait] Job element detected after %.0fs (%d chars)", elapsed, len(job_text))
            return len(job_text)

        # Signal 2: body text volume + stability
        body = driver.execute_script("return document.body ? document.body.innerText : '';")
        cur = len(body or "")

        log.debug("[smart-wait] %.0fs | %d chars | stable %d/%d", elapsed, cur, stable, JS_STABLE_ROUNDS)
        if cur >= MIN_CONTENT:
            stable = stable + 1 if cur == last_len else 0
            if stable >= JS_STABLE_ROUNDS:
                log.debug("[smart-wait] Stable at %d chars after %.0fs", cur, elapsed)
                return cur
        else:
            stable = 0
        last_len = cur
    log.debug("[smart-wait] Timeout at %d chars", last_len)
    return last_len


def _scroll_page(driver) -> bool:
    """
    Scroll to trigger lazy-loaded content.
    Returns True if scroll succeeded, False if the driver is no longer usable.
    Does not raise -- uses return value so callers can decide what to do.
    """
    result = driver.execute_script("return document.body ? true : false;")
    if not result:
        return False
    driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
    time.sleep(1)
    driver.execute_script("window.scrollTo(0, 0);")
    return True


def _is_js_rendered(url: str) -> bool:
    """Return True if URL belongs to a known JS-rendered ATS platform."""
    url_lower = url.lower()
    return any(domain in url_lower for domain in JS_RENDERED_DOMAINS)


def _is_shell_page(text: str) -> bool:
    """
    Return True if extracted text looks like a page shell rather than real
    job content -- enough chars to pass MIN_CONTENT but no job vocabulary.
    Catches custom-domain ATS sites that serve a JS shell whose navigation
    text alone exceeds the length threshold.
    """
    JOB_VOCAB = [
        "responsibilities", "requirements", "qualifications", "experience",
        "skills", "you will", "we are looking", "what you'll", "what you will",
        "the role", "about the role", "job description", "what we offer",
        "minimum", "preferred", "bachelor", "degree", "years of",
    ]
    text_lower = text.lower()
    return sum(1 for word in JOB_VOCAB if word in text_lower) < 2


def scrape_with_requests(url: str, log: logging.Logger):
    """Fast path: one HTTP request with a Chrome-like handshake (curl_cffi when
    installed). Returns (text, soup, hint) or (None, None, hint)."""
    for attempt in range(2):
        try:
            resp = job_feeds.http_get(url, timeout=20)
            code = resp.status_code
            if code in (404, 410):
                log.warning("[requests] Dead URL (%d) -- skipping all tiers", code)
                return None, None, "dead"
            if code in (403, 429):
                log.warning("[requests] Bot-blocked (%d) -- skipping Selenium, jumping to UC", code)
                return None, None, "bot"
            if code >= 400:
                log.warning("[requests] HTTP %d on attempt %d", code, attempt + 1)
                continue
            if (resp.encoding or "").lower() in ("latin-1", "iso-8859-1") and hasattr(resp, "apparent_encoding"):
                resp.encoding = resp.apparent_encoding
            if is_cloudflare_page(resp.text):
                log.warning("[requests] Cloudflare detected -- escalating")
                return None, None, None
            soup = BeautifulSoup(resp.text, "html.parser")
            note_page_address(soup, str(getattr(resp, "url", "") or url))
            text = extract_visible_text(soup)
            if is_error_page(text):
                log.warning("[requests] Got a server error page -- escalating")
                return None, None, None
            log.debug("[requests] OK -- %d chars", len(text))
            return text, soup, None
        except Exception as e:
            log.warning("[requests] Error attempt %d: %s", attempt + 1, str(e)[:150])
            if attempt == 0:
                time.sleep(1)
    return None, None, None


# ---------------------------------------------------------------------------
# Driver context managers -- guarantee Chrome process cleanup no matter what
# ---------------------------------------------------------------------------

@contextmanager
def _selenium_driver(log: logging.Logger):
    """
    Context manager that creates a Selenium Chrome driver and guarantees
    cleanup at the OS process level, not just at the driver.quit() level.

    The key insight: driver.quit() sends a graceful shutdown signal but can
    fail silently on Windows, especially if the page load is still in progress.
    We track the ChromeDriver PID before yielding, and after the with-block
    exits (for any reason -- normal return, exception, timeout, anything),
    we verify the process is actually gone and force-kill it if not.

    Usage:
        with _selenium_driver(log) as driver:
            if driver is None:
                return None, None   # selenium not available or failed to start
            driver.get(url)
            ...
    """
    if not SELENIUM_AVAILABLE:
        log.warning("[selenium] Not installed")
        yield None
        return

    driver = None
    driver_pid = None

    driver = webdriver.Chrome(service=Service(CHROMEDRIVER_EXE), options=_build_chrome_options())
    # Record the chromedriver PID immediately after launch so we can kill
    # it by PID if quit() fails later.
    driver_pid = driver.service.process.pid if driver.service.process else None

    try:
        yield driver
    finally:
        # Step 1: attempt graceful quit
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass  # expected to sometimes fail -- that's why we have step 2

        # Step 2: verify the chromedriver process is actually dead.
        # If it's still alive, kill it and all its children (Chrome renderers etc.)
        if driver_pid is not None:
            _force_kill_pid(driver_pid, log, label="selenium")

        # Step 3: sweep the pinned Chrome's leftovers. chromedriver exiting does not guarantee Chrome's
        # own process tree is gone -- the crashpad-handler subprocess is designed
        # to detach and outlive the browser it monitors, so it (and sometimes the
        # GPU/renderer processes) can survive even a clean driver.quit(). Since
        # driver_pid only ever tracked chromedriver, not chrome.exe itself, this
        # is the only thing that actually catches those survivors.
        kill_orphan_chromes(log)


def _get_chrome_major_version(log: logging.Logger) -> int | None:
    """
    Read the pinned Chrome binary's major version without executing it.
    undetected-chromedriver's own auto-detection doesn't recognise a
    portable binary outside the normal install path and silently falls
    back to a stale hardcoded default ("assuming chrome 108 or higher"),
    which breaks the entire UC tier for any site that reaches it.
    """
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Item '{CHROME_EXE}').VersionInfo.FileVersion"],
            capture_output=True, text=True, timeout=10,
        )
        return int(result.stdout.strip().split(".")[0])
    except Exception as e:
        log.debug("[uc] Could not read Chrome version: %s", e)
        return None


@contextmanager
def _uc_driver(log: logging.Logger):
    """
    Context manager for undetected-chromedriver. Same guarantee as
    _selenium_driver -- OS-level process cleanup after every use.

    UC is more prone to leaving zombie processes than regular Selenium because
    its stealth patching interferes with Chrome's normal shutdown sequence.
    The force-kill step here is especially important.
    """
    if not UC_AVAILABLE:
        log.warning("[uc] undetected-chromedriver not installed")
        yield None
        return

    driver = None
    driver_pid = None

    class SandboxedOptions(uc.ChromeOptions):
        """uc adds --no-sandbox even with no_sandbox=False."""
        def add_argument(self, argument):
            if argument != "--no-sandbox":
                super().add_argument(argument)

    opts = SandboxedOptions()
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1920,1080")

    driver = uc.Chrome(
        options=opts,
        headless=True,
        no_sandbox=False,
        driver_executable_path=CHROMEDRIVER_EXE,
        browser_executable_path=CHROME_EXE,
        version_main=_get_chrome_major_version(log),
    )
    driver_pid = driver.service.process.pid if driver.service.process else None

    try:
        yield driver
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass

        if driver_pid is not None:
            _force_kill_pid(driver_pid, log, label="uc")

        # Sweep the leftovers -- see comment in _selenium_driver's finally block.
        kill_orphan_chromes(log)


def _force_kill_pid(pid: int, log: logging.Logger, label: str = "") -> None:
    """
    Kill a process and all its children by PID using taskkill on Windows.
    This is the nuclear option -- it guarantees no orphan Chrome processes
    regardless of what state the driver is in.

    We use taskkill /T (terminate tree) which kills the process AND every
    child process it spawned (Chrome renderers, GPU processes, etc.).

    On non-Windows systems falls back to os.kill with SIGTERM then SIGKILL.
    """
    prefix = f"[{label}] " if label else ""
    try:
        if sys.platform == "win32":
            # /F = force, /T = include child processes, /PID = target by PID
            result = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
            if result.returncode == 0:
                log.debug("%sForce-killed driver process tree (PID %d)", prefix, pid)
            else:
                # returncode 128 means the process was already gone -- that's fine
                if b"not found" not in result.stderr.lower() and result.returncode != 128:
                    log.warning("%staskkill returned %d for PID %d", prefix, result.returncode, pid)
        else:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # already dead, which is what we wanted
    except (ProcessLookupError, PermissionError):
        pass  # process already gone -- this is the happy path
    except Exception as e:
        log.warning("%sUnexpected error killing PID %d: %s", prefix, pid, e)


def scrape_with_selenium(url: str, log: logging.Logger):
    """
    Selenium fallback. Returns (text, soup) or (None, None).
    Uses _selenium_driver context manager to guarantee Chrome cleanup.
    Control flow is explicit -- no exceptions used for routing.
    """
    with _selenium_driver(log) as driver:
        if driver is None:
            return None, None

        driver.set_page_load_timeout(30)
        driver.get(url)

        # Wait for body rather than catching TimeoutException
        body_present = WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        if not body_present:
            log.warning("[selenium] Body never appeared")
            return None, None

        _scroll_page(driver)
        _smart_wait(driver, log)

        page_html = driver.page_source
        if not page_html or is_cloudflare_page(page_html):
            log.warning("[selenium] Cloudflare detected or empty page -- escalating")
            return None, None

        soup = BeautifulSoup(page_html, "html.parser")
        note_page_address(soup, driver.current_url or url)
        text = extract_visible_text(soup)
        if is_error_page(text):
            log.warning("[selenium] Got a server error page -- escalating")
            return None, None
        log.debug("[selenium] OK -- %d chars", len(text))
        return text, soup


def scrape_with_uc(url: str, log: logging.Logger):
    """
    undetected-chromedriver last resort. Returns (text, soup) or (None, None).
    Uses _uc_driver context manager to guarantee Chrome cleanup.
    """
    log.info("[uc] Attempting bypass scrape...")

    with _uc_driver(log) as driver:
        if driver is None:
            return None, None

        driver.set_page_load_timeout(40)
        driver.get(url)
        time.sleep(6)
        _scroll_page(driver)
        _smart_wait(driver, log)

        page_html = driver.page_source
        if not page_html or is_cloudflare_page(page_html):
            log.warning("[uc] Still blocked by Cloudflare")
            return None, None

        soup = BeautifulSoup(page_html, "html.parser")
        note_page_address(soup, driver.current_url or url)
        text = extract_visible_text(soup)
        if is_error_page(text):
            log.warning("[uc] Got a server error page -- giving up")
            return None, None
        log.debug("[uc] OK -- %d chars", len(text))
        return text, soup


def _enough_text(text, tier: str, log: logging.Logger) -> bool:
    """Whether a tier's page has enough text to read jobs from; says so when it came up short."""
    if text and len(text) >= MIN_CONTENT:
        return True
    if text:
        log.info("[scrape] %s: only %d characters of text (need %d)", tier, len(text), MIN_CONTENT)
    return False


def scrape_page(url: str, log: logging.Logger):
    """
    Try requests -> Selenium -> undetected-chromedriver.
    Returns (text, soup) or (None, None).
    """
    domain = urlparse(url).netloc.lower()
    if any(blocked in domain for blocked in BLOCKED_DOMAINS):
        log.warning("[scrape] Skipping blocked domain: %s", domain)
        return None, None

    # Attempt 1 (skipped for known JS-rendered platforms)
    if _is_js_rendered(url):
        log.info("[scrape] Known JS-rendered platform -- skipping requests")
    else:
        text, soup, fail_type = scrape_with_requests(url, log)
        if fail_type == "dead":
            log.warning("[scrape] Hard 404/410 -- aborting all tiers")
            return None, None
        if fail_type == "bot":
            log.info("[scrape] Bot-block detected -- jumping directly to UC")
            text, soup = scrape_with_uc(url, log)
            if text and len(text) >= MIN_CONTENT:
                return text, soup
            return None, None
        if _enough_text(text, "requests", log):
            if _is_shell_page(text):
                log.info("[scrape] Shell page detected (no job vocabulary) -- escalating to Selenium")
            else:
                return text, soup

    # Attempt 2
    log.info("[scrape] Falling back to Selenium...")
    text, soup = scrape_with_selenium(url, log)
    if _enough_text(text, "selenium", log):
        return text, soup

    # Attempt 3
    log.info("[scrape] Falling back to undetected-chromedriver...")
    text, soup = scrape_with_uc(url, log)
    if _enough_text(text, "uc", log):
        return text, soup

    return None, None


# =============================================================================
# AI extraction (Ollama / Qwen2.5:7b via HTTP)
# =============================================================================

EXTRACTION_PROMPT = """\
You are a structured job listing extractor. Analyze the career page content below and extract ALL software engineering job postings you can find.

Company hint: {company}
Source URL: {url}

--- PAGE CONTENT ---
{content}
--- END CONTENT ---

Return ONLY a valid JSON object in this exact format -- no preamble, no markdown fences:
{{
  "jobs": [
    {{
      "title": "Exact job title as listed",
      "location": "City, Country. Use 'Remote' if remote. 'N/A' if not found.",
      "description": "1-2 sentence summary of what the role involves.",
      "qualifications": "Key requirements comma-separated, including the years of experience asked for, as written (e.g. '3+ years'). 'N/A' if not found.",
      "date_posted": "Date in YYYY-MM-DD format if listed, otherwise 'N/A'",
      "ref": "The job's reference/ID number exactly as shown (e.g. 12345 from 'Job No. 12345'). 'N/A' if none."
    }}
  ]
}}

Rules:
- Include ONLY software engineering roles (developers, engineers, QA, DevOps, ML, embedded).
- Skip student, intern and trainee positions.
- Include ONLY roles based in Israel or with Israeli cities mentioned.
- If you find no qualifying jobs, return {{"jobs": []}}
- For Israeli locations, use common English spellings (Tel Aviv, Haifa, Beer Sheva, Herzliya, Raanana, Netanya, Petah Tikva).
- "title" is the job title only: no location, date, company name or department.
- Do NOT invent jobs that are not clearly listed in the content.
- Skip blog posts, employee stories, news and articles, even when they name a role ("From Intern to Engineer at ..."): include only open positions someone can apply for.
- Output ONLY the JSON object.
"""


# Long pages are sent in overlapping chunks rather than one big prompt: a 7B
# model extracts poorly from very long input, and each chunk keeps the prompt
# at the size num_ctx=12288 was sized for.
# Ollama constrains generation to this shape, so field names and types can't
# drift (the prompt still explains what each field means).
# "ref" (the job's number on the page) only tells same-titled postings apart; the
# job's link is read from the page's HTML afterwards (see assign_job_links).
_JOB_FIELDS = ("title", "location", "description", "qualifications", "date_posted", "ref")
JOB_LIST_SCHEMA = {
    "type": "object",
    "properties": {"jobs": {"type": "array", "items": {
        "type": "object",
        "properties": {f: {"type": "string"} for f in _JOB_FIELDS},
        "required": list(_JOB_FIELDS),
    }}},
    "required": ["jobs"],
}

CHUNK_SIZE    = 8000
CHUNK_OVERLAP = 400    # so a listing straddling a boundary appears whole in one chunk
MAX_CHUNKS    = 4      # 32k chars per page; caps run time on huge pages


def _split_content(content: str) -> list:
    chunks = []
    start = 0
    while start < len(content) and len(chunks) < MAX_CHUNKS:
        end = min(start + CHUNK_SIZE, len(content))
        if end < len(content):
            # cut between lines (each listing line stays whole), else between words
            cut = content.rfind("\n", start + CHUNK_SIZE // 2, end)
            if cut == -1:
                cut = content.rfind(" ", start + CHUNK_SIZE // 2, end)
            if cut != -1:
                end = cut
        chunks.append(content[start:end])
        if end >= len(content):
            break
        start = end - CHUNK_OVERLAP
    return chunks


def call_ollama(content: str, company: str, url: str, log: logging.Logger):
    """Send scraped content to Ollama (chunked if long) and return merged job dicts."""
    chunks = _split_content(content)
    covered = sum(len(c) for c in chunks) - CHUNK_OVERLAP * (len(chunks) - 1)
    if len(chunks) > 1:
        log.info("[ai] Page is %d chars -- analyzing in %d chunks", len(content), len(chunks))
    if covered < len(content):
        log.info("[ai] Page content cut from %d to %d chars", len(content), covered)

    jobs, seen = [], set()
    for chunk in chunks:
        for job in _call_ollama_once(chunk, company, url, log):
            key = (str(job.get("title", "")).strip().lower(), _job_ref(job.get("ref")))
            if key not in seen:
                seen.add(key)
                jobs.append(job)
    return jobs


def _call_ollama_once(content: str, company: str, url: str, log: logging.Logger):
    """Send one chunk of page content to Ollama and return its list of job dicts."""
    prompt = EXTRACTION_PROMPT.format(
        company=company,
        url=url,
        content=content,
    )

    base_url = OLLAMA_CONFIG["base_url"]
    model    = OLLAMA_CONFIG["model"]
    timeout  = OLLAMA_CONFIG["timeout"]

    log.info("[ai] Analyzing with %s...", model)

    # State lives outside the loop so a retry actually changes the next request.
    use_json_fmt = True
    num_predict  = 2048
    for _attempt in range(4):
        payload = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            # num_ctx must fit the ~8k-char prompt plus a 4096-token answer;
            # the server default (OLLAMA_CONTEXT_LENGTH=8192) is too tight for that.
            "options": {"temperature": 0.05, "top_p": 0.9,
                        "num_predict": num_predict, "num_ctx": 12288},
        }
        if use_json_fmt:
            payload["format"] = JOB_LIST_SCHEMA

        try:
            resp = requests.post(
                f"{base_url}/api/generate",
                json=payload,
                timeout=timeout,
            )
            if resp.status_code == 500 and use_json_fmt:
                log.debug("[ai] format=json not supported, retrying without...")
                use_json_fmt = False
                continue
            resp.raise_for_status()
            raw = resp.json().get("response", "")
            if not raw:
                log.error("[ai] Empty response from Ollama")
                return []
            result = _parse_ai_response(raw, log)
            if result is None:
                if num_predict < 4096:
                    log.warning("[ai] JSON truncated -- retrying with num_predict=4096")
                    num_predict = 4096
                    continue
                salvaged = _salvage_complete_jobs(raw)
                if salvaged:
                    log.warning("[ai] Answer cut off even at 4096 tokens -- kept %d complete jobs", len(salvaged))
                    return salvaged
                log.error("[ai] JSON parse failed even at 4096 tokens -- skipping")
                return []
            return result

        except requests.exceptions.ConnectionError:
            log.error("[ai] Cannot reach Ollama at %s -- is it running?", base_url)
            return []
        except requests.exceptions.Timeout:
            log.error("[ai] Ollama timed out after %ds", timeout)
            return []
        except requests.exceptions.HTTPError as e:
            log.error("[ai] HTTP error: %s | %s", e, resp.text[:200])
            if not use_json_fmt:
                return []
            use_json_fmt = False
        except requests.exceptions.RequestException as e:
            log.error("[ai] Request failed: %s", e)
            return []

    return []


def _parse_ai_response(raw: str, log: logging.Logger) -> list:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    # Strip trailing commas before } or ] (common LLM mistake)
    raw = re.sub(r",\s*([}\]])", r"\1", raw)

    start = raw.find("{")
    end   = raw.rfind("}") + 1
    if start == -1:
        log.warning("[ai] No JSON found in response")
        return []
    if end <= start:
        log.warning("[ai] JSON cut off before its first object closed")
        return None
    try:
        data = json.loads(raw[start:end])
        jobs = data.get("jobs", [])
        if not isinstance(jobs, list):
            return []
        return jobs
    except json.JSONDecodeError as e:
        log.warning("[ai] JSON parse error: %s", e)
        return None  # None = truncated/malformed; [] = valid empty list


def _salvage_complete_jobs(raw: str) -> list:
    """Return the jobs that were written out in full before an answer was cut off,
    so a page with too many listings for the token budget still yields most of them."""
    raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    raw = re.sub(r",\s*([}\]])", r"\1", raw)
    m = re.search(r'"jobs"\s*:\s*\[', raw)
    if not m:
        return []
    decoder = json.JSONDecoder()
    jobs, pos = [], m.end()
    while True:
        while pos < len(raw) and raw[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(raw) or raw[pos] != "{":
            break
        try:
            obj, pos = decoder.raw_decode(raw, pos)
        except json.JSONDecodeError:
            break  # the cut-off object
        if isinstance(obj, dict):
            jobs.append(obj)
    return jobs


# =============================================================================
# Per-job links for scraped pages
# =============================================================================
# The AI reads a page as text, so it never sees where links point: it returned the
# listing page's URL, and sometimes made one up. Each job's own link is taken from
# the page's HTML instead, and only when exactly one link clearly belongs to that
# job. Otherwise the job keeps the listing page's URL: a wrong link is worse than none.

_SKIP_HREF_RE = re.compile(r"^(#(?![/!])|mailto:|tel:|javascript:)", re.IGNORECASE)
LINK_CARD_MAX_LEVELS = 6   # how far up from a job's title to look for the card that holds its link


def _absolute_link(href: str, base_url: str) -> str:
    """Absolute form of a link, without its #fragment unless that is an app route (#/jobs/1)."""
    url, fragment = urldefrag(urljoin(base_url, href.strip()))
    return f"{url}#{fragment}" if fragment.startswith(("/", "!")) else url


def note_page_address(soup: BeautifulSoup, address: str) -> None:
    """Record the address a page was loaded from (after redirects) as its <base>, so
    relative links on it resolve to where they really point."""
    if soup is None or not address:
        return
    base = soup.find("base", href=True)
    if base is not None:
        base["href"] = urljoin(address, base["href"])
    else:
        soup.insert(0, soup.new_tag("base", href=address))


_SHARE_RE = re.compile(
    r"(facebook\.com/(sharer|share)|linkedin\.com/(shareArticle|sharing/share-offsite)"
    r"|whatsapp\.com/send|wa\.me/|(twitter|x)\.com/(intent/(tweet|post)|share)|(t|telegram)\.me/share)",
    re.IGNORECASE)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s\"'<>]+")


def _site(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _share_target(href: str, base_url: str) -> str | None:
    """The page a social share button shares, when it is on the page's own site.
    Some career sites show a job's own address only in these buttons."""
    for values in parse_qs(urlparse(href).query).values():
        for value in values:
            match = _URL_IN_TEXT_RE.search(value)
            if match and _site(match.group()) == _site(base_url):
                return match.group()
    return None


def page_links(root, base_url: str, page_url: str) -> list:
    """(absolute url, link text in _norm_words form) for each link under root that leads off the page.
    A social share button counts as a link to the page it shares, or is ignored."""
    here = {_absolute_link(u, base_url).rstrip("/") for u in (page_url, base_url)}
    links = []
    for a in root.find_all("a", href=True):
        href = a["href"].strip()
        if not href or _SKIP_HREF_RE.match(href):
            continue
        if _SHARE_RE.search(href):
            href = _share_target(href, base_url)
            if not href:
                continue
        url = _absolute_link(href, base_url)
        if url.rstrip("/") not in here:
            links.append((url, _norm_words(a.get_text(" "))))
    return links


def _title_elements(soup: BeautifulSoup) -> dict:
    """Map each short element text (in _norm_words form) to the innermost elements showing exactly it."""
    index = {}
    for el in soup.find_all(True):
        text = _norm_words(el.get_text(" "))
        if 3 <= len(text) <= 200:
            index.setdefault(text, []).append(el)
    for text, els in index.items():
        if len(els) > 1:   # drop wrappers whose only content is an inner element with the same text
            index[text] = [e for e in els if not any(o is not e and any(p is e for p in o.parents) for o in els)]
    return index


_REF_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\d[A-Za-z0-9_-]*")


def _job_ref(value) -> str | None:
    """The job number the AI copied from the page (the longest token with a digit), or None."""
    tokens = [t for t in _REF_TOKEN_RE.findall(str(value or "")) if len(t) >= 3]
    return max(tokens, key=len).casefold() if tokens else None


def _shows_ref(node, ref: str) -> bool:
    """Whether the block shows the job number as a whole token."""
    return re.search(rf"(?<![\w-]){re.escape(ref)}(?![\w-])", node.get_text(" ").casefold()) is not None


def _card_link(start, title_ids: set, unplaced: list, base_url: str, page_url: str,
               link_counts: Counter):
    """(link, card) for the card around a title element, or (None, None). Climbs until a
    block holds links; stops first at a block that holds another job's title."""
    node = start
    for _ in range(LINK_CARD_MAX_LEVELS):
        node = node.parent
        if node is None:
            break
        if any(id(d) in title_ids and d is not start for d in node.descendants):
            break   # reached a block that also holds another job
        if unplaced:   # titles the page doesn't show as an element of their own: look for their text
            text = f" {_norm_words(node.get_text(' '))} "
            if any(f" {t} " in text for t in unplaced):
                break
        inside = Counter(url for url, _ in page_links(node, base_url, page_url))
        own = {url for url, n in inside.items() if n == link_counts[url]}
        if own:
            # exactly one link, found nowhere else on the page; a card that also holds a
            # link shown elsewhere may have its real link there and a stray one here
            return (own.pop() if len(own) == 1 and len(inside) == 1 else None), node
    return None, None


def _match_job_link(title: str, ref: str | None, titles: list, links: list, link_counts: Counter,
                    base_url: str, page_url: str, title_index, title_ids) -> str | None:
    """The one link on the page that belongs to this job, or None when that isn't certain."""
    if len(title) < 3:
        return None
    others = [t for t in titles if t and t != title]
    longer = [t for t in others if f" {title} " in f" {t} "]   # other titles that contain this one
    # 1. a link whose text shows this title (and not a longer title that contains it)
    found = {url for url, text in links
             if f" {title} " in f" {text} " and not any(f" {t} " in f" {text} " for t in longer)}
    if len(found) == 1:
        return found.pop()
    if found and ref is None:
        return None   # two postings with one title and no job number: can't tell them apart
    # 2. the title shown by itself in a card: the one link only that card has. When
    #    several cards show the title, the job number picks the card.
    index = title_index()
    nodes = index.get(title, [])
    if not nodes or (len(nodes) > 1 and ref is None):
        return None
    unplaced = [t for t in others if t not in index]
    found = set()
    for node in nodes:
        url, card = _card_link(node, title_ids(), unplaced, base_url, page_url, link_counts)
        if url and (len(nodes) == 1 or _shows_ref(card, ref)):
            found.add(url)
    return found.pop() if len(found) == 1 else None


def assign_job_links(jobs: list, soup, page_url: str) -> int:
    """Set each scraped job's url to its own link on the page when one clearly belongs
    to it, otherwise to the listing page. Returns how many got their own link."""
    for job in jobs:
        job["url"] = page_url   # the AI never sees the page's links, so the listing is the safe default
    if soup is None or not jobs:
        return 0
    base = soup.find("base", href=True)
    base_url = urljoin(page_url, base["href"]) if base is not None else page_url
    links = page_links(soup, base_url, page_url)
    if not links:
        return 0
    link_counts = Counter(url for url, _ in links)
    titles = [_norm_words(str(job.get("title", ""))) for job in jobs]
    cache = {}

    def title_index():   # built only if some title needs it: it reads every element's text
        if "index" not in cache:
            cache["index"] = _title_elements(soup)
        return cache["index"]

    def title_ids():     # every element that shows one of the jobs' titles
        if "ids" not in cache:
            index = title_index()
            cache["ids"] = {id(el) for t in set(titles) for el in index.get(t, [])}
        return cache["ids"]

    linked = 0
    for job, title in zip(jobs, titles):
        url = _match_job_link(title, _job_ref(job.get("ref")), titles, links, link_counts,
                              base_url, page_url, title_index, title_ids)
        if url:
            job["url"] = url
            linked += 1
    return linked


# =============================================================================
# JobSpy / Indeed integration
# =============================================================================

JOBSPY_CONFIG = {
    "search_term":    "junior software engineer",   # shared by every site
    "location":       "Israel",
    "country_indeed": "Israel",
    "results_wanted": 30,   # per site
    "hours_old":      168,  # last 7 days
    # Glassdoor needs API auth, Bayt answers 403 from an Israeli IP, Google Jobs
    # returns nothing for Israel, and ZipRecruiter is US-only.
    "sites":          ["indeed", "linkedin"],
}


def _jobspy_row_to_job(row) -> dict:
    """
    Convert a single JobSpy DataFrame row (pandas Series) into the dict
    format expected by filter_jobs().
    """
    import pandas as pd

    def safe(val, fallback="N/A"):
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return fallback
        return str(val).strip() or fallback

    # Location: prefer city, fall back to country
    city    = safe(getattr(row, "city",    None), "")
    country = safe(getattr(row, "country", None), "")
    if city and country:
        location = f"{city}, {country}"
    elif city:
        location = city
    elif country:
        location = country
    else:
        location = "Israel"

    # Normalise date to YYYY-MM-DD
    date_posted = safe(getattr(row, "date_posted", None))
    if date_posted and date_posted != "N/A":
        try:
            import datetime as dt
            if hasattr(date_posted, "strftime"):
                date_posted = date_posted.strftime("%Y-%m-%d")
            else:
                parsed = dt.datetime.strptime(str(date_posted)[:10], "%Y-%m-%d")
                date_posted = parsed.strftime("%Y-%m-%d")
        except Exception:
            pass

    return {
        "title":          safe(getattr(row, "title",       None)),
        "company":        safe(getattr(row, "company",     None)),
        "location":       location,
        "description":    safe(getattr(row, "description", None)),
        "qualifications": "N/A",
        "date_posted":    date_posted,
        "url":            safe(getattr(row, "job_url",     None)),
    }


def _jobspy_call(site: str, log: logging.Logger):
    """
    Run a single JobSpy scrape for one site.
    Returns a DataFrame or None.
    """
    import warnings
    kwargs = dict(
        site_name          = [site],
        search_term        = JOBSPY_CONFIG["search_term"],
        location           = JOBSPY_CONFIG["location"],
        results_wanted     = JOBSPY_CONFIG["results_wanted"],
        hours_old          = JOBSPY_CONFIG["hours_old"],
        description_format = "markdown",
    )

    if site == "indeed":
        kwargs["country_indeed"] = JOBSPY_CONFIG["country_indeed"]

    if site == "linkedin":
        kwargs["fetch_description"] = True   # slower, but gives the full text

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return jobspy_scrape(**kwargs)
    except Exception as e:
        log.error("[jobspy] %s search failed: %s", site.capitalize(), e)
        return None


def run_jobspy(log: logging.Logger) -> list:
    """
    Run JobSpy searches on Indeed and LinkedIn for Israeli software roles.
    Returns a flat list of job dicts in filter_jobs() format.
    """
    if not JOBSPY_AVAILABLE:
        log.warning("[jobspy] python-jobspy not installed -- skipping (pip install python-jobspy)")
        return []

    all_jobs = []
    for site in JOBSPY_CONFIG["sites"]:
        log.info("[jobspy] %s: searching %r ...", site.capitalize(), JOBSPY_CONFIG["search_term"])
        df = _jobspy_call(site, log)

        if df is None or df.empty:
            log.info("[jobspy]   No results")
            continue

        log.info("[jobspy]   %d raw results", len(df))
        for _, row in df.iterrows():
            all_jobs.append(_jobspy_row_to_job(row))

    log.info("[jobspy] Total raw jobs across all sites: %d", len(all_jobs))
    return all_jobs


# =============================================================================
# Filtering & deduplication
# =============================================================================

def filter_jobs(jobs: list, existing_ids: set, log: logging.Logger, source_url: str = "") -> dict:
    """
    Filter raw AI output. Returns {"Junior_Jobs": [...]}.
    """
    results = {TAB_JUNIOR: []}
    source_domain = urlparse(source_url).netloc.removeprefix("www.") if source_url else ""
    scrape_time = datetime.now()
    skipped = Counter()

    for job in jobs:
        title    = str(job.get("title", "")).strip()
        location = clean_location(str(job.get("location", "")).strip())
        company  = str(job.get("company", "")).strip()

        if not title:
            continue

        # The keyword list first; the local model gets a say on what it turns down,
        # unless the job is out anyway (student, senior, abroad).
        if not is_software_role(title) and not (
                classify_role(title) and is_israeli_location(location, source_domain)
                and title_judge.is_software(title, company, OLLAMA_CONFIG, log)):
            log.info("[filter] SKIP non-SW:     %s", title)
            skipped["non-SW"] += 1
            continue

        if is_student_role(title):
            log.info("[filter] SKIP student:    %s", title)
            skipped["student"] += 1
            continue

        # Classify -- rejects senior/principal/lead/director roles
        tab = classify_role(title)
        if tab is None:
            log.info("[filter] SKIP senior/lead: %s", title)
            skipped["senior"] += 1
            continue

        if not is_israeli_location(location, source_domain):
            log.info("[filter] SKIP non-IL:     %s | %s", title, location)
            skipped["non-IL"] += 1
            continue

        date_posted = normalize_date_posted(str(job.get("date_posted", "")).strip(), scrape_time)
        if not is_current_year(date_posted):
            log.debug("[filter] Skipping old posting: %s | %s", title, date_posted)
            skipped["old"] += 1
            continue

        description    = clean_field(str(job.get("description",    "N/A")))
        qualifications = clean_field(str(job.get("qualifications", "N/A")))

        asked = (required_years(qualifications, requirements_list=True), required_years(description))
        years = max((y for y in asked if y is not None), default=None)
        if years is not None and years > MAX_YEARS_ALLOWED:
            log.info("[filter] SKIP %d+ years:   %s", years, title)
            skipped["years"] += 1
            continue

        job_id = create_job_id(title, company, location)
        job_url = str(job.get("url", "")).strip()
        own_link = job_url.startswith("http") and job_url.rstrip("/") != source_url.strip().rstrip("/")
        link_id = job_link_id(title, job_url) if own_link else None
        # Same title, company and place but each with a link of its own, both listed on
        # this page in this run (a staffing agency's two "SAP FI Consultant" openings):
        # two jobs. Rows from earlier runs or other sites have no such mark, so a job
        # also posted elsewhere stays a duplicate.
        twin_mark = f"own:{source_url.strip()}|{job_id}" if own_link and source_url.strip() else None
        twin = twin_mark in existing_ids
        if link_id in existing_ids or (job_id in existing_ids and not twin):
            log.debug("[filter] Duplicate: %s @ %s", title, company)
            skipped["dup"] += 1
            continue

        # Quality gate: skip hollow entries with no useful content at all
        if description == "N/A" and qualifications == "N/A" and not job_url:
            log.debug("[filter] Skipping hollow job (no description, qualifications or link): %s @ %s", title, company)
            skipped["hollow"] += 1
            continue

        if twin_mark and job_id not in existing_ids:
            existing_ids.add(twin_mark)   # first saved this run from this page, with its own link
        existing_ids.add(job_id)
        if link_id:
            existing_ids.add(link_id)

        results[tab].append({
            "date_posted":    date_posted or "N/A",
            "date_added":     scrape_time.strftime("%Y-%m-%d"),
            "company":        company or "N/A",
            "title":          title,
            "description":    description,
            "qualifications": qualifications,
            "location":       location,
            "url":            str(job.get("url", "")).strip(),
        })

    if jobs:
        kept = len(results[TAB_JUNIOR])
        log.info("[filter] kept %d | %s", kept,
                 " | ".join(f"{k} {skipped[k]}" for k in ("dup", "senior", "student", "years", "non-IL", "non-SW", "old", "hollow")))
    return results


# =============================================================================
# Google Sheets
# =============================================================================

def _get_gc() -> gspread.Client:
    creds_path = os.getenv("GOOGLE_SHEETS_CREDS")
    if not creds_path:
        raise RuntimeError("GOOGLE_SHEETS_CREDS environment variable not set")
    if not os.path.isfile(creds_path):
        raise RuntimeError(f"Credentials file not found: {creds_path}")
    return gspread.service_account(creds_path)


def _open_spreadsheet(gc: gspread.Client, sheet_ref: str):
    """Open by URL, key, or name."""
    if sheet_ref.startswith("http"):
        return gc.open_by_url(sheet_ref)
    if len(sheet_ref) > 25 and "/" not in sheet_ref:
        return gc.open_by_key(sheet_ref)
    return gc.open(sheet_ref)


def _get_or_create_tab(spreadsheet, tab_name: str, log: logging.Logger):
    """Return existing tab or create with headers + formatting."""
    try:
        ws = spreadsheet.worksheet(tab_name)
        log.info("[sheets] Using existing tab: %s", tab_name)
        # Add headers if empty
        if not ws.row_values(1):
            ws.append_row(SHEET_COLUMNS)
            _format_header(ws, log)
        return ws
    except gspread.exceptions.WorksheetNotFound:
        log.info("[sheets] Creating tab: %s", tab_name)
        ws = spreadsheet.add_worksheet(title=tab_name, rows=2000, cols=len(SHEET_COLUMNS))
        ws.append_row(SHEET_COLUMNS)
        _format_header(ws, log)
        return ws


def _format_header(ws, log: logging.Logger):
    """Bold header row, freeze, set column widths -- single batch_update call."""
    try:
        n_cols = len(SHEET_COLUMNS)
        dim_requests = [
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": ws.id, "dimension": "COLUMNS",
                        "startIndex": i, "endIndex": i + 1,
                    },
                    "properties": {"pixelSize": w},
                    "fields": "pixelSize",
                }
            }
            for i, w in enumerate(COL_WIDTHS)
        ]
        freeze = {
            "updateSheetProperties": {
                "properties": {
                    "sheetId": ws.id,
                    "gridProperties": {"frozenRowCount": 1},
                },
                "fields": "gridProperties.frozenRowCount",
            }
        }
        ws.spreadsheet.batch_update({"requests": dim_requests + [freeze]})

        col_letter = chr(ord("A") + n_cols - 1)
        ws.format(f"A1:{col_letter}1", {
            "backgroundColor": {"red": 0.78, "green": 0.78, "blue": 0.78},
            "textFormat": {"bold": True, "fontSize": 11},
            "horizontalAlignment": "CENTER",
            "verticalAlignment": "MIDDLE",
        })
    except Exception as e:
        log.warning("[sheets] Header formatting failed: %s", e)


def _build_row_format_requests(ws, row_number: int) -> list:
    """Return the batch_update request dicts for a single data row (does NOT call API)."""
    row_idx    = row_number - 1
    url_col_idx = SHEET_COLUMNS.index("URL")
    n_cols     = len(SHEET_COLUMNS)

    return [
        # All columns: wrap
        {
            "repeatCell": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": row_idx, "endRowIndex": row_number,
                    "startColumnIndex": 0, "endColumnIndex": n_cols,
                },
                "cell": {"userEnteredFormat": {
                    "wrapStrategy": "WRAP",
                    "verticalAlignment": "TOP",
                    "textFormat": {"fontSize": 10},
                }},
                "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,textFormat)",
            }
        },
        # URL column: clip instead of wrap
        {
            "repeatCell": {
                "range": {
                    "sheetId": ws.id,
                    "startRowIndex": row_idx, "endRowIndex": row_number,
                    "startColumnIndex": url_col_idx, "endColumnIndex": url_col_idx + 1,
                },
                "cell": {"userEnteredFormat": {
                    "wrapStrategy": "CLIP",
                    "verticalAlignment": "TOP",
                    "textFormat": {"fontSize": 9},
                }},
                "fields": "userEnteredFormat(wrapStrategy,verticalAlignment,textFormat)",
            }
        },
        # Row height cap
        {
            "updateDimensionProperties": {
                "range": {
                    "sheetId": ws.id, "dimension": "ROWS",
                    "startIndex": row_idx, "endIndex": row_number,
                },
                "properties": {"pixelSize": 120},
                "fields": "pixelSize",
            }
        },
    ]


def _build_url_hyperlink_request(ws, row_number: int, url: str) -> dict | None:
    """
    Return an updateCells request that turns a URL cell into a clickable
    =HYPERLINK() formula. Set via updateCells (not values.append/insert_rows),
    so it's unaffected by the RAW value_input_option used for the rest of the
    row -- plain text there is what keeps date strings and scraped description
    text from being misread as formulas.
    """
    if not url or url == "N/A":
        return None
    url_col_idx = SHEET_COLUMNS.index("URL")
    escaped = url.replace('"', '""')
    return {
        "updateCells": {
            "range": {
                "sheetId": ws.id,
                "startRowIndex": row_number - 1, "endRowIndex": row_number,
                "startColumnIndex": url_col_idx, "endColumnIndex": url_col_idx + 1,
            },
            "rows": [{"values": [{"userEnteredValue": {"formulaValue": f'=HYPERLINK("{escaped}")'}}]}],
            "fields": "userEnteredValue",
        }
    }


def load_existing_ids(worksheets: dict, log: logging.Logger) -> set:
    """
    Load existing job IDs from the sheet's tabs to prevent duplicates.
    Reads Title (col 4), Company (col 3), Location (col 7) -- 1-based -- and,
    for the second key, the URL (col 8).
    """
    existing = set()
    col_map = {
        "title":    SHEET_COLUMNS.index("Job Title") + 1,
        "company":  SHEET_COLUMNS.index("Company") + 1,
        "location": SHEET_COLUMNS.index("Location") + 1,
        "url":      SHEET_COLUMNS.index("URL") + 1,
    }
    for tab_name, ws in worksheets.items():
        try:
            all_rows = ws.get_all_values()
            for row in all_rows[1:]:  # skip header
                title    = row[col_map["title"] - 1]    if len(row) >= col_map["title"]    else ""
                company  = row[col_map["company"] - 1]  if len(row) >= col_map["company"]  else ""
                location = row[col_map["location"] - 1] if len(row) >= col_map["location"] else ""
                url      = row[col_map["url"] - 1]      if len(row) >= col_map["url"]      else ""
                if title and company:
                    existing.add(create_job_id(title, company, location))
                if title and url.startswith("http"):
                    existing.add(job_link_id(title, url))
        except Exception as e:
            log.warning("[sheets] Could not load existing jobs from %s: %s", tab_name, e)
    log.info("[sheets] Loaded %d existing job IDs", len(existing))
    return existing


def save_jobs_to_tab(ws, jobs: list, tab_name: str, log: logging.Logger) -> list:
    """Insert new jobs at the top of a tab (row 2, right after the header) in batches,
    so the sheet always reads newest-to-oldest, then format all new rows in ONE batch_update call.
    Returns the jobs that were written, in the given order."""
    if not jobs:
        return []

    log.info("[sheets] Saving %d jobs to %s...", len(jobs), tab_name)
    key_order = ["date_posted", "date_added", "company", "title",
                 "description", "qualifications", "location", "url"]
    rows = [[job.get(k, "") for k in key_order] for job in jobs]

    # --- Step 1: insert all data rows at row 2, in batches, with rate-limit retry ---
    # Batches are inserted in REVERSE order so the final on-sheet order (top to bottom)
    # still matches `rows`' original order, sitting as one block above the existing rows.
    BATCH = 10
    batches = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)]
    written = []
    for idx, batch in enumerate(reversed(batches)):
        start = (len(batches) - 1 - idx) * BATCH
        for attempt in range(3):
            try:
                ws.insert_rows(batch, row=2, value_input_option="RAW")
                written = jobs[start:start + BATCH] + written
                break
            except gspread.exceptions.APIError as e:
                if "429" in str(e):
                    wait = 30 if attempt > 0 else 15
                    log.warning("[sheets] Rate limit hit -- waiting %ds...", wait)
                    time.sleep(wait)
                else:
                    log.error("[sheets] API error: %s", e)
                    break
            except Exception as e:
                log.error("[sheets] Write error: %s", e)
                if attempt < 2:
                    time.sleep(5)

        if idx + 1 < len(batches):
            time.sleep(2)  # gentle pacing between batches

    # --- Step 2: format ALL new rows (row 2 .. 2+len(rows)-1) in a SINGLE batch_update call ---
    if rows:
        all_format_reqs = []
        for offset in range(len(rows)):
            row_number = 2 + offset
            all_format_reqs.extend(_build_row_format_requests(ws, row_number))
            hyperlink_req = _build_url_hyperlink_request(ws, row_number, jobs[offset].get("url", ""))
            if hyperlink_req:
                all_format_reqs.append(hyperlink_req)
        try:
            # Split into chunks of 100 requests to stay within API limits
            CHUNK = 100
            for i in range(0, len(all_format_reqs), CHUNK):
                ws.spreadsheet.batch_update({"requests": all_format_reqs[i:i + CHUNK]})
                if i + CHUNK < len(all_format_reqs):
                    time.sleep(2)
        except Exception as e:
            log.warning("[sheets] Batch row formatting failed: %s", e)

    if len(written) < len(jobs):
        log.error("[sheets] %d of %d jobs were NOT written to %s", len(jobs) - len(written), len(jobs), tab_name)
    log.info("[sheets] Done saving to %s", tab_name)
    return written


# =============================================================================
# URL loading
# =============================================================================

def load_urls(urls_file: str, log: logging.Logger) -> list:
    path = Path(urls_file)
    if not path.exists():
        # Create sample file
        path.write_text(
            "# Add career page URLs here, one per line\n"
            "# Lines starting with # are ignored\n",
            encoding="utf-8"
        )
        log.warning("[urls] %s not found -- created empty template", urls_file)
        return []

    urls = []
    for line in path.read_text(encoding="utf-8").splitlines():
        # " #" starts a trailing comment; a "#" inside a URL (a page anchor) has no space before it
        line = line.split(" #", 1)[0].strip()
        if line and not line.startswith("#"):
            # Skip obviously non-job URLs
            if "docs.google.com/spreadsheets" in line:
                log.debug("[urls] Skipping Google Sheets URL: %s", line[:60])
                continue
            urls.append(line)

    log.info("[urls] Loaded %d URLs", len(urls))
    return urls


# =============================================================================
# Main
# =============================================================================

def kill_orphan_chromes(log: logging.Logger) -> None:
    """
    Kill any Chrome or ChromeDriver processes left over from previous runs
    before we start a new one. This is a safety net for the case where the
    script was interrupted mid-run (Ctrl+C, crash, Task Scheduler kill, etc.)
    and the context managers didn't get a chance to clean up.

    Only processes started from the scraper's own chrome/ folder are killed, so a
    Chrome the user has open is left alone.
    """
    if sys.platform != "win32":
        return  # the pinned Chrome is a Windows build

    folder = str(_CHROME_DIR.resolve()).replace("'", "''") + "\\"
    command = (
        "$p = @(Get-Process chrome,chromedriver -ErrorAction SilentlyContinue | Where-Object "
        f"{{ $_.Path -and $_.Path.StartsWith('{folder}', [StringComparison]::OrdinalIgnoreCase) }}); "
        "$p | Stop-Process -Force -ErrorAction SilentlyContinue; $p.Count"
    )
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                                capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("[startup] Could not clean up leftover Chrome processes: %s", e)
        return
    if result.stdout.strip() not in ("", "0"):
        log.info("[startup] Cleaned up orphan Chrome processes from previous run")
        time.sleep(1)  # brief pause to let OS fully release ports/handles


GAME_CHECK_INTERVAL  = 60   # seconds between checks while paused
RUN_DEADLINE_MINUTES = 110  # Task Scheduler stops the task at 2 h; end cleanly before that
GAMES_FILE = Path(__file__).parent / "games.txt"   # local, git-ignored; see games.example.txt
GAME_SCAN_DEPTH = 5

# Executables inside game folders that aren't the game itself.
_NOT_A_GAME_RE = re.compile(
    r"^(unins.*|.*setup.*|install.*|.*redist.*|dxsetup|dotnet.*|ue\dprereq.*|.*crash.*|.*report.*"
    r"|.*launcher.*|.*updater.*|.*update|.*helper.*|.*service.*|easyanticheat.*|cefsharp.*"
    r"|.*editor.*|.*maped.*|.*config.*|.*benchmark.*|.*client.*|.*server.*|breakpad.*)\.exe$",
    re.IGNORECASE,
)


def _registry_value(root, key: str, name: str):
    try:
        import winreg
        with winreg.OpenKey(root, key) as k:
            return winreg.QueryValueEx(k, name)[0]
    except (OSError, ImportError):
        return None


def _store_game_folders() -> list:
    """Install folders of Steam, GOG and Epic games, read from the stores' own settings."""
    folders = []
    try:
        import winreg
    except ImportError:
        return folders
    steam = _registry_value(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath")
    if steam:
        try:
            vdf = (Path(steam) / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="ignore")
            libraries = [p.replace("\\\\", "\\") for p in re.findall(r'"path"\s+"([^"]+)"', vdf)] or [steam]
        except OSError:
            libraries = [steam]
        for lib in libraries:
            common = Path(lib) / "steamapps" / "common"
            if common.is_dir():
                folders += [d for d in common.iterdir() if d.is_dir() and d.name != "Steamworks Shared"]
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\GOG.com\Games") as k:
            for i in range(winreg.QueryInfoKey(k)[0]):
                path = _registry_value(winreg.HKEY_LOCAL_MACHINE,
                                       rf"SOFTWARE\WOW6432Node\GOG.com\Games\{winreg.EnumKey(k, i)}", "path")
                if path:
                    folders.append(Path(path))
    except OSError:
        pass
    for manifest in Path(r"C:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests").glob("*.item"):
        try:
            location = json.loads(manifest.read_text(encoding="utf-8")).get("InstallLocation")
            if location:
                folders.append(Path(location))
        except (OSError, ValueError):
            pass
    return folders


def read_games_file(path: Path = GAMES_FILE) -> tuple:
    """games.txt: one entry per line, '#' comments. A name ending in .exe is a game
    executable; anything else is a folder whose .exe files count as games."""
    exes, folders = set(), []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return exes, folders
    for line in lines:
        entry = line.split("#", 1)[0].strip()
        if entry.lower().endswith(".exe"):
            exes.add(entry.lower())
        elif entry:
            folders.append(Path(entry))
    return exes, folders


def scan_game_executables(folders: list, depth: int = GAME_SCAN_DEPTH) -> set:
    found = set()
    for folder in folders:
        base_depth = len(Path(folder).parts)
        for root, dirs, files in os.walk(folder):
            if len(Path(root).parts) - base_depth >= depth:
                dirs.clear()
            found.update(f.lower() for f in files
                         if f.lower().endswith(".exe") and not _NOT_A_GAME_RE.match(f))
    return found


_game_exes_cache = None


def game_executables() -> set:
    """Executable names that mean "a game is running". Built once per run, kept only in memory."""
    global _game_exes_cache
    if _game_exes_cache is None:
        exes, folders = read_games_file()
        _game_exes_cache = exes | scan_game_executables(_store_game_folders() + folders)
    return _game_exes_cache


_last_processes = set()


def running_process_names() -> set:
    """Names of the running processes. When Windows doesn't answer (tasklist can hang on a
    busy PC), returns the previous answer, so one slow check neither ends the run nor a pause."""
    global _last_processes
    if sys.platform != "win32":
        return set()
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=30).stdout
    except (subprocess.TimeoutExpired, OSError) as e:
        logging.getLogger("job_scraper").warning("[pause] Could not list processes: %s", e)
        return _last_processes
    _last_processes = {line.split('","', 1)[0].strip('"').lower()
                       for line in out.splitlines() if line.startswith('"')}
    return _last_processes


def running_game(games: set = None, processes: set = None):
    """Name of a running game executable, or None."""
    games = game_executables() if games is None else games
    processes = running_process_names() if processes is None else processes
    return next(iter(sorted(games & processes)), None)


def _unload_ollama_model(log: logging.Logger) -> None:
    """Free the model's GPU memory now instead of after Ollama's idle timeout."""
    try:
        requests.post(f"{OLLAMA_CONFIG['base_url']}/api/generate",
                      json={"model": OLLAMA_CONFIG["model"], "keep_alive": 0}, timeout=30)
    except requests.exceptions.RequestException as e:
        log.debug("[pause] Could not unload model: %s", e)


START_PROMPT_TIMEOUT = 300  # seconds the "start now?" box stays up before it counts as "no"
_gaming_override = False    # set when the user chose to run despite a game; lasts for this run
_status_hook = None         # set by main(): shows the pause on the progress bar
START_REQUEST_PATH = Path(__file__).parent / "start_now.request"  # written by start_now.py
START_REQUEST_MAX_AGE = 600  # seconds; an older request was meant for an earlier run


def take_start_request() -> bool:
    """Whether start-scraper just asked for a start. Reading the request removes it."""
    try:
        age = time.time() - START_REQUEST_PATH.stat().st_mtime
        START_REQUEST_PATH.unlink()
    except OSError:
        return False
    return age < START_REQUEST_MAX_AGE


def _sleep_unless_asked_to_start(seconds: float) -> bool:
    """Sleep, returning True as soon as start-scraper asks."""
    end = time.time() + seconds
    while True:
        if take_start_request():
            return True
        left = end - time.time()
        if left <= 0:
            return False
        time.sleep(min(2, left))


def ask_to_start_now(timeout_s: int = START_PROMPT_TIMEOUT) -> bool:
    """Ask in an always-on-top Windows message box whether to run now despite the game.
    A message box rather than a notification, because Windows hides notifications while a
    game runs. True only for Yes; No, closing it, the timeout or any error mean "wait"."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        flags = 0x4 | 0x20 | 0x10000 | 0x40000  # MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND | MB_TOPMOST
        answer = ctypes.windll.user32.MessageBoxTimeoutW(
            None,
            "The scheduled job search is paused because a game is running.\n\n"
            "Start it now? It may lower game performance.\n\n"
            f"No answer within {timeout_s // 60} minutes means it keeps waiting.",
            "Job Scraper", flags, 0, timeout_s * 1000)
        return answer == 6  # IDYES
    except Exception:
        return False


def _set_status(text):
    if _status_hook:
        _status_hook(text)


def wait_while_gaming(log: logging.Logger, before_pause=None, deadline: datetime = None) -> bool:
    """Block while a game is running, with the GPU freed. Asks once per pause whether to
    run anyway. Returns False if the run's deadline passes first, so the caller can end
    the run cleanly."""
    global _gaming_override
    if _gaming_override or running_game() is None:
        return True
    log.info("[pause] A game is running -- pausing until it closes")  # game not named: logs stay generic
    if before_pause:
        before_pause()
    _set_status("paused: game running -- waiting for an answer")
    if ask_to_start_now():
        _gaming_override = True
        log.info("[pause] Starting anyway, as chosen in the prompt")
        show_console()
        _set_status(None)
        return True
    _set_status("paused: game running")
    _unload_ollama_model(log)
    paused_at = time.time()
    try:
        while running_game() is not None:
            if deadline is not None and datetime.now() >= deadline:
                log.info("[pause] Game still running at the run's time limit -- ending this run")
                return False
            if _sleep_unless_asked_to_start(GAME_CHECK_INTERVAL):
                _gaming_override = True
                log.info("[pause] Starting anyway, as asked by start-scraper")
                show_console()
                return True
    finally:
        _set_status(None)
    log.info("[pause] Resuming after %d min", (time.time() - paused_at) // 60)
    return True


# -- Run state: carry unreached pages over, rest pages that keep coming back empty ------
# Kept in a local, git-ignored file because it holds the company URLs.

RUN_STATE_PATH = Path(__file__).parent / "run_state.json"
REST_AFTER_EMPTY_RUNS = 4   # AI pages with no jobs this many runs in a row (two days of runs)...
REST_DAYS = 3               # ...are checked only once every this many days


def load_run_state(path: Path = RUN_STATE_PATH) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("skipped", [])
    state.setdefault("empty", {})
    return state


def save_run_state(state: dict, path: Path = RUN_STATE_PATH):
    # Written in place, so the file keeps its user-only permissions.
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def plan_urls(urls: list, state: dict, today: date) -> tuple:
    """Return (to_visit, resting). Pages the last run didn't reach go first, so a
    shortened run never leaves the same pages out twice. AI pages that found no jobs
    REST_AFTER_EMPTY_RUNS runs in a row are visited only every REST_DAYS days."""
    carried = set(state["skipped"])
    ordered = [u for u in urls if u in carried] + [u for u in urls if u not in carried]
    visit, resting = [], []
    for u in ordered:
        e = state["empty"].get(u)
        rest = (e and e["runs"] >= REST_AFTER_EMPTY_RUNS
                and (today - date.fromisoformat(e["last_checked"])).days < REST_DAYS)
        (resting if rest else visit).append(u)
    return visit, resting


def update_run_state(state: dict, url_results: list, urls: list, today: date) -> dict:
    state["skipped"] = [r["url"] for r in url_results if r["status"] == "SKIPPED"]
    for r in url_results:
        if r["status"] == "NO_JOBS" and r.get("via") == "ai":
            runs = state["empty"].get(r["url"], {}).get("runs", 0) + 1
            state["empty"][r["url"]] = {"runs": runs, "last_checked": today.isoformat()}
        elif r["status"] in ("SAVED", "FILTERED"):
            state["empty"].pop(r["url"], None)
    known = set(urls)
    state["empty"] = {u: e for u, e in state["empty"].items() if u in known}
    if "seen" in state:
        state["seen"] = {u: paths for u, paths in state["seen"].items() if u in known}
    return state


# -- Run summary: one JSON file per run, for whatever watches the scraper ---------------

SUMMARY_DIR = Path(__file__).parent / "debug"
_run = None   # the current run's facts; set by main() and closed by run()


def write_run_summary(run: dict, status: str, error: str = None) -> None:
    """Write debug/summary_YYYYMMDD_HHMM.json. It is written with status "running" at the
    start, so a run that was killed or lost power leaves that status behind."""
    results = run["url_results"]
    now = datetime.now().astimezone()
    summary = {
        "status": status,   # running | completed | failed (couldn't start) | crashed | cancelled
        "error": error,
        "started": run["started"].isoformat(timespec="seconds"),
        "finished": None if status == "running" else now.isoformat(timespec="seconds"),
        "duration_s": round((now - run["started"]).total_seconds()),
        "sources": dict(Counter(r["status"] for r in results)),
        "jobs_found": sum(r["jobs_found"] for r in results),
        "jobs_saved": len(run["saved"]),
        "jobs_not_written": run["not_written"],   # passed the filters, but the sheet refused them
        "failed_sources": [r["url"] for r in results if r["status"] == "FAILED"],
        "jobs": run["saved"],
    }
    path = SUMMARY_DIR / f"summary_{run['started']:%Y%m%d_%H%M}.json"
    try:
        SUMMARY_DIR.mkdir(exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:   # never lose a run over its summary
        logging.getLogger("job_scraper").warning("[summary] Could not write %s: %s", path.name, e)


def run() -> int:
    """Run main() and record how it ended. Returns the exit code."""
    status, error, code = "completed", None, 0
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
        status = "cancelled"
    except SystemExit as e:
        if e.code:
            status, code = "failed", 1
            error = e.code if isinstance(e.code, str) else None
    except Exception:
        status, code, error = "crashed", 1, traceback.format_exc()
        logging.getLogger("job_scraper").error("Unexpected error:\n%s", error)
    if _run:
        write_run_summary(_run, status, error)
    return code


def main():
    global _run, _gaming_override
    parser = argparse.ArgumentParser(description="Automated job listings scraper -> Google Sheets")
    parser.add_argument("--sheet", default="job-scrapper",
                        help="Google Sheet name or URL (default: job-scrapper)")
    parser.add_argument("--urls", default="company_urls.txt",
                        help="Path to URLs file (default: company_urls.txt)")
    parser.add_argument("--model", default=None,
                        help="Ollama model override (default: qwen2.5:7b)")
    parser.add_argument("--debug", action="store_true", help="Verbose debug output")
    parser.add_argument("--no-jobspy", action="store_true",
                        help="Skip Indeed/JobSpy search (run company URLs only)")
    parser.add_argument("--no-progress", action="store_true",
                        help="Plain log lines only, no live progress bar")
    args = parser.parse_args()
    deadline = datetime.now() + timedelta(minutes=RUN_DEADLINE_MINUTES)

    screen = None if args.no_progress else screen_console()
    log_file = log_path(datetime.now())
    log_offset = log_file.stat().st_size if log_file.exists() else 0   # this run's log starts here
    log = setup_logging(args.debug, screen)
    url_results = []
    _run = {"started": datetime.now().astimezone(), "url_results": url_results, "saved": [], "not_written": 0}
    write_run_summary(_run, "running")
    if take_start_request():
        log.info("[startup] Started by start-scraper")
        _gaming_override = running_game() is not None   # asked for mid-game: don't ask again
        show_console()

    # Kill any orphan Chrome/ChromeDriver processes from a previous interrupted run
    kill_orphan_chromes(log)

    if args.model:
        OLLAMA_CONFIG["model"] = args.model

    print("=" * 60)
    print("  Job Scraper -- Qwen2.5:7b + Google Sheets")
    print("=" * 60)

    # -- 1. Ollama check -------------------------------------------------------
    log.info("[startup] Checking Ollama connection...")
    try:
        resp = requests.get(f"{OLLAMA_CONFIG['base_url']}/api/tags", timeout=5)
        resp.raise_for_status()
        log.info("[startup] Ollama OK")
    except Exception:
        log.error("[startup] Cannot reach Ollama at %s", OLLAMA_CONFIG["base_url"])
        log.error("  Run: ollama serve")
        log.error("  Then: ollama pull %s", OLLAMA_CONFIG["model"])
        sys.exit("Cannot reach Ollama")

    # -- 2. Google Sheets ------------------------------------------------------
    log.info("[startup] Connecting to Google Sheets...")
    try:
        gc = _get_gc()
        spreadsheet = _open_spreadsheet(gc, args.sheet)
        ws_junior  = _get_or_create_tab(spreadsheet, TAB_JUNIOR,  log)
        sheet_url  = spreadsheet.url
        log.info("[startup] Sheet ready: %s", sheet_url)
    except Exception as e:
        log.error("[startup] Google Sheets error: %s", e)
        sys.exit(f"Google Sheets error: {e}")

    worksheets = {TAB_JUNIOR: ws_junior}

    # -- 3. Load existing job IDs for deduplication ----------------------------
    existing_ids = load_existing_ids(worksheets, log)

    # -- 4. Load URLs ----------------------------------------------------------
    urls = load_urls(args.urls, log)
    if not urls:
        log.error("[startup] No URLs to scrape. Add URLs to %s", args.urls)
        sys.exit("No URLs to scrape")

    # -- 5. JobSpy / Indeed search ---------------------------------------------
    start_time = datetime.now()
    all_new = {TAB_JUNIOR: []}
    failed_urls = []

    if not getattr(args, "no_jobspy", False):
        jobspy_jobs = run_jobspy(log)
        if jobspy_jobs:
            for job in jobspy_jobs:
                if not job.get("company"):
                    job["company"] = "N/A"
            jobspy_categorized = filter_jobs(jobspy_jobs, existing_ids, log)
            n_saved = len(jobspy_categorized[TAB_JUNIOR])
            log.info("[jobspy] Kept after filtering: %d", n_saved)
            all_new[TAB_JUNIOR].extend(jobspy_categorized[TAB_JUNIOR])
            url_results.append({
                "url":        "JobSpy (Indeed/LinkedIn)",
                "status":     "SAVED" if n_saved > 0 else "FILTERED",
                "jobs_found": len(jobspy_jobs),
                "jobs_saved": n_saved,
            })
    else:
        log.info("[jobspy] Skipped (--no-jobspy)")

    # -- 5b. Job feeds configured in local_config.json ---------------------------

    feeds = [(cfg, job_feeds.json_feed_jobs, "feed_url") for cfg in LOCAL_CONFIG.get("json_feeds", [])]
    feeds += [(cfg, job_feeds.card_feed_jobs, "page_url") for cfg in LOCAL_CONFIG.get("card_feeds", [])]
    for cfg, read_feed, url_key in feeds:
        label = f"{cfg.get('company', 'Configured')} job feed"
        try:
            feed_jobs = read_feed(cfg, log)
        except Exception as e:
            log.error("[feed] %s: could not load: %s", label, e)
            url_results.append({"url": label, "status": "FAILED", "jobs_found": 0, "jobs_saved": 0})
            continue
        categorized = filter_jobs(feed_jobs, existing_ids, log, source_url=cfg[url_key])
        n_saved = len(categorized[TAB_JUNIOR])
        all_new[TAB_JUNIOR].extend(categorized[TAB_JUNIOR])
        url_results.append({"url": label, "status": "SAVED" if n_saved else "FILTERED",
                            "jobs_found": len(feed_jobs), "jobs_saved": n_saved, "via": "feed"})

    feed_domains = {cfg.get("page_domain") for cfg, _, _ in feeds}
    feed_covered = [u for u in urls if urlparse(u).netloc.lower().removeprefix("www.") in feed_domains]
    if feed_covered:
        log.info("[urls] Skipping %d URL(s) covered by a direct feed: %s", len(feed_covered), ", ".join(feed_covered))
        urls = [u for u in urls if u not in feed_covered]

    all_urls = urls
    # Carried-over and resting pages belong to the regular list; a run on another
    # --urls file neither uses nor overwrites them.
    use_state = args.urls == parser.get_default("urls")
    run_state = load_run_state() if use_state else {"skipped": [], "empty": {}}
    seen_postings = {u: set(paths) for u, paths in run_state.get("seen", {}).items()}
    urls, resting = plan_urls(all_urls, run_state, start_time.date())
    carried = sum(u in set(run_state["skipped"]) for u in urls)
    if carried:
        log.info("[urls] Starting with %d page(s) the last run didn't reach", carried)
    if resting:
        log.info("[urls] Resting %d page(s) that found no jobs %d runs in a row (checked every %d days)",
                 len(resting), REST_AFTER_EMPTY_RUNS, REST_DAYS)
        url_results += [{"url": u, "status": "RESTING", "jobs_found": 0, "jobs_saved": 0} for u in resting]

    # -- 6. Company URL scrape loop --------------------------------------------

    def _dns_ok(url: str) -> bool:
        """Quick DNS pre-check to skip URLs whose host doesn't resolve."""
        try:
            host = urlparse(url).netloc.split(":")[0]
            socket.getaddrinfo(host, None)
            return True
        except socket.gaierror:
            return False

    # Jobs are written as they accumulate whenever the run pauses, so a run that is
    # stopped while paused (Task Scheduler's time limit, or closed by hand) keeps them.
    saved_upto = {TAB_JUNIOR: 0}

    def save_pending():
        for tab, ws in worksheets.items():
            pending = all_new[tab][saved_upto[tab]:]
            written = save_jobs_to_tab(ws, pending, tab, log)
            saved_upto[tab] = len(all_new[tab])
            _run["saved"] += written
            _run["not_written"] += len(pending) - len(written)

    global _status_hook
    bar = make_progress_bar(screen)
    if bar:
        page_task = bar.add_task("company pages", total=len(urls), saved=0)
        current = {"label": "company pages"}
        _status_hook = lambda text: bar.update(page_task, description=text or current["label"])
        bar.start()

    for i, url in enumerate(urls, 1):
        if bar:
            current["label"] = extract_company_from_url(url)
            bar.update(page_task, completed=i - 1, description=current["label"],
                       saved=len(all_new[TAB_JUNIOR]))
        if i > 1 and (i - 1) % 10 == 0:
            save_pending()  # so closing the window mid-run loses at most a few pages' jobs
        if datetime.now() >= deadline or not wait_while_gaming(log, save_pending, deadline):
            remaining = urls[i - 1:]
            log.warning("[deadline] Ending the run before Task Scheduler's time limit -- %d URL(s) not reached",
                        len(remaining))
            url_results += [{"url": u, "status": "SKIPPED", "jobs_found": 0, "jobs_saved": 0} for u in remaining]
            break
        if not _dns_ok(url):
            log.warning("[dns] Cannot resolve host -- skipping: %s", urlparse(url).netloc)
            url_results.append({"url": url, "status": "FAILED", "jobs_found": 0, "jobs_saved": 0})
            continue
        domain = urlparse(url).netloc
        log.info("[%d/%d] %s", i, len(urls), domain)

        seen_before = set(seen_postings.get(url, ()))
        try:
            company = extract_company_from_url(url)
            # Hiring-platform data first; scrape the page and ask the AI only if there is none.
            raw_jobs = job_feeds.fetch_feed_jobs(url, log, title_ok=title_can_pass,
                                                 job_board=domain.removeprefix("www.") in ISRAEL_ONLY_DOMAINS,
                                                 newest=NEWEST_ONLY.get(domain),
                                                 seen=seen_postings.setdefault(url, set()))
            via = "feed"
            if raw_jobs is None:
                via = "ai"
                text, soup = scrape_page(url, log)
                if not text:
                    log.warning("  Could not scrape -- skipping")
                    failed_urls.append(url)
                    url_results.append({"url": url, "status": "FAILED", "jobs_found": 0, "jobs_saved": 0})
                    continue
                raw_jobs = call_ollama(text, company, url, log)
                if raw_jobs:
                    try:
                        linked = assign_job_links(raw_jobs, soup, url)
                        log.info("  [links] %d of %d job(s) have their own link", linked, len(raw_jobs))
                    except Exception as e:   # never lose the jobs over a link
                        log.warning("  [links] Could not read the page's links: %s", e)
                        for job in raw_jobs:
                            job["url"] = url

            if not raw_jobs:
                log.info("  No jobs extracted from this page")
                url_results.append({"url": url, "status": "NO_JOBS", "jobs_found": 0, "jobs_saved": 0, "via": via})
            else:
                # Inject company name into each job before filtering
                for job in raw_jobs:
                    if not job.get("company"):
                        job["company"] = company

                categorized = filter_jobs(raw_jobs, existing_ids, log, source_url=url)
                n_saved = len(categorized[TAB_JUNIOR])
                log.info("  Found: %d", n_saved)
                all_new[TAB_JUNIOR].extend(categorized[TAB_JUNIOR])

                url_results.append({"url": url, "status": "SAVED" if n_saved else "FILTERED",
                                    "jobs_found": len(raw_jobs), "jobs_saved": n_saved, "via": via})

        except job_feeds.TooManyRequests as e:
            log.warning("  The site refused its job list (%s) -- the next run asks again", str(e)[:250])
            url_results.append({"url": url, "status": "REFUSED", "jobs_found": 0, "jobs_saved": 0})

        except Exception as e:
            seen_postings[url] = seen_before   # its jobs were lost: open them again next run
            log.error("  Unexpected error: %s", e)
            if args.debug:
                log.debug(traceback.format_exc())
            failed_urls.append(url)
            url_results.append({"url": url, "status": "FAILED", "jobs_found": 0, "jobs_saved": 0})

        # Polite delay between sites
        if i < len(urls):
            time.sleep(3)

    if bar:
        visited = sum(r["status"] not in ("SKIPPED", "RESTING") for r in url_results if r["url"] in set(urls))
        bar.update(page_task, completed=visited, description="done",
                   saved=len(all_new[TAB_JUNIOR]))
        bar.stop()
        _status_hook = None

    # -- 8. Save to Sheets -----------------------------------------------------
    save_pending()
    if use_state:
        # After a failed write to the sheet the old list stays, so the next run opens those postings again.
        if not _run["not_written"]:
            run_state["seen"] = {u: sorted(paths) for u, paths in seen_postings.items() if paths}
        try:
            save_run_state(update_run_state(run_state, url_results, all_urls, start_time.date()))
        except OSError as e:
            log.warning("[state] Could not save run state: %s", e)

    # -- 9. Summary ------------------------------------------------------------
    duration = datetime.now() - start_time
    total = len(all_new[TAB_JUNIOR])

    jobspy_result = next((r for r in url_results if r["url"].startswith("JobSpy")), None)

    print("\n" + "=" * 60)
    print("  COMPLETED")
    print("=" * 60)
    print(f"  Duration:       {str(duration).split('.')[0]}")
    if jobspy_result:
        print(f"  JobSpy:          {jobspy_result['jobs_saved']} saved "
              f"({jobspy_result['jobs_found']} raw)")
    print(f"  URLs scraped:   {len(urls) - len(failed_urls)}/{len(urls)}")
    skipped = sum(r["status"] == "SKIPPED" for r in url_results)
    if skipped:
        print(f"  Not reached:    {skipped} URL(s) -- run ended at its time limit; the next run starts with them")
    if resting:
        print(f"  Resting:        {len(resting)} URL(s) with no jobs lately, checked every {REST_DAYS} days")
    refused = sum(r["status"] == "REFUSED" for r in url_results)
    if refused:
        print(f"  Refused:        {refused} site(s) answered \"too many requests\"; the next run asks again")
    print(f"  New jobs saved: {total}")
    if failed_urls:
        print(f"  Failed URLs:    {len(failed_urls)}")
        for u in failed_urls:
            print(f"    - {u}")
    print(f"  Sheet: {sheet_url}")
    print("=" * 60)

    # -- 10. Write clean debug report -------------------------------------------
    debug_dir  = Path("debug")
    debug_dir.mkdir(exist_ok=True)
    debug_file = debug_dir / f"debug_{start_time.strftime('%Y%m%d_%H%M')}.txt"
    write_debug_report(debug_file, url_results, log_file, start_time, duration, sheet_url, log_offset)
    print(f"  Debug report:   {debug_file}")


if __name__ == "__main__":
    sys.exit(run())
