import http.server
import json
import os
import sys
import threading
import time

import httpx
import pytest

from app import signals


@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1", False), ("169.254.169.254", False), ("10.0.0.1", False), ("localhost", False),
    ("8.8.8.8", True), ("no-such-host.invalid", False)])
def test_is_public(host, ok):
    assert signals.is_public(host) is ok


seen = []
PAGES = {
    "/": "<h1>Acme</h1><p>" + "We move freight for manufacturers. " * 10 + "</p><a href='/careers'>Careers</a>",
    "/careers": "<p>" + "Hiring operations associates now. " * 10 + "</p>",
    "/blocked": "<title>Just a moment...</title><p>" + "Verify you are human. " * 20 + "</p>",
    "/offsite": "<p>" + "We move freight for manufacturers. " * 10
                + "</p><a href='https://example.org/jobs'>Jobs</a><a href='/steve'>Steve Jobs biography</a>",
    "/broken-links": "<p>" + "We move freight for manufacturers. " * 10 + "</p><a href='/careers'>Careers</a>"
                     "<script>Array.prototype.map = () => [[null, null]]</script>",
    "/sockets": "<p>" + "We move freight for manufacturers. " * 10 + "</p><script>new WebSocket('ws://'"
                " + location.host.replace('127.0.0.1', 'localhost') + '/ws')</script>",
    "/counter": "<p>" + "We move freight for manufacturers. " * 5 + "</p><p>2</p><p>Million+</p><p>2</p><p>Bn+</p>"
                "<p id=n>1</p><script>let n = 1; const t = setInterval(() => {document.getElementById('n').textContent"
                " = ++n + ' served'; if (n == 25) clearInterval(t)}, 100)</script>",
    "/moves-later": "<script>setTimeout(() => document.body.remove(), 50);"
                    "setTimeout(() => location = '/hop', 2500)</script>",
    "/internal": "<p>" + "Internal secret page. " * 20 + "</p>",
    "/thin": "<p>hi</p>",
    "/for-sale": "<p>acme.com is for sale! Buy this domain today. " + "Fast transfer and support. " * 5 + "</p>",
    "/recaptcha": "<p>" + "We move freight for manufacturers. " * 5 + "Protected by reCAPTCHA.</p>",
    "/repeats": "<p>Beware of fake job offers.</p>" * 400 + "<p>" + "We move freight for manufacturers. " * 5 + "</p>",
}


@pytest.fixture(scope="module")
def site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/to-metadata":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest")
                self.end_headers()
                return
            if self.path == "/hop":
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/internal")
                self.end_headers()
                return
            body = PAGES.get(self.path)
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write((body or "missing").encode())

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def by_source(found):
    return {s["source"]: s for s in found}


@pytest.fixture
def allow_local(monkeypatch):
    monkeypatch.setattr(signals, "is_public", lambda h: h == "127.0.0.1")


def test_browser_reads_homepage_and_follows_careers_link(site, allow_local):
    got = by_source(signals.browse(site + "/"))
    assert got["homepage"]["ok"] and "move freight" in got["homepage"]["text"]
    assert got["careers"]["ok"] and got["careers"]["url"].endswith("/careers")


@pytest.mark.parametrize("path,error", [
    ("/blocked", "bot check"), ("/for-sale", "for sale"), ("/thin", "almost no text"), ("/gone", "404")])
def test_unusable_page_is_a_failed_signal(site, allow_local, path, error):
    home = by_source(signals.browse(site + path))["homepage"]
    assert not home["ok"] and error in home["error"] and home["text"] == ""


def test_redirect_to_metadata_address_is_rejected(site, allow_local):
    home = by_source(signals.browse(site + "/to-metadata"))["homepage"]
    assert not home["ok"] and home["text"] == ""


def test_page_that_moves_to_a_private_address_while_being_read_is_rejected(site, allow_local):
    got = by_source(signals.browse(site + "/moves-later"))["homepage"]
    assert "/internal" in seen  # The page did move, so the check was exercised.
    assert not got["ok"] and got["text"] == ""


def test_private_address_is_never_opened(site):
    home = by_source(signals.browse(site + "/"))["homepage"]
    assert not home["ok"] and "public" in home["error"]


def test_hackernews_keeps_only_stories_from_the_domain():
    hits = {"hits": [
        {"title": "Acme raises $20M", "url": "https://blog.acme.com/a", "points": 5, "created_at": "2026-01-02T0"},
        {"title": "Not it", "url": "https://notacme.com/a", "points": 9, "created_at": "2026-01-02T0"}]}
    asked = []
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: asked.append(r.url.path) or httpx.Response(200, json=hits)))
    s = signals.hackernews("acme.com", client)
    assert asked == ["/api/v1/search_by_date"]  # The default order returns the most popular stories, often years old.
    assert "Acme raises $20M" in s["text"] and "Not it" not in s["text"]


def test_wikipedia_needs_and_sends_a_contact(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, json={"query": {"search": []}})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.delenv("BOT_CONTACT", raising=False)
    assert "BOT_CONTACT" in signals.wikipedia("acme.com", client)["error"]
    assert seen == []
    monkeypatch.setenv("BOT_CONTACT", "https://example.org/bot")
    assert "no Wikidata entry" in signals.wikipedia("acme.com", client)["error"]
    assert "https://example.org/bot" in seen[0]


def test_wikipedia_combines_wikidata_facts_and_article_intro(monkeypatch):
    monkeypatch.setenv("BOT_CONTACT", "https://example.org/bot")

    def handler(request):
        params = request.url.params
        if params.get("list") == "search":
            return httpx.Response(200, json={"query": {"search": [{"title": "Q1"}]}})
        if params["action"] == "wbgetentities":
            claim = {"mainsnak": {"datavalue": {"value": {"amount": "+2500"}}}}
            return httpx.Response(200, json={"entities": {"Q1": {
                "descriptions": {"en": {"value": "logistics company"}},
                "claims": {"P1128": [claim]}, "sitelinks": {"enwiki": {"title": "Acme Inc"}}}}})
        return httpx.Response(200, json={"query": {"pages": {"7": {"extract": "Acme moves freight."}}}})
    s = signals.wikipedia("acme.com", httpx.Client(transport=httpx.MockTransport(handler)))
    assert s["ok"] and s["url"] == "https://en.wikipedia.org/wiki/Acme_Inc"
    assert s["text"] == "logistics company. Employees recorded on Wikidata: 2500. Acme moves freight."


def test_collect_survives_every_source_breaking(monkeypatch):
    def boom(*a):
        raise RuntimeError("down")
    for name in ("browse_safely", "wikipedia", "hackernews"):
        monkeypatch.setattr(signals, name, boom)
    got = signals.collect("acme.com", "acme.com")
    assert {s["source"] for s in got} == {"homepage", "careers", "wikipedia", "hackernews"}
    assert not any(s["ok"] for s in got)


def test_careers_link_must_belong_to_the_company(site, allow_local):
    got = by_source(signals.browse(site + "/offsite"))
    assert got["homepage"]["ok"] and "no careers link" in got["careers"]["error"]


def test_broken_careers_step_keeps_the_homepage(site, allow_local):
    got = by_source(signals.browse(site + "/broken-links"))
    assert got["homepage"]["ok"] and not got["careers"]["ok"]


def test_page_cannot_open_websockets(site, allow_local):
    signals.browse(site + "/sockets")
    assert "/sockets" in seen and "/ws" not in seen


def test_stuck_browser_process_is_killed():
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        signals.run_child([sys.executable, "-c", "while True: pass"], timeout=1)
    assert time.monotonic() - started < 5


def test_browser_process_does_not_receive_secrets(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "secret")
    out = signals.run_child([sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"], timeout=20)
    assert "GROQ_API_KEY" not in json.loads(out) and os.environ["GROQ_API_KEY"] == "secret"


def test_browser_runs_end_to_end_in_its_own_process():
    got = by_source(signals.browse_safely("http://127.0.0.1:9/"))
    assert "public" in got["homepage"]["error"]


def test_ordinary_recaptcha_notice_is_not_a_block(site, allow_local):
    assert by_source(signals.browse(site + "/recaptcha"))["homepage"]["ok"]


def test_animated_counters_settle_and_repeated_figures_stay(site, allow_local):
    text = by_source(signals.browse(site + "/counter"))["homepage"]["text"]
    assert "2\nMillion+\n2\nBn+\n25 served" in text


def test_repeated_lines_do_not_crowd_out_the_page(site, allow_local):
    text = by_source(signals.browse(site + "/repeats"))["homepage"]["text"]
    assert text.count("fake job offers") == 1 and "move freight" in text


@pytest.mark.parametrize("busy,error", [(1, "no Wikidata entry"), (9, "too-busy")])
def test_busy_wikidata_is_tried_again(monkeypatch, busy, error):
    monkeypatch.setenv("BOT_CONTACT", "https://example.org/bot")
    monkeypatch.setattr(signals.time, "sleep", lambda s: None)
    replies = iter([{"error": {"code": "too-busy"}}] * busy + [{"query": {"search": []}}])
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=next(replies))))
    assert error in signals.wikipedia("acme.com", client)["error"]
