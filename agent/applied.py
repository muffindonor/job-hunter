"""The helper behind the page's "Applied" boxes. It keeps the ticks, and when the page's Send button is
pressed it adds every ticked job to the applications sheet with wsJob, the user's own tool. Runs in the
background on this PC only:

python -m agent.applied        (a second copy stops at once: the port is taken)
"""
import hmac
import importlib.util
import json
import logging
import secrets
import subprocess
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as store

PORT = 8766
START_SCRIPT = store.ROOT / "start_applied_helper.vbs"
log = logging.getLogger("applied")
_lock = threading.Lock()      # guards the ticks file and the two below
_sending = set()              # jobs of the batch now being sent
_errors = {}                  # {job key: why the last batch could not add it}


def token() -> str:
    """The secret in our own pages. Without it, any website open in the browser could call the helper."""
    path = store.DATA / "applied_token.txt"
    if not path.exists():
        store.DATA.mkdir(exist_ok=True)
        path.write_text(secrets.token_urlsafe(24), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


def start() -> None:
    """Explorer starts it, so that it doesn't get the scheduled task's administrator rights."""
    subprocess.Popen(["explorer.exe", str(START_SCRIPT)])


def load() -> dict:
    """{job key: {"date" it was ticked, "sheet": "" until sent, then "added" or "already there"}}"""
    try:
        return json.loads((store.DATA / "applied.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(ticks: dict) -> None:
    path = store.DATA / "applied.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ticks, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_wsjob():
    spec = importlib.util.spec_from_file_location("wsJob", store.load_config()["wsjob"])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _norm(text) -> str:
    return " ".join(str(text).casefold().split())


def already_there(ws, wsjob, review: dict, records: list) -> bool:
    """The same company and title, or the same link when no other job shares that link."""
    company, title = (wsjob.SHEET_COLUMNS.index(c) for c in ("Company", "Job Title"))
    wanted = (_norm(review["company"]), _norm(review["title"]))
    if any((_norm(row[company]), _norm(row[title])) == wanted for row in ws.get_all_values()[1:]):
        return True
    url = review["posting_url"]
    shared = sum(url in (r["job"]["url"], (r.get("review") or {}).get("posting_url")) for r in records) > 1
    return not shared and wsjob.url_already_saved(ws, url)


def sheet_row(wsjob, review: dict, date: str, use_ai: bool) -> dict:
    """wsJob's own row. Its local AI fills the fields from the posting text the agent already read;
    what the agent established (company, title, location) wins, and stands in when the AI can't answer."""
    found = {}
    if use_ai:
        wsjob.OLLAMA_CONFIG["model"] = wsjob._select_model_for_ram()
        found = wsjob.call_ollama(review["posting_text"][:wsjob.MAX_CONTENT], {"page_title": review["title"]},
                                  review["posting_url"]) or {}
    text = {k: v if isinstance(v, str) else ", ".join(map(str, v)) if isinstance(v, list) else str(v)
            for k, v in found.items()}
    return {"Date": date, "Company": review["company"], "Job Title": review["title"],
            "Job ID": text.get("job_id") or "N/A", "Description": text.get("description") or review["summary"],
            "Skills": text.get("skills") or "N/A",
            "Qualifications": text.get("qualifications") or ", ".join(review["requirements"]) or "N/A",
            "Location": review["location"] or "N/A", "CV": text.get("cv") or "N/A", "URL": review["posting_url"]}


def state() -> dict:
    with _lock:
        return {"ticks": load(), "sending": sorted(_sending), "errors": dict(_errors)}


def tick(key: str) -> None:
    """Remember the application. Nothing goes to the sheet until send()."""
    with _lock:
        ticks = load()
        if key in ticks:
            return
        record = store.load_record(key)
        if not record or not record.get("review"):
            raise LookupError("unknown job")
        ticks[key] = {"date": datetime.now().strftime("%Y-%m-%d"), "sheet": ""}
        _save(ticks)


def untick(key: str) -> None:
    """Forget the tick. A row already in the sheet stays: only the user deletes rows there."""
    with _lock:
        ticks = load()
        _errors.pop(key, None)
        if ticks.pop(key, None):
            _save(ticks)


def send() -> None:
    """Add every ticked job that isn't in the sheet yet, in the background. One batch at a time."""
    with _lock:
        if _sending:
            return
        _errors.clear()
        _sending.update(key for key, t in load().items() if not t["sheet"])
        batch = sorted(_sending)
    if batch:
        threading.Thread(target=_send_batch, args=(batch,)).start()


def _send_batch(batch: list) -> None:
    import job_scraper as js
    ws = wsjob = None
    for key in batch:
        try:
            if ws is None:
                wsjob = load_wsjob()
                ws = wsjob._get_or_create_worksheet(wsjob._get_gc(), "job-scraper", "Jobs")    # wsJob's defaults
            ticked = load().get(key)
            if ticked:                                         # else it was unticked meanwhile
                review = store.load_record(key)["review"]
                result = "already there"
                if not already_there(ws, wsjob, review, store.all_records()):
                    wsjob.save_to_sheet(ws, sheet_row(wsjob, review, ticked["date"], use_ai=js.running_game() is None))
                    result = "added"
                with _lock:
                    _save({**load(), key: {**ticked, "sheet": result}})
                log.info("%s: %s, %s", result, review["title"], review["company"])
        except (Exception, SystemExit) as e:      # wsJob exits when it can't reach the sheet
            log.exception("could not add %s", key)
            with _lock:
                _errors[key] = f"{type(e).__name__}: {e}"[:200]
        finally:
            with _lock:
                _sending.discard(key)


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict = None) -> None:
        data = json.dumps(body or {}).encode("utf-8")
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "null")      # what a page opened from disk calls itself
        self.send_header("Access-Control-Allow-Headers", "X-Token, Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _allowed(self) -> bool:
        ok = self.path == "/applied" and hmac.compare_digest(
            self.headers.get("X-Token", "").encode(), token().encode())
        if not ok:
            self._send(403)
        return ok

    def do_OPTIONS(self):
        self._send(200)

    def do_GET(self):
        if self._allowed():
            self._send(200, state())

    def do_POST(self):
        if not self._allowed():
            return
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1000)))
            if body.get("send"):
                send()
            elif body["applied"]:
                tick(str(body["key"]))
            else:
                untick(str(body["key"]))
            self._send(200, state())
        except Exception as e:
            log.exception("could not save")
            self._send(500, {"error": f"{type(e).__name__}: {e}"[:200]})

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False       # on Windows, reuse would let a second copy share the port


def main() -> None:
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        return
    store.DATA.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.FileHandler(store.DATA / "applied.log", encoding="utf-8")])
    log.info("ready")
    server.serve_forever()


if __name__ == "__main__":
    main()
