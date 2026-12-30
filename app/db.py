"""Postgres storage."""

import os
import uuid

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA = """
create table if not exists companies (
    domain text primary key,
    name text not null,
    website text not null,
    state text not null check (state in ('judge', 'done', 'failed')),
    attempts int not null default 0,
    synced boolean not null default false,
    pending_run uuid not null,
    verdict_run uuid,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create table if not exists signals (
    domain text not null references companies on delete cascade,
    run_id uuid not null,
    source text not null,
    ok boolean not null,
    url text,
    text text not null,
    error text,
    primary key (domain, run_id, source)
);
create table if not exists verdicts (
    domain text not null references companies on delete cascade,
    run_id uuid not null,
    verdict jsonb not null,
    created_at timestamptz not null default now(),
    primary key (domain, run_id)
);
"""


def clean(text: str) -> str:
    """Drop what Postgres cannot store: NUL characters and half emoji."""
    return text.encode("utf-8", "replace").decode().replace("\0", "")


def connect() -> psycopg.Connection:
    # Neon's pooled endpoint does not keep prepared statements reliably between transactions.
    conn = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row,
                           prepare_threshold=None, connect_timeout=15)
    if conn.execute("select to_regclass('verdicts') t").fetchone()["t"] is None:
        with conn.transaction():
            conn.execute("select pg_advisory_xact_lock(7201)")  # Two first connections can race here.
            conn.execute(SCHEMA)
    return conn


def get_state(conn, domain: str) -> dict | None:
    return conn.execute("select * from companies where domain = %s", [domain]).fetchone()


def delete_missing(conn, domains: list[str]) -> list[str]:
    """Delete the companies that are not in `domains`, with their signals and verdicts."""
    return [r["domain"] for r in conn.execute(
        "delete from companies where domain <> all(%s) returning domain", [domains]).fetchall()]


def save_signals(conn, domain: str, name: str, website: str, signals: list[dict], attempts: int = 0) -> None:
    run_id = uuid.uuid4()
    with conn.transaction():
        conn.execute(
            """insert into companies (domain, name, website, state, pending_run, attempts)
               values (%s, %s, %s, 'judge', %s, %s)
               on conflict (domain) do update set name = excluded.name, website = excluded.website,
                   state = 'judge', attempts = excluded.attempts,
                   pending_run = excluded.pending_run, updated_at = now()""",
            [domain, clean(name)[:200], clean(website), run_id, attempts])
        for s in signals:
            conn.execute(
                "insert into signals (domain, run_id, source, ok, url, text, error)"
                " values (%s, %s, %s, %s, %s, %s, %s)",
                [domain, run_id, s["source"], s["ok"], s["url"] and s["url"][:2000], clean(s["text"]), s["error"]])


def pending_signals(conn, domain: str) -> list[dict]:
    return conn.execute(
        """select s.source, s.ok, s.url, s.text, s.error from signals s
           join companies c on c.domain = s.domain and c.pending_run = s.run_id
           where s.domain = %s order by s.source""", [domain]).fetchall()


def save_verdict(conn, domain: str, verdict: dict) -> None:
    with conn.transaction():
        conn.execute(
            """insert into verdicts (domain, run_id, verdict)
               select domain, pending_run, %s from companies where domain = %s
               on conflict (domain, run_id) do update set verdict = excluded.verdict""",
            [Jsonb(verdict), domain])
        conn.execute(
            """update companies set state = 'done', verdict_run = pending_run, synced = false,
               updated_at = now() where domain = %s""", [domain])


def current_verdict(conn, domain: str) -> dict:
    return conn.execute(
        """select v.verdict from verdicts v
           join companies c on c.domain = v.domain and c.verdict_run = v.run_id
           where v.domain = %s""", [domain]).fetchone()["verdict"]


def mark_synced(conn, domain: str) -> None:
    conn.execute("update companies set synced = true where domain = %s", [domain])


def record_failure(conn, domain: str, max_attempts: int) -> int:
    return conn.execute(
        """update companies set attempts = attempts + 1, updated_at = now(),
           state = case when attempts + 1 >= %s then 'failed' else 'judge' end
           where domain = %s returning attempts""", [max_attempts, domain]).fetchone()["attempts"]


LISTING = """select c.domain, c.name, c.website, c.state, c.attempts, c.updated_at,
                    v.verdict, v.created_at as judged_at
             from companies c left join verdicts v on v.domain = c.domain and v.run_id = c.verdict_run"""


def list_companies(conn) -> list[dict]:
    return conn.execute(
        LISTING + " order by array_position(array['fit', 'maybe', 'not_fit'], v.verdict->>'fit') nulls last,"
                  " (v.verdict->>'score')::int desc, c.name limit 500").fetchall()


def get_company(conn, domain: str) -> dict | None:
    company = conn.execute(LISTING + " where c.domain = %s", [domain]).fetchone()
    if company:
        company["signals"] = conn.execute(
            """select s.source, s.ok, s.url, s.text, s.error from signals s
               join companies c on c.domain = s.domain
                    and s.run_id = coalesce(c.verdict_run, c.pending_run)
               where s.domain = %s order by s.source""", [domain]).fetchall()
    return company
