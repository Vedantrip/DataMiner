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

_PATTERN_CACHE: dict[str, re.Pattern] = {}


def _term_pattern(term: str) -> re.Pattern:
    pattern = _PATTERN_CACHE.get(term)
    if pattern is None:
        escaped = re.escape(term.strip()).replace(r"\ ", r"[\s\-]+")
        pattern = re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
        _PATTERN_CACHE[term] = pattern
    return pattern


def classify(text: str, categories: dict | None = None) -> tuple[list[str], dict, dict]:
    """Return (categories sorted by score, hit counts per term, score per category)."""
    if not text:
        return [], {}, {}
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
            scores[name] = round(weight * sum(found.values()), 2)
    ordered = sorted(scores, key=lambda c: (-scores[c], c))
    return ordered, hits, scores
