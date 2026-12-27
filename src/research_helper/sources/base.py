"""Common pieces of search sources: the found-paper record, the source protocol, dedupe."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Protocol, runtime_checkable

import httpx
from pydantic import BaseModel, ConfigDict, Field
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_random_exponential

from research_helper.schemas.ledger import Paper

USER_AGENT = "introllm-research-helper/0.1 (research prototype)"


class FoundPaper(BaseModel):
    """A search hit: ledger ``Paper`` plus what discovery and the reader need."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    paper: Paper
    abstract: str = ""
    source: str = Field(min_length=1)
    """Which source found it first: ``openalex``, ``arxiv``…"""
    pdf_url: str | None = None
    cited_by: int | None = None
    queries: tuple[str, ...] = ()
    """Search queries that returned this paper (more hits = more relevant)."""


class PaperSource(Protocol):
    name: str

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        """Return up to ``limit`` papers; raises ``SourceError`` when the source is down."""
        ...


@runtime_checkable
class TitlePaperSource(PaperSource, Protocol):
    def search_title(self, title: str, limit: int) -> list[FoundPaper]:
        """Return candidates for a title lead. The caller verifies the match."""
        ...


@runtime_checkable
class FullTextPaperSource(PaperSource, Protocol):
    def read_full_text(self, paper: Paper) -> list[str]:
        """Return open article paragraphs or an empty list if no rendering is available."""
        ...


@runtime_checkable
class CitationPaperSource(PaperSource, Protocol):
    def find_cited_papers(
        self, paper: Paper, question: str, excluded: set[str], limit: int
    ) -> list[FoundPaper]:
        """Resolve bibliographic records linked from this source in a relevant passage."""
        ...


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    response = exc.response
    # A server-specified pause takes precedence over our short exponential retries.
    if "Retry-After" in response.headers:
        return False
    return response.status_code == 429 or response.status_code >= 500


@retry(
    retry=retry_if_exception(_is_transient),
    stop=stop_after_attempt(3),
    wait=wait_random_exponential(multiplier=1, max=20),
    reraise=True,
)
def get_with_retries(
    client: httpx.Client, url: str, params: Mapping[str, str | int]
) -> httpx.Response:
    """GET with retries on timeouts, 429 and 5xx only (CONTRIBUTING §4.3)."""
    response = client.get(url, params=dict(params))
    response.raise_for_status()
    return response


_WORD = re.compile(r"[a-z0-9]+")


def normalize_title(title: str) -> str:
    return " ".join(_WORD.findall(title.lower()))


def dedupe_key(found: FoundPaper) -> str:
    paper = found.paper
    if paper.arxiv_id:
        return f"arxiv:{paper.arxiv_id.lower()}"
    if paper.doi:
        return f"doi:{paper.doi.lower()}"
    return f"title:{normalize_title(paper.title)}"


def merge_found(papers: Iterable[FoundPaper]) -> list[FoundPaper]:
    """Merge duplicates across sources and queries, keeping first-seen order.

    The first record wins; later duplicates add their queries and fill a missing abstract,
    PDF link or arXiv ID. Papers without an abstract are kept only if a later duplicate has one.
    """
    merged: dict[str, FoundPaper] = {}
    title_index: dict[str, str] = {}
    for found in papers:
        key = dedupe_key(found)
        key = title_index.get(normalize_title(found.paper.title), key)
        current = merged.get(key)
        if current is None:
            merged[key] = found
            title_index[normalize_title(found.paper.title)] = key
            continue
        merged[key] = _combine(current, found)
    return [p for p in merged.values() if p.abstract]


def _combine(first: FoundPaper, other: FoundPaper) -> FoundPaper:
    paper_updates: dict[str, Any] = {}
    if not first.paper.arxiv_id and other.paper.arxiv_id:
        paper_updates["arxiv_id"] = other.paper.arxiv_id
    if not first.paper.doi and other.paper.doi:
        paper_updates["doi"] = other.paper.doi
    queries = first.queries + tuple(q for q in other.queries if q not in first.queries)
    return first.model_copy(
        update={
            "paper": first.paper.model_copy(update=paper_updates),
            "abstract": first.abstract or other.abstract,
            "pdf_url": first.pdf_url or other.pdf_url,
            "queries": queries,
        }
    )


def rank_papers(papers: Iterable[FoundPaper], question: str) -> list[FoundPaper]:
    """Order by how many queries found a paper, then by word overlap with the question."""
    question_words = {w for w in _WORD.findall(question.lower()) if len(w) > 3}

    def score(found: FoundPaper) -> tuple[int, float, int]:
        text_words = set(_WORD.findall(f"{found.paper.title} {found.abstract}".lower()))
        overlap = len(question_words & text_words) / max(len(question_words), 1)
        return (len(found.queries), overlap, found.cited_by or 0)

    return sorted(papers, key=score, reverse=True)
