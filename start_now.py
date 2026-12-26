"""What start-scraper does: resume a run paused for a game, or start one.

start-scraper.vbs runs it with pythonw, so no console window appears. It leaves a request file for the run
to read, and starts the scheduled task if no run is active."""

import ctypes
import subprocess
from pathlib import Path

TASK_NAME = "Job Scraper"  # the Windows scheduled task that runs the search
REQUEST_PATH = Path(__file__).parent / "start_now.request"  # read by job_scraper.py


def _schtasks(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def start() -> str:
    """Ask for a run, and return what to tell the user."""
    running = "Running" in _schtasks("/query", "/tn", TASK_NAME, "/fo", "csv", "/nh").stdout
    REQUEST_PATH.touch()
    if running:
        return ("The job search is already running.\n\n"
                "If it is paused for a game, it resumes in a few seconds.")
    if _schtasks("/run", "/tn", TASK_NAME).returncode != 0:
        REQUEST_PATH.unlink(missing_ok=True)
        return f'Could not start the scheduled task "{TASK_NAME}".'
    return "Starting the job search."


if __name__ == "__main__":
    # Closes by itself after 8 seconds. MB_ICONINFORMATION | MB_SETFOREGROUND | MB_TOPMOST
    ctypes.windll.user32.MessageBoxTimeoutW(None, start(), "Job Scraper", 0x40 | 0x10000 | 0x40000, 0, 8000)
