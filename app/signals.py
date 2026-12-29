"""Collect independent public signals about a company. Every source can fail on its own."""

import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from app.sheet import normalize_domain

USER_AGENT = "company-intel-agent/1.0"
CAREERS = re.compile(r"^(careers?|jobs|join us|work with us|we.?re hiring)\b|\b(careers|jobs|open roles)$", re.I)
CAREERS_PATH = re.compile(r"/(careers?|jobs|join-us|work-with-us)(/|$)", re.I)
JOB_BOARDS = ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "myworkdayjobs.com",
              "smartrecruiters.com", "bamboohr.com", "teamtailor.com", "recruitee.com", "zohorecruit.com")
BROWSER_ENV = {"PATH", "HOME", "LANG", "PLAYWRIGHT_BROWSERS_PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT",
               "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES"}
BROWSER_SECONDS = 90
BLOCKED = re.compile(r"just a moment|attention required|verify you are human|access denied|"
                     r"(complete|solve|enter) the captcha", re.I)
PARKED = re.compile(r"\b(domain|\.[a-z]{2,}) (name )?(is|may be) for sale\b|buy this domain", re.I)
MIN_TEXT = 100


def signal(source: str, url: str | None = None, text: str = "", error: str | None = None) -> dict:
    return {"source": source, "ok": error is None, "url": url, "text": text, "error": error}


def is_public(host: str) -> bool:
    try:
        found = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return False
    return bool(found) and all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found)


def _tidy(body: str) -> str:
    """Drop repeated lines, which would crowd out the rest. Short ones stay: they are often a figure or a date."""
    lines, seen = [], set()
    for line in (" ".join(raw.split()) for raw in body.splitlines()):
        if line and (len(line) < 20 or line not in seen):
            lines.append(line)
            seen.add(line)
    return "\n".join(lines)


def _read(page, source: str, url: str, limit: int) -> dict:
    if not is_public(urlsplit(url).hostname or ""):
        return signal(source, url, error="host is not a public address")
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=25_000)
        try:
            page.wait_for_load_state("networkidle", timeout=5_000)
        except PlaywrightError:
            pass  # Busy pages never go idle; read what has rendered.
        # Request routing does not see redirects, so check where the page ended up.
        if not is_public(urlsplit(page.url).hostname or ""):
            return signal(source, url, error="redirected to a host that is not public")
        if response and response.status >= 400:
            return signal(source, page.url, error=f"HTTP {response.status}")
        body = page.inner_text("body", timeout=5_000)
        for _ in range(5):  # Counters that animate would be read mid-count, so wait until the text settles.
            page.wait_for_timeout(1_000)
            previous, body = body, page.inner_text("body", timeout=5_000)
            if body == previous:
                break
        text, title = _tidy(body), page.title()
        # The page may have moved to a private address while it was being read.
        if not is_public(urlsplit(page.url).hostname or ""):
            return signal(source, url, error="redirected to a host that is not public")
        if BLOCKED.search(title) or (len(text) < 1500 and BLOCKED.search(text)):
            return signal(source, page.url, error="bot check or access block; not bypassed")
        if len(text) < 1500 and PARKED.search(text):
            return signal(source, page.url, error="the domain is for sale")
        if len(text) < MIN_TEXT:
            return signal(source, page.url, error="almost no text on the page")
        return signal(source, page.url, f"{title}\n{text}"[:limit])
    except PlaywrightError as e:
        return signal(source, url, error=str(e).splitlines()[0][:200])


def _find_careers(page, home_url: str) -> str | None:
    home = (urlsplit(home_url).hostname or "").removeprefix("www.")
    for text, href in page.eval_on_selector_all("a[href]", "els => els.map(a => [a.innerText, a.href])"):
        url = urlsplit(href)
        host = url.hostname or ""
        ours = any(host == h or host.endswith("." + h) for h in (home, *JOB_BOARDS))
        if url.scheme in ("http", "https") and ours and (CAREERS.search(text.strip()) or CAREERS_PATH.search(url.path)):
            return href
    return None


def browse(website: str) -> list[dict]:
    """Render the homepage in Chromium, then follow its careers link."""
    url = website.strip() if "://" in website else f"https://{website.strip()}"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            context = browser.new_context(service_workers="block", accept_downloads=False)
            hosts: dict[str, bool] = {}

            def guard(route):
                host = urlsplit(route.request.url).hostname or ""
                if host not in hosts:
                    hosts[host] = is_public(host)
                if hosts[host] and route.request.resource_type not in ("image", "media", "font"):
                    route.continue_()
                else:
                    route.abort()

            context.route("**/*", guard)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            home = _read(page, "homepage", url, 6000)
            if not home["ok"]:
                return [home, signal("careers", error="homepage was not readable")]
            try:
                careers = _find_careers(page, page.url)
            except Exception as e:  # The page controls this data; keep the homepage whatever it returns.
                return [home, signal("careers", error=f"links were not readable: {type(e).__name__}")]
            if not careers:
                return [home, signal("careers", error="no careers link on the homepage")]
            return [home, _read(page, "careers", careers, 4000)]
        finally:
            browser.close()


def run_child(command: list[str], timeout: float) -> str:
    """Run a process without our secrets and kill all of it on timeout. A web page can hang a browser forever."""
    env = {k: v for k, v in os.environ.items() if k.upper() in BROWSER_ENV}
    posix = os.name == "posix"
    user = {}
    if posix and os.geteuid() == 0:
        # In the worker image. Another user cannot read our secrets from /proc.
        user = {"user": "runner", "group": "runner", "extra_groups": []}
        env["HOME"] = "/home/runner"
    # A file, not a pipe: an orphaned browser holding a pipe open would block us.
    with tempfile.TemporaryFile() as out:
        child = subprocess.Popen(command, stdout=out, env=env, cwd=Path(__file__).parent.parent,  # noqa: S603
                                 start_new_session=posix, **user)
        try:
            child.wait(timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"no result after {timeout} seconds") from None
        finally:
            if posix:
                try:
                    os.killpg(child.pid, 9)
                except ProcessLookupError:
                    pass
            child.kill()
            child.wait()
        out.seek(0)
        return out.read().decode()


def browse_safely(website: str) -> list[dict]:
    return json.loads(run_child([sys.executable, "-m", "app.signals", website], BROWSER_SECONDS))


def wikipedia(domain: str, client: httpx.Client) -> dict:
    """Find the company by its official website, so a namesake cannot match."""
    contact = os.environ.get("BOT_CONTACT")
    if not contact:
        return signal("wikipedia", error="BOT_CONTACT is not set; Wikimedia requires bots to give a contact")
    headers = {"User-Agent": f"{USER_AGENT} ({contact})"}

    def wikidata(**params):
        for wait in (3, 6, 0):
            r = client.get("https://www.wikidata.org/w/api.php", params={"format": "json", **params}, headers=headers)
            found = r.raise_for_status().json()
            if "error" not in found:  # Wikidata reports "too busy" with status 200.
                break
            time.sleep(wait)
        return found

    urls = [f"{scheme}://{www}{domain}{slash}" for scheme in ("https", "http")
            for www in ("", "www.") for slash in ("", "/")]
    found = wikidata(action="query", list="search", srsearch="haswbstatement:" + "|".join(f"P856={u}" for u in urls))
    if "error" in found:
        return signal("wikipedia", error=f"Wikidata is not available ({found['error'].get('code')})")
    hits = found["query"]["search"]
    if not hits:
        return signal("wikipedia", error="no Wikidata entry lists this website")
    qid = hits[0]["title"]
    found = wikidata(action="wbgetentities", ids=qid, props="descriptions|claims|sitelinks", languages="en")
    if "error" in found:
        return signal("wikipedia", error=f"Wikidata is not available ({found['error'].get('code')})")
    entity = found["entities"][qid]
    facts = [entity.get("descriptions", {}).get("en", {}).get("value", "")]
    counts = [c["mainsnak"]["datavalue"]["value"]["amount"].lstrip("+")
              for c in entity.get("claims", {}).get("P1128", []) if "datavalue" in c["mainsnak"]]
    if counts:
        facts.append(f"Employees recorded on Wikidata: {counts[-1]}")
    url = f"https://www.wikidata.org/wiki/{qid}"
    title = entity.get("sitelinks", {}).get("enwiki", {}).get("title")
    if title:
        r = client.get("https://en.wikipedia.org/w/api.php", params={
            "action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1, "format": "json",
            "titles": title}, headers=headers)
        pages = r.raise_for_status().json()["query"]["pages"]
        facts.append(next(iter(pages.values())).get("extract", ""))
        url = f"https://en.wikipedia.org/wiki/{title.replace(' ', '_')}"
    text = ". ".join(" ".join(f.split()) for f in facts if f)
    return signal("wikipedia", url, text[:2500]) if text else signal("wikipedia", url, error="empty entry")


def hackernews(domain: str, client: httpx.Client) -> dict:
    r = client.get("https://hn.algolia.com/api/v1/search_by_date", params={
        "query": domain, "restrictSearchableAttributes": "url", "tags": "story", "hitsPerPage": 20})
    lines = []
    for h in r.raise_for_status().json()["hits"]:
        host = normalize_domain(h.get("url") or "") or ""
        if host == domain or host.endswith("." + domain):
            lines.append(f"{h['created_at'][:10]}: {h['title']} ({h['points']} points)")
    if not lines:
        return signal("hackernews", error="no stories link to this website")
    return signal("hackernews", f"https://news.ycombinator.com/from?site={domain}", "\n".join(lines[:10]))


def collect(domain: str, website: str) -> list[dict]:
    try:
        found = browse_safely(website)
    except Exception as e:  # One broken source must never stop the others.
        found = [signal(s, error=f"browser failed: {type(e).__name__}") for s in ("homepage", "careers")]
    with httpx.Client(timeout=15, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        for name, source in (("wikipedia", wikipedia), ("hackernews", hackernews)):
            try:
                found.append(source(domain, client))
            except Exception as e:
                found.append(signal(name, error=f"lookup failed: {type(e).__name__}"))
    return found


if __name__ == "__main__":
    print(json.dumps(browse(sys.argv[1])))
