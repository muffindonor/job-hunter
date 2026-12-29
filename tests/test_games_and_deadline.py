"""Game detection, the pause/deadline logic and the run report. Placeholder names only."""

from datetime import date, datetime, timedelta

import job_scraper as js

REAL_ASK_TO_START_NOW = js.ask_to_start_now  # captured before the conftest fixture fakes it


def test_games_file_splits_executables_and_folders(tmp_path):
    f = tmp_path / "games.txt"
    f.write_text("# comment\nC:\\Fake\\SomeGame\n\nOtherGame.exe  # trailing comment\n", encoding="utf-8")
    exes, folders = js.read_games_file(f)
    assert exes == {"othergame.exe"}
    assert [str(p) for p in folders] == ["C:\\Fake\\SomeGame"]


def test_missing_games_file_is_fine(tmp_path):
    assert js.read_games_file(tmp_path / "nope.txt") == (set(), [])


def test_scan_keeps_game_executables_and_skips_helpers(tmp_path):
    game = tmp_path / "steamapps" / "common" / "SomeGame"
    (game / "bin").mkdir(parents=True)
    for name in ("SomeGame.exe", "bin/SomeGame-Win64-Shipping.exe", "unins000.exe", "UnityCrashHandler64.exe",
                 "SomeGameLauncher.exe", "SomeGame_Setup.exe", "vc_redist.x64.exe", "SomeGameClient.exe"):
        (game / name).write_bytes(b"")
    deep = game / "a" / "b" / "c" / "d" / "e"
    deep.mkdir(parents=True)
    (deep / "TooDeep.exe").write_bytes(b"")
    assert js.scan_game_executables([tmp_path / "steamapps" / "common"]) == {
        "somegame.exe", "somegame-win64-shipping.exe"}


def test_running_game_matches_process_names_case_insensitively():
    games = {"somegame.exe"}
    assert js.running_game(games, {"explorer.exe", "somegame.exe"}) == "somegame.exe"
    assert js.running_game(games, {"explorer.exe", "steam.exe", "riotclientservices.exe"}) is None


def test_no_game_means_no_pause(monkeypatch):
    monkeypatch.setattr(js, "running_game", lambda: None)
    called = []
    assert js.wait_while_gaming(js.logging.getLogger("t"), lambda: called.append(1)) is True
    assert called == []


def test_pause_saves_first_and_gives_up_at_the_deadline(monkeypatch):
    monkeypatch.setattr(js, "running_game", lambda: "somegame.exe")
    monkeypatch.setattr(js, "_unload_ollama_model", lambda log: None)
    monkeypatch.setattr(js, "GAME_CHECK_INTERVAL", 0)
    saved = []
    past = datetime.now() - timedelta(seconds=1)
    assert js.wait_while_gaming(js.logging.getLogger("t"), lambda: saved.append(1), past) is False
    assert saved == [1]


def test_pause_resumes_when_the_game_closes(monkeypatch):
    states = iter(["somegame.exe", "somegame.exe", None])
    monkeypatch.setattr(js, "running_game", lambda: next(states))
    monkeypatch.setattr(js, "_unload_ollama_model", lambda log: None)
    monkeypatch.setattr(js, "GAME_CHECK_INTERVAL", 0)
    future = datetime.now() + timedelta(hours=1)
    assert js.wait_while_gaming(js.logging.getLogger("t"), None, future) is True


def test_debug_report_lists_skipped_urls_and_feed_sources(tmp_path):
    report = tmp_path / "debug.txt"
    results = [
        {"url": "https://a.example/jobs", "status": "SAVED", "jobs_found": 3, "jobs_saved": 1, "via": "feed"},
        {"url": "https://b.example/jobs", "status": "SKIPPED", "jobs_found": 0, "jobs_saved": 0},
    ]
    js.write_debug_report(report, results, tmp_path / "no.log", datetime.now(), timedelta(minutes=5), "sheet")
    text = report.read_text(encoding="utf-8")
    assert "SKIPPED URLs" in text and "https://b.example/jobs" in text
    assert "https://a.example/jobs  [1 job(s) saved] [feed]" in text


def test_url_list_strips_trailing_comments_but_keeps_page_anchors(tmp_path):
    f = tmp_path / "urls.txt"
    f.write_text("# header\nhttps://a.example/jobs   # Acme -- a comment\nhttps://b.example/about/#careers\n"
                 "# DISABLED: https://c.example/jobs\n", encoding="utf-8")
    assert js.load_urls(str(f), js.logging.getLogger("t")) == [
        "https://a.example/jobs", "https://b.example/about/#careers"]


# -- run state: carried-over pages and resting empty pages ------------------------------

def test_new_state_file_is_empty(tmp_path):
    assert js.load_run_state(tmp_path / "none.json") == {"skipped": [], "empty": {}}
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert js.load_run_state(tmp_path / "bad.json") == {"skipped": [], "empty": {}}


def test_pages_the_last_run_missed_go_first():
    urls = ["https://a.example", "https://b.example", "https://c.example"]
    state = {"skipped": ["https://c.example", "https://gone.example"], "empty": {}}
    visit, resting = js.plan_urls(urls, state, date(2026, 1, 10))
    assert visit == ["https://c.example", "https://a.example", "https://b.example"] and resting == []


def test_pages_that_keep_coming_back_empty_rest_for_a_few_days():
    today = date(2026, 1, 10)
    n = js.REST_AFTER_EMPTY_RUNS
    state = {"skipped": [], "empty": {
        "https://a.example": {"runs": n, "last_checked": "2026-01-09"},                 # rests
        "https://b.example": {"runs": n, "last_checked": "2026-01-01"},                 # due again
        "https://c.example": {"runs": n - 1, "last_checked": "2026-01-09"},             # not yet
    }}
    visit, resting = js.plan_urls(["https://a.example", "https://b.example", "https://c.example"], state, today)
    assert resting == ["https://a.example"] and visit == ["https://b.example", "https://c.example"]


def test_state_update_counts_empty_ai_pages_and_resets_on_jobs(tmp_path):
    today = date(2026, 1, 10)
    state = {"skipped": ["https://old.example"], "empty": {
        "https://a.example": {"runs": 2, "last_checked": "2026-01-09"},
        "https://b.example": {"runs": 5, "last_checked": "2026-01-01"},
        "https://removed.example": {"runs": 1, "last_checked": "2026-01-01"},
    }}
    results = [
        {"url": "https://a.example", "status": "NO_JOBS", "via": "ai"},
        {"url": "https://b.example", "status": "FILTERED", "via": "ai"},
        {"url": "https://feed.example", "status": "NO_JOBS", "via": "feed"},   # feeds are cheap: never rest
        {"url": "https://c.example", "status": "SKIPPED"},
    ]
    urls = ["https://a.example", "https://b.example", "https://c.example", "https://feed.example"]
    js.update_run_state(state, results, urls, today)
    assert state == {"skipped": ["https://c.example"],
                     "empty": {"https://a.example": {"runs": 3, "last_checked": "2026-01-10"}}}
    state["seen"] = {urls[0]: ["/job/1"], "https://removed.example/": ["/job/2"]}
    js.update_run_state(state, [], urls, today)
    assert state["seen"] == {urls[0]: ["/job/1"]}
    js.save_run_state(state, tmp_path / "s.json")
    assert js.load_run_state(tmp_path / "s.json") == state


def test_debug_report_lists_resting_urls(tmp_path):
    report = tmp_path / "debug.txt"
    results = [{"url": "https://r.example/jobs", "status": "RESTING", "jobs_found": 0, "jobs_saved": 0}]
    js.write_debug_report(report, results, tmp_path / "no.log", datetime.now(), timedelta(minutes=1), "sheet")
    text = report.read_text(encoding="utf-8")
    assert "RESTING URLs" in text and "https://r.example/jobs" in text


# -- "start now?" prompt while a game is running ------------------------------------------

def _gaming(monkeypatch, answer, game_states):
    states = iter(game_states)
    monkeypatch.setattr(js, "running_game", lambda: next(states))
    monkeypatch.setattr(js, "_unload_ollama_model", lambda log: None)
    monkeypatch.setattr(js, "GAME_CHECK_INTERVAL", 0)
    monkeypatch.setattr(js, "_gaming_override", False)
    monkeypatch.setattr(js, "show_console", lambda: shown.append(1))
    asked = []
    monkeypatch.setattr(js, "ask_to_start_now", lambda: asked.append(1) or answer)
    shown = []
    return asked, shown


def test_yes_starts_right_away_and_shows_the_window(monkeypatch):
    asked, shown = _gaming(monkeypatch, True, ["somegame.exe"])
    saved = []
    assert js.wait_while_gaming(js.logging.getLogger("t"), lambda: saved.append(1)) is True
    assert asked == [1] and shown == [1] and saved == [1]


def test_after_yes_the_run_neither_asks_nor_pauses_again(monkeypatch):
    asked, _ = _gaming(monkeypatch, True, ["somegame.exe"])     # running_game is checked only once
    log = js.logging.getLogger("t")
    assert js.wait_while_gaming(log) is True
    assert js.wait_while_gaming(log) is True and js.wait_while_gaming(log) is True
    assert asked == [1]


def test_no_or_no_answer_waits_as_usual(monkeypatch):
    asked, shown = _gaming(monkeypatch, False, ["somegame.exe", "somegame.exe", None])
    future = datetime.now() + timedelta(hours=1)
    assert js.wait_while_gaming(js.logging.getLogger("t"), None, future) is True
    assert asked == [1] and shown == [] and js._gaming_override is False


def test_prompt_errors_count_as_no(monkeypatch):
    class Boom:
        def __getattr__(self, name):
            raise OSError("no user32")
    import ctypes
    monkeypatch.setattr(ctypes, "windll", Boom(), raising=False)
    assert REAL_ASK_TO_START_NOW(1) is False


def test_debug_report_holds_only_its_own_runs_log(tmp_path):
    log = tmp_path / "day.log"
    morning = "07:00:01 [INFO] morning run line\n"
    log.write_text(morning + "19:00:01 [INFO] evening run line\n", encoding="utf-8")
    report = tmp_path / "debug.txt"
    js.write_debug_report(report, [], log, datetime.now(), timedelta(minutes=1), "sheet",
                          log_offset=len(morning.encode("utf-8")))
    text = report.read_text(encoding="utf-8")
    assert "evening run line" in text and "morning run line" not in text
