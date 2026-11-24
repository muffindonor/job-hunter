# Job Board Scraper

An unattended Python pipeline that collects junior and student software jobs in Israel from ~90 company career pages, extracts structured fields with a local LLM, filters and deduplicates them, and writes them to Google Sheets, newest first.

```
 company_urls.txt ─┐
 JobSpy (Indeed,   ├─► scrape (3 tiers) ─► Ollama LLM ─► filter ─► dedupe ─► Google Sheets
   LinkedIn)       │      requests                extract     role,       MD5 id    Student_Jobs
 Elbit job feed ───┘      Selenium                JSON        seniority,            Junior_Jobs
                          undetected-chromedriver             location, date
```

## What it does

1. **Collects** postings from three kinds of source: a curated list of career-page URLs (`company_urls.txt`), the Indeed and LinkedIn boards through [JobSpy](https://github.com/Bunsly/JobSpy), and Elbit Systems' public JSON job feed (read directly, no scraping).
2. **Scrapes** each career page with the cheapest method that works, escalating only when needed (see below).
3. **Extracts** title, location, description, qualifications, date posted and job URL from the page text with a local Ollama model (`qwen2.5:7b` by default), calling its HTTP API.
4. **Filters**: software roles only (English and Hebrew keywords), Israeli locations only, seniors and leads rejected, old postings dropped.
5. **Deduplicates** against everything already in the sheet.
6. **Writes** new rows to two tabs, `Student_Jobs` and `Junior_Jobs`, inserted at the top so each tab reads newest to oldest.
7. **Reports**: every run writes a debug report that classifies each source as `SAVED`, `FILTERED`, `NO_JOBS` or `FAILED`.

## How it works

### Three-tier scraping
| Tier | Used for |
|------|----------|
| `requests` + BeautifulSoup | Plain HTML pages. A hard 404/410 aborts all tiers; a 403 or 429 jumps straight to tier 3; a Cloudflare challenge page escalates to tier 2. |
| Headless Selenium | Known JavaScript-rendered platforms (Workday, Greenhouse, Lever, SmartRecruiters, Comeet, iCIMS, Eightfold, Taleo, SuccessFactors and others skip tier 1 entirely), and "shell" pages that load with no job content. A smart wait polls until the page stops changing. |
| `undetected-chromedriver` | Sites that block automation, and anything tier 2 could not load. |

A DNS pre-check skips hosts that no longer resolve, and LinkedIn career pages are skipped outright because they block headless clients.

### LLM extraction
- The prompt asks for strict JSON (`{"jobs": [...]}`) and forbids inventing jobs.
- Long pages are split into overlapping chunks (8000 characters, 400 overlap, at most 4 chunks) because a 7B model extracts poorly from very long input. Results are merged and deduplicated by title and URL.
- If the JSON comes back truncated, the call is retried with a larger token budget (`num_predict` 2048 to 4096). If it is still cut off, the jobs written out in full before the cut are kept instead of discarding the whole chunk. If the server rejects `format=json`, it retries without it. Markdown fences and trailing commas, both common LLM mistakes, are stripped before parsing.
- Prompt text that leaks into a field (for example "N/A if not found") is detected and blanked.

### Filtering and deduplication
- **Role**: keyword match on the title (English and Hebrew); titles with student/intern words go to `Student_Jobs`, senior/lead/principal/manager/architect titles are rejected, everything else goes to `Junior_Jobs`.
- **Location**: Israeli city list, "Israel"/"ישראל", or an ISO `, IL` suffix. A few Israel-only sources skip the check, since the model often returns no location for them.
- **Dates**: some ATS pages only show "Posted 3 Days Ago", which models tend to copy verbatim. `normalize_date_posted()` resolves it against the scrape timestamp, and falls back to `N/A` for "30+ Days Ago" instead of writing a misleadingly precise date.
- **Dedup key**: MD5 of the lower-cased, punctuation-stripped title + company + location (Unicode-aware, so Hebrew titles stay distinct). IDs are recomputed from the sheet each run, so there is no separate state file.

### Reliability for unattended runs
- **Pinned browser**: Chrome and ChromeDriver come from [Chrome for Testing](https://googlechromelabs.github.io/chrome-for-testing/) binaries in `chrome/` (see `chrome/README.md`), so a silent browser auto-update cannot break an overnight run. The pinned binary's major version is passed to `undetected-chromedriver` explicitly, because its auto-detection falls back to a stale default for a portable Chrome.
- **Process cleanup**: each browser session runs inside a context manager that tries a graceful `driver.quit()`, force-kills the driver's process tree by PID if it survives, and then runs a blanket `taskkill` sweep, because Chrome's crashpad handler can outlive a clean quit. Orphans from an interrupted previous run are also killed at startup.
- **Rate limits**: Google Sheets writes are batched and retried on HTTP 429.
- **Gaming pause**: while a fullscreen game or app is in front, the run saves what it has, unloads the Ollama model to free the GPU, and resumes when the app closes.

### Debug report
Each run writes `debug/debug_YYYYMMDD_HHMM.txt`. From a real run: 374 raw jobs extracted, 30 saved, across 92 sources in 37 minutes (3 `SAVED`, 43 `FILTERED`, 41 `NO_JOBS`, 5 `FAILED`). The `FAILED` section lists the URLs worth fixing in `company_urls.txt`.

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
4. **URLs:** create `company_urls.txt` with one career-page URL per line (`#` starts a comment). The file is git-ignored.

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

The suite covers the pure logic offline: date normalization, the dedup key (including a Hebrew-title regression), role and location classification, text cleaning, company-name extraction, chunking, AI-response parsing (including the truncation retry and salvage, against a faked Ollama response), and the whole `filter_jobs` pipeline. Scraping, the live Ollama server and Sheets need live services and are not unit-tested; their health shows up in the debug report instead.

## Limitations
- Windows-oriented: pinned `win64` Chrome binaries, `taskkill` cleanup, and the fullscreen check use Windows APIs.
- No automated tests yet for the scraping tiers or the Sheets writer.
- The company list is not committed, so a fresh clone needs its own `company_urls.txt`.
- JobSpy is limited to Indeed and LinkedIn; other boards it supports were either behind authentication or returned nothing useful for Israel.

## Development notes
Built and maintained by Shay Liberman. Some later features and bug fixes were developed with [Claude Code](https://claude.com/claude-code); commits it co-authored carry a `Co-Authored-By` trailer in the git history.
