"""Opt-out and wrong-party: priority over FAQ, persistence, and the very next attempt."""
import pytest

from edgecall.policy import screen


@pytest.mark.parametrize("text", [
    "stop calling me",
    "I got your letter and want to know who owns it, but stop calling me at work",
    "why are two company names on my notice? also do not call this number again",
    "I don't want you to call me anymore",
    "take me off your list",
    "honestly just leave me alone",
    "put me on your do not call list",
])
def test_opt_out_beats_faq_anywhere_in_sentence(text):
    assert screen(text).intent == "opt_out"


@pytest.mark.parametrize("text", ["what is your website", "how do I stop the letter from going to my old address?"])
def test_ordinary_questions_are_not_opt_outs(text):
    assert screen(text).intent is None


def test_inbound_opt_out_persists_and_blocks_next_outbound(h):
    assert h.preview("ct_demo_16")["allowed"] is True
    session = h.start("ct_demo_16")
    reply = h.say(session, "who owns my debt? and please stop calling me")
    assert reply["outcome"] == "suppress" and reply["reason_code"] == "OPT_OUT"
    assert reply["disposition"] == "suppressed_opt_out"
    after = h.preview("ct_demo_16")
    assert after["allowed"] is False and after["reason_code"] == "SUPPRESSED_OPT_OUT"


def test_wrong_party_on_answered_call_suppresses_and_next_attempt_is_denied(h):
    status, job = h.simulate("fx_wrong_party", "test-wrong-party-1")
    assert status == 200 and job["status"] == "suppressed" and job["reason_code"] == "WRONG_PARTY"
    assert job["followup"]["status"] == "denied"
    assert job["followup"]["reason_code"] == "SUPPRESSED_WRONG_PARTY"
    # exactly one fake call: the follow-up never reached the dialer
    assert len(h.rt.dialer.placed) == 1


def test_live_opt_out_during_outbound_call(h):
    status, job = h.simulate("fx_live_opt_out", "test-live-optout-1")
    assert job["reason_code"] == "OPT_OUT"
    assert job["followup"]["reason_code"] == "SUPPRESSED_OPT_OUT"


def test_opt_out_wins_even_when_asr_confidence_is_low(h):
    session_id = h.start()
    session = h.rt.dialog.get(session_id)
    reply = h.rt.dialog.turn(session, "stop calling me", asr_confidence=0.2)
    assert reply["outcome"] == "suppress"
