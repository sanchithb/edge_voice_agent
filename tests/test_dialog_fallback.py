"""Low confidence: clarify exactly once, then a person (or a safe fallback when the queue is full)."""
from tests.conftest import Harness


def test_clarify_once_then_handoff(h):
    session = h.start()
    first = h.say(session, "um yeah so about the thing")
    assert first["outcome"] == "clarify" and first["reason_code"] == "CLARIFY_LOW_CONFIDENCE"
    second = h.say(session, "hmm")
    assert second["outcome"] == "handoff" and second["reason_code"] == "UNCLEAR_AFTER_CLARIFY"
    assert second["ended"] and second["handoff"]["clarify_count"] == 1


def test_clarify_resolves_to_faq(h):
    session = h.start()
    assert h.say(session, "I have a question")["outcome"] == "clarify"
    answer = h.say(session, "it's about a letter I got from you")
    assert answer["outcome"] == "answer" and answer["intent"] == "faq_notice"


def test_settlement_ambiguity_both_meanings(h):
    session = h.start()
    assert h.say(session, "settlement")["reason_code"] == "CLARIFY_SETTLEMENT_MEANING"
    relief = h.say(session, "I mean the companies that negotiate for you")
    assert relief["intent"] == "faq_debt_relief" and relief["outcome"] == "answer"
    other = h.start()
    h.say(other, "settlement")
    assert h.say(other, "settle my account with you")["reason_code"] == "SETTLEMENT_REQUEST"


def test_low_asr_confidence_triggers_clarify(h):
    session = h.rt.dialog.get(h.start())
    reply = h.rt.dialog.turn(session, "who owns my debt", asr_confidence=0.3)
    assert reply["outcome"] == "clarify" and reply["reason_code"] == "ASR_LOW_CONFIDENCE"


def test_person_on_request_at_any_point(h):
    session = h.start()
    reply = h.say(session, "representative")
    assert reply["outcome"] == "handoff" and reply["reason_code"] == "HUMAN_REQUESTED"


def test_sensitive_request_with_person_request_keeps_the_sensitive_reason(h):
    session = h.start()
    reply = h.say(session, "I want to talk to a person, I think this is identity theft")
    assert reply["reason_code"] == "IDENTITY_THEFT"


def test_silence_reprompts_then_ends(h):
    session = h.start()
    assert h.say(session, "")["reason_code"] == "NO_INPUT_REPROMPT"
    assert h.say(session, " ")["reason_code"] == "NO_INPUT_END"


def test_queue_overflow_gives_safe_fallback():
    harness = Harness(handoff={"agents_available": 1, "max_waiting": 0})
    first, second = harness.start(), harness.start()
    assert harness.say(first, "I want to dispute this")["disposition"] == "handoff_connected"
    overflow = harness.say(second, "I want to dispute this")
    assert overflow["disposition"] == "handoff_overflow_callback"
    assert overflow["templates"] == ["handoff.overflow@2"]
    assert any(r.get("component") == "handoff_queue" and r["outcome"] == "saturated" for r in harness.sink.records)
    harness.clock.advance(3600)
    third = harness.start()
    assert harness.say(third, "representative")["disposition"] == "handoff_connected"
    assert any(r.get("component") == "handoff_queue" and r["outcome"] == "recovered" for r in harness.sink.records)
    harness.rt.close()


def test_unsupported_language_hands_off(h):
    reply = h.say(h.start(), "hola necesito ayuda con mi cuenta")
    assert reply["reason_code"] == "UNSUPPORTED_LANGUAGE"
