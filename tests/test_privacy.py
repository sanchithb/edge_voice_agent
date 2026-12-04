"""Third-party privacy: generic wrong-party/voicemail language, no account data, no sensitive asks."""
import re

from edgecall.templates import TemplateStore

DEBT_WORDS = re.compile(r"\b(debt|collect\w*|balance|owe|account|payment|recovery|creditor)\b", re.I)
SENSITIVE_ASK = re.compile(r"\b(social security|ssn|card number|bank|routing|account number|date of birth)\b", re.I)


def test_wrong_party_and_outbound_greeting_reveal_nothing_about_a_debt():
    store = TemplateStore()
    for template_id in ("suppress.wrong_party", "greeting.outbound", "outbound.offer_person",
                        "clarify.outbound_confirm", "end.callback_offered"):
        assert not DEBT_WORDS.search(store.get(template_id).text), template_id


def test_no_template_asks_for_ssn_card_or_bank_details():
    for template in TemplateStore().all():
        for match in SENSITIVE_ASK.finditer(template.text):
            # Mentions are allowed only as "never ask" / "don't share" warnings.
            window = template.text[max(0, match.start() - 60):match.start()].lower()
            assert any(w in window for w in ("never ask", "don't", "never")), (template.template_id, match.group())


def test_inbound_greeting_discloses_automation():
    assert "automated assistant" in TemplateStore().get("greeting.inbound").text
    assert "automated assistant" in TemplateStore().get("greeting.outbound").text


def test_every_template_is_versioned_and_sourced():
    store = TemplateStore()
    for template in store.all():
        assert template.version and template.sources
        assert all(source in store.sources for source in template.sources)


def test_no_on_the_line_says_wrong_party_and_never_reaches_disclosure(h):
    status, job = h.simulate("fx_wrong_party", "privacy-wrong-1")
    templates = [t for turn in job["turns"] for t in turn["bot"]]
    assert templates == ["greeting.outbound@2", "suppress.wrong_party@2"]


def test_voicemail_is_never_left(h):
    status, job = h.simulate("fx_voicemail", "privacy-vm-1")
    assert job["reason_code"] == "VOICEMAIL_NO_MESSAGE" and job["voicemail_left"] is False
    assert "turns" not in job


def test_account_questions_never_get_an_answer(h):
    for text in ("what's my balance", "how much do I owe", "is this about my hospital bill"):
        reply = h.say(h.start(), text)
        assert reply["outcome"] == "handoff", text
