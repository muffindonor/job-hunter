"""Unit tests for the pure logic in job_scraper.py.

Scraping tiers, Ollama and Google Sheets need live services, so they are not
covered here. Everything below is deterministic and runs offline.
"""
import logging
from datetime import datetime

import pytest

import job_scraper as js

REF = datetime(2026, 10, 21, 7, 0, 0)  # reference "scrape time" for relative dates
LOG = logging.getLogger("test")


# -- normalize_date_posted ----------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("2026-10-01", "2026-10-01"),            # already ISO: untouched
    ("Posted Today", "2026-10-21"),
    ("posted today", "2026-10-21"),
    ("Posted Yesterday", "2026-10-20"),
    ("Posted 1 Day Ago", "2026-10-20"),
    ("Posted 3 Days Ago", "2026-10-18"),
    ("Posted 12 days ago", "2026-10-09"),
    ("Posted 30+ Days Ago", "N/A"),          # no exact count to anchor to
    ("30+ days ago", "N/A"),
    ("N/A", "N/A"),
    ("", "N/A"),
    (None, "N/A"),
    ("sometime last spring", "N/A"),         # unparseable: never invent a date
])
def test_normalize_date_posted(raw, expected):
    assert js.normalize_date_posted(raw, REF) == expected


def test_normalize_date_posted_crosses_month_boundary():
    assert js.normalize_date_posted("Posted 3 Days Ago", datetime(2026, 11, 2)) == "2026-10-30"


# -- is_current_year ----------------------------------------------------------

@pytest.mark.parametrize("value", ["", "N/A", "**PDNA**", "no year here"])
def test_is_current_year_keeps_unknown_dates(value):
    assert js.is_current_year(value) is True


def test_is_current_year_current_and_old():
    year = datetime.now().year
    assert js.is_current_year(f"{year}-01-15") is True
    assert js.is_current_year(f"{year - 1}-12-31") is False


# -- create_job_id (dedup key) ------------------------------------------------

def test_create_job_id_is_stable_and_normalized():
    a = js.create_job_id("Junior Software Engineer", "Initech", "Tel Aviv, Israel")
    b = js.create_job_id("  junior software engineer ", "initech", "tel aviv,  israel")
    assert a == b
    assert len(a) == 32  # MD5 hex digest


def test_create_job_id_differs_when_any_field_differs():
    base = js.create_job_id("QA Engineer", "Acme", "Tel Aviv")
    assert js.create_job_id("QA Engineer II", "Acme", "Tel Aviv") != base
    assert js.create_job_id("QA Engineer", "Globex", "Tel Aviv") != base
    assert js.create_job_id("QA Engineer", "Acme", "Haifa") != base


def test_create_job_id_keeps_hebrew_titles_distinct():
    # Regression: an ASCII-only strip once collapsed every Hebrew title at the
    # same company and location into a single ID.
    a = js.create_job_id("מפתח תוכנה", "Acme", "Haifa")
    b = js.create_job_id("מהנדס בדיקות", "Acme", "Haifa")
    assert a != b


# -- classify_role ------------------------------------------------------------

@pytest.mark.parametrize("title, expected", [
    ("Software Engineering Intern", None),    # student/intern roles are no longer wanted
    ("Student Software Developer", None),
    ("סטודנט לפיתוח תוכנה", None),
    ("Junior Backend Developer", js.TAB_JUNIOR),
    ("Graduate Software Engineer", js.TAB_JUNIOR),
    ("ג'וניור מפתח", js.TAB_JUNIOR),
    ("Software Engineer", js.TAB_JUNIOR),     # no signal either way: kept
    ("Senior Software Engineer", None),
    ("Staff Engineer", None),
    ("Engineering Manager", None),
    ("מפתח בכיר", None),
    ("Senior Intern Mentor", None),
])
def test_classify_role(title, expected):
    assert js.classify_role(title) == expected


# -- is_software_role ---------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Backend Developer", "QA Engineer", "DevOps Engineer", "Embedded Software Engineer",
    "מפתח תוכנה",
])
def test_is_software_role_true(title):
    assert js.is_software_role(title)


@pytest.mark.parametrize("title", ["Marketing Specialist", "Office Administrator", "HR Business Partner"])
def test_is_software_role_false(title):
    assert not js.is_software_role(title)


# -- is_israeli_location ------------------------------------------------------

@pytest.mark.parametrize("location", [
    "Tel Aviv, Israel", "Haifa", "Tel-Aviv, IL", "Herzliya, IL", "ישראל", "Rosh HaAyin",
])
def test_israeli_locations_accepted(location):
    assert js.is_israeli_location(location)


@pytest.mark.parametrize("location", ["London, UK", "Sao Paulo, Brazil", "Remote", "Austin, TX"])
def test_foreign_locations_rejected(location):
    assert not js.is_israeli_location(location)


def test_missing_location_depends_on_source():
    assert not js.is_israeli_location("N/A")                       # strict for JobSpy results
    assert js.is_israeli_location("N/A", "career.example.co.il")   # curated Israeli page
    assert js.is_israeli_location("", "example.com")


def test_israel_only_domains_skip_location_check(monkeypatch):
    monkeypatch.setattr(js, "ISRAEL_ONLY_DOMAINS", {"israeli-board.example"})
    assert js.is_israeli_location("London, UK", "israeli-board.example")
    assert not js.is_israeli_location("London, UK", "other-site.example")


# -- text cleaning ------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("Israel - Tel Aviv", "Tel Aviv"),
    ("Haifa District, Israel", "Haifa, Israel"),
    ("Tel Aviv, Israel. Use 'Remote' if remote.", "Tel Aviv, Israel"),  # prompt leakage
    ("N/A", "N/A"),
    ("", "N/A"),
])
def test_clean_location(raw, expected):
    assert js.clean_location(raw) == expected


def test_clean_field_blanks_prompt_leakage_and_keeps_real_text():
    assert js.clean_field("N/A if not found") == "N/A"
    assert js.clean_field("  Build REST services in Python  ") == "Build REST services in Python"
    assert js.clean_field("") == "N/A"


def test_clean_lines_unescapes_and_collapses_whitespace_within_lines():
    assert js.clean_lines("A&amp;B   <!-- hidden -->  C\n \n\tD ") == "A&B C\nD"


# -- company names from URLs --------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    ("https://www.initech.example/careers", "Initech Corp"),       # display name from local config
    ("https://careers.globex.example/", "Globex"),
    ("https://www.comeet.com/jobs/hooli/AB.123", "Hooli"),
    ("https://boards.greenhouse.io/acme-labs/jobs/1", "Acme Labs"),
    ("https://jobs.unknowncorp.com/openings", "Unknowncorp"),
])
def test_extract_company_from_url(url, expected, monkeypatch):
    monkeypatch.setattr(js, "LOCAL_CONFIG", {"company_names": {"initech": "Initech Corp"}})
    assert js.extract_company_from_url(url) == expected


# -- cloudflare detection -----------------------------------------------------

def test_cloudflare_page_needs_two_markers():
    assert js.is_cloudflare_page("Just a moment... checking your browser")
    assert not js.is_cloudflare_page("Just a moment of your time, please")


# -- chunking for the LLM -----------------------------------------------------

def test_split_content_short_text_is_one_chunk():
    assert js._split_content("short page") == ["short page"]


def test_split_content_overlaps_and_respects_limits():
    text = ("word " * 10000).strip()  # ~50k chars, longer than MAX_CHUNKS can cover
    chunks = js._split_content(text)
    assert len(chunks) == js.MAX_CHUNKS
    assert all(len(c) <= js.CHUNK_SIZE for c in chunks)
    # consecutive chunks share the overlap region
    assert chunks[0][-50:] in chunks[1]


# -- AI response parsing ------------------------------------------------------

def test_parse_ai_response_valid_fenced_and_trailing_comma():
    raw = '```json\n{"jobs": [{"title": "QA Engineer",},]}\n```'
    assert js._parse_ai_response(raw, LOG) == [{"title": "QA Engineer"}]


def test_parse_ai_response_distinguishes_empty_from_truncated():
    assert js._parse_ai_response('{"jobs": []}', LOG) == []     # valid, nothing found
    # Cut off after the first job finished: malformed JSON -> None, which makes
    # _call_ollama_once retry with a larger num_predict.
    truncated = '{"jobs": [{"title": "QA Engineer", "location": "Haifa"}, {"title": "Dev'
    assert js._parse_ai_response(truncated, LOG) is None


def test_parse_ai_response_truncated_before_first_object_is_retried():
    assert js._parse_ai_response('{"jobs": [{"title": "QA Engin', LOG) is None
    assert js._parse_ai_response("Sorry, no jobs here.", LOG) == []   # no JSON at all


def test_salvage_keeps_only_jobs_written_in_full():
    cut = '```json\n{"jobs": [{"title": "A", "url": "u1",}, {"title": "B"},\n {"title": "C", "loc'
    assert js._salvage_complete_jobs(cut) == [{"title": "A", "url": "u1"}, {"title": "B"}]
    assert js._salvage_complete_jobs('{"jobs": [{"title": "A') == []
    assert js._salvage_complete_jobs("no json") == []


class _FakeResponse:
    status_code = 200

    def __init__(self, text):
        self._text = text

    def raise_for_status(self):
        pass

    def json(self):
        return {"response": self._text}


def test_call_ollama_retries_larger_then_keeps_complete_jobs(monkeypatch):
    budgets = []

    def fake_post(url, json=None, timeout=None):
        budgets.append(json["options"]["num_predict"])
        return _FakeResponse('{"jobs": [{"title": "A"}, {"title": "B", "loc')

    monkeypatch.setattr(js.requests, "post", fake_post)
    assert js._call_ollama_once("page text", "Acme", "https://acme.example", LOG) == [{"title": "A"}]
    assert budgets == [2048, 4096]


# -- filter_jobs: the whole filtering pipeline --------------------------------

def _job(**overrides):
    job = {
        "title": "Junior Software Engineer",
        "company": "Acme",
        "location": "Tel Aviv, Israel",
        "description": "Build services.",
        "qualifications": "Python",
        "date_posted": "Posted Today",
        "url": "https://acme.example/jobs/1",
    }
    job.update(overrides)
    return job


def test_filter_jobs_routes_and_rejects():
    jobs = [
        _job(),                                                         # kept -> junior
        _job(title="Software Engineering Intern", url="https://acme.example/jobs/2"),  # student: rejected
        _job(title="Senior Software Engineer"),                          # senior: rejected
        _job(title="Office Administrator"),                              # not software: rejected
        _job(title="Backend Developer", location="Austin, TX"),         # non-Israel: rejected
        _job(title="Data Engineer", date_posted="2019-03-01"),          # old: rejected
    ]
    result = js.filter_jobs(jobs, set(), LOG)
    assert result == {js.TAB_JUNIOR: result[js.TAB_JUNIOR]}   # one tab only
    assert [j["title"] for j in result[js.TAB_JUNIOR]] == ["Junior Software Engineer"]


def test_filter_jobs_resolves_relative_dates_and_stamps_date_added():
    today = datetime.now().strftime("%Y-%m-%d")
    kept = js.filter_jobs([_job(date_posted="Posted Today")], set(), LOG)[js.TAB_JUNIOR][0]
    assert kept["date_posted"] == today
    assert kept["date_added"] == today


def test_filter_jobs_deduplicates_against_existing_ids_and_within_a_batch():
    existing = {js.create_job_id("Junior Software Engineer", "Acme", "Tel Aviv, Israel")}
    assert js.filter_jobs([_job()], existing, LOG) == {js.TAB_JUNIOR: []}

    batch = [_job(), _job(url="https://acme.example/jobs/other")]   # same title+company+location
    kept = js.filter_jobs(batch, set(), LOG)[js.TAB_JUNIOR]
    assert len(kept) == 1


def test_filter_jobs_drops_hollow_entries_without_a_direct_url():
    hollow = _job(description="N/A", qualifications="N/A", url="")
    assert js.filter_jobs([hollow], set(), LOG)[js.TAB_JUNIOR] == []


# -- required_years: experience that locks a junior out -----------------------

@pytest.mark.parametrize("text, expected", [
    ("3+ years of experience in Python", 3),
    ("At least 3 years of experience", 3),
    ("* 3\\-5 years of hands\\-on experience", 4),          # markdown-escaped dash; starts at the limit, wants more
    ("3 to 8 years of experience", 4),
    ("2-4 years of experience", 2),                          # any other range counts by its low end
    ("Minimum 5 yrs experience in C++", 5),
    ("Over 2 years of experience", 3),                        # "over 2" means 3 or more
    ("more than 4 years' experience", 5),
    ("ניסיון של שלוש שנים לפחות", 3),
    ("3 שנות ניסיון בפיתוח", 3),
    ("לפחות 2\\-3 שנות ניסיון בפיתוח Full Stack", 2),
    ("Experience: four years in backend", 4),
    ("2+ years of experience", 2),
    ("1-3 years of experience", 1),
    ("0\u20132 years of hands\u2011on experience", 0),        # en dash, non-breaking hyphen
    ("1 to 2 years of experience", 1),
    ("Up to 3 years of experience", None),                   # an upper limit is not a requirement
    ("Experience with Python is an advantage, 5 years", None),
    ("3+ years of experience - a plus", None),
    ("We have 10 years of experience in the market.\nOur company is 25 years old", 10),
    ("Over 20 years of experience, Acme delivers solutions", None),   # a company's age, not a requirement
    ("Acme was founded 5 years ago", None),                  # no experience wording
    ("Python and SQL", None),
    ("", None),
])
def test_required_years(text, expected):
    assert js.required_years(text) == expected


def test_required_years_takes_the_highest_of_several_requirements():
    assert js.required_years("* 1 year of experience with SQL\n* 4 years of experience in Java") == 4
    # one sentence's advantage doesn't excuse another sentence's requirement
    assert js.required_years("5 years of experience is an advantage. 3 years of experience in C#") == 3


@pytest.mark.parametrize("text, expected", [
    ("5+ years", 5),                                          # no experience wording needed
    ("4 Years, Deep learning, Python, PyTorch, C++", 4),
    ("5+ years of experience in Java, Kubernetes an advantage", 5),
    ("B.Sc., 2+ years, Python", 2),
    ("3 years - advantage", None),
    ("4-year degree, Python", None),
    ("Python, SQL", None),
])
def test_required_years_in_a_requirements_list(text, expected):
    assert js.required_years(text, requirements_list=True) == expected


def test_filter_jobs_reads_bare_years_in_qualifications_only():
    def job(title, description, qualifications):
        return {"title": title, "company": "Acme", "location": "Haifa, Israel",
                "description": description, "qualifications": qualifications, "date_posted": "N/A",
                "url": ""}
    jobs = [job("DevOps Engineer", "N/A", "5+ years"),
            job("Backend Developer", "Acme was founded 5 years ago", "Python")]
    kept = js.filter_jobs(jobs, set(), logging.getLogger("test"))["Junior_Jobs"]
    assert [j["title"] for j in kept] == ["Backend Developer"]


def test_filter_jobs_rejects_jobs_asking_for_four_or_more_years():
    jobs = [
        _job(title="Backend Developer", qualifications="4+ years of experience in Python",
             url="https://acme.example/jobs/1"),
        _job(title="Data Engineer", description="At least 5 years of experience", url="https://acme.example/jobs/2"),
        _job(title="Frontend Developer", qualifications="3+ years of experience", url="https://acme.example/jobs/3"),
        _job(title="QA Engineer", qualifications="Experience with Selenium is an advantage (3 years)",
             url="https://acme.example/jobs/4"),
    ]
    kept = js.filter_jobs(jobs, set(), LOG)[js.TAB_JUNIOR]
    assert [j["title"] for j in kept] == ["Frontend Developer", "QA Engineer"]


def test_architect_is_judged_by_experience_not_by_title():
    assert js.classify_role("AI Storage Software Architect") == js.TAB_JUNIOR
    assert js.is_software_role("AI Storage Software Architect")
    assert js.classify_role("ארכיטקט/ית תוכנה") == js.TAB_JUNIOR
    for title in ("Senior Software Architect", "Principal Cloud Architect", "ארכיטקט/ית ראשי/ת", "ארכיטקט/ית ענן בכיר/ה"):
        assert js.classify_role(title) is None
    job = {"title": "Software Architect", "company": "Acme", "location": "Haifa, Israel", "description": "Storage systems",
           "url": "https://acme.example/jobs/1", "date_posted": "N/A"}
    kept = lambda asked: len(js.filter_jobs([dict(job, qualifications=asked)], set(), LOG)[js.TAB_JUNIOR])
    assert kept("0-2 years of experience") == 1
    assert kept("8+ years of experience") == 0


def test_over_ten_years_counts_only_in_the_requirements():
    assert js.required_years("12+ years of experience in large scale projects", requirements_list=True) == 12
    assert js.required_years("12+ years of experience in large scale projects") is None
    assert js.required_years("A company with 15 years behind it", requirements_list=True) is None
    assert js.required_years("Acme has 25 years of experience", requirements_list=True) is None
