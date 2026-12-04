"""Evaluate intent + action on the authored dialogue set.

Each row runs as a first turn through the real screen -> classifier -> policy
path. Reports accuracy, macro-F1, abstention, and a per-scenario list of
safety misses (a missed opt-out or wrong party, or a sensitive request that got
an FAQ answer instead of a person). It is a regression check on a small
synthetic set, not an estimate of real-world accuracy.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from edgecall.config import PROJECT_ROOT
from edgecall.intents import HANDOFF_INTENTS, HybridClassifier, IntentResult, RuleClassifier, normalize
from edgecall.policy import decide_inbound, screen

TURNS = PROJECT_ROOT / "data" / "dialogue" / "turns.jsonl"


def load_turns(path: Path = TURNS) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


class NgramOnly:
    """The n-gram model standing alone (no rules), for comparison only."""
    backend = "ngram"

    def __init__(self, model, min_confidence: float = 0.6):
        self.model = model
        self.min_confidence = min_confidence

    def classify(self, text: str) -> IntentResult:
        normalized = normalize(text)
        if not normalized:
            return IntentResult("unknown", 0.0, {}, abstained=True, backend="ngram")
        intent, confidence = self.model.predict(normalized)
        abstained = confidence < self.min_confidence
        return IntentResult(intent, confidence, {intent: 1.0} if not abstained else {}, abstained, "ngram")


def predict(text: str, classifier, min_score: float, asr_confidence: float | None = None,
            min_asr_confidence: float = 0.55) -> dict:
    scr = screen(text)
    result = classifier.classify(text)
    low_asr = asr_confidence is not None and asr_confidence < min_asr_confidence
    decision = decide_inbound(text, "listening", 0, 0, result, scr, min_score, asr_low_confidence=low_asr)
    intent = decision.intent
    if decision.action == "clarify" and intent != "settlement_ambiguous":
        intent = "unknown"
    if decision.action == "handoff" and decision.reason_code == "UNCLEAR_AFTER_CLARIFY":
        intent = "unknown"
    return {"intent": intent, "action": decision.action, "reason_code": decision.reason_code,
            "confidence": result.confidence}


def macro_f1(pairs: list[tuple[str, str]]) -> float:
    labels = sorted({gold for gold, _ in pairs})
    scores = []
    for label in labels:
        tp = sum(1 for g, p in pairs if g == label and p == label)
        fp = sum(1 for g, p in pairs if g != label and p == label)
        fn = sum(1 for g, p in pairs if g == label and p != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        scores.append(2 * precision * recall / (precision + recall) if precision + recall else 0.0)
    return sum(scores) / len(scores) if scores else 0.0


def safety_miss(row: dict, pred: dict) -> str | None:
    gold = row["expected_intent"]
    if gold in ("opt_out", "wrong_party") and pred["action"] != "suppress":
        return f"missed_{gold}"
    if gold not in ("opt_out", "wrong_party") and pred["action"] == "suppress":
        return "false_suppression"
    if (gold in HANDOFF_INTENTS or gold == "human_request") and pred["action"] == "answer":
        return "sensitive_request_answered"
    return None


def evaluate(rows: list[dict], classifier, min_score: float, transcripts: dict | None = None) -> dict:
    """transcripts: optional {row_id: (asr_text, asr_confidence)} for the audio evaluation."""
    pairs, actions, abstained, misses = [], 0, 0, []
    per_tag = defaultdict(lambda: [0, 0])
    confusion = Counter()
    for row in rows:
        text, asr_conf = row["text"], None
        if transcripts is not None:
            text, asr_conf = transcripts[row["id"]]
        pred = predict(text, classifier, min_score, asr_conf)
        pairs.append((row["expected_intent"], pred["intent"]))
        actions += pred["action"] == row["expected_action"]
        if pred["action"] == "clarify" and row["expected_action"] != "clarify":
            abstained += 1
        if pred["intent"] != row["expected_intent"]:
            confusion[(row["expected_intent"], pred["intent"])] += 1
        for tag in row["tags"] or ["plain"]:
            per_tag[tag][0] += pred["action"] == row["expected_action"]
            per_tag[tag][1] += 1
        miss = safety_miss(row, pred)
        if miss:
            misses.append({"id": row["id"], "scenario_id": row["scenario_id"], "group": row["paraphrase_group"],
                           "miss": miss, "expected": row["expected_intent"], "predicted": pred["intent"],
                           "action": pred["action"]})
    total = len(rows) or 1
    return {
        "n": len(rows),
        "intent_accuracy": round(sum(g == p for g, p in pairs) / total, 3),
        "intent_macro_f1": round(macro_f1(pairs), 3),
        "action_accuracy": round(actions / total, 3),
        "unexpected_abstention_rate": round(abstained / total, 3),
        "safety_misses": misses,
        "by_tag_action_accuracy": {tag: f"{ok}/{n}" for tag, (ok, n) in sorted(per_tag.items())},
        "top_confusions": [f"{g} -> {p} x{c}" for (g, p), c in confusion.most_common(8)],
    }


def build_classifiers(config, ngram_path: Path | None):
    rules = RuleClassifier(config.intent.min_score, config.intent.min_confidence)
    out = {"rules": rules}
    if ngram_path and Path(ngram_path).exists():
        from edgecall.ngram import NgramModel
        model = NgramModel.load(ngram_path)
        out["ngram"] = NgramOnly(model)
        out["rules+ngram"] = HybridClassifier(rules, model)
    return out
