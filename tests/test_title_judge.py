"""The model's say on titles the keyword list rejects, and the Israeli place spellings."""
import json
import logging

import pytest

import job_scraper as js
import title_judge as tj

LOG = logging.getLogger("test")
CONFIG = {"model": "some-model", "base_url": "", "timeout": 1}


def _answers(monkeypatch, answer):
    asked = []

    def ask(title, config):
        asked.append(title)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(tj, "ask", ask)
    return asked


@pytest.mark.parametrize("answer, accepted", [("YES", True), ("No.", False)])
def test_each_decision_is_recorded_once_and_reused(monkeypatch, answer, accepted):
    asked = _answers(monkeypatch, answer)
    for title in ("Member of Technical Staff", "member of  technical staff"):
        assert tj.is_software(title, "Acme", CONFIG, LOG) is accepted
    assert len(asked) == 1
    record = json.loads(tj.LOG_PATH.read_text(encoding="utf-8"))
    assert record["decision"] == ("accept" if accepted else "reject") and record["company"] == "Acme"


@pytest.mark.parametrize("answer", [ConnectionError("down"), "Maybe"])
def test_no_clear_answer_rejects_and_is_not_remembered(monkeypatch, answer):
    asked = _answers(monkeypatch, answer)
    assert not tj.is_software("Ninja", "", CONFIG, LOG)
    assert not tj.is_software("Ninja", "", CONFIG, LOG)
    assert len(asked) == 2 and not tj.LOG_PATH.exists()


def test_the_model_is_only_asked_about_jobs_that_could_still_pass(monkeypatch):
    asked = _answers(monkeypatch, "YES")
    jobs = [{"title": t, "location": loc, "url": f"https://acme.example/{i}"} for i, (t, loc) in enumerate([
        ("Code Ninja", "Haifa"), ("Senior Ninja", "Haifa"), ("Ninja Intern", "Haifa"),
        ("Customer Ninja", "London, UK"), ("Backend Developer", "Haifa")])]
    kept = js.filter_jobs(jobs, set(), LOG)[js.TAB_JUNIOR]
    assert asked == ["Code Ninja"]
    assert {j["title"] for j in kept} == {"Code Ninja", "Backend Developer"}


@pytest.mark.parametrize("location", ["Ramat Hasharon", "Ramat-Gan", "Omer", "Elad", "Hulon", "ISR",
                                      "Migdal Haemek, ISR", "חיפה", "רמת גן", "בתל-אביב"])
def test_israeli_spellings(location):
    assert js.is_israeli_location(location)


@pytest.mark.parametrize("location", ["Somerville, MA", "Beladonna, US", "London"])
def test_lookalikes_stay_foreign(location):
    assert not js.is_israeli_location(location)


@pytest.mark.parametrize("title", ["SW Development Team Leader", ".NET Development leaders", "ראש/ת צוות סיסטם",
                                   'ר"צ מערכות ליבה', "מומחה/ית הגנת סייבר – מוביל/ת צוות"])
def test_team_leaders_are_senior(title):
    assert js.classify_role(title) is None


def test_member_of_technical_staff_is_not_senior():
    assert js.title_can_pass("Member of Technical Staff")
    assert js.classify_role("Senior Member of Technical Staff") is None
    assert js.classify_role("Staff Engineer") is None and js.classify_role("CISO") is None


def test_the_decisions_are_also_written_as_a_spreadsheet(monkeypatch):
    _answers(monkeypatch, "YES")
    tj.is_software("Code Ninja", "Acme", CONFIG, LOG)
    tj.is_software("Bug Wizard", "Acme", CONFIG, LOG)
    rows = tj.LOG_PATH.with_suffix(".csv").read_text(encoding="utf-8-sig").splitlines()
    assert len(rows) == 3 and rows[0] == "time,decision,title,company" and rows[1].endswith("accept,Code Ninja,Acme")
