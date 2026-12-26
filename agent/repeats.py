"""Is this the same posting as one we already have? The same job is often listed twice: under another city
spelling, or on a job board as well as the company's site. A doubtful pair counts as two different jobs."""
import re
from urllib.parse import urlparse

from .review import _same

SAME_SITE = 0.9      # shared words needed on one site, where every posting carries the same company text
OTHER_SITE = 0.5     # and across sites, where the same job is often cut or reworded


def _words(text) -> list:
    return re.findall(r"[\w+#]+", str(text).casefold())


def _titles(record: dict) -> set:
    """As the scraper wrote it, and as the reader did."""
    return {" ".join(_words(t)) for t in (record["job"]["title"], (record.get("review") or {}).get("title"))} - {"", "none"}


def _same_company(a: str, b: str) -> bool:
    """"Check Point" is "Check Point Software Technologies", and "(via a job board)" doesn't count."""
    a, b = sorted(("".join(_words(re.sub(r"\(.*?\)", " ", name))) for name in (a, b)), key=len)
    return bool(a) and b.startswith(a)


def _shared(a: str, b: str, smaller: bool) -> float:
    a, b = set(_words(a)), set(_words(b))
    return len(a & b) / max(1, min(len(a), len(b)) if smaller else len(a | b))


def same_posting(a: dict, b: dict) -> bool:
    """For two records whose postings were read: the same title, and the same link or a similar text."""
    if not _titles(a) & _titles(b):
        return False
    a, b = a["review"], b["review"]
    if not (a["posting_read"] and b["posting_read"]):
        return False
    if _same(a["posting_url"]) == _same(b["posting_url"]):
        return True
    if urlparse(a["posting_url"]).netloc == urlparse(b["posting_url"]).netloc:
        return _shared(a["posting_text"], b["posting_text"], smaller=False) >= SAME_SITE
    return (_same_company(a["company"], b["company"])
            and _shared(a["posting_text"], b["posting_text"], smaller=True) >= OTHER_SITE)


def already_read(record: dict, records: list) -> dict | None:
    """The record whose posting is exactly this unread job's link, so that it needn't be read again."""
    return next((r for r in records if r["key"] != record["key"] and r["status"] in ("relevant", "irrelevant")
                 and (r.get("review") or {}).get("posting_read")
                 and _same(r["review"]["posting_url"]) == _same(record["job"]["url"])
                 and _titles(r) & _titles(record)), None)


def original_of(record: dict, records: list) -> dict | None:
    """The relevant record that is the same posting as this one, a record with a CV first."""
    found = [r for r in records if r["key"] != record["key"] and r["status"] == "relevant" and same_posting(record, r)]
    return min(found, key=lambda r: (not r.get("cv"), r["day"]), default=None)


def mark(record: dict, original: dict) -> None:
    """Only listed on the page from now on: no CV is made for it."""
    if original["status"] == "irrelevant":
        record.update(status="irrelevant", reason=original["reason"])
        return
    record.update(status="repeat", same_as={"key": original["key"], "day": original["day"]},
                  reason=f"the same posting as the one from {original['day']}")
