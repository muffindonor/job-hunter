# Job Board Scraper

An unattended Python pipeline that collects junior and entry-level software jobs in Israel from ~100 company career pages, reads hiring platforms' own job data where it can and extracts the rest with a local LLM, filters and deduplicates them, and writes them to Google Sheets, newest first.

```
                     ┌─► platform feed (Comeet, Workday, Ashby, ──────────┐
 company_urls.txt ───┤   Greenhouse, Lever, SmartRecruiters)              │
                     └─► scrape (3 tiers) ─► Ollama LLM extract ──────────┤
 JobSpy (Indeed, LinkedIn) ───────────────────────────────────────────────┼─► filter ─► dedupe ─► Google Sheets
 JSON job feeds (local config) ───────────────────────────────────────────┘   role,      MD5 id    Junior_Jobs
                                                                              location,
                                                                              date
```

## What it does

1. **Collects** postings from three kinds of source: a curated list of career-page URLs (`company_urls.txt`), the Indeed and LinkedIn boards through [JobSpy](https://github.com/speedyapply/JobSpy), and JSON job feeds of career sites listed in the local config.
2. **Reads platform data first**: when a career page runs on a hiring platform with public job data, the jobs are read from that data directly, with no scraping or AI step (see below).
3. **Scrapes** every other career page with the cheapest method that works, escalating only when needed.
4. **Extracts** title, location, description, qualifications and date posted from the page text with a local Ollama model (`qwen2.5:7b` by default), calling its HTTP API, then takes each job's own link from the page's HTML.
5. **Filters**: software roles only (English and Hebrew keywords), Israeli locations only, seniors and leads rejected, jobs asking for 4 or more years of experience rejected, old postings dropped.
6. **Deduplicates** against everything already in the sheet.
7. **Writes** new rows to the `Junior_Jobs` tab, inserted at the top so it reads newest to oldest.
8. **Reports**: every run writes a debug report that classifies each source as `SAVED`, `FILTERED`, `NO_JOBS`, `FAILED`, `SKIPPED`, `RESTING` or `REFUSED`, and marks sources read from platform data.

## How it works

### Hiring-platform feeds (`job_feeds.py`)
Many career pages are a hiring platform's widget, and the platform publishes the same jobs as structured data. For each URL the scraper first checks the URL, then the page's HTML, for one of these, and reads it directly:

| Platform | Source |
|----------|--------|
| Comeet | the position list embedded in the company's hosted Comeet page |
| Workday | the public `/wday/cxs/<tenant>/<site>/jobs` search, keeping the filters in the saved URL |
| Ashby, Greenhouse, Lever (incl. EU), SmartRecruiters | their public job-board APIs |
| Single-file JSON feeds | configured per site in `local_config.json` |

Workday often refuses requests with HTTP 429, more so the more postings are opened. At least some of these are a check for bots ("Security Check"), which the scraper takes as a no and doesn't try to pass. So on Workday sites each posting is opened once (the ones already opened are remembered in `run_state.json`), with a pause between requests. After a refusal the scraper keeps what it read and opens the rest on the next run. If the job list itself is refused, it is asked for once more (not after a check for bots); if that fails too, the site is reported as `REFUSED` and left for the next run, and the log records the reason the site gave. To have already opened postings read again, for example after loosening the filters, delete `"seen"` from `run_state.json`.

A very big board can also be listed under `newest_only` in `local_config.json` with a number of jobs, to read only that many of its newest. The saved URL needs a filter, because only filtered lists are newest first, and not on every board.

This gives exact titles, locations, dates and per-job links, and skips the AI step for those pages. Full postings are fetched only for titles that can pass the role filter. Detection only trusts explicit markers: a Comeet ID is accepted from a `comeet_uid`-style field or a hosted-page link, never from any number that looks like one, and a Comeet board linked from a company page must list that company's domain. A feed that fails is retried once after 5 seconds, because platforms sometimes answer with an error page instead of their data; the log then shows the HTTP status and the start of what came back. If it fails again or the page has none, the page goes through the normal scraping path.

### Job cards read from the page

A career site that puts every job in its own HTML, one block each, can be listed under `card_feeds` in `local_config.json` with CSS selectors for the card, title, description and link, plus the labels of its location and date lines. Each job then keeps its exact title and link with no AI step, and its page is left out of the scraped URLs. If the page can't be read or holds no cards after one retry, the run lists it as `FAILED`.

### Three-tier scraping
| Tier | Used for |
|------|----------|
| One HTTP request + BeautifulSoup | Plain HTML pages, fetched with [`curl_cffi`](https://github.com/lexiforest/curl_cffi) and a Chrome-like TLS handshake when it is installed (plain `requests` otherwise). A hard 404/410 aborts all tiers; a 403 or 429 jumps straight to tier 3; a Cloudflare challenge page escalates to tier 2. |
| Headless Selenium | Known JavaScript-rendered platforms (Workday, Greenhouse, Lever, SmartRecruiters, Comeet, iCIMS, Eightfold, Taleo, SuccessFactors and others skip tier 1 entirely), and "shell" pages that load with no job content. A smart wait polls until the page stops changing. |
| `undetected-chromedriver` | Sites that block automation, and anything tier 2 could not load. |

A DNS pre-check skips hosts that no longer resolve, and LinkedIn career pages are skipped outright because they block headless clients.

### LLM extraction
- The page text keeps its line structure (one line per heading, list item, table cell and so on), so a job's title, location and date reach the model as separate lines. Flattened into one line, the model glued them together ("Software Engineer Karmiel (On-site)"), which broke both the title and the duplicate check. The prompt also asks for the title alone.
- The prompt forbids inventing jobs and tells the model to skip blog posts and employee stories that name a role (career sites often show them next to the openings), and the answer is constrained to a JSON schema of the job fields (Ollama structured outputs), so field names and types can't drift.
- Long pages are split, between lines, into overlapping chunks (8000 characters, 400 overlap, at most 4 chunks) because a 7B model extracts poorly from very long input. Results are merged and deduplicated by title and job number.
- If the JSON comes back truncated, the call is retried with a larger token budget (`num_predict` 2048 to 4096). If it is still cut off, the jobs written out in full before the cut are kept instead of discarding the whole chunk. If the server rejects `format=json`, it retries without it. Markdown fences and trailing commas, both common LLM mistakes, are stripped before parsing.
- Prompt text that leaks into a field (for example "N/A if not found") is detected and blanked.

### Per-job links
The model reads text, so it can't see where links point: it used to return the listing page's URL for every job, and sometimes made a link up. Its URL is now never used. Each job's link is taken from the page's HTML, and only when exactly one link clearly belongs to that job:
1. a link whose text shows the job's title (a longer title that contains it, such as "Senior QA Engineer" for "QA Engineer", doesn't count), or
2. the title shown in a card: the nearest block around it that holds exactly one link, appearing nowhere else on the page. The block must not hold another job's title element. A title merely mentioned in a description doesn't count.

Some sites show a job's own address only in its social share buttons. A share button counts as a link to the page it shares, when that page is on the site itself. A share button for another site, or with no address, is ignored.

When several cards show the same title (staffing agencies often list two "SAP FI Consultant" openings), the job's number picks the card. The model copies the number shown with each job ("Job No. 48213"), and the card must show that number as a whole token.

When that isn't certain (same-titled postings without a number, a card with several links, a title the model reworded, a page with no job links at all), the job keeps the listing page's URL. A wrong link is worse than none. Relative links resolve against the address the page actually loaded from, after redirects. On 17 real career pages this linked 62 of 95 jobs, all checked correct; most of the rest were on pages whose jobs have no links of their own. On a 240-job staffing-agency listing it links 235, all correct. Before the job numbers and the stricter card check, it linked 136.

### Filtering and deduplication
- **Role**: keyword match on the title (English and Hebrew); student/intern/trainee titles and senior/lead/principal/manager titles are rejected, everything else goes to `Junior_Jobs`. "Architect" alone is not rejected: the years of experience asked for decide. (Student roles used to go to a `Student_Jobs` tab, which the scraper no longer writes or reads.)
- **Experience**: a job whose description or qualifications ask for 4 or more years of experience is rejected, since it won't hire a junior. A range counts by its low end ("2-4 years" passes), except that one starting at 3 is rejected ("3-5 years") and "over 3 years" counts as 4. Ignored: sentences that call it an advantage or preferred, "up to" limits, numbers over 10 (a company's age, unless the requirements list asks for 11-20 years as experience) and, in the description, years mentioned without the word experience. The qualifications field is the job's requirements list, so there a bare "5+ years" counts, and each comma-separated item is judged on its own. Hebrew is read too, including number words ("שלוש שנות ניסיון"). Jobs with no description text can't be judged and are kept.
- **Location**: Israeli city list, "Israel"/"ישראל", or an ISO `, IL` suffix. Israel-only job boards (`israel_only_domains` in `local_config.json`) skip the check, since the model often returns no location for them. Their pages are always scraped as they are: a hiring platform they link to belongs to one of the listed companies, not to the board.
- **Dates**: some ATS pages only show "Posted 3 Days Ago", which models tend to copy verbatim. `normalize_date_posted()` resolves it against the scrape timestamp, and falls back to `N/A` for "30+ Days Ago" instead of writing a misleadingly precise date.
- **Dedup keys**: a job is a duplicate if either key is already in the sheet. IDs are recomputed from the sheet each run, so there is no separate state file.
  - MD5 of the lower-cased, punctuation-stripped title + company + place (Unicode-aware, so Hebrew titles stay distinct). The place ignores country and work-mode words, since the model words the same place differently from run to run: "Yokneam Ilit, Israel. On-site" and "Yokneam Illit (On-site)" are one place.
  - For a job with its own link: the title + that link, whatever the location says. The listing page's URL is never used as a key, because one listing can show the same title for two cities.
  - Two jobs on one listing page in the same run, each with a link of its own, are two jobs even when title, company and place match. A job already saved, or found on another site, stays a duplicate under a new link.

### Reliability for unattended runs
- **Pinned browser**: Chrome and ChromeDriver come from [Chrome for Testing](https://googlechromelabs.github.io/chrome-for-testing/) binaries in `chrome/` (see `chrome/README.md`), so a silent browser auto-update cannot break an overnight run. The pinned binary's major version is passed to `undetected-chromedriver` explicitly, because its auto-detection falls back to a stale default for a portable Chrome.
- **Process cleanup**: each browser session runs inside a context manager that tries a graceful `driver.quit()`, force-kills the driver's process tree by PID if it survives, and then closes anything still running from the scraper's own `chrome/` folder, because Chrome's crashpad handler can outlive a clean quit. Orphans from an interrupted previous run are also killed at startup. A Chrome you have open yourself is never touched.
- **Rate limits**: Google Sheets writes are batched and retried on HTTP 429.
- **Error pages**: a short page showing a server or firewall error (for example a "502 Hosting Server Connect Timeout" page served to the browser) is treated as a failed load and moves on to the next scraping tier, instead of being read as a page with no jobs, which could wrongly rest it.
- **Gaming pause**: while one of your games is running, the run saves what it has, unloads the Ollama model to free the GPU, and resumes when the game closes. Games are recognised by process name: the executables in your Steam, GOG and Epic install folders (found through the stores' own settings) plus anything listed in a local, git-ignored `games.txt`. Launchers, clients, crash handlers and installers don't count. The log only says that a game is running, never which.
- **Start anyway**: when a run pauses for a game, an always-on-top Windows message box asks whether to start now. Yes runs it immediately and shows its console window. No, or no answer within 5 minutes, keeps the normal pause. It's a message box because Windows holds back notifications while a game is running.
- **Start later**: `start-scraper.vbs` resumes a run that is paused for a game, or starts the scheduled task (named `Job Scraper`) if no run is active. A resumed run keeps its original time limit. To run it from Win+R as `start-scraper`, register it once in PowerShell: `New-Item 'HKCU:\Software\Microsoft\Windows\CurrentVersion\App Paths\start-scraper.exe' -Value '<path>\start-scraper.vbs'`.
- **Live view**: the console shows a progress bar (pages done, new jobs, time left) pinned under the scrolling log, built with [rich](https://github.com/Textualize/rich). Scheduled runs send their output to a log file and keep the window hidden, so the view is drawn straight into the console window, ready if the window is shown; the log files stay plain text. `--no-progress` turns it off.
- **Clean ending**: Task Scheduler stops a task after 2 hours, but that kills only the launcher, not the Python process, so a long-paused run used to keep running and block later starts. The run now ends itself at 1 h 50 min: it saves what it found, writes the report and lists the pages it didn't reach as `SKIPPED`. The next run starts with those pages, so a shortened run never leaves the same companies out twice.
- **Resting empty pages**: a page the AI found no jobs on four runs in a row (two days) is checked only every three days after that, and listed as `RESTING`; it goes back to every run as soon as it shows jobs. Platform feeds are cheap and are always read. Both lists are kept in a local, git-ignored `run_state.json`.

### Debug report
Each run writes `debug/debug_YYYYMMDD_HHMM.txt`, holding only that run's part of the day's log. When a scraping tier returns a page with too little text to read jobs from, the log says how many characters it got. From a real run: 374 raw jobs extracted, 30 saved, across 92 sources in 37 minutes (3 `SAVED`, 43 `FILTERED`, 41 `NO_JOBS`, 5 `FAILED`). The `FAILED` section lists the URLs worth fixing in `company_urls.txt`.

Next to it, `debug/summary_YYYYMMDD_HHMM.json` holds the same run for a program to read: how it ended (`completed`, `failed`, `crashed` with the traceback, `cancelled`), how long it took, sources per status, failed sources, jobs the sheet refused, and the jobs saved. It is first written as `running`, so a run that was killed or lost power stays marked that way.

## Job agent (`agent/`)
Optional second step, run after the scraper with `python -m agent`. It reads each run's summary file and:

1. **Screens** the new jobs in one call and drops the ones that are certainly wrong, such as a foreign location or another profession.
2. **Reads the real posting** of each remaining job. The model gets a single tool, `open_page` (a small MCP server that reuses the scraper's page readers), and decides which links to follow, whether the job is relevant, and how to apply. A posting it can't judge is listed for a person to check.
3. **Builds a one-page CV** for each relevant job. The model only picks numbered, pre-written bullets, projects and skills; code checks the choice against the rules, writes the `.docx` with the exact wording, exports it with Word and sends any failure back to the model. Every posting gets its own CV. When the very same posting turns up again (same title, and the same link or a similar text), it is only listed, with a command that makes a CV anyway (`python -m agent --cv <key>`). A CV that fails is tried again on the next two runs, and each error is written to `agent_data/cv_errors.log`.
4. **Writes a web page per day** (`reports/index.html` is the newest): run health, each job with its requirements, gaps, CV and apply link, and what was left out and why.

Each day's page has a **Log** tab with the tokens each step used. Tick **Applied** on the jobs you applied to, then press **Send** at the bottom: every ticked job is added to the applications sheet through wsJob, a separate tool. `agent/applied.py` does this. It is a small helper on `127.0.0.1` that only answers pages carrying its secret, and the agent starts it after each run. To have it from login, put a shortcut to `start_applied_helper.vbs` in the Windows Startup folder. A tick made while the helper is off waits in the browser.

The model runs through [Claude Code](https://claude.com/claude-code)'s unattended mode with no built-in tools: no files and no shell. Pages are treated as untrusted: `open_page` refuses private network addresses, and an apply link is kept only if it was on a page the agent opened. Jobs wait for the next run when the model can't answer, and a notice at the top of the page says so. The page opens in the browser when the agent finishes, unless a game is running (`--no-open` turns that off).

Setup: `pip install -r requirements-agent.txt`, then copy `agent_config.example.json` to `agent_config.json`. The CV step expects a private folder of CV rules and project entries that is not part of this repo.

The scheduled task needs no administrator rights ("Run with highest privileges" off). Chrome runs with its sandbox on.

## Setup (Windows)

**Prerequisites:** Python 3.12, [Ollama](https://ollama.com), a Google Cloud service account with the Sheets and Drive APIs enabled.

```powershell
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt

ollama pull qwen2.5:7b
```

1. **Chrome:** download matching Chrome and ChromeDriver zips from Chrome for Testing and unzip them into `chrome/`. Details in `chrome/README.md`.
2. **Google Sheets:** create a sheet named `job-scrapper` (or pass `--sheet`), and share it with the service account's email as an editor.
3. **Credentials:** `set GOOGLE_SHEETS_CREDS=C:\path\to\service-account.json`
4. **URLs:** create `company_urls.txt` with one career-page URL per line. A line starting with `#`, or anything after ` #` on a line, is a comment.
5. **Optional local settings:** copy `local_config.example.json` to `local_config.json` for Israel-only boards, display names, extra JavaScript-rendered sites, single-file JSON job feeds and job-card pages, and `games.example.txt` to `games.txt` for games the store scan misses.

`company_urls.txt`, `local_config.json`, `games.txt` and the generated `run_state.json` are personal and git-ignored; the public code holds no company list and no game names.

```powershell
python job_scraper.py                 # full run
python job_scraper.py --no-jobspy     # company pages only
python job_scraper.py --debug         # verbose logging
python job_scraper.py --sheet "<name or URL>" --urls other_urls.txt --model qwen2.5:7b
```

| Environment variable | Purpose | Default |
|---|---|---|
| `GOOGLE_SHEETS_CREDS` | path to the service-account JSON | required |
| `OLLAMA_BASE_URL` | Ollama server | `http://localhost:11434` |
| `OLLAMA_MODEL` | model name | `qwen2.5:7b` |
| `OLLAMA_TIMEOUT` | seconds per request | `180` |

### Scheduling
Run it from Windows Task Scheduler through a small `.bat` that activates the venv and sets the environment variables. Task Scheduler's own "Hidden" setting is unreliable for tasks launched under an interactive logon, so launch the `.bat` through `wscript.exe` and a one-line VBScript (`WshShell.Run "<path>\run.bat", 0, True`) to get no console window. The `.bat` and `.vbs` hold machine-specific paths and are not committed.

## Tests

```powershell
pip install -r requirements-dev.txt
pytest tests
```

The suite covers the pure logic offline: date normalization, the dedup key (including a Hebrew-title regression), role and location classification, text cleaning, company-name extraction, chunking, AI-response parsing (including the truncation retry and salvage, against a faked Ollama response), the whole `filter_jobs` pipeline, per-job link matching (including the cases where it must not guess), the line-structured page text, error pages, the dedup keys, every platform feed adapter against faked platform responses, feed detection (including numbers that only look like Comeet IDs), game detection, the pause and run deadline, and the run report. Live scraping, the live Ollama server and Sheets need live services and are not unit-tested; their health shows up in the debug report instead.

## Limitations
- Windows-oriented: pinned `win64` Chrome binaries, `taskkill` cleanup, and the game check (process list, store folders from the registry) use Windows APIs.
- No automated tests yet for the scraping tiers or the Sheets writer.
- The company list is not committed, so a fresh clone needs its own `company_urls.txt`.
- JobSpy is limited to Indeed and LinkedIn; other boards it supports were either behind authentication or returned nothing useful for Israel.

## Development notes
Built and maintained by Shay Liberman. Some later features and bug fixes were developed with [Claude Code](https://claude.com/claude-code); commits it co-authored carry a `Co-Authored-By` trailer in the git history.
