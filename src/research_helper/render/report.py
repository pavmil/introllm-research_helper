"""Report rendering with citations by construction (ADR-0003).

The writer refers to verified claims as ``[C3]``. Here the code replaces those markers with
numbered references to the claim's paper; markers of unknown or unverified claims are dropped
and counted, so the report can never cite something that is not in the ledger.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from research_helper.agents.schemas import WriterDraft
from research_helper.schemas.ledger import Claim, Paper

_MARKER = r"\[C\d+(?:\s*[,;]\s*C\d+)*\]"
_MARKERS = re.compile(rf"{_MARKER}(?:\s*{_MARKER})*")
_CLAIM_ID = re.compile(r"C\d+")
_MAX_AUTHORS_SHOWN = 3


@dataclass
class _Citations:
    claims: Mapping[str, Claim]
    papers: Mapping[str, Paper]
    order: list[str] = field(default_factory=list)
    """Paper IDs in order of first citation; the index + 1 is the reference number."""
    used_claims: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    _pattern: re.Pattern[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        # A verbatim verified claim can itself quote a string such as "[C99]".
        # Match the entire claim before resolving the surrounding writer markers.
        literals = {
            claim.text.rstrip(".") for claim in self.claims.values() if _MARKERS.search(claim.text)
        }
        alternatives = [re.escape(text) for text in sorted(literals, key=len, reverse=True)]
        self._pattern = re.compile("|".join([*alternatives, f"(?P<markers>{_MARKERS.pattern})"]))

    def number(self, claim_id: str) -> int | None:
        claim = self.claims.get(claim_id)
        if claim is None or claim.paper_id not in self.papers:
            self.dropped.append(claim_id)
            return None
        if claim_id not in self.used_claims:
            self.used_claims.append(claim_id)
        if claim.paper_id not in self.order:
            self.order.append(claim.paper_id)
        return self.order.index(claim.paper_id) + 1

    def resolve(self, text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            if match.group("markers") is None:
                return match.group()
            ids = _CLAIM_ID.findall(match.group())
            numbers = sorted({n for n in (self.number(i) for i in ids) if n is not None})
            return f"[{', '.join(str(n) for n in numbers)}]" if numbers else ""

        resolved = self._pattern.sub(replace, text)
        return re.sub(r"\s+([.,;:])(?!\.)", r"\1", resolved)


@dataclass(frozen=True)
class RenderedReport:
    markdown: str
    cited_claim_ids: tuple[str, ...]
    dropped_markers: tuple[str, ...]


def render_report(
    *,
    question: str,
    draft: WriterDraft | None,
    claims: Mapping[str, Claim],
    papers: Mapping[str, Paper],
    limitations: Sequence[str],
) -> RenderedReport:
    """Build the Markdown report; ``draft=None`` lists the verified claims as bullets.

    ``claims`` must contain only verified claims: anything else cannot be cited.
    """
    cites = _Citations(claims=claims, papers=papers)
    lines = [f"# {question.strip()}", ""]
    if draft is not None:
        lines += ["## Кратко", "", cites.resolve(draft.tldr), ""]
        for section in draft.sections:
            lines += [f"## {section.heading.strip()}", "", cites.resolve(section.text), ""]
        if draft.open_questions:
            lines += ["## Открытые вопросы", ""]
            lines += [f"- {cites.resolve(q)}" for q in draft.open_questions]
            lines.append("")
    elif claims:
        lines += ["## Проверенные утверждения", ""]
        lines += [f"- {cites.resolve(f'{c.text} [{c.claim_id}]')}" for c in claims.values()]
        lines.append("")
    else:
        lines += [
            "## Кратко",
            "",
            "**Недостаточно данных.** Ни одно утверждение не прошло проверку по найденным "
            "фрагментам статей, поэтому ответа нет.",
            "",
        ]
    lines += ["## Ограничения", ""] + [f"- {item}" for item in limitations] + [""]
    if cites.order:
        lines += ["## Источники", ""]
        lines += [_reference(i + 1, papers[pid]) for i, pid in enumerate(cites.order)]
        lines.append("")
    return RenderedReport(
        markdown="\n".join(lines).rstrip() + "\n",
        cited_claim_ids=tuple(cites.used_claims),
        dropped_markers=tuple(cites.dropped),
    )


def _reference(number: int, paper: Paper) -> str:
    authors = ", ".join(paper.authors[:_MAX_AUTHORS_SHOWN])
    if len(paper.authors) > _MAX_AUTHORS_SHOWN:
        authors += " et al."
    parts = [p for p in (authors, f"({paper.year})" if paper.year else "") if p]
    head = " ".join(parts)
    title = f"[{paper.title}]({paper.url})" if paper.url else paper.title
    venue = f" *{paper.venue}*." if paper.venue else ""
    return f"{number}. {head + '. ' if head else ''}{title}.{venue}"
