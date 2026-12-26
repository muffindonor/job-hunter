"""The web page: one file per day in reports/, index.html is the newest day."""
import html
from datetime import datetime, timedelta
from pathlib import Path

from .applied import PORT, token
from .config import REPORTS, load_usage

LATE_AFTER = timedelta(hours=2, minutes=30)   # a run takes up to 2 hours

STYLE = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2330;--soft:#5b6575;--line:#dde1e8;--accent:#1f5fbf;--good:#1b7a43;--warn:#96590a;--bad:#b3261e}
@media(prefers-color-scheme:dark){:root{--bg:#14171c;--card:#1d2128;--ink:#e6e9ee;--soft:#a0a9b8;--line:#323844;--accent:#82b1ff;--good:#6fcf97;--warn:#f0b35a;--bad:#ff8a80}}
*{box-sizing:border-box}body{margin:0;overflow-wrap:anywhere;background:var(--bg);color:var(--ink);font:16px/1.55 "Segoe UI",system-ui,sans-serif}
main{max-width:860px;margin:0 auto;padding:28px 18px 80px}h1{font-size:1.6rem;margin:0 0 4px}h2{font-size:1.15rem;margin:36px 0 12px}
h3{font-size:1.15rem;margin:0}a{color:var(--accent)}nav{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}
nav a{padding:4px 10px;border:1px solid var(--line);border-radius:6px;text-decoration:none}nav a[aria-current]{background:var(--accent);color:var(--card);border-color:var(--accent)}
.health{padding:10px 14px;border-radius:8px;background:var(--card);border:1px solid var(--line)}.health p{margin:2px 0}
.notice{padding:14px 16px;margin:0 0 22px;border-radius:8px;border:2px solid var(--warn);background:var(--card);font-weight:600}
.bad{color:var(--bad);font-weight:600}.warn{color:var(--warn)}.ok{color:var(--good)}.soft{color:var(--soft)}
article{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:0 0 16px}
article.applied{opacity:.55}.top{display:flex;justify-content:space-between;gap:12px;align-items:start}.fit{white-space:nowrap;font-weight:600}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin:14px 0;align-items:center}.button{padding:7px 14px;border-radius:7px;border:1px solid var(--accent);text-decoration:none;font-weight:600}
.button.main{background:var(--accent);color:var(--card)}ul{margin:4px 0 10px;padding-inline-start:20px}h4{margin:12px 0 2px;font-size:.95rem}
details{margin-top:8px}summary{cursor:pointer;color:var(--accent)}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;font-size:.92rem;border-top:1px solid var(--line);padding-top:10px}
[hidden]{display:none!important}.tabs{display:flex;gap:4px;margin:22px 0 0;border-bottom:1px solid var(--line)}
.tabs button{font:inherit;font-weight:600;padding:8px 18px;border:0;border-bottom:3px solid transparent;background:none;color:var(--soft);cursor:pointer}
.tabs button[aria-selected=true]{color:var(--accent);border-color:var(--accent)}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;margin:14px 0;background:var(--card);font-size:.93rem}
th,td{padding:7px 10px;border:1px solid var(--line);text-align:start}td.n,th.n{text-align:end;font-variant-numeric:tabular-nums;white-space:nowrap}
#send{position:fixed;inset:auto 0 0;display:flex;flex-wrap:wrap;gap:6px 16px;justify-content:center;align-items:center;padding:12px 18px;background:var(--card);border-top:1px solid var(--line);box-shadow:0 -4px 16px #0002}
#send button{font:inherit;cursor:pointer}#send button:disabled{opacity:.6}
code{overflow-wrap:anywhere;font-size:.88rem}label{cursor:pointer}
"""

SCRIPT = """
const boxes=[...document.querySelectorAll('input[data-key]')],helper=document.body.dataset.helper;
const bar=document.getElementById('send'),button=bar.querySelector('button'),status=bar.querySelector('span');
// The helper keeps the ticks. One made while it is off waits in this browser ('1').
const waiting=(k,v)=>{try{const n='applied-'+k;if(v===undefined)return localStorage.getItem(n)==='1';
  v?localStorage.setItem(n,'1'):localStorage.removeItem(n)}catch(e){return false}};
let state=null,off=false,timer,queue=Promise.resolve();const wanted=new Map(),refused=new Map();
const call=async body=>{const r=await fetch(helper,{method:body?'POST':'GET',headers:{'X-Token':document.body.dataset.token,'Content-Type':'application/json'},
  body:body&&JSON.stringify(body)});const a=await r.json();if(!r.ok)throw new Error(a.error||'refused');return a};
const jobs=n=>n===1?'1 ticked job':n+' ticked jobs';
const paint=()=>{const ticks=state?state.ticks:{},sending=state?state.sending:[],errors=state?state.errors:{};
  for(const box of boxes){const k=box.dataset.key,t=ticks[k],now=sending.includes(k);
    box.checked=wanted.has(k)?wanted.get(k):!!t||waiting(k);box.disabled=now;
    let text='',css='soft';
    if(now)text='Adding to your Google Sheet…';
    else if(refused.has(k)){text='Could not be saved: '+refused.get(k);css='warn'}
    else if(box.checked&&t&&t.sheet){text=t.sheet==='added'?'Added to your Google Sheet.':'Already in your Google Sheet.';css='ok'}
    else if(box.checked&&errors[k]){text='Not added: '+errors[k];css='warn'}
    else if(box.checked)text='Ticked, not sent yet.';
    const s=box.closest('.actions').querySelector('.saved');s.textContent=text;s.className='saved '+css;
    box.closest('article').classList.toggle('applied',box.checked)}
  const unsent=Object.keys(ticks).filter(k=>!ticks[k].sheet&&!sending.includes(k)),here=new Set(boxes.map(b=>b.dataset.key));
  const local=boxes.filter(b=>waiting(b.dataset.key)&&!ticks[b.dataset.key]).length,others=unsent.filter(k=>!here.has(k)).length;
  const count=unsent.length+local,failed=unsent.filter(k=>errors[k]).length;
  bar.hidden=!count&&!sending.length;button.hidden=!!sending.length;
  button.textContent=off?'Try again':'Send '+jobs(count)+' to Google Sheet';
  status.textContent=sending.length?'Sending: '+sending.length+' left. You can close this page.'
    :off?jobs(count)+' saved. The helper is not running, so nothing can be sent yet.'
    :failed?failed+' could not be added. The reason is next to each job.':others?others+' of them from other days.':''};
const ask=async body=>{try{state=await call(body);off=false}catch(e){if(e instanceof TypeError)off=true;else throw e}};
const run=job=>{queue=queue.then(job).catch(e=>{status.textContent=e.message;bar.hidden=false});return queue};
const sync=()=>run(async()=>{clearTimeout(timer);
  try{await ask();
    if(!off)for(const box of boxes){const k=box.dataset.key;if(!waiting(k))continue;
      if(!state.ticks[k])try{await ask({key:k,applied:true})}catch(e){refused.set(k,e.message)}
      if(off)break;waiting(k,false)}
    paint()}
  finally{timer=setTimeout(sync,state&&!off&&state.sending.length?2000:60000)}});
for(const box of boxes)box.addEventListener('change',()=>{const k=box.dataset.key,on=box.checked;
  wanted.set(k,on);refused.delete(k);waiting(k,on);paint();
  run(async()=>{try{await ask({key:k,applied:on});if(!off)waiting(k,false);else if(!on)throw new Error('the helper is not running, so untick it again later.')}catch(e){waiting(k,false);refused.set(k,e.message)}
    if(wanted.get(k)===on)wanted.delete(k);paint()})});
button.addEventListener('click',()=>{button.disabled=true;sync();
  run(async()=>{try{if(!off)await ask({send:true})}finally{button.disabled=false;paint()}});sync()});
document.addEventListener('visibilitychange',()=>{if(!document.hidden)sync()});
paint();sync();
const tabs=[...document.querySelectorAll('.tabs button')];
const pick=name=>{for(const t of tabs){const on=t.dataset.tab===name;t.setAttribute('aria-selected',on);document.getElementById(t.dataset.tab).hidden=!on}
  for(const a of document.querySelectorAll('nav a'))a.hash=name==='log'?'log':''};
for(const t of tabs)t.addEventListener('click',()=>pick(t.dataset.tab));if(location.hash==='#log')pick('log');
const stale=document.getElementById('stale');
if(stale&&Date.now()-Number(stale.dataset.made)*1000>15*3600*1000)stale.hidden=false;
"""


def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def _link(target: str, label: str, css: str = "button") -> str:
    if "@" in target and "/" not in target:
        target = "mailto:" + target.removeprefix("mailto:")
    if not target.lower().startswith(("http://", "https://", "mailto:")):
        return ""
    return f'<a class="{css}" href="{esc(target)}" target="_blank" rel="noreferrer noopener">{esc(label)}</a>'


def health(day: str, summaries: list, run_times: list, now: datetime) -> list:
    """(css class, message) for each scheduled run of the day."""
    lines = []
    runs = [(datetime.fromisoformat(s["started"]).replace(tzinfo=None), s) for s in summaries]
    for time in run_times:
        due = datetime.fromisoformat(f"{day}T{time}")
        run = next((s for started, s in runs if timedelta(minutes=-10) < started - due < timedelta(hours=6)), None)
        if run is None:
            if now > due + timedelta(minutes=30):
                lines.append(("bad", f"{time} run: did not start. Was the PC off?"))
            continue
        failed = len(run["failed_sources"])
        detail = f"{run['jobs_saved']} new jobs, {run['duration_s'] // 60} minutes, sites that could not be read: {failed}"
        if run["status"] == "completed":
            lines.append(("warn" if failed > 10 or run["jobs_not_written"] else "ok", f"{time} run: finished. {detail}."))
            if run["jobs_not_written"]:
                lines.append(("bad", f"{run['jobs_not_written']} jobs could not be written to the Google Sheet."))
        elif run["status"] == "running" and now < due + LATE_AFTER:
            lines.append(("warn", f"{time} run: still going."))
        elif run["status"] == "running":
            lines.append(("bad", f"{time} run: stopped without finishing. The PC may have been shut down."))
        else:
            reason = (run["error"] or "no reason given").strip().splitlines()[-1]
            lines.append(("bad", f"{time} run: {run['status']}. {reason}"))
    return lines


def _items(title: str, items: list) -> str:
    return f"<h4>{title}</h4><ul dir=auto>{''.join(f'<li>{esc(i)}</li>' for i in items)}</ul>" if items else ""


def cv_command(key: str) -> str:
    return rf"venv\Scripts\python -m agent --cv {key}"


def repeated(records: list) -> str:
    """Postings that were already on the page. No CV is made for them."""
    return "".join(f'<li dir="auto">{_link(r["job"]["url"], r["job"]["title"], "") or esc(r["job"]["title"])}, '
                   f'{esc(r["job"]["company"])} ({esc(r["job"]["location"])}): <a href="{esc(r["same_as"]["day"])}.html#{esc(r["same_as"]["key"])}">'
                   f'the same posting as this one</a> from {esc(r["same_as"]["day"])}. For a CV anyway: '
                   f'<code>{esc(cv_command(r["key"]))}</code></li>' for r in records)


def _card(record: dict) -> str:
    review, cv = record["review"], record.get("cv")
    fit = {"strong": ("ok", "Strong fit"), "possible": ("warn", "Possible fit"), "stretch": ("bad", "Stretch")}[review["fit"]]
    actions = ""
    if cv:
        actions += f'<a class="button main" href="{esc(Path(cv["pdf"]).as_uri())}" target="_blank">Open CV</a>'
    actions += _link(review["apply"], "Apply") + _link(review["posting_url"], "Open posting")
    notes = []
    if not review["posting_read"]:
        notes.append("The real posting could not be read, so this is based on the scraper's data. Check it before applying.")
    if not review["apply"]:
        notes.append("Apply on the posting page itself." if review["posting_read"] else "No apply link was found.")
    if review["apply_note"]:
        notes.append(review["apply_note"])
    if review["asks_grades"]:
        notes.append("The posting asks for a grade sheet." + (" It is merged into the CV PDF." if cv and "Grades" in cv["pdf"] else ""))
    if cv and cv.get("existing"):      # results from before 2026-12-26, when the agent still reused CVs
        notes.append(f"This CV already existed and may have been made for another posting. To get a new one: {cv_command(record['key'])}")
    if cv and cv.get("similar"):
        notes.append(("You may have applied to this one already" if "submitted" in Path(cv["similar"]).parts else
                      "You may have a CV for this job already") + f": {cv['similar']}. A new one was made anyway.")
    if record.get("cv_problem"):
        left = record.get("cv_retries_left", 0)
        notes.append("No CV: " + record["cv_problem"]
                     + (f" The next run tries again (retries left: {left})." if left else ""))
    if review["fit"] == "stretch":
        notes.append(f"Stretch: {review.get('stretch_reason') or 'a senior job, or barely software'}."
                     + ("" if cv else " No CV was made."))
    elif not cv and not record.get("cv_problem"):
        notes.append("The CV for this job has not been made yet.")
    where = f'<p class="soft">CV folder: <code>{esc(cv["folder"])}</code></p>' if cv else ""
    choice = f'<p class="soft">{esc(cv["choice"])}</p>' if cv and cv["choice"] else ""
    return f"""<article id="{record['key']}"><div class="top"><div><h3 dir="auto">{esc(review['title'])}</h3>
<div dir="auto">{esc(review['company'])} · {esc(review['location'])} · Experience: {esc(review['years'])}</div></div>
<div class="fit {fit[0]}">{fit[1]}</div></div>
<p>{esc(review['summary'])}</p><p class="soft">{esc(review['reason'])}</p>
<div class="actions">{actions}<label><input type="checkbox" data-key="{record['key']}"> Applied</label><span class="saved soft" role="status"></span></div>
{''.join(f'<p class="warn">{esc(n)}</p>' for n in notes)}{where}{choice}
{_items('They ask for', review['requirements'])}{_items('An advantage', review['advantages'])}
{_items('What you are missing', cv['gaps'] if cv else [])}
<details><summary>Full posting text</summary><pre dir="auto">{esc(review['posting_text'])}</pre></details></article>"""


def listed(records: list) -> str:
    return "".join(f'<li dir="auto">{_link(r["job"]["url"], r["job"]["title"], "") or esc(r["job"]["title"])}, '
                   f'{esc(r["job"]["company"])}: {esc(r["reason"])}</li>' for r in records)


def usage_log(day: str, usage: list) -> str:
    """The Log tab: tokens per agent, then every call."""
    calls = [u for u in usage if u["day"] == day]
    if not calls:
        return '<p class="soft">No token use was recorded on this day.</p>'

    def row(tag: str, name: str, model: str, of: list) -> str:
        new, cached, out = (sum(u[k] for u in of) for k in ("input", "cached", "output"))
        cells = "".join(f'<{tag} class="n">{n:,}</{tag}>' for n in (len(of), new, cached, out, new + cached + out))
        return f"<tr><{tag}>{esc(name)}</{tag}><{tag}>{esc(model)}</{tag}>{cells}</tr>"

    groups = {}
    for u in calls:
        groups.setdefault((u["agent"], u["model"]), []).append(u)
    head = "".join(f'<th class="n">{h}</th>' for h in ("Calls", "Read (new)", "Read (cached)", "Written", "Total"))
    each = "".join(f'<tr><td>{esc(u["time"])}</td><td>{esc(u["agent"])}</td><td dir="auto">{esc(u["job"])}</td>'
                   f'<td class="n">{u["input"] + u["cached"] + u["output"]:,}</td></tr>' for u in calls)
    return f"""<div class="scroll"><table><tr><th>Agent</th><th>Model</th>{head}</tr>
{''.join(row('td', *key, of) for key, of in groups.items())}{row('th', 'All', '', calls)}</table></div>
<p class="soft">Tokens used on this day. The Screener drops the obvious misses, the Reader reads each posting, the CV writer
picks what goes in a CV. Cached text was sent before, so it counts for much less.</p>
<details><summary>Every call</summary><div class="scroll"><table><tr><th>Time</th><th>Agent</th><th>Job</th><th class="n">Tokens</th></tr>
{each}</table></div></details>"""


def day_page(day: str, days: list, records: list, summaries: list, run_times: list, now: datetime,
             notice: str = "", usage: list = ()) -> str:
    order = {"strong": 0, "possible": 1, "stretch": 2}
    good = sorted((r for r in records if r["status"] == "relevant"), key=lambda r: order[r["review"]["fit"]])
    out = [r for r in records if r["status"] == "irrelevant"]
    waiting = [r for r in records if r["status"] == "waiting"]
    unknown = [r for r in records if r["status"] == "unknown"]
    repeats = [r for r in records if r["status"] == "repeat"]
    lines = "".join(f'<p class="{css}">{esc(text)}</p>' for css, text in health(day, summaries, run_times, now))
    if waiting:
        lines += f'<p class="warn">{len(waiting)} jobs are still waiting to be read. The next run tries them again.</p>'
    stale = (f'<p id="stale" class="bad" data-made="{now.timestamp():.0f}" hidden>This page is more than 15 hours old. '
             "The latest run may not have happened.</p>") if day == days[0] else ""
    nav = "".join(f'<a href="{d}.html"{" aria-current=page" if d == day else ""}>{d}</a>' for d in days[:14])
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Jobs {day}</title><style>{STYLE}</style></head><body data-helper="http://127.0.0.1:{PORT}/applied" data-token="{esc(token())}"><main>
{f'<div class="notice" role="alert">{esc(notice)}</div>' if notice else ''}
<h1>{datetime.fromisoformat(day):%A, %d %B %Y}</h1><div class="soft">{len(good)} relevant jobs out of {len(records)} new</div>
<nav>{nav}</nav><div class="health">{stale}{lines}</div>
<div class="tabs" role="tablist"><button role="tab" aria-selected="true" data-tab="jobs">Jobs</button><button role="tab" aria-selected="false" data-tab="log">Log</button></div>
<section id="log" role="tabpanel" hidden><h2>Tokens used</h2>{usage_log(day, usage)}</section>
<section id="jobs" role="tabpanel"><h2>Relevant jobs</h2>
{''.join(_card(r) for r in good) or '<p class="soft">Nothing relevant so far today.</p>'}
{f'<h2>Same posting as an earlier one: no new CV</h2><ul>{repeated(repeats)}</ul>' if repeats else ''}
{f'<h2>Could not be read: have a look yourself</h2><ul>{listed(unknown)}</ul>' if unknown else ''}
{f'<details><summary>{len(out)} jobs left out, and why</summary><ul>{listed(out)}</ul></details>' if out else ''}
</section></main><div id="send" hidden><button class="button main" type="button"></button><span class="soft" role="status"></span></div><script>{SCRIPT}</script></body></html>"""


def write_pages(records: list, summaries: list, run_times: list, now: datetime = None, notice: str = "") -> Path:
    """notice is shown in a box at the top of the newest page."""
    now = now or datetime.now()
    REPORTS.mkdir(exist_ok=True)
    usage = load_usage()
    days = sorted({r["day"] for r in records} | {now.strftime("%Y-%m-%d")}, reverse=True)
    for day in days:
        text = day_page(day, days, [r for r in records if r["day"] == day], summaries, run_times, now,
                        notice if day == days[0] else "", usage)
        (REPORTS / f"{day}.html").write_text(text, encoding="utf-8")
        if day == days[0]:
            (REPORTS / "index.html").write_text(text, encoding="utf-8")
    return REPORTS / "index.html"
