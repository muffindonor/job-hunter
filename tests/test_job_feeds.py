"""Hiring-platform feed adapters, against faked platform responses. Placeholder companies only."""

import json
import logging

import pytest

import job_feeds as jf

LOG = logging.getLogger("test")


class FakeResponse:
    def __init__(self, data=None, text=None, status=200):
        self._data, self.text, self.status_code = data, text if text is not None else json.dumps(data), status

    def json(self):
        return self._data if self._data is not None else json.loads(self.text)


def fake_get(routes):
    """http_get replacement: the first route whose key is in the URL answers."""
    def get(url, *a, **kw):
        for key, resp in routes.items():
            if key in url:
                return resp
        raise AssertionError(f"unexpected GET {url}")
    return get


CARD_CFG = {"company": "Example Company", "page_url": "https://jobs.example.com/all/", "country": "Israel",
            "card": ".job", "title": "h3", "description": ".text", "link": ".copy", "link_attr": "data-copy",
            "location_label": "Location", "date_label": "Posted"}

CARD_PAGE = """
<div class="job"><h3>QA Engineer</h3><button class="copy" data-copy="/jobs/7/"></button>
  <div class="text"><p>Test the product.</p><p>Requirements:</p><ul><li>1 year</li><li>Python</li></ul></div>
  <span>Location : Haifa</span><span>Posted : 3/11/2026</span></div>
<div class="job"><h3>No link, so not a job we can point at</h3></div>
"""


def test_card_rows_reads_each_card_with_its_own_link():
    assert jf.card_rows(CARD_PAGE, CARD_CFG) == [{
        "title": "QA Engineer", "company": "Example Company", "location": "Haifa, Israel",
        "description": "Test the product.", "qualifications": "1 year\nPython",
        "date_posted": "2026-11-03", "url": "https://jobs.example.com/jobs/7/"}]


def test_card_feed_retries_once_then_reports_a_page_without_cards(monkeypatch):
    monkeypatch.setattr(jf.time, "sleep", lambda s: None)
    answers = iter([FakeResponse(text="Bad gateway", status=502), FakeResponse(text=CARD_PAGE)])
    monkeypatch.setattr(jf, "http_get", lambda *a, **kw: next(answers))
    assert [r["title"] for r in jf.card_feed_jobs(CARD_CFG, LOG)] == ["QA Engineer"]

    monkeypatch.setattr(jf, "http_get", fake_get({"example": FakeResponse(text="<p>new layout</p>")}))
    with pytest.raises(ValueError, match="no job cards"):
        jf.card_feed_jobs(CARD_CFG, LOG)


# -- detection -------------------------------------------------------------------

@pytest.mark.parametrize("url, kind", [
    ("https://www.comeet.com/jobs/acme/AB.123", "comeet"),
    ("https://acme.wd5.myworkdayjobs.com/AcmeCareers?locationHierarchy1=abc&timeType=x", "workday"),
    ("https://acme.wd1.myworkdayjobs.com/en-US/External", "workday"),
    ("https://wd3.myworkdaysite.com/recruiting/acme/acme-site?jobFamilyGroup=1", "workday"),
    ("https://jobs.ashbyhq.com/acme", "ashby"),
    ("https://boards.greenhouse.io/acme", "greenhouse"),
    ("https://jobs.lever.co/acme", "lever"),
    ("https://jobs.smartrecruiters.com/Acme1", "smartrecruiters"),
])
def test_detect_feed_from_url(url, kind):
    assert jf.detect_feed(url)[0] == kind


def test_workday_detection_reads_tenant_site_and_filters():
    kind, p = jf.detect_feed("https://acme.wd5.myworkdayjobs.com/AcmeCareers?locationHierarchy1=a&locationHierarchy1=b")
    assert (p["tenant"], p["site"]) == ("acme", "AcmeCareers")
    assert p["facets"] == {"locationHierarchy1": ["a", "b"]}


def test_detect_embedded_widgets_on_a_company_page():
    page = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmeco"></script>'
    assert jf.detect_feed("https://acme.example/careers", page) == ("greenhouse", {"id": "acmeco"})
    page = 'var comeetvar = {"comeet_token":"X","comeet_uid":"AB.123"};'
    kind, p = jf.detect_feed("https://www.acme.example/careers", page)
    assert kind == "comeet" and p["uid"] == "AB.123" and p["name"] == "acme"


def test_numbers_that_merely_look_like_comeet_ids_are_ignored():
    page = '<svg height="30.752"><rect rx="12.967"/></svg> {"pid": "1A.374"}'
    assert jf.detect_feed("https://acme.example/careers", page) is None


def test_fetch_feed_jobs_falls_back_when_there_is_no_feed(monkeypatch):
    monkeypatch.setattr(jf, "http_get", fake_get({"acme.example": FakeResponse(text="<html>jobs</html>")}))
    assert jf.fetch_feed_jobs("https://acme.example/careers", LOG) is None


def test_fetch_feed_jobs_falls_back_when_the_feed_breaks(monkeypatch):
    calls = []
    def boom(*a, **kw):
        calls.append(a)
        raise ConnectionError("down")
    monkeypatch.setattr(jf, "http_get", boom)
    monkeypatch.setattr(jf, "FEED_RETRY_WAIT", 0)
    assert jf.fetch_feed_jobs("https://jobs.ashbyhq.com/acme", LOG) is None
    assert len(calls) == 2   # tried twice before giving up


def test_fetch_feed_jobs_retries_a_feed_that_answers_with_an_error_page_once(monkeypatch):
    answers = iter([ValueError("Expecting value: line 1 column 1 (char 0)"), [{"title": "QA Engineer"}]])
    def read(*a):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(jf, "_read_feed", read)
    monkeypatch.setattr(jf, "FEED_RETRY_WAIT", 0)
    assert jf.fetch_feed_jobs("https://jobs.ashbyhq.com/acme", LOG) == [{"title": "QA Engineer"}]



def test_a_reply_that_is_not_json_says_what_came_back():
    resp = FakeResponse(text="<html>\n  <title>Service Unavailable</title>", status=503)
    try:
        jf._json(resp)
    except ValueError as e:
        assert str(e) == "HTTP 503, not JSON: '<html> <title>Service Unavailable</title>'"
    else:
        raise AssertionError("expected ValueError")

# -- Comeet ----------------------------------------------------------------------------

def _comeet_page(uid="AB.123", domains=("acme.example",)):
    company = {"company_uid": uid, "name": "Acme", "company_domain_set": list(domains)}
    positions = [{
        "name": "Junior Backend Developer", "company_name": "Acme",
        "location": {"city": "Haifa", "country": "IL"}, "time_updated": "2026-11-20T10:00:00Z",
        "url_comeet_hosted_page": "https://www.comeet.com/jobs/acme/AB.123/junior/1",
        "custom_fields": {"details": [{"name": "Description", "value": "<p>Build APIs.</p>"},
                                      {"name": "Requirements", "value": "<ul><li>Python</li></ul>"}]},
    }]
    return f"<script>COMPANY_DATA = {json.dumps(company)};\nCOMPANY_POSITIONS_DATA = {json.dumps(positions)};</script>"


def test_comeet_rows(monkeypatch):
    monkeypatch.setattr(jf, "http_get", fake_get({"comeet.com/jobs/acme/AB.123": FakeResponse(text=_comeet_page())}))
    [row] = jf.comeet_jobs("acme", "AB.123", "careers.acme.example")
    assert row == {"title": "Junior Backend Developer", "company": "Acme", "location": "Haifa, Israel",
                   "description": "Build APIs.", "qualifications": "Python", "date_posted": "2026-11-20",
                   "url": "https://www.comeet.com/jobs/acme/AB.123/junior/1"}


def test_comeet_board_of_another_company_is_rejected(monkeypatch):
    page = _comeet_page(domains=("someone-else.example",))
    monkeypatch.setattr(jf, "http_get", fake_get({"comeet.com": FakeResponse(text=page)}))
    with pytest.raises(ValueError):
        jf.comeet_jobs("acme", "AB.123", "acme.example")


# -- Workday ---------------------------------------------------------------------------

def test_workday_fetches_details_only_for_titles_that_can_pass(monkeypatch):
    listing = {"total": 2, "jobPostings": [
        {"title": "Junior Software Engineer", "externalPath": "/job/Haifa/Junior_R1", "locationsText": "Israel, Haifa", "postedOn": "Posted Today"},
        {"title": "Senior Director", "externalPath": "/job/Haifa/Director_R2", "locationsText": "Israel, Haifa", "postedOn": "Posted Today"},
    ]}
    detail = {"jobPostingInfo": {"title": "Junior Software Engineer", "location": "Israel, Haifa", "startDate": "2026-11-21",
                                 "jobDescription": "<p>Write code.</p><p>Requirements:</p><ul><li>C++</li></ul>",
                                 "externalUrl": "https://acme.wd5.myworkdayjobs.com/Site/job/Haifa/Junior_R1"}}
    posts, gets = [], []
    monkeypatch.setattr(jf.time, "sleep", lambda s: None)
    monkeypatch.setattr(jf, "http_post_json", lambda url, body: posts.append(body) or FakeResponse(listing))
    monkeypatch.setattr(jf, "http_get", lambda url, **kw: gets.append(url) or FakeResponse(detail))
    rows = jf.workday_jobs("acme.wd5.myworkdayjobs.com", "acme", "Site", {"x": ["1"]},
                           title_ok=lambda t: "Senior" not in t and "Director" not in t)
    assert len(gets) == 1 and gets[0].endswith("/wday/cxs/acme/Site/job/Haifa/Junior_R1")
    assert posts[0]["appliedFacets"] == {"x": ["1"]} and posts[0]["searchText"] == ""
    assert rows[0]["qualifications"] == "C++" and rows[0]["description"] == "Write code."
    assert rows[0]["date_posted"] == "2026-11-21" and rows[0]["location"] == "Israel, Haifa"


# -- Ashby, Greenhouse, Lever, SmartRecruiters ------------------------------------------

def test_ashby_rows(monkeypatch):
    data = {"jobs": [{"title": "QA Engineer", "location": "Tel Aviv", "isListed": True,
                      "address": {"postalAddress": {"addressCountry": "Israel"}},
                      "descriptionPlain": "Test things.\nRequirements\nPytest", "publishedAt": "2026-11-01T00:00:00Z",
                      "jobUrl": "https://jobs.ashbyhq.com/acme/1"},
                     {"title": "Hidden", "isListed": False}]}
    monkeypatch.setattr(jf, "http_get", fake_get({"ashbyhq.com": FakeResponse(data)}))
    [row] = jf.ashby_jobs("acme")
    assert (row["location"], row["qualifications"], row["date_posted"]) == ("Tel Aviv, Israel", "Pytest", "2026-11-01")


def test_greenhouse_rows(monkeypatch):
    data = {"jobs": [{"title": "Data Engineer", "company_name": "Acme", "location": {"name": "Haifa, Israel"},
                      "content": "&lt;p&gt;Pipelines&lt;/p&gt;", "first_published": "2026-10-05T09:00:00-04:00",
                      "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"}]}
    monkeypatch.setattr(jf, "http_get", fake_get({"greenhouse.io": FakeResponse(data)}))
    [row] = jf.greenhouse_jobs("acme")
    assert (row["company"], row["location"], row["description"]) == ("Acme", "Haifa, Israel", "Pipelines")


def test_lever_rows(monkeypatch):
    data = [{"text": "Backend Developer", "categories": {"location": "Haifa"}, "country": "IL",
             "createdAt": 1767225600000, "hostedUrl": "https://jobs.lever.co/acme/1",
             "descriptionPlain": "Services.", "lists": [{"text": "Requirements", "content": "<li>Go</li>"}]}]
    monkeypatch.setattr(jf, "http_get", fake_get({"lever.co": FakeResponse(data)}))
    [row] = jf.lever_jobs("acme")
    assert (row["location"], row["qualifications"], row["date_posted"]) == ("Haifa, Israel", "Go", "2026-01-01")


def test_smartrecruiters_keeps_israeli_jobs_that_can_pass(monkeypatch):
    listing = {"totalFound": 3, "content": [
        {"name": "Junior Developer", "location": {"city": "Tel Aviv", "country": "il"}, "releasedDate": "2026-11-02T00:00:00Z", "ref": "https://api.smartrecruiters.com/v1/companies/Acme1/postings/1"},
        {"name": "Junior Developer", "location": {"city": "Lisbon", "country": "pt"}, "ref": "x2"},
        {"name": "Sales Manager", "location": {"city": "Tel Aviv", "country": "il"}, "ref": "x3"},
    ]}
    detail = {"company": {"name": "Acme"}, "postingUrl": "https://jobs.smartrecruiters.com/Acme1/1",
              "jobAd": {"sections": {"jobDescription": {"text": "<p>Code</p>"}, "qualifications": {"text": "<p>Java</p>"}}}}
    monkeypatch.setattr(jf, "http_get", fake_get({"postings?": FakeResponse(listing), "postings/1": FakeResponse(detail)}))
    rows = jf.smartrecruiters_jobs("Acme1", title_ok=lambda t: "Sales" not in t)
    assert [(r["location"], r["qualifications"]) for r in rows] == [("Tel Aviv, Israel", "Java")]


# -- JSON job feeds from local_config.json ----------------------------------------------

def test_json_feed_row_uses_city_codes_and_requirements():
    cfg = {"company": "Acme", "job_url": "https://careers.acme.example/job/?id={jobId}", "city_codes": {"100": "Haifa"}}
    job = {"jobId": 7, "jobTitle": "Firmware Engineer", "openDate": "2026-11-03T08:00:00", "area": "North",
           "description": "&lt;div&gt;Build firmware&lt;/div&gt;&lt;div&gt;Requirements&lt;/div&gt;&lt;div&gt;C&lt;/div&gt;",
           "requirements": "", "extendedProperties": [{"PropertyName": "Cities", "Value": "100"}]}
    row = jf.json_feed_row(job, cfg)
    assert (row["location"], row["description"], row["qualifications"]) == ("Haifa, Israel", "Build firmware", "C")
    assert row["url"] == "https://careers.acme.example/job/?id=7" and row["date_posted"] == "2026-11-03"


def _big_board(monkeypatch, n, refuse_after=None):
    """A Workday board with n jobs, newest first; returns the postings opened."""
    opened, asked = [], []
    monkeypatch.setattr(jf.time, "sleep", lambda s: None)

    def listing(url, body, **kw):
        asked.append(body["offset"])
        jobs = [{"title": f"Engineer {i}", "externalPath": f"/job/{i}"} for i in range(n)]
        page = {"total": n if body["offset"] == 0 else 0, "jobPostings": jobs[body["offset"]:body["offset"] + 20]}
        return type("R", (), {"json": lambda self: page})()

    def posting(url, **kw):
        if refuse_after is not None and len(opened) >= refuse_after:
            return type("R", (), {"status_code": 429, "text": "<html>", "json": lambda self: json.loads("<html>")})()
        opened.append(url.rsplit("/", 1)[1])
        return type("R", (), {"json": lambda self: {"jobPostingInfo": {"title": "Engineer", "location": "Israel"}}})()
    monkeypatch.setattr(jf, "http_post_json", listing)
    monkeypatch.setattr(jf, "http_get", posting)
    return opened, asked


def _newest(n, seen, title_ok=lambda t: True):
    return jf.workday_jobs("acme.wd5.myworkdayjobs.com", "acme", "Site", {"x": ["1"]}, title_ok, newest=n, seen=seen)


def test_newest_only_reads_the_latest_jobs_and_opens_each_once(monkeypatch):
    opened, asked = _big_board(monkeypatch, 300)
    seen = {"/job/3", "/job/gone"}
    rows = _newest(50, seen, title_ok=lambda t: int(t.split()[1]) % 10 == 3)
    assert asked == [0, 20, 40]                       # past page 2, though its "total" is 0
    assert opened == ["13", "23", "33", "43"] and len(rows) == 4
    assert seen == {"/job/3", "/job/13", "/job/23", "/job/33", "/job/43"}   # the closed one is forgotten
    assert _newest(50, seen, title_ok=lambda t: int(t.split()[1]) % 10 == 3) == [] and len(opened) == 4


def test_newest_only_keeps_what_it_read_when_the_site_refuses(monkeypatch):
    opened, _ = _big_board(monkeypatch, 5, refuse_after=2)
    seen = set()
    assert len(_newest(40, seen)) == 2
    assert seen == {"/job/0", "/job/1"}               # the other three are opened next run


def test_newest_only_skips_a_broken_posting_and_reads_the_rest(monkeypatch):
    opened, _ = _big_board(monkeypatch, 5)
    working = jf.http_get

    def http_get(url, **kw):
        if url.endswith("/1"):
            return type("R", (), {"status_code": 500, "text": "<html>", "json": lambda self: json.loads("<html>")})()
        return working(url, **kw)
    monkeypatch.setattr(jf, "http_get", http_get)
    seen = set()
    assert len(_newest(40, seen)) == 4
    assert seen == {"/job/0", "/job/2", "/job/3", "/job/4"}     # the broken one is tried again next run


def test_newest_only_gives_up_on_a_site_that_does_not_answer(monkeypatch):
    _big_board(monkeypatch, 10)
    tried = []

    def http_get(url, **kw):
        tried.append(url)
        raise TimeoutError("no answer")
    monkeypatch.setattr(jf, "http_get", http_get)
    assert _newest(40, set()) == [] and len(tried) == 3


def test_a_refusal_is_recognised_even_with_a_json_body():
    refusal = type("R", (), {"status_code": 429, "text": "{}", "json": lambda self: {}})()
    with pytest.raises(jf.TooManyRequests):
        jf._json(refusal)


def test_newest_only_reaches_workday_from_the_url(monkeypatch):
    opened, asked = _big_board(monkeypatch, 100)
    seen = set()
    rows = jf.fetch_feed_jobs("https://acme.wd5.myworkdayjobs.com/Site?x=1", LOG, newest=20, seen=seen)
    assert asked == [0] and len(rows) == len(seen) == 20


def test_split_requirements_at_what_we_need_to_see():
    text = "About the team.\nWhat we need to see:\n4+ years of relevant working experience."
    assert jf.split_requirements(text) == ("About the team.", "4+ years of relevant working experience.")


def _refusal(**headers):
    page = "<html><head><style>body { color: red }</style></head><body>Just a moment</body></html>"
    return type("R", (), {"status_code": 429, "text": page, "headers": headers})()


def test_a_whole_workday_list_is_read(monkeypatch):
    opened, asked = _big_board(monkeypatch, 103)
    seen = set()
    rows = _newest(None, seen, title_ok=lambda t: t == "Engineer 102")
    assert asked == [0, 20, 40, 60, 80, 100]     # not just two pages, though page 2 says "total": 0
    assert opened == ["102"] and len(rows) == 1 and seen == {"/job/102"}


def _refuse_lists(monkeypatch, refused, answer):
    """The nth requests for the job list in `refused` get `answer` instead."""
    working, calls, waits = jf.http_post_json, [], []

    def http_post_json(url, body, **kw):
        calls.append(body["offset"])
        return answer if len(calls) in refused else working(url, body, **kw)
    monkeypatch.setattr(jf, "http_post_json", http_post_json)
    monkeypatch.setattr(jf.time, "sleep", waits.append)
    return calls, waits


def test_a_refused_list_is_asked_for_once_more(monkeypatch):
    _big_board(monkeypatch, 5)
    calls, waits = _refuse_lists(monkeypatch, {1}, _refusal(**{"Retry-After": "12"}))
    assert len(_newest(None, set())) == 5 and calls == [0, 0] and waits[0] == 12


def test_a_list_refused_twice_is_not_scraped_from_the_page(monkeypatch):
    _big_board(monkeypatch, 5)
    calls, _ = _refuse_lists(monkeypatch, {1, 2}, _refusal())
    seen = {"/job/0"}
    with pytest.raises(jf.TooManyRequests, match="HTTP 429.*Just a moment"):
        jf.fetch_feed_jobs("https://acme.wd5.myworkdayjobs.com/Site?x=1", LOG, seen=seen)
    assert calls == [0, 0] and seen == {"/job/0"}


def test_a_check_for_bots_is_taken_as_a_no(monkeypatch):
    _big_board(monkeypatch, 5)
    page = _refusal(**{"cf-mitigated": "challenge"})
    type(page).text = "<body>Security Check. Client IP: 203.0.113.7</body>"
    calls, waits = _refuse_lists(monkeypatch, {1}, page)
    with pytest.raises(jf.TooManyRequests, match="check for bots") as refusal:
        _newest(None, set())
    assert calls == [0] and waits == [] and "203.0.113.7" not in str(refusal.value)


def test_a_long_wait_is_left_to_the_next_run(monkeypatch):
    _big_board(monkeypatch, 5)
    calls, waits = _refuse_lists(monkeypatch, {1}, _refusal(**{"Retry-After": "3600"}))
    with pytest.raises(jf.TooManyRequests):
        _newest(None, set())
    assert calls == [0] and waits == []


def test_a_list_refused_partway_keeps_what_it_has_and_forgets_nothing(monkeypatch):
    opened, _ = _big_board(monkeypatch, 60)
    _refuse_lists(monkeypatch, {2, 3}, _refusal())
    seen = {"/job/1", "/job/45"}
    assert len(_newest(None, seen)) == 19
    assert "/job/45" in seen and len(seen) == 21     # 45 wasn't reached, so it may still be listed
