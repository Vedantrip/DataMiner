from __future__ import annotations

import re

DEFAULT_KEYWORDS: dict[str, dict] = {
    "agentic_ai": {
        "weight": 1.0,
        "terms": [
            "agentic ai", "ai agent", "autonomous agent", "multi-agent",
            "agentic", "tool use", "agent autonomy",
        ],
    },
    "cybersecurity": {
        "weight": 1.0,
        "terms": [
            "cybersecurity", "cyber security", "cyber attack", "cyber incident",
            "information security", "ransomware", "malware", "vulnerability",
            "critical information infrastructure", "cert-in", "nciipc",
        ],
    },
    "defence_ai": {
        "weight": 1.0,
        "terms": [
            "artificial intelligence", "machine learning", "ai in defence",
            "defence ai", "defense ai", "autonomous systems", "drdo",
            "indian army", "armed forces", "defence cyber", "military ai",
        ],
    },
    "policy_governance": {
        "weight": 0.8,
        "terms": [
            "guidelines", "framework", "policy", "audit", "governance",
            "risk management", "standard", "compliance", "preparedness",
        ],
    },
    "supply_chain": {
        "weight": 1.0,
        "terms": [
            "supply chain", "vendor", "procurement", "supplier",
            "indigenisation", "srijan", "defence industry",
        ],
    },
}

# Scores are hits per 1,000 words. A short text uses this word count as its
# base, so a few hits in a small page do not give a very large score.
MIN_WORDS_FOR_RATE = 1000

_PATTERN_CACHE: dict[str, re.Pattern] = {}


def _term_pattern(term: str) -> re.Pattern:
    pattern = _PATTERN_CACHE.get(term)
    if pattern is None:
        escaped = re.escape(term.strip()).replace(r"\ ", r"[\s\-]+")
        pattern = re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
        _PATTERN_CACHE[term] = pattern
    return pattern


def classify(text: str, categories: dict | None = None) -> tuple[list[str], dict, dict]:
    """Return (categories sorted by score, hit counts per term, score per category).

    The score is the weighted keyword hits per 1,000 words. A long report does
    not rank high just because it is long.
    """
    if not text:
        return [], {}, {}
    basis = max(len(text.split()), MIN_WORDS_FOR_RATE)
    specs = categories or DEFAULT_KEYWORDS
    hits: dict[str, dict[str, int]] = {}
    scores: dict[str, float] = {}
    for name, spec in specs.items():
        if isinstance(spec, dict):
            terms = spec.get("terms", [])
            weight = float(spec.get("weight", 1.0))
        else:
            terms = list(spec)
            weight = 1.0
        found = {}
        for term in terms:
            count = len(_term_pattern(term).findall(text))
            if count:
                found[term] = count
        if found:
            hits[name] = found
            scores[name] = round(weight * 1000.0 * sum(found.values()) / basis, 2)
    ordered = sorted(scores, key=lambda c: (-scores[c], c))
    return ordered, hits, scores
