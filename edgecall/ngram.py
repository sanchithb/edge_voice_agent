"""Optional word + character n-gram classifier (multinomial naive Bayes).

Train off-device, ship a small JSON artifact, and only consult it when the
rules abstain (see intents.HybridClassifier). Policy never depends on it.
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path

ARTIFACT_VERSION = "ngram-nb.v1"


def features(normalized: str) -> list[str]:
    words = normalized.split()
    feats = [f"w:{w}" for w in words]
    feats += [f"b:{a}_{b}" for a, b in zip(words, words[1:])]
    padded = f" {normalized} "
    feats += [f"c:{padded[i:i + 4]}" for i in range(max(0, len(padded) - 3))]
    return feats


class NgramModel:
    def __init__(self, priors: dict, likelihoods: dict, unknown: dict, labels: list[str], meta: dict):
        self.priors = priors
        self.likelihoods = likelihoods
        self.unknown = unknown
        self.labels = labels
        self.meta = meta

    @classmethod
    def train(cls, rows: list[tuple[str, str]], alpha: float = 0.5, min_count: int = 1, max_features: int = 4000):
        label_counts = Counter(label for _, label in rows)
        feature_counts: dict[str, Counter] = defaultdict(Counter)
        vocab = Counter()
        for text, label in rows:
            feats = features(text)
            feature_counts[label].update(feats)
            vocab.update(feats)
        kept = {f for f, c in vocab.most_common(max_features) if c >= min_count}
        labels = sorted(label_counts)
        total = sum(label_counts.values())
        priors = {label: math.log(label_counts[label] / total) for label in labels}
        likelihoods, unknown = {}, {}
        for label in labels:
            counts = {f: c for f, c in feature_counts[label].items() if f in kept}
            denom = sum(counts.values()) + alpha * (len(kept) + 1)
            likelihoods[label] = {f: round(math.log((c + alpha) / denom), 4) for f, c in counts.items()}
            unknown[label] = round(math.log(alpha / denom), 4)
        meta = {"version": ARTIFACT_VERSION, "examples": len(rows), "features": len(kept), "alpha": alpha}
        return cls(priors, likelihoods, unknown, labels, meta)

    def predict(self, normalized: str) -> tuple[str, float]:
        feats = features(normalized)
        if not feats:
            return "unknown", 0.0
        scores = {}
        for label in self.labels:
            table = self.likelihoods[label]
            fallback = self.unknown[label]
            scores[label] = self.priors[label] + sum(table.get(f, fallback) for f in feats)
        best = max(scores, key=scores.get)
        top = scores[best]
        # Softmax over log scores, tempered by feature count so long inputs aren't overconfident.
        temperature = max(1.0, len(feats) / 8.0)
        norm = sum(math.exp((s - top) / temperature) for s in scores.values())
        return best, 1.0 / norm

    def save(self, path: Path) -> int:
        payload = {"meta": self.meta, "labels": self.labels, "priors": self.priors,
                   "likelihoods": self.likelihoods, "unknown": self.unknown}
        data = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(data, encoding="utf-8")
        return len(data.encode())

    @classmethod
    def load(cls, path: Path) -> "NgramModel":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if raw["meta"].get("version") != ARTIFACT_VERSION:
            raise ValueError("unsupported n-gram artifact version")
        return cls(raw["priors"], raw["likelihoods"], raw["unknown"], raw["labels"], raw["meta"])
