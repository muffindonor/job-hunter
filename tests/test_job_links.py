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


def test_a_card_never_reaches_into_a_neighbours_card():
    # the first job has no link of its own; the climb must stop at the block that
    # also shows the second job instead of taking the second job's link
    body = ('<section><div><h3>QA Engineer</h3></div>'
            '<div><h3>Backend Developer</h3><a href="/jobs/2">Apply</a></div></section>')
    assert _links(body, ["QA Engineer", "Backend Developer"]) == [PAGE, "https://careers.example.com/jobs/2"]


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


def test_existing_rows_give_both_keys():
    class Sheet:
        def get_all_values(self):
            return [js.SHEET_COLUMNS,
                    ["2026-01-01", "2026-01-01", "Acme", "Junior QA Engineer", "d", "q", "Haifa",
                     "https://acme.example/jobs/1"]]
    ids = js.load_existing_ids({"tab": Sheet()}, LOG)
    assert js.create_job_id("Junior QA Engineer", "Acme", "Haifa, Israel") in ids
    assert js.job_link_id("junior qa engineer", "https://acme.example/jobs/1") in ids
