"""Policy: what the system is allowed to do. Kept apart from intent recognition.

Two halves:
  * inbound  - safety screen (opt-out, wrong party, person request, language)
               then the intent -> action table, clarify-once, and handoff choice.
  * outbound - every check a synthetic call must pass before (and again at)
               dispatch to the fake dialer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from edgecall.intents import FAQ_INTENTS, HANDOFF_INTENTS, IntentResult, normalize
from edgecall.reasons import SENSITIVITY_RANK

# ---------------------------------------------------------------- screen ----
# Opt-out wins over everything, wherever it appears in the sentence. Erring
# toward suppression costs a callback; erring the other way costs trust.
OPT_OUT_PATTERNS = [re.compile(p) for p in (
    r"\bstop (calling|contacting|texting|phoning|the calls|these calls|all calls|bothering)\b",
    r"\b(quit|cease) (calling|contacting)\b",
    r"\b(do not|never) (call|contact|phone|ring)( me| this number| here| us| again)?\b",
    r"\bnot want (you|anyone|any more|anymore|any further|you all)? ?(to )?(call|calls|contact|calling)\b",
    r"\bno (more|further) (calls|contact|phone calls|calling)\b",
    r"\b(take|remove|delete) (me|my number|this number|my name)( off| from)\b",
    r"\b(put|add) (me|my number|this number) on (your|the) do not call\b",
    r"\bdo not call list\b",
    r"\bleave me alone\b",
    r"\b(opt|opting) out\b",
    r"\bunsubscribe\b",
    r"\bcease (all )?(communication|contact)\b",
    r"\bnever (call|contact) (me|here|this number) again\b",
)]

WRONG_PARTY_PATTERNS = [re.compile(p) for p in (
    r"\bwrong (number|person|house)\b",
    r"\byou (have|got) the wrong\b",
    r"\b(no one|nobody|no body|noone) (here )?(by|with|named) that name\b",
    r"\bno one (here )?by that name\b",
    r"\bnot the (right )?person you\b",
    r"\b(he|she|they) (does|do) not live here\b",
    r"\bdoes not live here\b",
    r"\b(i do not|never heard of|do not) know (that person|who that is|anyone by that name|him|her|them)\b",
    r"\b(this|that) is not (his|her|their) (number|phone)\b",
    r"\bi am not (him|her|that person|who you are looking for)\b",
)]

HUMAN_PATTERNS = [re.compile(p) for p in (
    r"\b(representative|operator|agent|real person|live person|human|somebody real)\b",
    r"\b(talk|speak) (to|with) (a |an |some )?(person|someone|somebody|man|woman|rep)\b",
    r"\b(transfer|connect) me\b",
)]

# Small cue list for languages the demo cannot serve. Real deployments would
# route by IVR language choice; this only catches the obvious cases.
NON_ENGLISH_CUES = frozenset({
    "hola", "habla", "hablo", "español", "espanol", "necesito", "ayuda", "por", "favor", "cuenta", "quiero",
    "hablar", "usted", "gracias", "bonjour", "parlez", "français", "francais", "merci", "aidez",
    "obrigado", "você", "xin", "chào", "你好", "請", "说", "中文",
})
LANGUAGE_REQUEST = re.compile(r"\b(in|speak|speaks|speaking|habla|hablas) (spanish|español|espanol|french|chinese|vietnamese|portuguese|russian)\b"
                              r"|\b(spanish|español|espanol|french|chinese|vietnamese) (please|speaker|por favor)\b")


@dataclass
class Screen:
    intent: str | None = None  # opt_out | wrong_party | unsupported_language | no_input
    human_requested: bool = False


def screen(text: str) -> Screen:
    normalized = normalize(text)
    if not normalized:
        return Screen("no_input")
    if any(p.search(normalized) for p in OPT_OUT_PATTERNS):
        return Screen("opt_out")
    if any(p.search(normalized) for p in WRONG_PARTY_PATTERNS):
        return Screen("wrong_party")
    tokens = normalized.split()
    cue_hits = sum(1 for token in tokens if token in NON_ENGLISH_CUES)
    if LANGUAGE_REQUEST.search(normalized) or (cue_hits >= 2 and cue_hits >= len(tokens) / 3) or (
            len(tokens) <= 2 and cue_hits == len(tokens)):
        return Screen("unsupported_language")
    human = False
    for pattern in HUMAN_PATTERNS:
        match = pattern.search(normalized)
        if match and not any(w in ("not", "no", "never") for w in normalized[:match.start()].split()[-3:]):
            human = True
    return Screen(None, human_requested=human)


# ------------------------------------------------------------ inbound -------
FAQ_TEMPLATES = {
    "faq_notice": "faq.notice_explained",
    "faq_validation": "faq.validation",
    "faq_owner_servicer": "faq.owner_vs_servicer",
    "faq_creditor_collector": "faq.creditor_vs_collector",
    "faq_verify_call": "faq.verify_call",
    "faq_official_channel": "faq.official_channel",
    "faq_debt_relief": "faq.debt_relief_info",
}
HANDOFF_TABLE = {
    "account_specific": ("ACCOUNT_SPECIFIC", "handoff.account"),
    "payment": ("PAYMENT_REQUEST", "handoff.account"),
    "settlement_request": ("SETTLEMENT_REQUEST", "handoff.account"),
    "dispute": ("DISPUTE", "handoff.dispute"),
    "identity_theft": ("IDENTITY_THEFT", "handoff.identity_theft"),
    "hardship": ("HARDSHIP", "handoff.hardship"),
    "legal": ("LEGAL_QUESTION", "handoff.legal"),
    "multiple_accounts": ("MULTIPLE_ACCOUNTS", "handoff.multiple_accounts"),
    "privacy_health": ("PRIVACY_HEALTH", "handoff.privacy"),
    "human_request": ("HUMAN_REQUESTED", "handoff.general"),
    "unsupported_language": ("UNSUPPORTED_LANGUAGE", "handoff.language"),
    "unclear": ("UNCLEAR_AFTER_CLARIFY", "handoff.general"),
    "right_party": ("RIGHT_PARTY_TRANSFER", "handoff.general"),
}


@dataclass
class Decision:
    action: str            # answer | clarify | reprompt | handoff | suppress | end
    reason_code: str
    template_id: str
    intent: str
    next_state: str = "listening"
    follow_up: str | None = None   # template appended after an answer


SETTLEMENT_WITH_US = re.compile(r"\b(with you|my account|settle (it|my|this|the)|the first|first one|my debt|pay less|an account)\b")
SETTLEMENT_COMPANIES = re.compile(r"\b(compan|second|other|those|firms?|negotiat|relief|program)")


def _handoff(intent: str) -> Decision:
    reason, template = HANDOFF_TABLE[intent]
    return Decision("handoff", reason, template, intent, next_state="ended")


def decide_inbound(text: str, state: str, clarify_count: int, no_input_count: int,
                   result: IntentResult, scr: Screen, min_score: float,
                   asr_low_confidence: bool = False) -> Decision:
    """Pure function: same inputs, same decision. Easy to test and to log."""
    # 1. Silence.
    if scr.intent == "no_input":
        if no_input_count == 0:
            return Decision("reprompt", "NO_INPUT_REPROMPT", "reprompt.no_input", "no_input", next_state=state)
        return Decision("end", "NO_INPUT_END", "end.no_input", "no_input", next_state="ended")
    # 2. Safety screen beats everything else, including low ASR confidence.
    if scr.intent == "opt_out":
        return Decision("suppress", "OPT_OUT", "suppress.opt_out", "opt_out", next_state="ended")
    if scr.intent == "wrong_party":
        return Decision("suppress", "WRONG_PARTY", "suppress.wrong_party", "wrong_party", next_state="ended")
    if scr.intent == "unsupported_language":
        return _handoff("unsupported_language")

    candidates = [] if asr_low_confidence else result.candidates(min_score)
    normalized = normalize(text)

    # 3. States that expect a specific kind of answer.
    if state == "outbound_confirm":
        if "affirm" in candidates[:1] and not scr.human_requested:
            return Decision("answer", "OK", "outbound.offer_person", "affirm", next_state="outbound_offer")
        if "deny" in candidates[:1]:
            # "No" to "is this the person we're trying to reach" -> treat as wrong party.
            return Decision("suppress", "WRONG_PARTY", "suppress.wrong_party", "wrong_party", next_state="ended")
        if scr.human_requested or "affirm" in candidates:
            return Decision("answer", "OK", "outbound.offer_person", "affirm", next_state="outbound_offer")
        if clarify_count == 0:
            return Decision("clarify", "CLARIFY_LOW_CONFIDENCE", "clarify.outbound_confirm", "unknown",
                            next_state="outbound_confirm")
        return Decision("end", "UNCLEAR_AFTER_CLARIFY", "end.callback_offered", "unknown", next_state="ended")
    if state == "outbound_offer":
        if scr.human_requested or (candidates and candidates[0] == "affirm"):
            return _handoff("right_party")
        if candidates and candidates[0] in ("deny", "goodbye"):
            return Decision("end", "RIGHT_PARTY_DECLINED", "end.callback_offered", "deny", next_state="ended")
        handoff_candidates = [c for c in candidates if c in HANDOFF_INTENTS]
        if handoff_candidates:
            return _handoff(min(handoff_candidates, key=lambda c: SENSITIVITY_RANK[HANDOFF_TABLE[c][0]]))
        return _handoff("right_party")
    if state == "clarifying_settlement":
        if SETTLEMENT_COMPANIES.search(normalized) and not SETTLEMENT_WITH_US.search(normalized):
            return Decision("answer", "FAQ_ANSWERED", FAQ_TEMPLATES["faq_debt_relief"], "faq_debt_relief",
                            follow_up="prompt.anything_else")
        if SETTLEMENT_WITH_US.search(normalized) or {"settlement_request", "payment", "affirm"} & set(candidates):
            return _handoff("settlement_request")

    # 4. General listening.
    handoff_candidates = [c for c in candidates if c in HANDOFF_INTENTS]
    if handoff_candidates:
        chosen = min(handoff_candidates, key=lambda c: SENSITIVITY_RANK[HANDOFF_TABLE[c][0]])
        return _handoff(chosen)
    if scr.human_requested:
        return _handoff("human_request")
    faq_candidates = [c for c in candidates if c in FAQ_INTENTS]
    top = candidates[0] if candidates else None
    if top == "goodbye" or (top == "deny" and not faq_candidates):
        return Decision("end", "CALLER_GOODBYE", "end.goodbye", "goodbye", next_state="ended")
    if top == "affirm" and not faq_candidates:
        return Decision("reprompt", "OK", "prompt.go_ahead", "affirm", next_state="listening")
    if top == "settlement_ambiguous" and not faq_candidates:
        if clarify_count == 0:
            return Decision("clarify", "CLARIFY_SETTLEMENT_MEANING", "clarify.settlement", "settlement_ambiguous",
                            next_state="clarifying_settlement")
        return _handoff("unclear")
    if not result.abstained and not asr_low_confidence and top in FAQ_INTENTS and len(faq_candidates) == 1:
        return Decision("answer", "FAQ_ANSWERED", FAQ_TEMPLATES[top], top, follow_up="prompt.anything_else")
    # 5. Low confidence or two FAQ answers competing: clarify once, then a person.
    if clarify_count == 0:
        if asr_low_confidence:
            reason = "ASR_LOW_CONFIDENCE"
        elif len(faq_candidates) > 1:
            reason = "CLARIFY_AMBIGUOUS"
        else:
            reason = "CLARIFY_LOW_CONFIDENCE"
        return Decision("clarify", reason, "clarify.generic", result.intent if not result.abstained else "unknown",
                        next_state="clarifying")
    return _handoff("unclear")


# ------------------------------------------------------------ outbound ------
@dataclass
class OutboundDecision:
    allowed: bool
    reason_code: str
    reason_codes: list[str] = field(default_factory=list)
    local_time: datetime | None = None
    check_point: str = "preview"


def _tz(name: str | None):
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def evaluate_outbound(*, contact: dict | None, debt_ref: str | None, at: datetime, store, config,
                      check_point: str = "preview", exclude_job: str | None = None) -> OutboundDecision:
    """All reasons are collected; the first one is the primary reason code."""
    cfg = config.outbound
    reasons: list[str] = []
    if store.kill_switch_engaged():
        reasons.append("KILL_SWITCH")
    if contact is None:
        reasons.append("UNKNOWN_CONTACT")
        return OutboundDecision(False, reasons[0], reasons, None, check_point)
    debt_ref = debt_ref or contact["debt_ref"]
    suppression = store.active_suppression(contact["contact_id"], contact["channel_ref"])
    if suppression:
        reasons.append("SUPPRESSED_OPT_OUT" if suppression == "OPT_OUT" else "SUPPRESSED_WRONG_PARTY")
    if contact["consent"] == "revoked":
        reasons.append("CONSENT_REVOKED")
    elif contact["consent"] != "granted":
        reasons.append("CONSENT_MISSING")
    tz = _tz(contact.get("timezone"))
    local = None
    if tz is None:
        reasons.append("TZ_UNKNOWN")
    else:
        local = at.astimezone(tz)
        if local.date().isoformat() in cfg.holiday_holds:
            reasons.append("HOLIDAY_HOLD")
        start, end = cfg.window()
        if not (start <= local.time().replace(tzinfo=None) < end):
            reasons.append("OUTSIDE_CONTACT_HOURS")
    since = at - timedelta(days=7)
    if store.count_attempts(contact["contact_id"], debt_ref, since, at) >= cfg.max_attempts_per_7_days:
        reasons.append("FREQUENCY_LIMIT")
    if store.has_conversation(contact["contact_id"], debt_ref, at - timedelta(days=cfg.recent_conversation_days), at):
        reasons.append("RECENT_CONVERSATION")
    if store.recent_job(contact["contact_id"], debt_ref, at - timedelta(minutes=cfg.duplicate_window_minutes), at,
                        exclude_job=exclude_job):
        reasons.append("DUPLICATE_REQUEST")
    if reasons:
        return OutboundDecision(False, reasons[0], reasons, local, check_point)
    return OutboundDecision(True, "ALLOWED", ["ALLOWED"], local, check_point)
