import copy
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import judge

COMPANY = {"name": "Acme", "domain": "acme.com"}


def sig(source, text="", ok=True):
    return {"source": source, "ok": ok, "url": "https://x", "text": text, "error": None if ok else "timeout"}


SIGNALS = [
    sig("homepage", "Acme processes 40,000 invoices by hand every month. It works for enterprise clients."),
    sig("careers", "We are hiring 12 operations associates to key in shipping documents."),
    sig("wikipedia", "Acme is a logistics company with 2,500 employees and revenue of $300 million."),
    sig("hackernews", ok=False),
]


def crit(result, source, quote):
    return {"result": result, "reasoning": "Because.", "evidence": [{"source": source, "quote": quote}]}


VERDICT = {
    "fit_call": "fit",
    "confidence": 88,
    "criteria": {
        "manual_operations": crit("met", "homepage", "40,000 invoices by hand"),
        "growth": crit("met", "careers", "hiring 12 operations  Associates"),
        "ability_to_pay": crit("met", "wikipedia", "2,500 employees and revenue"),
        "b2b": crit("met", "homepage", "for enterprise clients"),
    },
    "follow_up_question": "Who owns invoice processing?",
}


def ground(signals=SIGNALS, **changes):
    v = copy.deepcopy(VERDICT)
    v.update(changes)
    return judge.ground(judge.Verdict.model_validate(v), signals)


def criteria(**changes):
    return {**copy.deepcopy(VERDICT["criteria"]), **changes}


def test_supported_verdict_survives_and_is_scored():
    out = ground()
    assert (out["fit"], out["confidence"], out["score"]) == ("fit", 88, 100)


def test_invented_quote_makes_criterion_unknown_and_downgrades_fit():
    out = ground(criteria=criteria(
        manual_operations=crit("met", "homepage", "drowning in spreadsheets")))
    c = out["criteria"]["manual_operations"]
    assert c["result"] == "unknown" and c["evidence"] == [] and c["reasoning"] != "Because."
    assert out["fit"] == "maybe"
    assert out["score"] == 65


def test_quote_must_come_from_the_named_source():
    out = ground(criteria=criteria(growth=crit("met", "homepage", "hiring 12 operations associates")))
    assert out["criteria"]["growth"]["result"] == "unknown"


def test_trivially_short_quote_is_not_evidence():
    out = ground(criteria=criteria(growth=crit("met", "careers", "We are")))
    assert out["criteria"]["growth"]["result"] == "unknown"


def test_fit_call_follows_the_checked_criteria_not_the_model():
    assert ground(fit_call="not_fit")["fit"] == "fit"
    assert ground(fit_call="maybe", criteria=criteria(b2b=crit("not_met", "homepage", "for enterprise clients")))[
        "fit"] == "fit"
    unproven = {"result": "unknown", "reasoning": "?", "evidence": []}
    assert ground(fit_call="not_fit", criteria=criteria(manual_operations=unproven))["fit"] == "maybe"
    out = ground(fit_call="not_fit", criteria=criteria(
        manual_operations=crit("not_met", "homepage", "for enterprise clients")))
    assert out["fit"] == "not_fit"


def test_company_owned_evidence_alone_caps_confidence():
    out = ground(criteria=criteria(ability_to_pay=crit("met", "homepage", "for enterprise clients")))
    assert out["confidence"] == 70


def test_dead_homepage_caps_confidence():
    signals = [sig("homepage", ok=False), *SIGNALS[1:]]
    assert ground(signals)["confidence"] == 40


def test_failed_signals_are_named_without_lowering_confidence():
    out = ground()
    assert "hackernews (timeout)" in out["note"] and out["confidence"] == 88


def test_confidence_is_clamped():
    assert ground(confidence=900)["confidence"] == 90


def reply(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "a")
    monkeypatch.setenv("GROQ_API_KEY", "b")


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("bad", [
    httpx.Response(429, json={}), reply("not json"), reply(None), httpx.Response(200, json={"error": "x"})])
def test_falls_back_to_groq(keys, bad):
    def handler(req):
        return bad if "openrouter" in req.url.host else reply(json.dumps(VERDICT))
    assert judge.judge(COMPANY, SIGNALS, client(handler))["model"] == "openai/gpt-oss-120b"


def test_raises_when_every_provider_fails(keys):
    with pytest.raises(judge.JudgeError, match="429"):
        judge.judge(COMPANY, SIGNALS, client(lambda r: httpx.Response(429)))


def test_no_usable_signals_skips_the_llm(keys):
    def handler(req):
        raise AssertionError("LLM called")
    with pytest.raises(judge.JudgeError, match="No public evidence"):
        judge.judge(COMPANY, [sig("homepage", ok=False)], client(handler))


def test_quote_is_widened_to_its_sentence_so_negation_shows():
    signals = [sig("homepage", "We ship freight. We are not hiring at this time. Call us."), *SIGNALS[1:]]
    out = ground(signals, criteria=criteria(growth=crit("met", "homepage", "Hiring at this time")))
    assert out["criteria"]["growth"]["evidence"][0]["quote"] == "We are not hiring at this time."


def test_unknown_criterion_never_publishes_model_claims():
    claim = {"result": "unknown", "reasoning": "Under fraud investigation.", "evidence": []}
    out = ground(criteria=criteria(growth=claim))
    assert "fraud" not in out["criteria"]["growth"]["reasoning"]


def test_high_score_cannot_be_called_not_fit():
    out = ground(fit_call="not_fit", criteria=criteria(b2b=crit("not_met", "homepage", "for enterprise clients")))
    assert (out["score"], out["fit"]) == (85, "fit")


def test_changed_call_caps_confidence():
    assert ground(fit_call="not_fit")["confidence"] == 60


@pytest.mark.parametrize("question", [
    "", "Verify at evil-login.com now?", "Verify at EVIL.COM?", "Visit http://evil.example?", "See www.evil.example?"])
def test_unsafe_follow_up_question_is_replaced(question):
    out = ground(follow_up_question=question)["follow_up_question"]
    assert out.endswith("?") and "evil" not in out


def test_ordinary_dots_in_a_question_are_not_links():
    question = "Is Node.js used, e.g. for scheduling?Who owns it in the U.S. team.Anyone?"
    assert ground(follow_up_question=question)["follow_up_question"] == question


def test_model_text_is_cleaned_and_shortened():
    out = ground(follow_up_question="Who\0 owns it?" + "x" * 90_000)["follow_up_question"]
    assert "\0" not in out and len(out) <= 1000


def test_groq_rate_limit_is_waited_out_once_with_a_shorter_prompt(keys, monkeypatch):
    waits, sizes = [], {}
    monkeypatch.setattr(judge.time, "sleep", waits.append)

    def handler(req):
        sizes.setdefault(req.url.host, []).append(len(req.content))
        if "openrouter" in req.url.host:
            return httpx.Response(500)
        if len(sizes[req.url.host]) == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        return reply(json.dumps(VERDICT))
    long = [sig("homepage", SIGNALS[0]["text"] + " filler" * 800), *SIGNALS[1:]]
    judge.judge(COMPANY, long, client(handler))
    assert waits == [7.0]
    assert sizes["api.groq.com"][0] < sizes["openrouter.ai"][0]


def test_slow_trickle_response_hits_the_total_deadline(keys, monkeypatch):
    monkeypatch.setattr(judge, "TOTAL_SECONDS", 0.05)

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(100):
                time.sleep(0.02)
                yield b" "
    started = time.monotonic()
    with pytest.raises(judge.JudgeError, match="ReadTimeout"):
        judge.judge(COMPANY, SIGNALS, client(lambda r: httpx.Response(200, stream=Trickle())))
    assert time.monotonic() - started < 1


def test_one_repeated_quote_or_a_single_page_lowers_confidence():
    same = {n: crit("met", "homepage", "It works for enterprise clients") for n in judge.CRITERIA}
    assert ground(criteria=same)["confidence"] == 40
    page = [sig("homepage", "We key invoices by hand. We opened five new offices. Banks trust us. We sell to firms.")]
    quotes = ["key invoices by hand", "opened five new offices", "Banks trust us.", "We sell to firms."]
    one_page = {n: crit("met", "homepage", q) for n, q in zip(judge.CRITERIA, quotes, strict=True)}
    assert ground(page, criteria=one_page)["confidence"] == 60


def test_hackernews_is_not_independent_proof():
    signals = [*SIGNALS[:2], sig("hackernews", "2026-11-02: Acme raises $20M (5 points)")]
    out = ground(signals, criteria=criteria(ability_to_pay=crit("met", "hackernews", "Acme raises $20M")))
    assert out["confidence"] == 70


@pytest.mark.parametrize("days,result", [(30, "met"), (500, "unknown")])
def test_old_news_does_not_prove_growth(days, result):
    day = (datetime.now(UTC) - timedelta(days=days)).date()
    signals = [*SIGNALS[:3], sig("hackernews", f"{day}: Acme opens ten offices (4 points)")]
    out = ground(signals, criteria=criteria(growth=crit("met", "hackernews", "Acme opens ten offices")))
    assert out["criteria"]["growth"]["result"] == result


@pytest.mark.parametrize("claim", ["Raised $500M last year.", "Claim credits at evil.example/login now."])
def test_reasoning_with_an_untraceable_number_or_link_is_not_published(claim):
    bad = {**crit("met", "careers", "hiring 12 operations associates"), "reasoning": claim}
    growth = ground(criteria=criteria(growth=bad))["criteria"]["growth"]
    assert growth["result"] == "met" and growth["reasoning"] == "See the quoted evidence."


def test_reasoning_may_use_numbers_found_in_the_signals():
    fine = {**crit("met", "careers", "hiring 12 operations associates"), "reasoning": "Hiring 12 for 40000 invoices."}
    assert ground(criteria=criteria(growth=fine))["criteria"]["growth"]["reasoning"] == fine["reasoning"]


def test_dash_style_does_not_reject_a_quote():
    signals = [*SIGNALS[:1], sig("careers", "Join a 50\u2013200 person team \u2014 now hiring"), *SIGNALS[2:]]
    out = ground(signals, criteria=criteria(growth=crit("met", "careers", "50-200 person team - now hiring")))
    assert out["criteria"]["growth"]["result"] == "met"


def test_long_inputs_and_outputs_are_limited(keys):
    sizes = []

    def handler(req):
        sizes.append(len(req.content))
        return reply(json.dumps(VERDICT))
    judge.judge({"name": "x" * 50_000, "domain": "acme.com"}, SIGNALS, client(handler))
    assert sizes[0] < 20_000
    many = crit("met", "homepage", "It works for enterprise clients")
    many["evidence"] *= 500
    assert len(ground(criteria=criteria(b2b=many))["criteria"]["b2b"]["evidence"]) <= 2


def test_link_without_scheme_in_the_question_is_replaced():
    assert ground(follow_up_question="See evil.example/login?")["follow_up_question"] == judge.FALLBACK_QUESTION


def test_reasoning_may_mention_the_twelve_month_rule_and_today():
    fine = {**crit("met", "careers", "hiring 12 operations associates"),
            "reasoning": f"Posted within 12 months of {datetime.now(UTC).date()}."}
    signals = [SIGNALS[0], sig("careers", "We are hiring many operations associates now."), *SIGNALS[2:]]
    fine["evidence"][0]["quote"] = "hiring many operations associates"
    assert ground(signals, criteria=criteria(growth=fine))["criteria"]["growth"]["reasoning"] == fine["reasoning"]


@pytest.mark.parametrize("quote", ["hiring 12 operations associates.", '"hiring 12 operations associates..."'])
def test_punctuation_added_around_a_quote_does_not_reject_it(quote):
    assert ground(criteria=criteria(growth=crit("met", "careers", quote)))["criteria"]["growth"]["result"] == "met"


def test_nearly_empty_verdict_gets_a_second_opinion(keys):
    unknown = {"result": "unknown", "reasoning": "?", "evidence": []}
    empty = {**VERDICT, "criteria": dict.fromkeys(judge.CRITERIA, unknown)}

    def handler(req):
        return reply(json.dumps(empty if "openrouter" in req.url.host else VERDICT))
    assert judge.judge(COMPANY, SIGNALS, client(handler))["score"] == 100

    def second_is_down(req):
        return reply(json.dumps(empty)) if "openrouter" in req.url.host else httpx.Response(500)
    assert judge.judge(COMPANY, SIGNALS, client(second_is_down))["score"] == 0


@pytest.mark.parametrize("style", ["%B %d, %Y", "%b %Y", "%B %dth, %Y", "%Y-%m-%d", "%d-%m-%Y", "%m/%d/%Y",
                                   "%d-%b-%Y", "%Y/%m/%d", "%Y-%m-%dT10:00"])
@pytest.mark.parametrize("days,result", [(30, "met"), (800, "unknown")])
def test_old_date_on_any_page_does_not_prove_growth(days, result, style):
    day = (datetime.now(UTC) - timedelta(days=days)).strftime(style)
    signals = [*SIGNALS[:1], sig("careers", f"{day} Acme appoints a new chief executive"), *SIGNALS[2:]]
    out = ground(signals, criteria=criteria(growth=crit("met", "careers", "Acme appoints a new chief executive")))
    assert out["criteria"]["growth"]["result"] == result


def test_company_named_like_a_domain_keeps_its_reasoning():
    def reasoning(text):
        v = copy.deepcopy(VERDICT)
        v["criteria"]["b2b"]["reasoning"] = text
        return judge.ground(judge.Verdict.model_validate(v), SIGNALS, "monday.com")["criteria"]["b2b"]["reasoning"]
    assert reasoning("Monday.com sells to businesses.") == "Monday.com sells to businesses."
    for bad in ("See evil.com now.", "See monday.com.evil.io now.", "See monday.com/login now.", "See x-monday.com"):
        assert reasoning(bad) == "See the quoted evidence."


def test_words_that_start_like_a_month_are_not_dates():
    assert not judge._stale("Marketing 2024 and Junior 2024 roles, maybe 2024, decide 2024", "2025-12-30")
    assert all(judge._stale(f"{day:%B} 2024", "2025-12-30") for day in (datetime(2024, m, 1) for m in range(1, 13)))
