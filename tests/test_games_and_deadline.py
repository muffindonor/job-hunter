"""Game detection, the pause/deadline logic and the run report. Placeholder names only."""

from datetime import datetime, timedelta

import job_scraper as js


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
