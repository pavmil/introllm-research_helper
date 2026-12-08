"""Support lookup in the same paper when the selected fragment is incomplete."""

from __future__ import annotations

from collections.abc import Sequence

from research_helper.sources.base import normalize_title

_COMMON = {"which", "their", "these", "through", "results", "models", "model", "paper", "study"}


def supporting_paragraph(
    claim: str, original: Sequence[str], paragraphs: Sequence[str]
) -> tuple[int, str] | None:
    """Find a passage containing substantive claim terms missing from current citations."""
    claim_words = _terms(claim)
    existing = _terms(" ".join(original))
    missing = claim_words - existing
    if not missing:
        return None

    def score(passage: str) -> tuple[int, int]:
        terms = _terms(passage)
        return len(missing & terms), len(claim_words & terms)

    return max(
        ((index, p) for index, p in enumerate(paragraphs) if missing & _terms(p)),
        key=lambda item: score(item[1]),
        default=None,
    )


def _terms(text: str) -> set[str]:
    return {word for word in normalize_title(text).split() if len(word) >= 5} - _COMMON
