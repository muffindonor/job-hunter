"""Page text with line breaks, per-job links from the page's HTML, error pages and the
dedup keys that use them. Placeholder companies and addresses only."""
import logging

from bs4 import BeautifulSoup

import job_scraper as js

LOG = logging.getLogger("test")
PAGE = "https://careers.example.com/jobs?city=haifa"


def _soup(body: str) -> BeautifulSoup:
    soup = BeautifulSoup(f"<html><body>{body}</body></html>", "html.parser")
    js.extract_visible_text(soup)   # the scraper reads the text first, then the links
    return soup


def _links(body: str, titles: list, page: str = PAGE) -> list:
    jobs = [{"title": t, "url": "https://made-up.example/job"} for t in titles]
    js.assign_job_links(jobs, _soup(body), page)
    return [j["url"] for j in jobs]


# -- page text keeps its lines ------------------------------------------------------

def test_page_text_puts_each_block_on_its_own_line():
    soup = BeautifulSoup("<nav>Menu</nav><div><h3>QA Engineer</h3><span>Haifa</span> &amp; "
                         "<span>Remote</span></div><ul><li>Backend   Developer</li><li></li></ul>",
                         "html.parser")
    assert js.extract_visible_text(soup) == "QA Engineer\nHaifa & Remote\nBackend Developer"


def test_split_content_cuts_between_lines():
    line = "x" * 99 + "\n"
    chunks = js._split_content(line * 200)
    assert all(c.endswith("x") or c.endswith("\n") for c in chunks)
    assert all(len(c) <= js.CHUNK_SIZE for c in chunks)
    assert chunks[0].endswith("x" * 99)          # cut at a line break, not inside a line


# -- error pages ----------------------------------------------------------------------

def test_short_server_error_pages_are_errors():
    assert js.is_error_page("502 Hosting Server Connect Timeout | Website Firewall\nHTTP 502")
    assert js.is_error_page("503 Service Unavailable")
    assert not js.is_error_page("Open positions\nBackend Developer\nHaifa")
    # a real, long career page that happens to mention a gateway is not an error page
    assert not js.is_error_page("Gateway team: bad gateway alerts on call. " + "Backend Developer\n" * 200)


# -- per-job links ----------------------------------------------------------------------

def test_link_whose_text_is_the_title():
    body = ('<div><a href="/jobs/1">QA Engineer</a><span>Haifa</span></div>'
            '<div><a href="/jobs/2">Backend Developer</a></div>')
    assert _links(body, ["QA Engineer", "Backend Developer"]) == [
        "https://careers.example.com/jobs/1", "https://careers.example.com/jobs/2"]


def test_link_wrapping_the_whole_card():
    body = '<a href="https://ats.example/p/77"><h3>Data Engineer</h3><p>Haifa | Full time</p></a>'
    assert _links(body, ["Data Engineer"]) == ["https://ats.example/p/77"]


def test_title_in_a_card_takes_the_cards_only_link():
    body = ('<div class="card"><h3>QA Engineer</h3><p>Haifa</p><a href="/jobs/1">Apply</a></div>'
            '<div class="card"><h3>Backend Developer</h3><p>Haifa</p><a href="/jobs/2">Apply</a></div>')
    assert _links(body, ["QA Engineer", "Backend Developer"]) == [
        "https://careers.example.com/jobs/1", "https://careers.example.com/jobs/2"]


def test_a_title_containing_another_title_does_not_take_its_link():
    body = '<a href="/jobs/1">Software Engineer</a><a href="/jobs/2">Senior Software Engineer</a>'
    assert _links(body, ["Software Engineer", "Senior Software Engineer"]) == [
        "https://careers.example.com/jobs/1", "https://careers.example.com/jobs/2"]


def test_unsure_cases_keep_the_listing_page():
    # two postings with the same title: no way to tell which link is which
    assert _links('<a href="/jobs/1">QA Engineer</a><a href="/jobs/2">QA Engineer</a>',
                  ["QA Engineer", "QA Engineer"]) == [PAGE, PAGE]
    # a card with two different links
    assert _links('<div><h3>QA Engineer</h3><a href="/jobs/1">Apply</a><a href="/about">About us</a></div>'
                  '<div><a href="/jobs/1">Apply</a></div>', ["QA Engineer"]) == [PAGE]
    # the title isn't on the page as such (the AI reworded it)
    assert _links('<a href="/jobs/1">QA Engineer II</a>', ["Quality Engineer"]) == [PAGE]
    # the only link is shared by every job, so it isn't this job's
    assert _links('<div><h3>QA Engineer</h3></div><div><h3>Backend Developer</h3></div>'
                  '<a href="/apply">Send your CV</a>', ["QA Engineer", "Backend Developer"]) == [PAGE, PAGE]
    # no links on the page at all
    assert _links("<div><h3>QA Engineer</h3><p>Haifa</p></div>", ["QA Engineer"]) == [PAGE]


def _share_buttons(job_id: str) -> str:
    target = f"https%3A%2F%2Fcareers.example.com%2Fjobs%2F{job_id}%2F"
    return (f'<a href="https://www.facebook.com/sharer/sharer.php?u={target}"></a>'
            f'<a href="https://www.linkedin.com/shareArticle?mini=true&url={target}"></a>'
            f'<a href="https://api.whatsapp.com/send?text={target}"></a>')


def test_a_cards_share_buttons_give_the_jobs_own_address():
    body = (f'<div><div><h3>QA Engineer</h3>{_share_buttons("11")}</div></div>'
            f'<div><div><h3>Backend Developer</h3>{_share_buttons("12")}</div></div>')
    assert _links(body, ["QA Engineer", "Backend Developer"]) == [
        "https://careers.example.com/jobs/11/", "https://careers.example.com/jobs/12/"]


def test_share_buttons_that_share_something_else_are_ignored():
    # another site's address, or no address at all: never a job's link
    body = ('<div><h3>QA Engineer</h3>'
            '<a href="https://www.facebook.com/sharer/sharer.php?u=https%3A%2F%2Fother.example%2Fx"></a>'
            '<a href="https://twitter.com/intent/tweet"></a></div>')
    assert _links(body, ["QA Engineer"]) == [PAGE]
    # a real link to a LinkedIn job is not a share button
    body = '<div><h3>QA Engineer</h3><a href="https://www.linkedin.com/jobs/view/123">Apply</a></div>'
    assert _links(body, ["QA Engineer"]) == ["https://www.linkedin.com/jobs/view/123"]


def test_a_card_never_reaches_into_a_neighbours_card():
    # the first job has no link of its own; the climb must stop at the block that
    # also shows the second job instead of taking the second job's link
    body = ('<section><div><h3>QA Engineer</h3></div>'
            '<div><h3>Backend Developer</h3><a href="/jobs/2">Apply</a></div></section>')
    assert _links(body, ["QA Engineer", "Backend Developer"]) == [PAGE, "https://careers.example.com/jobs/2"]


def test_a_neighbour_shown_under_a_reworded_title_still_stops_the_climb():
    # the AI shortened the second title, so the page has no element showing exactly it;
    # its text inside the block is enough to stop
    body = ('<section><div><h3>QA Engineer</h3></div>'
            '<div><h3>Backend Developer - Haifa</h3><a href="/jobs/2">Apply</a></div></section>')
    assert _links(body, ["QA Engineer", "Backend Developer"])[0] == PAGE


def test_another_title_mentioned_in_a_description_does_not_block_the_card():
    body = ('<div><h3>QA Engineer</h3><p>You will work with the Backend Developer team.</p>'
            '<a href="/jobs/1">Details</a></div>'
            '<div><h3>Backend Developer</h3><a href="/jobs/2">Details</a></div>')
    assert _links(body, ["QA Engineer", "Backend Developer"]) == [
        "https://careers.example.com/jobs/1", "https://careers.example.com/jobs/2"]


def _ref_links(body: str, jobs: list) -> list:
    jobs = [{"title": t, "ref": r} for t, r in jobs]
    js.assign_job_links(jobs, _soup(body), PAGE)
    return [j["url"] for j in jobs]


SAME_TITLES = ('<ul><li><span>Job No. 1001</span><h2>QA Engineer</h2><a href="/job/qa-engineer/">Details</a></li>'
               '<li><span>Job No. 1002</span><h2>QA Engineer</h2><a href="/job/qa-engineer-2/">Details</a></li></ul>')


def test_the_job_number_tells_same_titled_cards_apart():
    assert _ref_links(SAME_TITLES, [("QA Engineer", "Job No. 1002"), ("QA Engineer", "1001")]) == [
        "https://careers.example.com/job/qa-engineer-2/", "https://careers.example.com/job/qa-engineer/"]


def test_same_titled_cards_without_a_usable_job_number_keep_the_listing_page():
    assert _ref_links(SAME_TITLES, [("QA Engineer", "N/A"), ("QA Engineer", "N/A")]) == [PAGE, PAGE]
    # a number no card shows, or one only part of another number
    assert _ref_links(SAME_TITLES, [("QA Engineer", "1003"), ("QA Engineer", "100")]) == [PAGE, PAGE]


def test_job_ref_reads_the_number_out_of_the_ai_answer():
    assert js._job_ref("Job No. 48213") == "48213"
    assert js._job_ref("R-1234") == "r-1234"
    assert js._job_ref("N/A") is None and js._job_ref("") is None and js._job_ref(None) is None
    assert js._job_ref("7") is None   # too short to tell postings apart


def test_chunk_answers_keep_same_titled_jobs_with_different_numbers(monkeypatch):
    answers = iter([[{"title": "QA Engineer", "ref": "1001"}, {"title": "QA Engineer", "ref": "1002"}],
                    [{"title": "QA Engineer", "ref": "1002"}, {"title": "Backend Developer", "ref": "N/A"}]])
    monkeypatch.setattr(js, "_call_ollama_once", lambda *a: next(answers))
    monkeypatch.setattr(js, "_split_content", lambda c: ["chunk 1", "chunk 2"])
    jobs = js.call_ollama("page", "Acme", PAGE, LOG)
    assert [(j["title"], j["ref"]) for j in jobs] == [
        ("QA Engineer", "1001"), ("QA Engineer", "1002"), ("Backend Developer", "N/A")]


def test_the_ai_url_is_never_kept():
    assert _links("<p>QA Engineer</p>", ["QA Engineer"]) == [PAGE]


def test_links_back_to_the_page_itself_and_non_links_are_ignored():
    body = ('<div><h3>QA Engineer</h3><a href="#top">Top</a><a href="mailto:jobs@example.com">Mail</a>'
            f'<a href="{PAGE}">Back</a><a href="/jobs/1">Apply</a></div>')
    assert _links(body, ["QA Engineer"]) == ["https://careers.example.com/jobs/1"]


def test_app_route_fragments_are_kept_and_others_dropped():
    assert _links('<a href="#/job/5">QA Engineer</a>', ["QA Engineer"]) == [PAGE + "#/job/5"]
    assert _links('<a href="/jobs/1#apply">QA Engineer</a>', ["QA Engineer"]) == [
        "https://careers.example.com/jobs/1"]


def test_relative_links_resolve_against_the_address_the_page_loaded_from():
    soup = BeautifulSoup('<html><head></head><body><a href="jobs/1">QA Engineer</a></body></html>',
                         "html.parser")
    js.note_page_address(soup, "https://ats.example/acme/")       # the listing redirected here
    js.extract_visible_text(soup)
    jobs = [{"title": "QA Engineer"}]
    js.assign_job_links(jobs, soup, "https://careers.example.com/")
    assert jobs[0]["url"] == "https://ats.example/acme/jobs/1"


def test_titles_are_matched_ignoring_case_and_punctuation():
    assert _links('<a href="/jobs/1">QA ENGINEER – Automation</a>', ["QA Engineer - Automation"]) == [
        "https://careers.example.com/jobs/1"]


# -- dedup keys ----------------------------------------------------------------------

def test_location_wording_does_not_change_the_dedup_key():
    same = ["Yokneam Ilit, Israel. On-site", "Yokneam Illit (On-site)", "Israel, Yokneam Ilit", "yokneam ilit"]
    assert len({js.create_job_id("QA Engineer", "Acme", loc) for loc in same}) == 1
    assert js.create_job_id("QA Engineer", "Acme", "Haifa") != js.create_job_id("QA Engineer", "Acme", "Tel Aviv")
    assert js.create_job_id("QA Engineer", "Acme", "Remote") != js.create_job_id("QA Engineer", "Acme", "Haifa")


def _job(**overrides):
    job = {"title": "Junior QA Engineer", "company": "Acme", "location": "Haifa, Israel",
           "description": "Tests things.", "qualifications": "N/A", "date_posted": "Posted Today",
           "url": "https://acme.example/jobs/1"}
    job.update(overrides)
    return job


def test_same_title_at_the_same_job_link_is_a_duplicate_whatever_the_location():
    kept = js.filter_jobs([_job(), _job(location="Tel Aviv, Israel")], set(), LOG, source_url=PAGE)
    assert len(kept[js.TAB_JUNIOR]) == 1
    existing = {js.job_link_id("Junior QA Engineer", "https://acme.example/jobs/1/")}
    assert js.filter_jobs([_job(location="Netanya")], existing, LOG, source_url=PAGE)[js.TAB_JUNIOR] == []


def test_the_listing_page_link_is_not_used_as_a_dedup_key():
    # two cities, same title, both only linked to the listing page: two different jobs
    jobs = [_job(url=PAGE), _job(url=PAGE, location="Tel Aviv, Israel")]
    assert len(js.filter_jobs(jobs, set(), LOG, source_url=PAGE)[js.TAB_JUNIOR]) == 2


def test_same_titled_jobs_with_their_own_links_on_one_page_are_both_kept():
    twins = [_job(url="https://acme.example/jobs/1"), _job(url="https://acme.example/jobs/2"),
             _job(url=PAGE)]   # a third without its own link can't be told apart: duplicate
    existing = set()
    assert len(js.filter_jobs(twins, existing, LOG, source_url=PAGE)[js.TAB_JUNIOR]) == 2
    # next run: both are already saved
    assert js.filter_jobs(twins, existing, LOG, source_url=PAGE)[js.TAB_JUNIOR] == []


def test_a_job_already_saved_stays_a_duplicate_under_a_new_link():
    # saved by an earlier run (or found on another page this run), now seen with a link of its own
    existing = {js.create_job_id("Junior QA Engineer", "Acme", "Haifa")}
    assert js.filter_jobs([_job()], existing, LOG, source_url=PAGE)[js.TAB_JUNIOR] == []
    existing = set()
    js.filter_jobs([_job(url="https://jobs.example.org/view/9")], existing, LOG)   # e.g. a job site
    assert js.filter_jobs([_job()], existing, LOG, source_url=PAGE)[js.TAB_JUNIOR] == []
    js.filter_jobs([_job(url="https://acme.example/jobs/7")], existing := set(), LOG, source_url=PAGE)
    assert js.filter_jobs([_job()], existing, LOG, source_url="https://other.example/careers")[js.TAB_JUNIOR] == []


def test_existing_rows_give_both_keys():
    class Sheet:
        def get_all_values(self):
            return [js.SHEET_COLUMNS,
                    ["2026-01-01", "2026-01-01", "Acme", "Junior QA Engineer", "d", "q", "Haifa",
                     "https://acme.example/jobs/1"]]
    ids = js.load_existing_ids({"tab": Sheet()}, LOG)
    assert js.create_job_id("Junior QA Engineer", "Acme", "Haifa, Israel") in ids
    assert js.job_link_id("junior qa engineer", "https://acme.example/jobs/1") in ids


def test_a_tier_that_returns_too_little_text_says_so(caplog):
    log = logging.getLogger("test.short")
    with caplog.at_level(logging.INFO, logger="test.short"):
        assert js._enough_text("x" * js.MIN_CONTENT, "requests", log)
        assert not js._enough_text("No Post Found", "selenium", log)
        assert not js._enough_text(None, "uc", log)
    assert [r.getMessage() for r in caplog.records] == [
        f"[scrape] selenium: only 13 characters of text (need {js.MIN_CONTENT})"]
