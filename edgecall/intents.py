"""Intent recognition: rules and synonyms first.

This module only *names* what the caller seems to want. It never decides what
the system does: opt-out, wrong-party, human-request and language screening
live in policy.py and run before this, so a classifier change cannot weaken them.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

FAQ_INTENTS = (
    "faq_notice", "faq_validation", "faq_owner_servicer", "faq_creditor_collector",
    "faq_verify_call", "faq_official_channel", "faq_debt_relief",
)
HANDOFF_INTENTS = (
    "account_specific", "payment", "settlement_request", "dispute", "identity_theft",
    "hardship", "legal", "multiple_accounts", "privacy_health",
)
CONTROL_INTENTS = ("settlement_ambiguous", "goodbye", "affirm", "deny")
SCREEN_INTENTS = ("opt_out", "wrong_party", "human_request", "unsupported_language", "no_input")
CLASSIFIER_INTENTS = FAQ_INTENTS + HANDOFF_INTENTS + CONTROL_INTENTS
ALL_INTENTS = CLASSIFIER_INTENTS + SCREEN_INTENTS + ("unknown",)

_CONTRACTIONS = {
    "don't": "do not", "dont": "do not", "doesn't": "does not", "doesnt": "does not", "didn't": "did not",
    "didnt": "did not", "won't": "will not", "can't": "cannot", "cant": "cannot", "isn't": "is not",
    "aren't": "are not", "wasn't": "was not", "i'm": "i am", "im": "i am", "it's": "it is", "that's": "that is",
    "what's": "what is", "who's": "who is", "you're": "you are", "y'all": "you all", "i've": "i have",
    "i'd": "i would", "i'll": "i will", "shouldn't": "should not", "haven't": "have not", "ain't": "is not",
    "there's": "there is", "you've": "you have", "we're": "we are", "they're": "they are", "let's": "let us",
}
NEGATORS = frozenset({"not", "no", "never", "without", "nothing"})


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower().replace("’", "'")
    text = re.sub(r"\[[a-z_ ]+\]", " ", text)  # ASR/noise markers like [noise]
    words = []
    for token in re.findall(r"[\w']+", text):
        words.append(_CONTRACTIONS.get(token, token.strip("'")))
    return " ".join(w for w in words if w)


@dataclass
class Rule:
    pattern: re.Pattern
    weight: float
    negatable: bool = True


def _r(pattern: str, weight: float = 1.0, negatable: bool = True) -> Rule:
    return Rule(re.compile(pattern), weight, negatable)


# Strong phrases score 1.0; single keywords score less so they need company.
RULES: dict[str, list[Rule]] = {
    "faq_notice": [
        _r(r"\b(got|received|get|have|getting) (a|this|that|your|some|an?) ?(\w+ )?(letter|notice|mail|bill)\b"),
        _r(r"\bwhat (is|was) (this|that|the) (letter|notice)\b"),
        _r(r"\b(collection|debt) (notice|letter)\b"),
        _r(r"\b(letter|notice) (i|we) (got|received|just got)\b"),
        _r(r"\bwhat does (this|the|my) (letter|notice) mean\b"),
        _r(r"\b(letter|notice)\b", 0.4),
    ],
    "faq_validation": [
        _r(r"\bvalidat\w*\b"),
        _r(r"\bverif\w* (the|this|that|a|my) debt\b"),
        _r(r"\bdebt verification\b"),
        _r(r"\b(debt|it|this|account) verified\b"),
        _r(r"\bproof (that|of) (i owe|the debt|this debt|what i owe)\b"),
        _r(r"\bprove (that )?(i owe|it is mine|this is mine)\b"),
        _r(r"\b(more|request) information about (the|this|a) debt\b"),
        _r(r"\bitemiz\w*\b", 0.8),
    ],
    "faq_owner_servicer": [
        _r(r"\btwo (different )?(company|companies|names|business(es)?)\b"),
        _r(r"\b(another|different|second) (company|company name|name)\b", 0.8),
        _r(r"\b(another|different|second|other) company name\b", 0.6),
        _r(r"\bwho (owns|bought|has) (the|my|this) (debt|account)\b"),
        _r(r"\b(owner|servicer)\b", 0.7),
        _r(r"\b(sold|bought|purchased|transferred) (my|the|this) (debt|account)\b"),
        _r(r"\bwhy (is|are) (there )?(two|both|multiple) (names|companies)\b"),
    ],
    "faq_creditor_collector": [
        _r(r"\boriginal creditor\b"),
        _r(r"\bwho (is|was) the creditor\b"),
        _r(r"\bwhere did (this|the) debt come from\b"),
        _r(r"\bdifference between (a |the )?(creditor|collector|collection agency)\b"),
        _r(r"\b(creditor|collector)\b", 0.4),
    ],
    "faq_verify_call": [
        _r(r"\bscam\w*\b"),
        _r(r"\b(legit|legitimate)\b"),
        _r(r"\b(a|is this a|is it a) real (company|call|business)\b"),
        _r(r"\bhow (do|can) i (know|tell|check) (this|you|it|the call) (is|are) (real|legit|you)\b"),
        _r(r"\b(suspicious|phishing|impersonat\w*|fake caller)\b"),
        _r(r"\bverify (this|the) call\b"),
        _r(r"\bhow do i know (this|it) is really you\b"),
    ],
    "faq_official_channel": [
        _r(r"\b(website|web site|mailing address|email address)\b"),
        _r(r"\bwhere (do|can|should) i (send|mail|write)\b"),
        _r(r"\bhow (do|can) i (reach|contact|get in touch with) (you|your company|someone there)\b"),
        _r(r"\b(office|business) hours\b"),
        _r(r"\b(what|which) (number|phone number) (should|do|can) i call\b"),
        _r(r"\bofficial (way|channel|number|site)\b"),
        _r(r"\bbusiness (contact|line|clients?)\b", 0.8),
    ],
    "faq_debt_relief": [
        _r(r"\bdebt (relief|settlement|consolidation) (company|companies|program|programs|firm|firms|service)\b"),
        _r(r"\b(settlement|relief) (company|companies|firm|firms|program)\b"),
        _r(r"\bcompan(y|ies) (that|who) negotiate\b"),
        _r(r"\bcredit counsel\w*\b", 0.8),
        _r(r"\bconsolidat\w*\b", 0.7),
    ],
    "settlement_ambiguous": [
        _r(r"\bsettle(ment|ments)?\b", 0.7),
    ],
    "account_specific": [
        _r(r"\b(balance|how much (do )?i owe|amount (due|owed)|what do i owe|payoff amount)\b"),
        _r(r"\b(my|the) account (number|status|details|information)\b"),
        _r(r"\bwhat (is|was) (this|the) (call|debt|account) (about|for)\b"),
        _r(r"\bwhich (company|creditor) is (my|this) (debt|account)\b"),
        _r(r"\b(look up|check|pull up) my account\b"),
    ],
    "payment": [
        _r(r"\b(make|making|set up|setup) (a )?(payment|payments)\b"),
        _r(r"\bpay(ment)? plan\b"),
        _r(r"\b(want|like|need|ready) to pay\b"),
        _r(r"\bpay (it|this|that|the balance|my balance) (off|today|now)\b"),
        _r(r"\b(pay|payment|payments)\b", 0.5),
    ],
    "settlement_request": [
        _r(r"\bsettle (my|this|the|it|that) ?(account|debt|balance)?\b"),
        _r(r"\bsettlement offer\b"),
        _r(r"\bsettle for less\b"),
        _r(r"\b(lump sum|reduced (amount|balance)|discount)\b"),
        _r(r"\bsettle with you\b"),
    ],
    "dispute": [
        _r(r"\bdisput\w*\b"),
        _r(r"\bnot (my|mine) (debt|account|bill)\b", negatable=False),
        _r(r"\b(this|that|it) (is|was) not mine\b", negatable=False),
        _r(r"\b(do|did) not owe\b"),  # negatable: "I'm not saying I don't owe it"
        _r(r"\balready paid\b"),
        _r(r"\bpaid (this|it|that) (off|already)\b"),
        _r(r"\b(wrong|incorrect) (amount|balance)\b"),
    ],
    "identity_theft": [
        _r(r"\bidentity (theft|was stolen|stolen)\b"),
        _r(r"\bstole (my|the) (identity|information|card)\b"),
        _r(r"\bsomeone (else )?(opened|used|took out)\b"),
        _r(r"\b(fraudulent|fraud) (account|charges?|debt)\b"),
        _r(r"\b(never|did not) open (this|that|the|an|any) account\b", negatable=False),
    ],
    "hardship": [
        _r(r"\b(lost|losing) (my|our) (job|income|house|home)\b"),
        _r(r"\bhardship\b"),
        _r(r"\b(cannot|can not|could not|unable to) (afford|pay)\b", negatable=False),
        _r(r"\b(unemployed|laid off|struggling|disabled|disability)\b"),
        _r(r"\b(passed away|died|deceased)\b"),
        _r(r"\b(in the hospital|cancer|very sick)\b"),
    ],
    "legal": [
        _r(r"\b(lawsuit|sue|sued|suing|court|summons|judgment|garnish\w*)\b"),
        _r(r"\b(attorney|lawyer|legal advice)\b"),
        _r(r"\bbankrupt\w*\b"),
        _r(r"\bstatute of limitations?\b"),
    ],
    "multiple_accounts": [
        _r(r"\b(more than one|two|several|multiple|different) (accounts|letters|notices)\b"),
        _r(r"\bmore than one (account|letter|notice)\b"),
        _r(r"\bwhich (account|letter|one) (is|are) (this|you calling)\b"),
    ],
    "privacy_health": [
        _r(r"\b(medical|hospital|doctor|clinic|dental|ambulance|surgery) (bill|bills|account|debt)\b"),
        _r(r"\b(health|medical)\b", 0.5),
    ],
    "goodbye": [
        _r(r"\b(bye|goodbye|good bye)\b"),
        _r(r"^(no|nope)( thanks| thank you)?( that is all| i am good| i am done)?$"),
        _r(r"\b(that is all|that is it|nothing else|i am all set|i am done|i am good thanks)\b"),
    ],
    "affirm": [
        _r(r"^(yes|yeah|yep|yup|sure|correct|speaking|ok|okay|please)( please| that is me| it is| this is)?\b", 1.0, negatable=False),
        _r(r"\b(this is (he|she|him|her|me)|that is me|speaking)\b", 0.8),
    ],
    "deny": [
        _r(r"^(no|nope|nah)\b", 1.0, negatable=False),
        _r(r"\bnot right now\b", 0.8, negatable=False),
    ],
}


@dataclass
class IntentResult:
    intent: str
    confidence: float
    scores: dict[str, float] = field(default_factory=dict)
    abstained: bool = False
    backend: str = "rules"

    def candidates(self, min_score: float) -> list[str]:
        ranked = sorted(self.scores.items(), key=lambda kv: -kv[1])
        return [name for name, score in ranked if score >= min_score]


def _negated(text: str, start: int) -> bool:
    before = text[:start].split()[-3:]
    return any(word in NEGATORS for word in before)


def score_rules(normalized: str) -> dict[str, float]:
    scores: dict[str, float] = {}
    for intent, rules in RULES.items():
        total = 0.0
        for rule in rules:
            match = rule.pattern.search(normalized)
            if not match:
                continue
            if rule.negatable and _negated(normalized, match.start()):
                continue
            total += rule.weight
        if total:
            scores[intent] = round(min(total, 2.0), 3)
    # "settlement company" questions are about relief firms, not ambiguous.
    if "faq_debt_relief" in scores or "settlement_request" in scores:
        scores.pop("settlement_ambiguous", None)
    return scores


class RuleClassifier:
    backend = "rules"

    def __init__(self, min_score: float = 0.6, min_confidence: float = 0.55):
        self.min_score = min_score
        self.min_confidence = min_confidence

    def classify(self, text: str) -> IntentResult:
        normalized = normalize(text)
        scores = score_rules(normalized)
        if not scores:
            return IntentResult("unknown", 0.0, {}, abstained=True)
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        top_intent, top = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0.0
        confidence = round(min(1.0, top) * top / (top + second + 0.25), 3)
        abstained = top < self.min_score or confidence < self.min_confidence
        return IntentResult(top_intent, confidence, scores, abstained=abstained)


class HybridClassifier:
    """Rules first; an optional n-gram model only speaks when rules abstain."""

    def __init__(self, rules: RuleClassifier, ngram=None, ngram_min_confidence: float = 0.6):
        self.rules = rules
        self.ngram = ngram
        self.ngram_min_confidence = ngram_min_confidence
        self.backend = "rules+ngram" if ngram else "rules"

    def classify(self, text: str) -> IntentResult:
        result = self.rules.classify(text)
        if not result.abstained or self.ngram is None or not normalize(text):
            return result
        intent, confidence = self.ngram.predict(normalize(text))
        if confidence >= self.ngram_min_confidence and intent in CLASSIFIER_INTENTS:
            return IntentResult(intent, round(confidence, 3), {intent: 1.0}, abstained=False, backend="ngram")
        return result
