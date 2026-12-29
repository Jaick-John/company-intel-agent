import copy
import json
import time

import httpx
import pytest

from app import judge

COMPANY = {"name": "Acme", "domain": "acme.com"}


def sig(source, text="", ok=True):
    return {"source": source, "ok": ok, "url": "https://x", "text": text, "error": None if ok else "timeout"}


SIGNALS = [
    sig("homepage", "Acme processes 40,000 invoices by hand every month for enterprise clients."),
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


def test_not_fit_without_a_supported_negative_becomes_maybe():
    assert ground(fit_call="not_fit")["fit"] == "maybe"
    out = ground(fit_call="not_fit", criteria=criteria(
        manual_operations=crit("not_met", "homepage", "for enterprise clients")))
    assert out["fit"] == "not_fit"


def test_company_owned_evidence_alone_caps_confidence():
    out = ground(criteria=criteria(ability_to_pay=crit("met", "homepage", "for enterprise clients")))
    assert out["confidence"] == 70


def test_dead_homepage_caps_confidence():
    signals = [sig("homepage", ok=False), *SIGNALS[1:]]
    assert ground(signals)["confidence"] == 40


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
    assert (out["score"], out["fit"]) == (85, "maybe")


def test_changed_call_caps_confidence():
    assert ground(fit_call="not_fit")["confidence"] == 60


@pytest.mark.parametrize("question", ["", "Visit http://evil.example?", "See www.evil.example?"])
def test_unsafe_follow_up_question_is_replaced(question):
    out = ground(follow_up_question=question)["follow_up_question"]
    assert out.endswith("?") and "evil" not in out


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
