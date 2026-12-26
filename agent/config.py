"""Settings (agent_config.json, git-ignored) and the agent's stored results."""
import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "agent_data"        # one JSON file per job, plus the pages read for it
REPORTS = ROOT / "reports"
SUMMARIES = ROOT / "debug"
_usage_lock = threading.Lock()      # postings are read three at a time


def load_config(path: Path = ROOT / "agent_config.json") -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def job_key(job: dict) -> str:
    """The same row from the scraper is one job, whatever link it came with. The same job under another
    city spelling gets its own key; repeats.py finds those."""
    raw = "|".join(" ".join(str(job.get(k, "")).lower().split()) for k in ("company", "title", "location"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load_record(key: str) -> dict | None:
    try:
        return json.loads((DATA / "jobs" / f"{key}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def save_record(record: dict) -> None:
    path = DATA / "jobs" / f"{record['key']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def all_records() -> list:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((DATA / "jobs").glob("*.json"))]


def log_usage(agent: str, job: str, reply: dict) -> None:
    """One line per model a call used, for the page's Log tab."""
    now = datetime.now()
    lines = [json.dumps({"day": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M"), "agent": agent, "job": job,
                         "model": model, "input": u.get("inputTokens", 0) + u.get("cacheCreationInputTokens", 0),
                         "cached": u.get("cacheReadInputTokens", 0), "output": u.get("outputTokens", 0)},
                        ensure_ascii=False) + "\n" for model, u in (reply.get("modelUsage") or {}).items()]
    with _usage_lock, open(DATA / "usage.jsonl", "a", encoding="utf-8") as f:
        f.writelines(lines)


def load_usage() -> list:
    try:
        lines = (DATA / "usage.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    usage = []
    for line in lines:
        try:
            usage.append(json.loads(line))
        except ValueError:      # half-written when the PC went off: the page matters more than one line
            continue
    return usage


def load_summaries() -> list:
    found = []
    for path in sorted(SUMMARIES.glob("summary_*.json")):
        try:
            found.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return found
