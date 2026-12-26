"""python -m agent                    review new jobs, build CVs, update the page
python -m agent --since 2026-12-21 also go back to jobs saved since that day
python -m agent --cv <key> ...     make a new CV for these jobs (the page shows each key)
python -m agent --page-only        only rewrite the page
python -m agent --no-open          don't open the page in the browser at the end"""
import argparse
import logging
import os
import re
import subprocess
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import applied
from . import config as store
from . import repeats
from . import review as reviewing
from .claude import ClaudeError, LimitError
from .page import write_pages

log = logging.getLogger("agent")
READERS = 3          # postings read at the same time
STATUS = {"yes": "relevant", "no": "irrelevant", "unknown": "unknown"}
CV_RETRIES = 2       # later runs that try again after a CV failed
MIN_POSTING = 300    # characters needed to tailor a CV to


def new_records(summaries: list, since: str) -> list:
    """A record for each job saved since that day that has none yet."""
    records = []
    seen = set()
    for summary in summaries:
        day = summary["started"][:10]
        for job in summary["jobs"] if day >= since else []:
            key = store.job_key(job)
            if key not in seen and store.load_record(key) is None:
                seen.add(key)
                records.append({"key": key, "day": day, "status": "waiting", "job": job, "cost": 0.0})
    return records


def too_many_years(result: dict) -> bool:
    """The years rule again, in code: the model has misjudged ranges such as "3-5 years"."""
    import job_scraper as js
    asked = js.required_years(result["years"], requirements_list=True)
    return asked is not None and asked > js.MAX_YEARS_ALLOWED


class Trouble:
    """What kept Claude from answering in this run, for the notice on the page."""

    def __init__(self):
        self.limit = threading.Event()
        self.message = ""

    def add(self, error: ClaudeError) -> None:
        if not self.limit.is_set():
            self.message = str(error)
        if isinstance(error, LimitError):
            self.limit.set()

    def notice(self, records: list) -> str:
        """Empty when nothing is left over."""
        unread = sum(r["status"] == "waiting" for r in records)
        no_cv = sum(needs_cv(r) for r in records)
        if not unread and not no_cv:
            return ""
        why = "Your Claude limit ran out before the agent finished" if self.limit.is_set() else "The agent could not finish"
        detail = f" ({self.message})" if self.message else ""
        return (f"{why}{detail}. Still to do: {unread} jobs to read, {no_cv} CVs to make. "
                "The next run continues from here.")


def needs_cv(record: dict) -> bool:
    """A stretch job is only listed: no CV is made for it unless the user asked (--cv)."""
    return (record["status"] == "relevant" and (record["review"]["fit"] != "stretch" or record.get("cv_wanted", False))
            and not record.get("cv") and (not record.get("cv_problem") or record.get("cv_retries_left", 0) > 0))


def open_page(path) -> None:
    """Show the page in a new browser tab, but never on top of a game. Explorer opens it, because the
    scheduled task has administrator rights and a browser started from here would get them too."""
    import job_scraper as js
    if js.running_game() is not None:
        log.info("a game is running: the page was not opened")
        return
    subprocess.Popen(["explorer.exe", str(path)])


def read_one(record: dict, model: str, trouble: Trouble) -> None:
    if trouble.limit.is_set():
        return
    try:
        result, cost = reviewing.review(record["job"], record["key"], model)
    except ClaudeError as e:
        log.warning("not read yet: %s: %s", record["job"]["title"], e)
        trouble.add(e)
        return
    if result["relevant"] != "no" and too_many_years(result):
        result.update(relevant="no", reason=f"Asks for too much experience: {result['years']}")
    record.update(review=result, reason=result["reason"], status=STATUS[result["relevant"]])
    record["cost"] += cost
    store.save_record(record)
    log.info("%s: %s (%s)", record["status"], result["title"], result["company"])


def log_cv_error(record: dict, error: Exception) -> None:
    """agent_data/cv_errors.log: every failed CV with its full error."""
    with open(store.DATA / "cv_errors.log", "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {record['key']} {record['review']['title']}, {record['review']['company']}, "
                f"retries left: {record['cv_retries_left']}\n{''.join(traceback.format_exception(error))}\n")


def make_cv(record: dict, settings: dict, trouble: Trouble, own: set = frozenset()) -> None:
    from . import cv
    if len(record["review"]["posting_text"]) < MIN_POSTING:
        record.update(cv_problem="there is not enough posting text to tailor a CV to.", cv_retries_left=0)
        store.save_record(record)
        return
    try:
        record["cv"], cost = cv.build(record["review"], record["key"], record["day"], settings, own)
        record["cost"] += cost
        for name in ("cv_problem", "cv_retries_left"):
            record.pop(name, None)
        log.info("CV: %s", record["cv"]["folder"])
    except ClaudeError as e:
        log.warning("CV waits for the next run: %s", e)
        trouble.add(e)
        return
    except Exception as e:     # one bad CV must not stop the others or the page
        log.exception("no CV for %s", record["review"]["title"])
        record.update(cv_problem=str(e)[:300] or type(e).__name__,
                      cv_retries_left=record.get("cv_retries_left", CV_RETRIES + 1) - 1)
        log_cv_error(record, e)
    store.save_record(record)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", help="first day to take jobs from (default: start_day in agent_config.json)")
    parser.add_argument("--cv", nargs="+", default=[], metavar="KEY", help="make a new CV for these jobs")
    parser.add_argument("--page-only", action="store_true")
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()
    store.DATA.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[
        logging.StreamHandler(), logging.FileHandler(store.DATA / "agent.log", encoding="utf-8")])
    settings = store.load_config()
    lock = store.DATA / "running.lock"
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
    except FileExistsError:
        if datetime.now().timestamp() - lock.stat().st_mtime < 3 * 3600:
            log.info("another run is still going")
            return
        lock.touch()
    try:
        summaries, trouble = store.load_summaries(), Trouble()
        for key in args.cv:
            want_cv(key)
        if not args.page_only:
            work(settings, summaries, args.since or settings["start_day"], trouble)
        records = store.all_records()
        path = write_pages(records, summaries, settings["run_times"], notice=trouble.notice(records))
        log.info("page: %s", path)
        if not args.page_only:
            applied.start()
            if not args.no_open:
                open_page(path)
    finally:
        lock.unlink(missing_ok=True)


def want_cv(key: str) -> None:
    """The user asked for a CV for this job: also when it repeats another posting, or was given a reused CV."""
    record = store.load_record(key) if re.fullmatch(r"[0-9a-f]{16}", key) else None
    if record is None:
        log.error("no job has the key %s", key)
        return
    for name in ("same_as", "cv", "cv_problem", "cv_retries_left"):
        record.pop(name, None)
    record.update(cv_wanted=True, status="relevant" if record.get("review") else "waiting")
    store.save_record(record)


def skip_read_again(waiting: list, records: list) -> list:
    """The waiting jobs whose posting wasn't read before; the others are marked."""
    left = []
    for record in waiting:
        original = None if record.get("cv_wanted") else repeats.already_read(record, records)
        if original:
            repeats.mark(record, original)
            store.save_record(record)
            log.info("read before (%s): %s", original["key"], record["job"]["title"])
        else:
            left.append(record)
    return left


def mark_repeats(records: list) -> None:
    """Newest first, so that of two new records the later one is the repeat."""
    for record in sorted(records, key=lambda r: r["day"], reverse=True):
        if record["status"] != "relevant" or record.get("cv") or record.get("cv_wanted"):
            continue
        original = repeats.original_of(record, records)
        if original:
            repeats.mark(record, original)
            store.save_record(record)
            log.info("same posting as %s: %s", original["key"], record["review"]["title"])


def work(settings: dict, summaries: list, since: str, trouble: Trouble) -> None:
    for record in new_records(summaries, since):
        store.save_record(record)
    records = store.all_records()
    waiting = skip_read_again([r for r in records if r["status"] == "waiting"], records)
    log.info("%d jobs to look at", len(waiting))
    if waiting:
        try:
            dropped, cost = reviewing.screen([r["job"] for r in waiting], settings["review_model"])
            log.info("%d dropped from the list alone ($%.3f)", len(dropped), cost)
        except ClaudeError as e:
            log.warning("the list could not be screened: %s", e)
            trouble.add(e)
            return
        for n, reason in dropped.items():
            waiting[n].update(status="irrelevant", reason=reason)
            store.save_record(waiting[n])
        with ThreadPoolExecutor(READERS) as pool:
            list(pool.map(lambda r: read_one(r, settings["review_model"], trouble),
                          [r for r in waiting if r["status"] == "waiting"]))
    records = store.all_records()
    mark_repeats(records)
    if waiting:
        write_pages(records, summaries, settings["run_times"],    # readable while the CVs are made
                    notice="The agent is still working: the CVs are being made. Refresh later, or wait for the page to open.")
    own = {Path(r["cv"]["folder"]).name for r in records if r.get("cv") and not r["cv"].get("existing")}
    for record in records:
        if needs_cv(record) and not trouble.limit.is_set():
            make_cv(record, settings, trouble, own)


if __name__ == "__main__":
    main()
