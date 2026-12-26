"""The desktop shortcut's "start now". The scheduled task is faked."""

import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import job_scraper as js
import start_now


def _task(monkeypatch, tmp_path, state, run_code=0):
    calls = []

    def fake(*args):
        calls.append(args[0])
        return SimpleNamespace(stdout=f'"\\Job Scraper","N/A","{state}"', returncode=run_code)

    monkeypatch.setattr(start_now, "_schtasks", fake)
    monkeypatch.setattr(start_now, "REQUEST_PATH", tmp_path / "start_now.request")
    return calls


def test_both_sides_use_the_same_request_file():
    assert start_now.REQUEST_PATH.name == "start_now.request"
    assert start_now.REQUEST_PATH.parent == js.Path(js.__file__).parent


def test_starts_the_task_when_no_run_is_active(monkeypatch, tmp_path):
    calls = _task(monkeypatch, tmp_path, "Ready")
    start_now.start()
    assert calls == ["/query", "/run"]
    assert js.take_start_request() is True


def test_only_leaves_a_request_when_a_run_is_active(monkeypatch, tmp_path):
    calls = _task(monkeypatch, tmp_path, "Running")
    start_now.start()
    assert calls == ["/query"]
    assert js.take_start_request() is True


def test_a_task_that_will_not_start_leaves_no_request(monkeypatch, tmp_path):
    _task(monkeypatch, tmp_path, "Ready", run_code=1)
    assert "Could not start" in start_now.start()
    assert js.take_start_request() is False


def test_a_request_is_used_once_and_an_old_one_not_at_all():
    js.START_REQUEST_PATH.touch()
    assert js.take_start_request() is True
    assert js.take_start_request() is False
    js.START_REQUEST_PATH.touch()
    old = time.time() - js.START_REQUEST_MAX_AGE - 5
    os.utime(js.START_REQUEST_PATH, (old, old))
    assert js.take_start_request() is False
    assert not js.START_REQUEST_PATH.exists()


def test_the_shortcut_resumes_a_paused_run(monkeypatch):
    monkeypatch.setattr(js, "running_game", lambda: "somegame.exe")
    monkeypatch.setattr(js, "_unload_ollama_model", lambda log: None)
    monkeypatch.setattr(js, "GAME_CHECK_INTERVAL", 0)
    js.START_REQUEST_PATH.touch()
    future = datetime.now() + timedelta(hours=1)
    assert js.wait_while_gaming(js.logging.getLogger("t"), None, future) is True
    assert js._gaming_override is True
