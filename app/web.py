"""Public dashboard and API. The pipeline itself runs in GitHub Actions."""

import logging
import os
import threading
import time
from html import escape

import httpx
import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse

from app import db
from app.judge import CRITERIA

app = FastAPI(title="Company intelligence agent")

COOLDOWN = 60
lock = threading.Lock()
last_run = 0.0  # shortcut: per-process, move to Postgres if the site runs more than one instance


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'")
    return response


@app.exception_handler(psycopg.OperationalError)
def database_down(request, error):
    logging.error("database error: %s", type(error).__name__)
    return PlainTextResponse("The database is not reachable right now. Reload in a minute.", 503)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/companies")
def companies():
    with db.connect() as conn:
        return db.list_companies(conn)


@app.get("/companies/{domain}")
def company(domain: str):
    with db.connect() as conn:
        found = db.get_company(conn, domain.lower())
    if not found:
        raise HTTPException(404, "No company with that domain")
    return found


@app.post("/run", status_code=202)
def run():
    global last_run
    with lock:
        wait = int(last_run + COOLDOWN - time.time()) + 1
        if wait > 0:
            raise HTTPException(429, f"A run just started. Try again in {wait} seconds.", {"Retry-After": str(wait)})
        last_run = time.time()
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPO'].strip()}/actions/workflows/pipeline.yml/dispatches"
    try:
        httpx.post(url, json={"ref": "main"}, timeout=15, headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN'].strip()}",
            "Accept": "application/vnd.github+json"}).raise_for_status()
    except httpx.HTTPError as e:
        last_run = 0.0
        reason = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        raise HTTPException(502, f"GitHub did not start the run ({reason}). Try again shortly.") from e
    return {"message": "Run started. It usually takes 1 to 5 minutes. This page will tell you when results are ready."}


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Company intelligence agent</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; color: #1c2126; max-width: 72rem; margin: 2rem auto; padding: 0 1rem }}
h1 {{ font-size: 1.5rem; margin: 0 }}
button {{ font: inherit; padding: .5rem 1rem; min-height: 44px; cursor: pointer }}
.scroll {{ overflow-x: auto }}
table {{ border-collapse: collapse; width: 100%; margin-top: 1rem }}
th, td {{ text-align: left; vertical-align: top; padding: .6rem .75rem .6rem 0; border-bottom: 1px solid #d5dade }}
td:last-child {{ min-width: 20rem }}
@media (max-width: 40rem) {{
  thead {{ position: absolute; clip-path: inset(50%); width: 1px; overflow: hidden }}
  tr, td {{ display: block }}
  tr {{ border-bottom: 1px solid #d5dade; padding: .5rem 0 }}
  td {{ border: 0; padding: .15rem 0 }}
  td:last-child {{ min-width: 0 }}
  td[data-label]::before {{ content: attr(data-label) ": "; color: #4a545e }}
}}
</style></head><body>
<h1>Company intelligence agent</h1>
<p>Ranks companies as prospects for an AI automation service. A good fit has heavy manual operations to automate,
is growing and can pay. Add a company to the Google Sheet you were sent, then start a run
or wait for the next scheduled one. Developers can use the <a href="/docs">API</a>.</p>
<button id="run">Start a run</button> <span id="message" role="status"></span>
<div class="scroll"><table>
<thead><tr><th>Company</th><th>Fit</th><th>Score</th><th>Confidence</th><th>What to ask, and why</th></tr></thead>
<tbody>{rows}</tbody></table></div>
<script>
const button = document.getElementById("run"), message = document.getElementById("message");
button.onclick = async () => {{
  button.disabled = true;
  message.textContent = "Starting...";
  try {{
    const r = await fetch("/run", {{ method: "POST" }}), body = await r.json();
    message.textContent = body.message || body.detail;
    if (r.ok) watch();
  }} catch {{ message.textContent = "Could not reach the server. Try again."; }}
  button.disabled = false;
}};
const settled = page => [...page.querySelectorAll("tbody tr")].map(r => r.textContent)
  .filter(t => !t.includes("Waiting for a verdict")).join(), before = settled(document);
let watching;
function watch() {{
  clearInterval(watching);
  const end = Date.now() + 10 * 60000;
  watching = setInterval(async () => {{
    const r = await fetch("/").catch(() => null);
    if (r?.ok && settled(new DOMParser().parseFromString(await r.text(), "text/html")) !== before)
      message.innerHTML = 'New results are ready. <a href="/">Show them</a>';
    else if (Date.now() > end)
      message.textContent = "Nothing new after 10 minutes. Check the Status column in the Sheet.";
    else return;
    clearInterval(watching);
  }}, 20000);
}}
</script></body></html>"""


def render_row(c: dict) -> str:
    domain, name = escape(c["domain"]), escape(c["name"])
    link = f'<a href="https://{domain}">{name}</a><br><small><a href="/companies/{domain}">Signals</a></small>'
    v = c["verdict"]
    if not v:
        status = "No verdict after several tries" if c["state"] == "failed" else "Waiting for a verdict"
        if c["state"] == "judge" and c["attempts"]:
            status = f"No verdict yet (failed attempts: {c['attempts']}). It will be retried."
        return f'<tr><td>{link}</td><td colspan="4">{status}</td></tr>'
    why = "".join(
        f"<li>{escape(n.replace('_', ' '))}: {escape(x['result'].replace('_', ' '))}. {escape(x['reasoning'])}"
        + "".join(f" <q>{escape(e['quote'])}</q> ({escape(e['source'])})" for e in x["evidence"]) + "</li>"
        for n in CRITERIA if (x := v["criteria"].get(n)))
    cells = {"Fit": escape(v["fit"].replace("_", " ")), "Score": v["score"], "Confidence": f"{v['confidence']}%"}
    facts = "".join(f'<td data-label="{k}">{x}</td>' for k, x in cells.items())
    return (f"<tr><td>{link}</td>{facts}<td>{escape(v['follow_up_question'])}<br>"
            f"<small>Judged {c['judged_at']:%d %b %Y, %H:%M} UTC. {escape(v['note'])}</small>"
            f"<details><summary>Evidence for {name}</summary><ul>{why}</ul></details></td></tr>")


@app.get("/", response_class=HTMLResponse)
def dashboard():
    with db.connect() as conn:
        found = db.list_companies(conn)
    return PAGE.format(rows="".join(map(render_row, found)) or '<tr><td colspan="5">No companies yet</td></tr>')
