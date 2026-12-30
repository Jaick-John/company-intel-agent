from datetime import UTC, datetime, timedelta

import pytest

from app import db, pipeline
from app.judge import JudgeError
from app.sheet import Sheet

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
VERDICT = {
    "fit": "fit", "confidence": 80, "score": 100, "model": "m", "note": "",
    "follow_up_question": "Who?",
    "criteria": {"growth": {"result": "met", "reasoning": "Hiring.",
                            "evidence": [{"source": "careers", "quote": "hiring 12 people"}]}},
}


class FakeSheet(Sheet):
    def __init__(self, *rows):
        self.data = [{"Company": c, "Website": w, "Status": s, "Processed URL": ""} for c, w, s in rows]
        self.broken = False

    def rows(self):
        return [dict(r, _row=i) for i, r in enumerate(self.data, 2)]

    def write_rows(self, rows, values):
        if self.broken:
            raise RuntimeError("sheet down")
        for r in rows:
            self.data[r["_row"] - 2].update(values, **{"Processed URL": r["Website"]})

    def status(self, i=0):
        return self.data[i]["Status"]


class World:
    def __init__(self, conn):
        self.conn, self.collected, self.judged = conn, [], 0
        self.fail_judge = False
        self.bad = set()

    def collect(self, domain, website):
        self.collected.append(domain)
        if domain in self.bad:
            raise RuntimeError("boom")
        return [{"source": "homepage", "ok": True, "url": "u", "text": "t\x00ext\ud83d", "error": None}]

    def judge(self, company, signals):
        self.judged += 1
        assert signals[0]["text"] == "text?"
        if self.fail_judge:
            raise JudgeError("429")
        return VERDICT

    def run(self, sheet, now=NOW):
        return pipeline.run(sheet, lambda: self.conn, self.collect, self.judge, now)


@pytest.fixture
def world(conn):
    return World(conn)


def count(world, table):
    return world.conn.execute(f"select count(*) n from {table}").fetchone()["n"]


def test_company_removed_from_the_sheet_is_deleted_and_judged_afresh_if_added_again(world):
    sheet = FakeSheet(("Acme", "acme.com", ""), ("Beta", "beta.com", ""))
    world.run(sheet)
    acme = sheet.data.pop(0)
    world.run(sheet)
    assert [c["domain"] for c in db.list_companies(world.conn)] == ["beta.com"]
    sheet.data.clear()
    world.run(sheet)
    assert count(world, "companies") == count(world, "signals") == count(world, "verdicts") == 0
    sheet.data.append({"Company": acme["Company"], "Website": acme["Website"], "Status": "", "Processed URL": ""})
    world.run(sheet)
    assert world.judged == 3 and sheet.status() == "done"


def test_unreadable_sheet_deletes_nothing(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.run(sheet)
    broken = Sheet(type("Worksheet", (), {"get_all_values": lambda self: []})())
    with pytest.raises(ValueError):
        world.run(broken)
    assert count(world, "companies") == 1


def test_new_row_gets_a_verdict_and_reruns_do_nothing(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    assert world.run(sheet) == 0
    world.run(sheet)
    assert sheet.status() == "done" and sheet.data[0]["Fit"] == "fit"
    assert "hiring 12 people" in sheet.data[0]["Evidence"]
    assert world.judged == 1 and count(world, "companies") == 1 and count(world, "signals") == 1


def test_duplicate_rows_share_one_company(world):
    sheet = FakeSheet(("Acme", "acme.com", ""), ("Acme Inc", "https://www.acme.com/", ""))
    world.run(sheet)
    assert [sheet.status(0), sheet.status(1)] == ["done", "done"]
    assert world.judged == 1 and count(world, "companies") == 1


def test_one_bad_company_does_not_stop_the_run(world):
    world.bad = {"bad.com"}
    sheet = FakeSheet(("Bad", "bad.com", ""), ("Good", "good.com", ""))
    assert world.run(sheet) == 1
    assert sheet.status(1) == "done" and sheet.status(0).startswith("retry after ")


def test_missing_website_is_flagged(world):
    sheet = FakeSheet(("Acme", "", ""), ("L", "linkedin.com/company/l", ""))
    world.run(sheet)
    assert [sheet.status(0), sheet.status(1)] == ["needs website", "needs website"]


def test_failed_sheet_write_is_retried_without_a_new_judgment(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.run(sheet)
    sheet.data[0]["Status"] = "rerun"
    sheet.broken = True
    assert world.run(sheet) == 1
    assert world.judged == 2
    sheet.broken = False
    world.run(sheet)
    assert world.judged == 2 and sheet.status() == "done"


def test_rerun_forces_a_fresh_verdict_and_keeps_history(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.run(sheet)
    sheet.data[0]["Status"] = "rerun"
    world.run(sheet)
    assert world.judged == 2 and count(world, "verdicts") == 2 and count(world, "companies") == 1


def test_llm_outage_retries_only_the_judging_even_for_a_rerun(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.run(sheet)
    sheet.data[0]["Status"] = "rerun"
    world.fail_judge = True
    world.run(sheet)
    assert sheet.status().startswith("retry after ")
    assert sheet.data[0]["Fit"] == "fit"
    world.fail_judge = False
    world.run(sheet, NOW + timedelta(hours=2))
    assert sheet.status() == "done"
    assert len(world.collected) == 2 and count(world, "verdicts") == 2


def test_gives_up_after_repeated_llm_failures(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.fail_judge = True
    now = NOW
    for _ in range(4):
        world.run(sheet, now)
        now += timedelta(days=2)
    assert sheet.status() == "failed" and world.judged == 4
    world.run(sheet, now)
    assert world.judged == 4
    world.fail_judge = False
    sheet.data[0]["Status"] = "rerun"
    world.run(sheet, now)
    assert sheet.status() == "done"


def test_changed_website_clears_the_old_companys_verdict(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.run(sheet)
    sheet.data[0]["Website"] = "new.com"
    world.fail_judge = True
    world.run(sheet)
    assert sheet.data[0]["Fit"] == "" and sheet.status().startswith("retry after ")


def test_batch_is_capped(world):
    sheet = FakeSheet(*[(f"C{i}", f"c{i}.com", "") for i in range(7)])
    world.run(sheet)
    assert world.judged == pipeline.BATCH
    world.run(sheet)
    assert world.judged == 7


def test_listing_puts_best_prospect_first(world):
    world.run(FakeSheet(("Acme", "acme.com", "")))
    listed = db.list_companies(world.conn)
    assert listed[0]["domain"] == "acme.com" and listed[0]["verdict"]["score"] == 100
    assert db.get_company(world.conn, "acme.com")["signals"][0]["source"] == "homepage"
    assert db.get_company(world.conn, "nope.com") is None


def test_failing_rows_do_not_starve_a_healthy_one(world):
    world.bad = {f"bad{i}.com" for i in range(5)}
    sheet = FakeSheet(*[(b, b, "") for b in sorted(world.bad)], ("Good", "good.com", ""))
    world.run(sheet)
    world.run(sheet)
    assert sheet.status(5) == "done"


def test_unexpected_error_keeps_a_rerun_request(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.run(sheet)
    sheet.data[0]["Status"] = "rerun"
    world.bad = {"acme.com"}
    assert world.run(sheet) == 1
    assert sheet.status() == "rerun"


def test_corrected_website_on_the_same_host_is_judged_again(world):
    sheet = FakeSheet(("Acme", "https://acme.com/old", ""))
    world.run(sheet)
    sheet.data[0]["Website"] = "http://acme.com/new"
    world.run(sheet)
    assert world.judged == 2 and sheet.status() == "done"


def test_rerun_during_a_retry_collects_fresh_signals(world):
    sheet = FakeSheet(("Acme", "acme.com", ""))
    world.fail_judge = True
    world.run(sheet)
    sheet.data[0]["Status"] = "rerun"
    world.fail_judge = False
    world.run(sheet)
    assert len(world.collected) == 2 and sheet.status() == "done"


def test_unreachable_company_is_collected_again_then_fails_with_a_reason(world):
    from app.judge import judge
    sheet, now = FakeSheet(("Acme", "acme.com", "")), NOW
    down = {"source": "homepage", "ok": False, "url": "u", "text": "", "error": "timeout"}
    for n in range(1, 5):
        pipeline.run(sheet, lambda: world.conn, lambda *a: world.collected.append(a) or [down], judge, now)
        assert len(world.collected) == n
        now += timedelta(days=2)
    assert sheet.status() == "failed" and "No public evidence" in sheet.data[0]["Reasoning"]


@pytest.mark.parametrize("edit", [{"Website": "http://acme.com/new"}, {"Status": "rerun"}])
def test_edit_during_a_run_is_picked_up_by_the_next_run(world, edit):
    sheet = FakeSheet(("Acme", "https://acme.com/old", ""))

    def judge_while_someone_edits(company, signals):
        if not world.judged:
            sheet.data[0].update(edit)
        return world.judge(company, signals)
    for _ in range(2):
        pipeline.run(sheet, lambda: world.conn, world.collect, judge_while_someone_edits, NOW)
    assert world.judged == 2 and sheet.status() == "done"


def test_lost_database_connection_does_not_fail_the_rest(world):
    sheet = FakeSheet(*[(f"C{i}", f"c{i}.com", "") for i in range(3)])
    dying = db.connect()

    def collect(domain, website):
        dying.close()
        return world.collect(domain, website)
    conns = iter([dying, world.conn])
    assert pipeline.run(sheet, lambda: next(conns), collect, world.judge, NOW) == 1
    assert [sheet.status(i) for i in range(3)].count("done") == 2


def test_criteria_are_listed_by_weight():
    c = {"result": "met", "reasoning": "R.", "evidence": []}
    names = ["b2b", "growth", "ability_to_pay", "manual_operations"]  # The order Postgres returns.
    cells = pipeline.to_cells({**VERDICT, "criteria": dict.fromkeys(names, c)}, NOW)
    assert cells["Reasoning"].startswith("manual operations")


def test_newest_row_is_never_starved_by_a_backlog(world):
    sheet = FakeSheet(*[(f"C{i}", f"c{i}.com", "") for i in range(50)])
    world.run(sheet)
    assert sheet.status(49) == "done" and len(set(world.collected)) == pipeline.BATCH


def test_many_invalid_rows_are_marked_in_parts_and_do_not_block_a_company(world):
    sheet = FakeSheet(*[("Junk", "x", "") for _ in range(300)], ("Acme", "acme.com", ""))
    world.run(sheet)
    assert [r["Status"] for r in sheet.data].count("needs website") == 200 and sheet.status(300) == "done"
