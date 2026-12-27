"""Suggest sentences that look like evidence, for the review screen.

The review screen is where a human reads a document and codes a quote. Reading
every page of 537 documents is the slow part. This module pulls the sentences
that carry the most keyword hits and shows them as clickable suggestions, each
with its page number. The human still decides what to code; nothing is saved
without a click.
"""

from __future__ import annotations

import re

from . import verify
from .classify import _term_pattern

# A sentence that is too short or too long is rarely a good quote.
_MIN_CHARS = 30
_MAX_CHARS = 420
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def _terms_for(categories: dict | None) -> list[tuple[str, float]]:
    """Flatten the keyword file into (term, weight) pairs."""
    if not categories:
        from .classify import DEFAULT_KEYWORDS

        categories = DEFAULT_KEYWORDS
    pairs: list[tuple[str, float]] = []
    for spec in categories.values():
        if isinstance(spec, dict):
            terms = spec.get("terms", [])
            weight = float(spec.get("weight", 1.0))
        else:
            terms = list(spec)
            weight = 1.0
        for term in terms:
            pairs.append((str(term).strip(), weight))
    return pairs


def _clean(sentence: str) -> str:
    return " ".join(sentence.split())


def candidate_quotes(
    text: str,
    categories: dict | None = None,
    limit: int = 8,
    already_coded: set[str] | None = None,
) -> list[dict]:
    """Return the best sentences to code, each with a page number.

    Each item has keys: page_number, quote, score, terms. ``score`` is the
    sum of keyword weights found in the sentence. ``terms`` lists the matched
    terms. Sentences already coded (matched by normalised text) are skipped.
    """
    if not (text or "").strip():
        return []
    terms = _terms_for(categories)
    patterns = [(term, weight, _term_pattern(term)) for term, weight in terms]
    coded = already_coded or set()

    scored: list[dict] = []
    seen: set[str] = set()
    for page_number, body in verify.pages_of(text):
        for raw in _SENTENCE_RE.split(body or ""):
            sentence = _clean(raw)
            if len(sentence) < _MIN_CHARS or len(sentence) > _MAX_CHARS:
                continue
            key = verify.normalise(sentence)
            if key in seen:
                continue
            seen.add(key)
            if key in coded:
                continue
            matched: list[str] = []
            score = 0.0
            for term, weight, pattern in patterns:
                count = len(pattern.findall(sentence))
                if count:
                    matched.append(term)
                    score += weight * count
            if score <= 0:
                continue
            scored.append({
                "page_number": page_number,
                "quote": sentence,
                "score": round(score, 2),
                "terms": matched,
            })

    scored.sort(key=lambda item: (-item["score"], -len(item["quote"])))
    return scored[: max(1, int(limit))]