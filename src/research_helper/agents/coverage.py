"""Relevance ordering for a bounded set of evidence targets."""

from __future__ import annotations

from collections.abc import Sequence
from difflib import SequenceMatcher

from research_helper.agents.schemas import CoverageTarget
from research_helper.sources.base import FoundPaper, normalize_title

_MIN_TITLE_SIMILARITY = 0.84


def matches_reference(title: str, reference: str) -> bool:
    """Verify a model's title lead against real metadata."""
    expected = normalize_title(reference)
    if not expected:
        return False
    actual = normalize_title(title)
    if actual == expected:
        return True
    return (
        len(expected.split()) >= 4
        and SequenceMatcher(None, expected, actual, autojunk=False).ratio() >= _MIN_TITLE_SIMILARITY
    )


def rank_for_target(papers: Sequence[FoundPaper], target: CoverageTarget) -> list[FoundPaper]:
    """Prefer a resolved reference and papers matched to this target's method."""
    query = normalize_title(target.query)
    keywords = set(query.split())
    question_words = {word for word in normalize_title(target.question).split() if len(word) > 4}

    reference = normalize_title(target.reference)

    def score(paper: FoundPaper) -> tuple[bool, bool, bool, bool, int, int]:
        title = normalize_title(paper.paper.title)
        title_words = set(title.split())
        abstract = set(normalize_title(paper.abstract).split())
        return (
            title == reference,
            query == normalize_title(paper.paper.title.partition(":")[0]),
            matches_reference(title, target.reference),
            bool(query and f" {query} " in f" {title} "),
            3 * len(keywords & title_words) + len(keywords & abstract),
            len(question_words & abstract),
        )

    return sorted(papers, key=score, reverse=True)


def coverage_shortlist(
    ranked: list[FoundPaper], targets: Sequence[CoverageTarget], limit: int
) -> list[FoundPaper]:
    """Give each target a representative paper and fill remaining places by general rank."""
    selected: dict[str, FoundPaper] = {}
    for target in targets:
        relevant = [
            p
            for p in ranked
            if target.query in p.queries or matches_reference(p.paper.title, target.reference)
        ]
        if relevant:
            best = rank_for_target(relevant, target)[0]
            selected.setdefault(best.paper.paper_id, best)
    return (list(selected.values()) + [p for p in ranked if p.paper.paper_id not in selected])[
        :limit
    ]
