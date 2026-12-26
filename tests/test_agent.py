"""The job agent's own logic: link checks, the CV rules it enforces, and the page. Claude, Word
and the web are not used."""
from datetime import datetime

import pytest

docx = pytest.importorskip("docx")

from agent import __main__ as runner  # noqa: E402
from agent import applied, browser, claude, cv, page, repeats, review  # noqa: E402
from agent import config as store  # noqa: E402
from agent.claude import ClaudeError, LimitError  # noqa: E402

BANK = {
    "warzone-coach": {"text": "## CV header\nFreelance Developer | Nov 2026\n", "skills": "Python, SQL",
                      "bullets": {1: "Built a", 2: "Made b", 3: "Wrote c", 4: "Ran d"}},
    "api": {"text": "", "skills": "C#, ASP.NET Core, Docker", "bullets": {1: "Prevented e", 2: "Sent f", 3: "x" * 170}},
    "game": {"text": "", "skills": "C, OpenGL", "bullets": {1: "Parsed g", 2: "Built h"}},
    "cobol-bank-batch": {"text": "", "skills": "COBOL", "bullets": {1: "Posted i", 2: "Fixed j"}},
}
CONFIG = {"education_line": "B.Sc. | Grades in Relevant courses: ",
          "other_experience": [{"title": "Earlier Job", "bullets": ["Did k"]}, {"title": "Service", "bullets": []}],
          "courses": ["OS (92)", "Labs (99)"], "extra_skills": ["AI-assisted coding tools", "Git"],
          "project_titles": {"api": {"name": "API", "rest": " – Backend", "url": "https://github.com/x/api"},
                             "game": {"name": "Game", "rest": " – 3D"}, "cobol-bank-batch": {"name": "B", "rest": ""}}}


def choice(**changes):
    return {"courses": ["OS (92)", "Labs (99)"], "experience_bullets": [3, 4], "languages": list(cv.LANGUAGES),
            "projects": [{"entry": "api", "bullets": [1, 2]}, {"entry": "game", "bullets": [1, 2]}],
            "skills": [{"label": "Back End", "items": ["ASP.NET Core", "Docker"]},
                       {"label": "Tools", "items": ["Git", "AI-assisted coding tools"]}], **changes}


def test_a_good_choice_passes():
    assert cv.problems_with(choice(), BANK, CONFIG, cobol=False) == []


@pytest.mark.parametrize("changes, expected", [
    ({"experience_bullets": [1, 2]}, "never both 1 and 2"),
    ({"experience_bullets": [1, 3]}, 'open with "Built"'),
    ({"projects": [{"entry": "api", "bullets": [1, 2]}]}, "2 or 3 different projects"),
    ({"projects": [{"entry": "api", "bullets": [1, 3]}, {"entry": "game", "bullets": [1, 2]}]}, "too long"),
    ({"projects": [{"entry": "api", "bullets": [1, 9]}, {"entry": "game", "bullets": [1, 2]}]}, "no bullet 9"),
    ({"projects": [{"entry": "cobol-bank-batch", "bullets": [1, 2]}, {"entry": "api", "bullets": [1, 2]}]}, "not an allowed"),
    ({"languages": ["Python"]}, "languages must be exactly"),
    ({"courses": ["OS (100)", "Labs (99)"]}, "courses must be"),
    ({"skills": [{"label": "T", "items": ["Kubernetes", "AI-assisted coding tools"]}, {"label": "U", "items": ["Git"]}]}, "Kubernetes"),
    ({"skills": [{"label": "T", "items": ["COBOL", "AI-assisted coding tools"]}, {"label": "U", "items": ["Git"]}]}, "COBOL"),
    ({"skills": [{"label": "T", "items": ["Git"]}, {"label": "U", "items": ["Docker"]}]}, "is missing from the skills"),
])
def test_choices_that_break_a_rule_are_refused(changes, expected):
    assert expected in " | ".join(cv.problems_with(choice(**changes), BANK, CONFIG, cobol=False))


def test_a_skill_must_match_as_a_whole_word():
    assert cv._known_skill("C", "python, c, opengl", set())
    assert not cv._known_skill("C", "python, c++, c#, css", set())


PAGES = [{"url": "https://acme.example/jobs/1", "text": "Send a CV to jobs@acme.example",
          "links": [{"text": "Apply", "url": "https://ats.example/apply/1"}]}]
JOB = {"title": "Dev", "company": "Acme", "location": "Haifa", "url": "https://acme.example/jobs", "description": "row"}


@pytest.mark.parametrize("apply, kept", [
    ("https://ats.example/apply/1", "https://ats.example/apply/1"),
    ("jobs@acme.example", "jobs@acme.example"),
    ("https://evil.example/apply", ""),
    ("someone@else.example", ""),
])
def test_only_apply_links_seen_on_a_page_are_kept(apply, kept):
    answer = {"apply": apply, "posting_url": "https://acme.example/jobs/1/", "posting_read": True}
    result = review.verified(answer, PAGES, JOB)
    assert result["apply"] == kept
    assert result["posting_text"].startswith("Send a CV") and result["posting_read"]


def test_a_posting_that_was_never_opened_is_marked_unread():
    result = review.verified({"apply": "", "posting_url": "https://acme.example/jobs/2", "posting_read": True}, PAGES, JOB)
    assert not result["posting_read"] and result["posting_url"] == JOB["url"] and result["posting_text"] == "row"


@pytest.mark.parametrize("url", ["http://localhost:11434/api", "http://127.0.0.1/", "http://192.168.1.1/",
                                 "file:///C:/secret.txt", "ftp://example.com/"])
def test_the_browser_tool_refuses_this_pc_and_the_home_network(url):
    assert not browser.is_public(url)


NOW = datetime(2026, 12, 24, 21, 0)


def run(started, status="completed", **changes):
    return {"started": f"2026-12-24T{started}:00+02:00", "status": status, "error": None, "duration_s": 1800,
            "jobs_saved": 3, "jobs_not_written": 0, "failed_sources": [], "jobs": [], **changes}


def test_health_reports_missing_crashed_and_abandoned_runs():
    assert "did not start" in page.health("2026-12-24", [run("07:00")], ["07:00", "19:00"], NOW)[1][1]
    crashed = page.health("2026-12-24", [run("07:00", "crashed", error="Traceback\nTimeoutExpired: tasklist")], ["07:00"], NOW)
    assert crashed[0][0] == "bad" and "TimeoutExpired" in crashed[0][1]
    assert "stopped without finishing" in page.health("2026-12-24", [run("07:00", "running")], ["07:00"], NOW)[0][1]
    assert page.health("2026-12-24", [run("07:00")], ["07:00"], NOW)[0][0] == "ok"
    assert page.health("2026-12-24", [], ["07:00"], datetime(2026, 12, 24, 6, 0)) == []


def test_page_escapes_what_strangers_wrote_and_drops_odd_links():
    reviewed = {"title": "<script>x</script>", "company": "A&B", "location": "Haifa", "years": "1", "summary": "s",
                "reason": "r", "fit": "strong", "posting_read": True, "posting_url": "javascript:alert(1)",
                "apply": "jobs@acme.example", "apply_note": "", "asks_grades": False, "requirements": ["<b>"],
                "advantages": [], "posting_text": "<img src=x onerror=y>"}
    records = [{"key": "k", "day": "2026-12-24", "status": "relevant", "job": JOB, "review": reviewed},
               {"key": "u", "day": "2026-12-24", "status": "unknown", "job": JOB, "reason": "blocked"}]
    text = page.day_page("2026-12-24", ["2026-12-24"], records, [], [], NOW)
    assert "<script>x" not in text and "<img" not in text and "javascript:alert" not in text
    assert 'href="mailto:jobs@acme.example"' in text and "have a look yourself" in text


def test_jobs_wait_when_claude_cannot_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.store, "DATA", tmp_path)

    def limit(*a, **kw):
        raise ClaudeError("usage limit")
    monkeypatch.setattr(runner.reviewing, "review", limit)
    record = runner.new_records([run("07:00", jobs=[JOB, JOB])], "2026-12-24")
    assert len(record) == 1
    runner.read_one(record[0], "sonnet", runner.Trouble())
    assert record[0]["status"] == "waiting"


def test_the_limit_stops_the_run_and_shows_a_notice(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.store, "DATA", tmp_path)
    calls = []

    def limit(*a, **kw):
        calls.append(1)
        raise LimitError("You've hit your limit, resets 7pm")
    monkeypatch.setattr(runner.reviewing, "review", limit)
    trouble = runner.Trouble()
    waiting = [{"key": str(i), "status": "waiting", "job": JOB} for i in range(3)]
    for record in waiting:
        runner.read_one(record, "sonnet", trouble)
    assert len(calls) == 1      # no point in asking again
    notice = trouble.notice(waiting + [{"status": "relevant", "review": {"fit": "possible"}},
                                       {"status": "relevant", "review": {"fit": "possible"}, "cv_problem": "x"}])
    assert "limit ran out" in notice and "resets 7pm" in notice and "3 jobs to read, 1 CVs" in notice
    assert notice[:30] in page.day_page("2026-12-24", ["2026-12-24"], [], [], [], NOW, notice).replace("&#x27;", "'")
    assert runner.Trouble().notice([{"status": "irrelevant"}]) == ""


@pytest.mark.parametrize("message, status, kind", [
    ("You've hit your limit · resets 7pm", None, LimitError), ("Weekly limit reached", None, LimitError),
    ("You've hit your monthly spend limit", None, LimitError), ("You're out of usage credits", None, LimitError),
    ("anything", 429, LimitError), ("Not logged in", None, ClaudeError), ("network error", 500, ClaudeError)])
def test_limit_errors_are_told_apart(message, status, kind):
    assert type(claude._error(message, status)) is kind


def test_the_page_opens_in_a_tab_but_not_over_a_game(tmp_path, monkeypatch):
    import job_scraper as js
    opened = []
    monkeypatch.setattr(runner.subprocess, "Popen", opened.append)
    monkeypatch.setattr(js, "running_game", lambda: "game.exe")
    runner.open_page(tmp_path / "index.html")
    assert opened == []
    monkeypatch.setattr(js, "running_game", lambda: None)
    runner.open_page(tmp_path / "index.html")
    assert opened == [["explorer.exe", str(tmp_path / "index.html")]]


@pytest.mark.parametrize("years, expected", [
    ("3-5 years of backend experience", True), ("3 to 8 years of working experience", True), ("4+ years", True),
    ("3+ years", False), ("2-4 years", False), ("not stated", False), ("at least 3 years", False)])
def test_ranges_above_the_limit_are_too_much(years, expected):
    assert runner.too_many_years({"years": years}) is expected


def test_cvs_are_found_in_day_folders_and_names_do_not_clash(tmp_path):
    for folder in ("Old-Acme", "2026-12-23/Backend-Acme", "submitted/2026-12/QA-Acme"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "My CV.pdf").touch()
    assert set(cv.existing_folders(tmp_path, "My CV")) == {"Old-Acme", "2026-12-23/Backend-Acme", "submitted/2026-12/QA-Acme"}
    assert cv._free_folder(tmp_path / "2026-12-23", "Backend-Acme").name == "Backend-Acme-2"
    assert cv._free_folder(tmp_path / "2026-12-24", "Backend-Acme") == tmp_path / "2026-12-24" / "Backend-Acme"


def test_a_stretch_job_is_listed_without_a_cv():
    reviewed = {"title": "Lead", "company": "A", "location": "Haifa", "years": "3", "summary": "s", "reason": "r",
                "fit": "stretch", "stretch_reason": "leads a team of architects", "posting_read": True, "posting_url": "",
                "apply": "", "apply_note": "", "asks_grades": False, "requirements": [], "advantages": [], "posting_text": "t"}
    record = {"key": "k", "day": "2026-12-24", "status": "relevant", "job": JOB, "review": reviewed}
    assert not runner.needs_cv(record)
    assert "leads a team of architects. No CV was made." in page._card(record)
    assert runner.needs_cv({**record, "review": {**reviewed, "fit": "possible"}})


def test_the_document_carries_nothing_over_from_the_cv_it_copies(tmp_path):
    document = docx.Document()
    bullet = document.styles["List Bullet"]

    def add(text, is_bullet=False):
        p = document.add_paragraph()
        if is_bullet:
            p.style = bullet
            props = p._p.get_or_add_pPr().get_or_add_numPr()
            props.get_or_add_ilvl().val, props.get_or_add_numId().val = 0, 1
        for part in text.split("^"):
            r = p.add_run(part)
            r.font.color.rgb = docx.shared.RGBColor(0x30, 0x30, 0x30)
    for text, is_bullet in [("EDUCATION", 0), ("Old | Grades in Relevant courses: ^Old course (1)", 0), ("PROFESSIONAL EXPERIENCE", 0),
                            ("Old job", 0), ("Old bullet", 1), ("Medic | Old clearance", 0), ("TECHNICAL PROJECTS", 0),
                            ("Old project", 0), ("Old project bullet", 1), ("TECHNICAL SKILLS", 0), ("Old^: skills", 1)]:
        add(text, is_bullet)
    layout, target = tmp_path / "old.docx", tmp_path / "new" / "cv.docx"
    document.save(layout)
    cv.write_docx(choice(), BANK, CONFIG, layout, target)
    result = docx.Document(target)
    text = "\n".join(p.text for p in result.paragraphs)
    assert "Old" not in text and "clearance" not in text
    assert "Wrote c\nRan d" in text and "Earlier Job\nDid k\nService" in text and "Prevented e\nSent f" in text
    assert "OS (92), Labs (99)" in text and "Languages: Python" in text
    links = {h.text: h.address for p in result.paragraphs for h in p.hyperlinks}
    assert links == {"API": "https://github.com/x/api"}


# -- Token log and the Applied box -----------------------------------------------------------

def test_the_log_tab_adds_up_tokens_per_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    reply = {"modelUsage": {"claude-x": {"inputTokens": 10, "cacheCreationInputTokens": 1000,
                                         "cacheReadInputTokens": 5000, "outputTokens": 200}}}
    store.log_usage("Reader", "<b>Dev</b>, Acme", reply)
    store.log_usage("Reader", "QA, Acme", reply)
    store.log_usage("CV writer", "QA, Acme", reply)
    store.log_usage("CV writer", "no usage reported", {})
    usage = store.load_usage()
    text = page.usage_log(usage[0]["day"], usage)
    assert '<td>Reader</td><td>claude-x</td><td class="n">2</td><td class="n">2,020</td><td class="n">10,000</td>' in text
    assert '<th class="n">18,630</th>' in text and "<b>Dev" not in text
    assert "No token use" in page.usage_log("2020-01-01", usage)


class FakeWsJob:
    SHEET_COLUMNS = ["Date", "Company", "Job Title", "Job ID", "Description", "Skills", "Qualifications", "Location", "CV", "URL"]
    MAX_CONTENT, OLLAMA_CONFIG = 8000, {}

    def __init__(self, answer=None, rows=(), links=()):
        self.answer, self.rows, self.links, self.saved, self.connected = answer, list(rows), links, [], 0

    def _select_model_for_ram(self): return "m"
    def call_ollama(self, *a): return self.answer
    def _get_gc(self): return None
    def _get_or_create_worksheet(self, gc, sheet, tab):
        self.connected += 1
        return self

    def get_all_values(self): return [self.SHEET_COLUMNS, *self.rows]
    def url_already_saved(self, ws, url): return url in self.links
    def save_to_sheet(self, ws, row): self.saved.append(row)


@pytest.fixture
def ticked(tmp_path, monkeypatch):
    import job_scraper as js
    monkeypatch.setattr(store, "DATA", tmp_path)
    monkeypatch.setattr(js, "running_game", lambda: None)
    reviewed = {"company": "Acme", "title": "Dev", "location": "Haifa", "summary": "Builds things.", "requirements": ["C#", "SQL"],
                "posting_url": "https://acme.example/1", "posting_text": "text"}
    for key in ("k1", "k2"):
        store.save_record({"key": key, "status": "relevant", "job": {**JOB, "url": f"https://acme.example/{key}"},
                           "review": {**reviewed, "title": f"Dev {key}", "posting_url": f"https://acme.example/{key}"}})

    def use(ws):
        monkeypatch.setattr(applied, "load_wsjob", lambda: ws)
        return ws
    return use


def send_now():
    """send(), without waiting for its thread."""
    applied._errors.clear()
    applied._send_batch([k for k, t in applied.load().items() if not t["sheet"]])


def test_ticks_wait_for_send_and_then_go_together(ticked):
    ws = ticked(FakeWsJob({"company": "Wrong", "job_id": 12, "skills": ["C#", "SQL"], "cv": "Backend", "description": "d"}))
    applied.tick("k1")
    applied.tick("k2")
    assert ws.saved == [] and applied.load()["k1"]["sheet"] == ""
    applied._save({**applied.load(), "k1": {"date": "2026-12-01", "sheet": ""}})
    send_now()
    send_now()
    assert [r["Job Title"] for r in ws.saved] == ["Dev k1", "Dev k2"] and ws.connected == 1
    row = ws.saved[0]
    assert row["Date"] == "2026-12-01"       # the day it was ticked, not the day it was sent
    assert (row["Company"], row["Job ID"], row["Skills"], row["CV"]) == ("Acme", "12", "C#, SQL", "Backend")
    assert set(row) == set(ws.SHEET_COLUMNS)
    applied.untick("k1")
    assert list(applied.load()) == ["k2"] and len(ws.saved) == 2


def test_an_unticked_job_is_not_sent(ticked):
    ws = ticked(FakeWsJob(None))
    applied.tick("k1")
    applied.untick("k1")
    applied._send_batch(["k1"])
    assert ws.saved == [] and applied.state() == {"ticks": {}, "sending": [], "errors": {}}


def test_send_works_without_the_local_ai(ticked):
    ws = ticked(FakeWsJob(None))
    applied.tick("k1")
    send_now()
    assert ws.saved[0]["Description"] == "Builds things." and ws.saved[0]["Qualifications"] == "C#, SQL"


def test_a_job_already_in_the_sheet_is_not_added_again(ticked):
    ws = ticked(FakeWsJob(rows=[["", " ACME", "dev  K1"] + [""] * 7], links=["https://acme.example/k2"]))
    applied.tick("k1")
    applied.tick("k2")
    send_now()
    assert {t["sheet"] for t in applied.load().values()} == {"already there"} and ws.saved == []
    with pytest.raises(LookupError):
        applied.tick("../../x")


def test_one_failure_does_not_stop_the_batch_and_can_be_sent_again(ticked, monkeypatch):
    ws = ticked(FakeWsJob(None))
    save = ws.save_to_sheet
    monkeypatch.setattr(ws, "save_to_sheet", lambda w, row: save(w, row) if row["Job Title"] == "Dev k2" else 1 / 0)
    applied.tick("k1")
    applied.tick("k2")
    send_now()
    state = applied.state()
    assert state["ticks"]["k2"]["sheet"] == "added" and state["ticks"]["k1"]["sheet"] == ""
    assert "ZeroDivisionError" in state["errors"]["k1"] and state["sending"] == []
    monkeypatch.setattr(ws, "save_to_sheet", save)
    send_now()
    assert len(ws.saved) == 2 and applied.state()["errors"] == {}


def test_no_connection_to_the_sheet_keeps_every_tick(ticked, monkeypatch):
    ws = ticked(FakeWsJob(None))
    monkeypatch.setattr(ws, "_get_gc", lambda: exit(1))        # what wsJob does
    applied.tick("k1")
    applied.tick("k2")
    send_now()
    assert set(applied.state()["errors"]) == {"k1", "k2"} and applied.load()["k1"]["sheet"] == ""


def test_the_helper_needs_the_pages_secret(ticked):
    import threading
    import time
    import requests
    ws = ticked(FakeWsJob())
    server = applied.Server(("127.0.0.1", 0), applied.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url, good = f"http://127.0.0.1:{server.server_port}/applied", {"X-Token": applied.token()}
    try:
        assert requests.get(url).status_code == 403
        assert requests.post(url, json={"key": "k1", "applied": True}, headers={"X-Token": "x"}).status_code == 403
        assert applied.load() == {}
        assert requests.post(url, json={"key": "k1", "applied": True}, headers=good).json()["ticks"]["k1"]["sheet"] == ""
        assert ws.saved == []
        assert requests.post(url, json={"send": True}, headers={"X-Token": "x"}).status_code == 403
        assert requests.post(url, json={"send": True}, headers=good).status_code == 200
        until = time.time() + 5
        while requests.get(url, headers=good).json()["sending"] and time.time() < until:
            time.sleep(.02)
        assert requests.get(url, headers=good).json()["ticks"]["k1"]["sheet"] == "added" and len(ws.saved) == 1
        assert requests.post(url, json={"key": "nope", "applied": True}, headers=good).status_code == 500
        assert requests.options(url).headers["Access-Control-Allow-Origin"] == "null"
    finally:
        server.shutdown()
        server.server_close()


# -- Repeated postings, CV retries and damaged files -------------------------------------------

def reviewed(key, day="2026-12-24", status="relevant", job=None, **review_changes):
    review_data = {"title": "QA Engineer", "company": "Check Point", "location": "Tel Aviv", "years": "2", "summary": "s", "reason": "r",
                   "fit": "possible", "posting_read": True, "posting_url": f"https://acme.example/jobs/{key}", "apply": "",
                   "apply_note": "", "asks_grades": False, "requirements": [], "advantages": [],
                   "posting_text": "one two three four five six seven eight nine ten", **review_changes}
    return {"key": key, "day": day, "status": status, "reason": "r", "cost": 0.0, "review": review_data,
            "job": {**JOB, "title": review_data["title"], "url": review_data["posting_url"], **(job or {})}}


@pytest.mark.parametrize("changes, same", [
    ({"posting_url": "https://acme.example/jobs/a/"}, True),                               # the same link
    ({"posting_url": "https://acme.example/jobs/a", "title": "Data Engineer"}, False),     # one page, another job
    ({}, True),                                                                            # published again, word for word
    ({"posting_text": "one two three four five six seven eight nine other"}, False),       # one site, another order
    ({"posting_url": "https://board.example/7", "company": "Check Point Software (via Board)",
      "posting_text": "one two three four five six and more words"}, True),                # a job board's copy
    ({"posting_url": "https://board.example/7", "company": "Wix"}, False),
    ({"posting_url": "https://board.example/7", "posting_text": "nothing in common"}, False),
    ({"posting_url": "https://acme.example/jobs/a", "posting_read": False}, False),
])
def test_only_the_very_same_posting_counts_as_a_repeat(changes, same):
    assert repeats.same_posting(reviewed("a"), reviewed("b", **changes)) is same


def test_a_repeat_is_listed_and_gets_no_cv_until_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    old, new = reviewed("a" * 16, "2026-12-23"), reviewed("b" * 16, posting_url="https://acme.example/jobs/" + "a" * 16)
    runner.mark_repeats([old, new])
    assert (old["status"], new["status"]) == ("relevant", "repeat") and not runner.needs_cv(new)
    text = page.day_page("2026-12-24", ["2026-12-24"], [new], [], [], NOW)
    assert f'href="2026-12-23.html#{"a" * 16}"' in text and f"-m agent --cv {'b' * 16}" in text
    runner.want_cv("b" * 16)
    asked = store.load_record("b" * 16)
    runner.mark_repeats([old, asked])
    assert asked["status"] == "relevant" and runner.needs_cv(asked)
    runner.want_cv("../../etc")        # only logged


def test_a_posting_that_was_read_before_is_not_read_again(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    kept, dropped = reviewed("a"), reviewed("b", status="irrelevant", title="Lead")
    def waiting(key, like, **job):
        return {"key": key, "day": "2026-12-25", "status": "waiting", "cost": 0.0, "job": {**like["job"], "location": "Israel", **job}}
    again, again_dropped = waiting("c", kept), waiting("d", dropped)
    other = waiting("e", kept, title="Another job")
    assert runner.skip_read_again([again, again_dropped, other], [kept, dropped]) == [other]
    assert again["status"] == "repeat" and again_dropped["status"] == "irrelevant"


def test_a_cv_is_always_made_for_the_posting(tmp_path, monkeypatch):
    kit, cvs = tmp_path / "kit", tmp_path / "cvs"
    kit.mkdir()
    (cvs / "QA-CheckPoint").mkdir(parents=True)
    (cvs / "QA-CheckPoint" / "My CV.pdf").touch()
    monkeypatch.setattr(cv, "DATA", tmp_path)
    monkeypatch.setattr(cv, "read_bank", lambda kit: BANK)
    monkeypatch.setattr(cv, "system_prompt", lambda *a: "")
    monkeypatch.setattr(cv, "find_layout", lambda *a: None)
    monkeypatch.setattr(cv, "write_docx", lambda c, b, k, layout, target: (target.parent.mkdir(parents=True), target.with_suffix(".pdf").touch()))
    monkeypatch.setattr(cv, "export_pdf", lambda *a: None)
    monkeypatch.setattr(cv, "run_check", lambda *a: [])
    monkeypatch.setattr(cv, "ask", lambda *a: (choice(similar_folder="QA-CheckPoint", role_name="QA-CheckPoint", choice="", gaps=[]), 0.1))
    config = {**CONFIG, "cv_kit": kit, "cv_folder": cvs, "cv_file_name": "My CV", "cv_model": "m"}
    made, _ = cv.build(reviewed("a")["review"], "a", "2026-12-24", config)
    assert made["folder"] == str(cvs / "2026-12-24" / "QA-CheckPoint") and made["similar"] == str(cvs / "QA-CheckPoint")
    made, _ = cv.build(reviewed("a")["review"], "a", "2026-12-24", config, own={"QA-CheckPoint"})
    assert made["folder"].endswith("QA-CheckPoint-2") and made["similar"] == ""


def test_a_failed_cv_is_tried_twice_more_and_logged(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    monkeypatch.setattr(cv, "build", lambda *a: 1 / 0)
    record, tries = reviewed("a", posting_text="word " * 100), 0
    while runner.needs_cv(record):
        runner.make_cv(record, {}, runner.Trouble())
        tries += 1
    assert tries == 3 and record["cv_retries_left"] == 0 and "No CV: division by zero" in page._card(record)
    assert (tmp_path / "cv_errors.log").read_text(encoding="utf-8").count("ZeroDivisionError") == 3


def test_a_half_written_token_line_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path)
    (tmp_path / "usage.jsonl").write_text('{"day": "1"}\n{"day": "2026\n{"day": "3"}\n', encoding="utf-8")
    assert [u["day"] for u in store.load_usage()] == ["1", "3"]
