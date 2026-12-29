import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from app import db, web


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPO", "me/repo")
    monkeypatch.setattr(web, "last_run", 0.0)
    return TestClient(web.app)


def test_health_needs_no_database(client, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert client.get("/health").json() == {"ok": True}
    assert "frame-ancestors" in client.get("/health").headers["content-security-policy"]


def test_run_starts_the_workflow_then_cools_down(client, monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append((url, kw))
        return httpx.Response(204, request=httpx.Request("POST", url))
    monkeypatch.setattr(web.httpx, "post", post)
    assert client.post("/run").status_code == 202
    second = client.post("/run")
    assert second.status_code == 429 and int(second.headers["retry-after"]) > 0
    assert len(calls) == 1 and "me/repo/actions/workflows/pipeline.yml" in calls[0][0]


def test_failed_start_is_reported_and_does_not_burn_the_cooldown(client, monkeypatch):
    monkeypatch.setattr(web.httpx, "post", lambda url, **kw: httpx.Response(
        403, request=httpx.Request("POST", url)))
    failed = client.post("/run")
    assert failed.status_code == 502 and "HTTP 403" in failed.json()["detail"]
    assert client.post("/run").status_code == 502


def test_run_ignores_stray_whitespace_in_pasted_settings(client, monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append((url, kw["headers"]["Authorization"]))
        return httpx.Response(204, request=httpx.Request("POST", url))
    monkeypatch.setattr(web.httpx, "post", post)
    monkeypatch.setenv("GITHUB_TOKEN", " t\n")
    monkeypatch.setenv("GITHUB_REPO", "me/repo ")
    assert client.post("/run").status_code == 202
    assert calls[0][1] == "Bearer t" and "/me/repo/actions/" in calls[0][0]


def test_dashboard_escapes_company_data(client, conn):
    db.save_signals(conn, "acme.com", "<script>x</script>", "acme.com", [])
    page = client.get("/")
    assert page.status_code == 200
    assert "<script>x" not in page.text and "&lt;script&gt;x" in page.text


def test_best_prospects_come_first_and_long_names_are_cut(client, conn):
    for domain, fit, score in (("a.com", "not_fit", 65), ("b.com", "maybe", 25), ("c.com", "fit", 75)):
        db.save_signals(conn, domain, "x" * 50_000, domain, [])
        db.save_verdict(conn, domain, {"fit": fit, "score": score})
    db.save_signals(conn, "d.com", "D", "d.com", [])
    listed = client.get("/companies").json()
    assert [c["domain"] for c in listed] == ["c.com", "b.com", "a.com", "d.com"] and len(listed[0]["name"]) == 200


def test_query_endpoints(client, conn):
    db.save_signals(conn, "acme.com", "Acme", "acme.com", [])
    assert client.get("/companies").json()[0]["domain"] == "acme.com"
    assert client.get("/companies/acme.com").json()["name"] == "Acme"
    assert client.get("/companies/nope.com").status_code == 404


def test_simultaneous_clicks_start_one_run(client, monkeypatch):
    calls = []

    def slow_post(url, **kw):
        calls.append(url)
        time.sleep(0.2)
        return httpx.Response(204, request=httpx.Request("POST", url))
    monkeypatch.setattr(web.httpx, "post", slow_post)
    with ThreadPoolExecutor(8) as pool:
        codes = [f.result().status_code for f in [pool.submit(client.post, "/run") for _ in range(8)]]
    assert codes.count(202) == 1 and len(calls) == 1


def test_first_connections_can_race_to_create_the_schema(conn):
    conn.execute("drop table verdicts, signals, companies")
    with ThreadPoolExecutor(8) as pool:
        for f in [pool.submit(lambda: db.connect().close()) for _ in range(16)]:
            f.result()


def test_dashboard_explains_fit_and_shows_failed_companies(client, conn):
    db.save_signals(conn, "acme.com", "Acme", "acme.com", [])
    db.record_failure(conn, "acme.com", 1)
    page = client.get("/").text
    assert "No verdict after several tries" in page and "manual operations to automate" in page


def test_failed_attempts_are_shown_as_retrying(client, conn):
    db.save_signals(conn, "acme.com", "Acme", "acme.com", [])
    db.record_failure(conn, "acme.com", 4)
    assert "failed attempts: 1" in client.get("/").text


def test_database_outage_is_explained(client, monkeypatch):
    def down():
        raise psycopg.OperationalError("secret-host refused")
    monkeypatch.setattr(web.db, "connect", down)
    page = client.get("/")
    assert page.status_code == 503 and "Reload" in page.text and "secret-host" not in page.text


def test_page_says_when_a_new_verdict_arrives():
    waiting = "<tr><td>Acme</td><td>No verdict yet</td></tr>"
    shown = {"rows": ""}

    def serve(route):
        if route.request.method == "POST":
            route.fulfill(status=202, json={"message": "Run started."})
        else:
            route.fulfill(content_type="text/html", body=web.PAGE.format(**shown))
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 320, "height": 700})
        page.clock.install()
        page.route("**/*", serve)
        page.goto("http://site.test/")
        page.click("#run")
        page.get_by_text("Run started.").wait_for()
        shown["rows"] = waiting
        with page.expect_response("http://site.test/"):
            page.clock.run_for(20_000)
        assert page.inner_text("#message") == "Run started."
        shown["rows"] = "<tr><td>Acme</td><td>fit<details></details></td></tr>"
        page.clock.run_for(20_000)
        page.get_by_text("New results are ready").wait_for()
        browser.close()
