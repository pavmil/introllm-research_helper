"""Provider wire format and mapping of provider passages onto ledger spans."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from typing import Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_helper.config import OllamaSettings
from research_helper.errors import SourceError
from research_helper.schemas.ledger import Paper, Span, TextLevel
from research_helper.sources.base import FoundPaper, normalize_title

BUILTIN = "builtin"
EXTERNAL_PROVIDERS: tuple[str, ...] = ("storm", "paperqa", "openscholar")
_SECTION_OF_PROVIDER = {BUILTIN: 0, "storm": 1, "paperqa": 2, "openscholar": 3}
"""Span ``section_idx`` encodes which provider brought the text, so span IDs never collide."""
MAX_PASSAGE_CHARS = 1200
"""Long passages blow up the expert prompt of a small local model."""
_MIN_SENTENCE_CHARS = 25
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])")


class _Wire(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class ProviderPaper(_Wire):
    """A candidate paper we hand to an external provider."""

    paper_id: str
    title: str
    abstract: str = ""
    year: int | None = None
    url: str | None = None
    pdf_url: str | None = None
    arxiv_id: str | None = None
    cited_by: int | None = None


class LLMEndpoint(_Wire):
    base_url: str
    model: str
    num_ctx: int
    embedding_model: str


class ProviderRequest(_Wire):
    question: str
    papers: list[ProviderPaper]
    llm: LLMEndpoint
    max_passages: int = 20


class ProviderPassage(_Wire):
    title: str = ""
    text: str = Field(min_length=1)
    url: str | None = None
    paper_id: str | None = None
    """Our paper ID when the provider worked on papers we gave it."""
    score: float | None = None


class ProviderCall(_Wire):
    """Usage reported by one remote chat or embedding request."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class ProviderReply(_Wire):
    provider: str
    calls: list[ProviderCall] = Field(default_factory=list)
    answer: str = ""
    passages: list[ProviderPassage] = Field(default_factory=list)
    seconds: float = 0.0
    notes: list[str] = Field(default_factory=list)


class EvidenceSpan(BaseModel):
    """A span shown to the expert, with the provider that brought it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    span: Span
    provider: str
    score: float | None = None

    @property
    def span_id(self) -> str:
        return self.span.span_id


class EvidenceProvider(Protocol):
    name: str

    def collect(self, question: str, papers: Sequence[FoundPaper]) -> ProviderReply:
        """Run the provider; raises ``SourceError`` if it is unreachable or fails."""
        ...


class HttpEvidenceProvider:
    """An external system behind a local HTTP service (``baselines/<name>/server.py``)."""

    def __init__(
        self,
        name: str,
        base_url: str,
        llm: OllamaSettings,
        *,
        http: httpx.Client | None = None,
        timeout_seconds: float = 1800.0,
    ) -> None:
        self.name = name
        self.base_url = base_url
        self._llm = llm
        self._http = http or httpx.Client(base_url=base_url)
        self._timeout = timeout_seconds

    def is_up(self) -> bool:
        try:
            return self._http.get("/health", timeout=2.0).status_code == httpx.codes.OK
        except httpx.HTTPError:
            return False

    def collect(self, question: str, papers: Sequence[FoundPaper]) -> ProviderReply:
        request = ProviderRequest(
            question=question,
            papers=[_to_provider_paper(p) for p in papers],
            llm=LLMEndpoint(
                base_url=self._llm.base_url,
                model=self._llm.model,
                num_ctx=self._llm.num_ctx,
                embedding_model=self._llm.embedding_model,
            ),
        )
        try:
            response = self._http.post("/run", json=request.model_dump(), timeout=self._timeout)
            response.raise_for_status()
            reply = ProviderReply.model_validate(response.json())
            if reply.provider != self.name:
                raise SourceError(f"Unexpected provider identity for {self.name}")
            return reply
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text[:300]
            raise SourceError(f"provider {self.name} failed: {detail}") from exc
        except httpx.HTTPError as exc:
            raise SourceError(
                f"provider {self.name} is not reachable at {self.base_url} ({exc}); "
                "start it with `make providers`"
            ) from exc
        except (ValueError, ValidationError) as exc:
            raise SourceError(f"provider {self.name} returned an invalid reply: {exc}") from exc


def _to_provider_paper(found: FoundPaper) -> ProviderPaper:
    paper = found.paper
    return ProviderPaper(
        paper_id=paper.paper_id,
        title=paper.title,
        abstract=found.abstract,
        year=paper.year,
        url=paper.url,
        pdf_url=found.pdf_url,
        arxiv_id=paper.arxiv_id,
        cited_by=found.cited_by,
    )


def split_sentences(text: str) -> list[str]:
    """Split an abstract into sentences; very short pieces are glued to the previous one."""
    sentences: list[str] = []
    for piece in _SENTENCE_END.split(" ".join(text.split())):
        if sentences and len(piece) < _MIN_SENTENCE_CHARS:
            sentences[-1] = f"{sentences[-1]} {piece}"
        elif piece:
            sentences.append(piece)
    return sentences


def abstract_spans(found: FoundPaper) -> list[EvidenceSpan]:
    """One span per abstract sentence (section 0)."""
    return [
        EvidenceSpan(
            span=Span(
                paper_id=found.paper.paper_id,
                section_idx=_SECTION_OF_PROVIDER[BUILTIN],
                sent_start=i,
                sent_end=i,
                section_path="abstract",
                text=sentence,
            ),
            provider=BUILTIN,
        )
        for i, sentence in enumerate(split_sentences(found.abstract))
    ]


def passages_to_evidence(
    reply: ProviderReply, papers: list[FoundPaper]
) -> tuple[list[EvidenceSpan], list[FoundPaper]]:
    """Attach provider passages to known papers (by ID, then title); unknown ones become papers.

    Returns the spans and the papers that were not in ``papers`` before.
    """
    section = _SECTION_OF_PROVIDER.get(reply.provider, len(_SECTION_OF_PROVIDER))
    by_id = {p.paper.paper_id: p for p in papers}
    by_title = {normalize_title(p.paper.title): p for p in papers}
    new_papers: dict[str, FoundPaper] = {}
    counters: dict[str, int] = {}
    spans: list[EvidenceSpan] = []
    for passage in reply.passages:
        found = by_id.get(passage.paper_id or "") or by_title.get(normalize_title(passage.title))
        if found is None:
            found = _paper_from_passage(reply.provider, passage)
            found = new_papers.setdefault(found.paper.paper_id, found)
        paper_id = found.paper.paper_id
        index = counters.get(paper_id, 0)
        counters[paper_id] = index + 1
        spans.append(
            EvidenceSpan(
                span=Span(
                    paper_id=paper_id,
                    section_idx=section,
                    sent_start=index,
                    sent_end=index,
                    section_path=reply.provider,
                    text=passage.text.strip()[:MAX_PASSAGE_CHARS],
                ),
                provider=reply.provider,
                score=passage.score,
            )
        )
    return spans, list(new_papers.values())


def _paper_from_passage(provider: str, passage: ProviderPassage) -> FoundPaper:
    key = passage.url or passage.title or passage.text[:80]
    digest = hashlib.sha256(key.encode()).hexdigest()[:10]
    return FoundPaper(
        paper=Paper(
            paper_id=f"{provider}-{digest}",
            title=passage.title.strip() or (passage.url or "untitled source"),
            url=passage.url,
            text_level=TextLevel.ABSTRACT,
        ),
        abstract="",
        source=provider,
    )


def unique_spans(spans: Iterable[EvidenceSpan]) -> list[EvidenceSpan]:
    seen: set[str] = set()
    out = []
    for span in spans:
        if span.span_id not in seen:
            seen.add(span.span_id)
            out.append(span)
    return out
