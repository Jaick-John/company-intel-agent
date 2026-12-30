"""One pipeline run: Sheet rows in, verdicts out. Safe to repeat."""

import logging
import random
import sys
import time
from datetime import UTC, datetime, timedelta

from app import db
from app.judge import CRITERIA, JudgeError, judge
from app.sheet import OUTPUTS, Sheet, is_rerun, needs_work, normalize_domain
from app.signals import collect

log = logging.getLogger("pipeline")

BATCH = 5
START_BUDGET = 6 * 60  # seconds; one company can take 13 minutes at worst and the job stops at 25
RETRY_HOURS = [1, 6, 24]
BLANK = {"Status": "", **dict.fromkeys(OUTPUTS, "")}


def retry_after(due: datetime) -> str:
    return f"retry after {due.isoformat(timespec='seconds')}"


def to_cells(verdict: dict, now: datetime) -> dict:
    criteria = [(n, verdict["criteria"][n]) for n in CRITERIA if n in verdict["criteria"]]  # Postgres reorders keys.
    reasoning = [f"{n.replace('_', ' ')}: {c['result'].replace('_', ' ')}. {c['reasoning']}" for n, c in criteria]
    evidence = [f'[{e["source"]}] "{e["quote"]}"' for _, c in criteria for e in c["evidence"]]
    return {
        "Status": "done", "Fit": verdict["fit"], "Score": verdict["score"], "Confidence": verdict["confidence"],
        "Reasoning": "\n".join(filter(None, [verdict["note"], *reasoning])),
        "Evidence": "\n".join(dict.fromkeys(evidence)) or "none",
        "Follow-up question": verdict["follow_up_question"],
        "Updated at": now.isoformat(timespec="minutes"),
    }


def process(conn, sheet, domain: str, rows: list[dict], sites: set[str], collect, judge, now: datetime) -> None:
    """Take one company to a verdict. `rows` need work; `sites` are the websites on all of its rows."""
    state = db.get_state(conn, domain)
    rerun = any(is_rerun(r) for r in rows)
    changed = bool(state) and state["website"] not in sites
    if changed or any(r["Processed URL"] and normalize_domain(r["Processed URL"]) != domain for r in rows):
        sheet.write_domain(domain, BLANK, sites, rerun)  # The old verdict was about another website.

    # An unsynced verdict goes to the Sheet before a rerun counts, or a failed write would repeat the rerun.
    finished = state and state["state"] == "done" and not changed and not (rerun and state["synced"])
    if not finished:
        fresh = not state or state["state"] != "judge" or changed or rerun
        signals = [] if fresh else db.pending_signals(conn, domain)
        if not any(s["ok"] for s in signals):
            website = rows[0]["Website"].strip()
            db.save_signals(conn, domain, rows[0]["Company"].strip() or domain, website, collect(domain, website),
                            0 if fresh else state["attempts"])
            state = db.get_state(conn, domain)
        try:
            verdict = judge({"name": state["name"], "domain": domain}, db.pending_signals(conn, domain))
        except JudgeError as e:
            attempts = db.record_failure(conn, domain, len(RETRY_HOURS) + 1)
            log.warning("%s: no verdict (attempt %d): %s", domain, attempts, e)
            values = {"Status": "failed"}
            if attempts <= len(RETRY_HOURS):
                values = {"Status": retry_after(now + timedelta(hours=RETRY_HOURS[attempts - 1]))}
            if changed or not state["verdict_run"]:
                values["Reasoning"] = f"No verdict yet. {e}"
            sheet.write_domain(domain, values, sites, rerun)
            return
        db.save_verdict(conn, domain, verdict)
    sheet.write_domain(domain, to_cells(db.current_verdict(conn, domain), now), sites, rerun)
    db.mark_synced(conn, domain)


def run(sheet, connect, collect, judge, now: datetime) -> int:
    """Process waiting companies and return how many hit an unexpected error."""
    waiting: dict[str, list[dict]] = {}
    sites: dict[str, set[str]] = {}
    invalid = []
    for row in sheet.rows():
        domain = normalize_domain(row["Website"])
        if domain:
            sites.setdefault(domain, set()).add(row["Website"].strip())
        if needs_work(row, now):
            if domain:
                waiting.setdefault(domain, []).append(row)
            else:
                invalid.append(row)
    if invalid:  # In parts, or Google could refuse a very large update and stop every run.
        sheet.write_rows(invalid[-200:], {**BLANK, "Status": "needs website"})
    conn = connect()
    if removed := db.delete_missing(conn, list(sites)):
        log.info("no longer in the Sheet, deleted: %s", ", ".join(removed))
    if not waiting:
        log.info("nothing to do")
        return 0

    errors = 0
    started = time.monotonic()
    # The newest row goes first. The rest are random, so rows that crash every run cannot block others for good.
    *others, newest = waiting
    for domain in [newest, *random.sample(others, min(BATCH - 1, len(others)))]:
        rows = waiting[domain]
        if time.monotonic() - started > START_BUDGET:
            log.info("time budget reached; the rest wait for the next run")
            break
        try:
            if conn.closed:
                conn = connect()
            process(conn, sheet, domain, rows, sites[domain], collect, judge, now)
            log.info("%s: processed", domain)
        except Exception:
            errors += 1
            log.exception("%s: failed; continuing", domain)
            if any(is_rerun(r) for r in rows):
                continue  # Overwriting the status would lose the request.
            try:
                sheet.write_domain(domain, {"Status": retry_after(now + timedelta(minutes=15))},
                                   sites[domain], rerun=False)
            except Exception:
                log.exception("%s: could not write the retry status", domain)
    return errors


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.exit(1 if run(Sheet.open(), db.connect, collect, judge, datetime.now(UTC)) else 0)
