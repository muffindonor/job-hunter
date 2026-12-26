"""Asks the local model about job titles the keyword list rejects, and records each answer.

Every new answer is one line in debug/title_decisions.jsonl, to check the model's judgement.
The same file is the cache: a title already answered by this model and prompt isn't asked again.
To overrule an answer, edit its "decision" to "accept" or "reject".
"""
import csv
import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path

import requests

LOG_PATH = Path(__file__).parent / "debug" / "title_decisions.jsonl"

PROMPT = (
    "You decide whether a job posting is work for a computer science or software engineering graduate. "
    "YES: writing, testing, operating or securing software or firmware; data, AI/ML, algorithms; DevOps; "
    "chip design verification; cyber security, including SOC analysts, incident response and threat "
    "intelligence; data analysis; database, system and network administration (in Hebrew also איש/אשת סיסטם). "
    "NO: mechanical, civil, chemical, process, manufacturing, electro-optics or analog hardware engineering, "
    "sales, HR, risk, audit or compliance, helpdesk and IT support, management of non-software work. "
    "Titles may be in Hebrew or English. Answer with one word: YES or NO."
)
PROMPT_ID = hashlib.sha1(PROMPT.encode()).hexdigest()[:8]

_cache = {}
_cache_path = None


def _key(title: str, model: str) -> tuple:
    return " ".join(title.casefold().split()), model, PROMPT_ID


def _load() -> None:
    global _cache_path
    if _cache_path == LOG_PATH:
        return
    _cache.clear()
    _cache_path = LOG_PATH
    if not LOG_PATH.exists():
        return
    for line in LOG_PATH.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if r["prompt"] == PROMPT_ID and r["decision"] in ("accept", "reject"):
                _cache[_key(r["title"], r["model"])] = r["decision"] == "accept"
        except (ValueError, KeyError, TypeError):
            continue   # a half-written or hand-broken line: ask again


def _add_to_sheet(record: dict) -> None:
    """The same answers as a .csv beside the log, which Windows opens in Excel."""
    path = LOG_PATH.with_suffix(".csv")
    new = not path.exists()
    with path.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
        out = csv.writer(f)
        if new:
            out.writerow(["time", "decision", "title", "company"])
        out.writerow([record["time"], record["decision"], record["title"], record["company"]])


def ask(title: str, config: dict) -> str:
    """The model's raw answer."""
    resp = requests.post(
        f"{config['base_url']}/api/chat",
        # The same num_ctx as the page extraction: a different one makes Ollama reload the model
        json={"model": config["model"], "stream": False, "options": {"temperature": 0, "num_ctx": 12288},
              "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": title}]},
        timeout=config["timeout"],
    )
    resp.raise_for_status()
    return resp.json()["message"]["content"].strip()


def is_software(title: str, company: str, config: dict, log: logging.Logger) -> bool:
    """True when the model says the title is software work. A model that can't be
    reached or answers something else counts as no, and is asked again next time."""
    _load()
    key = _key(title, config["model"])
    if key in _cache:
        log.info("[title-ai] %s (earlier answer): %s", "accept" if _cache[key] else "reject", title)
        return _cache[key]
    try:
        answer = ask(title, config)
    except Exception as e:
        log.warning("[title-ai] no answer for %s: %s", title, str(e)[:100])
        return False
    word = answer.upper().strip(" .*\"'")
    if word not in ("YES", "NO"):
        log.warning("[title-ai] unclear answer for %s: %s", title, answer[:60])
        return False
    accepted = _cache[key] = word == "YES"
    decision = "accept" if accepted else "reject"
    log.info("[title-ai] %s: %s", decision, title)
    record = {"time": datetime.now().isoformat(timespec="seconds"), "decision": decision, "title": title,
              "company": company, "model": config["model"], "prompt": PROMPT_ID, "answer": answer}
    try:
        LOG_PATH.parent.mkdir(exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        _add_to_sheet(record)
    except OSError as e:
        log.warning("[title-ai] could not record the decision: %s", e)
    return accepted
