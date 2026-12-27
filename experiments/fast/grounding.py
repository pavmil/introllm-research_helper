"""Small deterministic filters for the local review, without additional inference."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from functools import lru_cache

from research_helper.agents.coverage import coverage_shortlist
from research_helper.agents.schemas import CoverageTarget
from research_helper.providers.base import EvidenceSpan
from research_helper.sources.base import FoundPaper, normalize_title

# Short forms must match whole tokens. Preserve distinctions like A1 vs A10 and X vs X++.
_DASHES = str.maketrans("‐‑‒–—−", "------")
_STOP = frozenset(
    [
        "the",
        "and",
        "for",
        "what",
        "which",
        "how",
        "from",
        "with",
        "without",
        "does",
        "did",
        "have",
        "results",
        "method",
        "methods",
        "model",
        "models",
        "their",
        "between",
        "each",
        "this",
        "that",
        "these",
        "those",
        "about",
        "using",
        "can",
        "are",
        "was",
        "were",
        "compare",
        "comparison",
        "compared",
        "different",
        "when",
        "than",
        "into",
        "across",
        "study",
        "paper",
        "based",
    ]
)
_RESULT = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|×|x\b)|\b(?:improv\w*|outperform\w*|achiev\w*|"
    r"introduce|propose|demonstrate|show|find|reduce\w*|gain\w*|observ\w*)\b",
    re.I,
)
_NUMBER = re.compile(r"(?<!\w)\d+(?:[.,]\d+)*%?")
# Only collapse high-overlap restatements from one source with matching polarity and values.
_DUPLICATE_OVERLAP = 0.85


def _clean(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_DASHES).casefold()


@lru_cache(maxsize=256)
def _name_pattern(name: str) -> re.Pattern[str]:
    parts = re.split(r"[\s_-]+", _clean(name))
    body = r"[\s_-]*".join(re.escape(part) for part in parts)
    return re.compile(r"(?<![\w+])(?<!\w-)" + body + r"(?![\w+]|-\w)")


def mentions(text: str, names: Sequence[str]) -> list[str]:
    """Match complete names, including minor hyphen and spacing variations."""
    clean = _clean(text)
    return [n for n in names if _name_pattern(n).search(clean)]


def subjects(question: str, planned: list[str]) -> list[str]:
    """Allow only names actually supplied by the user, never inferred comparison partners."""
    names: dict[str, str] = {}
    for value in planned:
        word = value.strip()
        key = normalize_title(word)
        if len(key) >= 2 and key not in _STOP and mentions(question, [word]):
            names.setdefault(key, word)
    if not names:
        # Fallback for mixed-case model identifiers missed by the planner.
        for token in re.findall(r"(?<![\w-])[A-Za-z][A-Za-z0-9+_-]*", question):
            if re.search(r"[a-z][A-Z]", token) or re.search(
                r"[A-Z]{2,}-[A-Za-z]|[A-Z][a-z]+-[A-Z]", token
            ):
                names.setdefault(token.casefold(), token)
    return list(names.values())[:3]


def searches(names: list[str], queries: list[str]) -> list[str]:
    """Give each named subject a separate search within the existing three-query limit."""
    if not names:
        return queries
    dedicated = []
    for name in names:
        # Very short abbreviations need context. arXiv ignores terms shorter than 3.
        candidates = [q for q in queries if mentions(q, names) == [name]]
        if len(name) < 4 and candidates:
            dedicated.append(min(candidates, key=len))
        else:
            dedicated.append(name)
    distinct = [q for q in queries if len(mentions(q, names)) < 2]
    return list(dict.fromkeys(dedicated + distinct))[:3]


def terms(text: str) -> set[str]:
    """Return content words for ranking, including Cyrillic and numbers."""
    return {w for w in re.findall(r"\w+", _clean(text)) if len(w) > 2 and w not in _STOP}


def shortlist(
    papers: list[FoundPaper], targets: list[CoverageTarget], names: list[str], limit: int
) -> list[FoundPaper]:
    """Reserve places for distinct named subjects and prefer original studies."""
    usable = [p for p in papers if not p.paper.is_retracted and p.abstract.strip()]
    if not names:
        return coverage_shortlist(usable, targets, limit)
    topic = terms(" ".join(t.query for t in targets))
    chosen: dict[str, FoundPaper] = {}
    for name in names:
        matches = [p for p in usable if mentions(p.paper.title + " " + p.abstract, [name])]
        if matches:
            best = max(
                matches,
                key=lambda p: (
                    bool(mentions(p.paper.title.partition(":")[0], [name])),
                    bool(mentions(p.paper.title, [name])),
                    bool(mentions(p.abstract[:500], [name])),
                    len(topic & terms(p.paper.title)),
                    len(topic & terms(p.abstract)),
                ),
            )
            chosen[best.paper.paper_id] = best
    ranked = sorted(
        usable,
        key=lambda p: (
            len(mentions(p.paper.title, names)),
            len(mentions(p.abstract, names)),
            len(topic & terms(p.paper.title)),
            len(topic & terms(p.abstract)),
        ),
        reverse=True,
    )
    for row in ranked:
        chosen.setdefault(row.paper.paper_id, row)
    return list(chosen.values())[:limit]


def relevant_papers(
    papers: list[FoundPaper], targets: list[CoverageTarget], names: list[str]
) -> list[FoundPaper]:
    """Filter evidence by the specific active aspects, preserving independent general topics."""
    if not names:
        return papers
    labels = [t.heading + " " + t.query for t in targets]
    active = mentions(" ".join(labels), names) or names
    general = {w for label in labels if not mentions(label, names) for w in terms(label)}
    result = []
    for row in papers:
        source = row.paper.title + " " + row.abstract
        if mentions(source, active) or general.intersection(terms(source)):
            result.append(row)
    return result


def ranked_spans(
    spans: list[EvidenceSpan], topic: set[str], names: list[str], used: set[str]
) -> list[EvidenceSpan]:
    """Prioritize method and result sentences over introductory boilerplate."""

    def score(e: EvidenceSpan) -> tuple[bool, int]:
        text = e.span.text
        return (
            e.span_id not in used,
            len(terms(text) & topic) + 2 * len(mentions(text, names)) + bool(_RESULT.search(text)),
        )

    return sorted(spans, key=score, reverse=True)


def attributable(
    text: str, heading: str, names: list[str], title: str, fragments: Sequence[str]
) -> bool:
    """Reject unsupported named attributions before either verifier call."""
    cited = " ".join(fragments)
    evidence = set(mentions(cited + " " + title, names))
    named = set(mentions(text, names))
    target = set(mentions(heading, names))
    if not named <= evidence:
        return False
    if target and not target.intersection(named or evidence):
        return False
    if names and not evidence:
        # General aspects may be independent of another aspect's named system.
        return bool(terms(heading).intersection(terms(cited + " " + title)))
    # Metadata alone cannot justify a cross-model comparison.
    return len(named) <= 1 or named <= set(mentions(cited, names))


def clean_finding(text: str, headings: Sequence[str]) -> str:
    """Remove section numbering and exclude non-answers from the evidence ledger."""
    text = re.sub(r"^\s*(?:\d+[):]\s*|\d+\.\s+|[-*]\s+)", "", text).strip()
    if len(text) < 10 or re.search(r"\[[^]]*\]", text):
        return ""
    if any(_clean(text).strip(" .:") == _clean(h).strip(" .:") for h in headings):
        return ""
    if re.search(
        r"\b(?:provided|available|given) (?:evidence|fragments|sources|abstracts?) "
        r"(?:do|does|did|is|are) not\b|нет (?:сведений|данных) в (?:статье|источниках)",
        text,
        re.I,
    ):
        return ""
    return text


def duplicate(left: str, right: str) -> bool:
    """Detect near-verbatim repetitions without conflating numbers or negations."""
    a, b = _clean(left), _clean(right)
    if a.strip(" .") == b.strip(" ."):
        return True
    negation = r"\b(?:not|no|never|without|не|нет|без)\b"
    if _NUMBER.findall(a) != _NUMBER.findall(b) or re.findall(negation, a) != re.findall(
        negation, b
    ):
        return False
    x, y = terms(a), terms(b)
    # Jaccard alone would merge "X beats Y" with "Y beats X".
    overlap = len(x & y) / max(len(x), len(y), 1)
    if overlap < _DUPLICATE_OVERLAP:
        return False
    shared = x & y
    return [w for w in re.findall(r"\w+", a) if w in shared] == [
        w for w in re.findall(r"\w+", b) if w in shared
    ]


def _quantities(text: str) -> set[tuple[str, str, str]]:
    """Compare explicit percentages and factors, preserving one-sided bounds."""
    plain = _clean(text).replace(r"\times", "×").replace(r"\%", "%").replace("$", "")
    pattern = (
        r"(?:(?P<bound>\bup to|\bat most|\bдо|\bне более|≤|\bat least|\bне менее|≥)\s*)?"
        r"(?<![\w.,])(\d+(?:[.,]\d+)?)(?:\s*(?:-+|to)\s*(\d+(?:[.,]\d+)?))?\s*"
        r"(%|×|x\b|percent\b|раз(?:а)?\b)"
    )
    values = set()
    for match in re.finditer(pattern, plain):
        bound, number, end, unit = match.groups()
        if end:
            number += "-" + end
        side = ""
        if bound:
            side = "min" if bound in {"at least", "не менее", "≥"} else "max"
        values.add((number.replace(",", "."), "%" if unit in {"%", "percent"} else "x", side))
    return values


def preserves_quantities(text: str, fragments: Sequence[str]) -> bool:
    """A necessary check before semantic verification, never evidence of support."""
    return _quantities(text) <= _quantities(" ".join(fragments))
