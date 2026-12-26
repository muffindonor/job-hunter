import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import job_scraper as js  # noqa: E402  (needs the path above)


@pytest.fixture(autouse=True)
def no_real_windows(monkeypatch, tmp_path):
    """Never open the real "start now?" message box or show the console during tests.
    Tests that exercise the prompt replace these again with their own fakes."""
    monkeypatch.setattr(js, "ask_to_start_now", lambda *a, **kw: False)
    monkeypatch.setattr(js, "show_console", lambda: None)
    monkeypatch.setattr(js, "_gaming_override", False)
    monkeypatch.setattr(js, "START_REQUEST_PATH", tmp_path / "start_now.request")
