"""The per-run JSON summary, and the Windows calls that must not end a run."""
import json
import logging
import subprocess
from datetime import datetime

import pytest

import job_scraper as js

LOG = logging.getLogger("test")


@pytest.fixture
def summary(tmp_path, monkeypatch):
    monkeypatch.setattr(js, "SUMMARY_DIR", tmp_path)
    monkeypatch.setattr(js, "_run", None)

    def read():
        files = list(tmp_path.glob("summary_*.json"))
        assert len(files) == 1
        return json.loads(files[0].read_text(encoding="utf-8"))
    return read


def _fake_main(ending):
    def main():
        js._run = {"started": datetime.now().astimezone(), "not_written": 1,
                   "saved": [{"title": "מפתח", "url": "https://acme.example/1"}],
                   "url_results": [{"url": "https://a.example", "status": "SAVED", "jobs_found": 7, "jobs_saved": 1},
                                   {"url": "https://b.example", "status": "FAILED", "jobs_found": 0, "jobs_saved": 0}]}
        js.write_run_summary(js._run, "running")
        if ending:
            raise ending
    return main


@pytest.mark.parametrize("ending, status, code", [
    (None, "completed", 0),
    (SystemExit("Cannot reach Ollama"), "failed", 1),
    (RuntimeError("boom"), "crashed", 1),
    (KeyboardInterrupt(), "cancelled", 0),
])
def test_summary_records_how_the_run_ended(summary, monkeypatch, ending, status, code):
    monkeypatch.setattr(js, "main", _fake_main(ending))
    assert js.run() == code
    s = summary()
    assert s["status"] == status and s["finished"]
    assert s["sources"] == {"SAVED": 1, "FAILED": 1} and s["failed_sources"] == ["https://b.example"]
    assert (s["jobs_found"], s["jobs_saved"], s["jobs_not_written"]) == (7, 1, 1)
    assert s["jobs"][0]["title"] == "מפתח"
    if status == "crashed":
        assert "RuntimeError: boom" in s["error"]
    if status == "failed":
        assert s["error"] == "Cannot reach Ollama"


def test_a_killed_run_stays_marked_running(summary, monkeypatch):
    _fake_main(None)()
    assert summary()["status"] == "running" and summary()["finished"] is None


def test_help_writes_no_summary(tmp_path, summary, monkeypatch):
    def show_help():
        raise SystemExit(0)
    monkeypatch.setattr(js, "main", show_help)
    assert js.run() == 0
    assert list(tmp_path.iterdir()) == []


def _tasklist_hangs(*a, **kw):
    raise subprocess.TimeoutExpired("tasklist", 30)


def test_a_hanging_tasklist_keeps_the_last_answer(monkeypatch):
    monkeypatch.setattr(js.sys, "platform", "win32")
    monkeypatch.setattr(js.subprocess, "run", _tasklist_hangs)
    monkeypatch.setattr(js, "_last_processes", {"somegame.exe"})
    assert js.running_game({"somegame.exe"}) == "somegame.exe"   # a pause isn't ended by it
    monkeypatch.setattr(js, "_last_processes", set())
    assert js.running_game({"somegame.exe"}) is None             # and a run isn't stopped by it


def test_a_hanging_taskkill_does_not_stop_startup(monkeypatch):
    monkeypatch.setattr(js.sys, "platform", "win32")
    monkeypatch.setattr(js.subprocess, "run", _tasklist_hangs)
    js.kill_orphan_chromes(LOG)


def test_chrome_cleanup_only_targets_the_pinned_chrome_folder(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="0\n", stderr="")
    monkeypatch.setattr(js.sys, "platform", "win32")
    monkeypatch.setattr(js.subprocess, "run", run)
    monkeypatch.setattr(js, "_CHROME_DIR", js.Path("C:/it's here/chrome"))
    js.kill_orphan_chromes(LOG)
    assert len(calls) == 1 and "taskkill" not in calls[0]
    assert "it''s here" in calls[0][-1] and "StartsWith" in calls[0][-1]


def test_saving_returns_only_the_jobs_the_sheet_took(monkeypatch):
    monkeypatch.setattr(js.time, "sleep", lambda s: None)
    monkeypatch.setattr(js, "_build_row_format_requests", lambda ws, row: [])
    monkeypatch.setattr(js, "_build_url_hyperlink_request", lambda ws, row, url: None)

    class Sheet:
        def insert_rows(self, batch, **kw):
            if batch[0][3] == "job 10":
                raise ValueError("refused")
    jobs = [{"title": f"job {i}"} for i in range(25)]
    written = js.save_jobs_to_tab(Sheet(), jobs, "Junior_Jobs", LOG)
    assert [j["title"] for j in written] == [f"job {i}" for i in [*range(10), *range(20, 25)]]
