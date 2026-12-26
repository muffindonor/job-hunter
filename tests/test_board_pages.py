"""A page that lists several companies' boards must not be read as any one of them."""
import logging

import job_feeds as f

LOG = logging.getLogger("test")


def _page(*boards):
    return "".join(f'<a href="https://boards.greenhouse.io/{b}">job</a>' for b in boards)


def test_links_many_boards():
    assert f.links_many_boards(_page("alpha", "beta", "gamma"))
    assert not f.links_many_boards(_page("alpha", "Alpha", "alphais"))   # one company, two boards


def test_a_job_board_page_is_not_read_as_one_of_its_companies(monkeypatch):
    class Response:
        status_code = 200
        text = _page("alpha", "beta", "gamma")
    monkeypatch.setattr(f, "http_get", lambda *a, **kw: Response())
    monkeypatch.setattr(f, "_read_feed", lambda *a: [{"title": "foreign job"}])
    assert f.fetch_feed_jobs("https://jobs.example.com/", LOG) is None
