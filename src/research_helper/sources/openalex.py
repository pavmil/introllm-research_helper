"""OpenAlex works search (no key needed; shared daily budget per IP without one)."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from research_helper.errors import SourceError
from research_helper.schemas.ledger import Paper
from research_helper.sources.base import USER_AGENT, FoundPaper, get_with_retries

logger = logging.getLogger(__name__)

BASE_URL = "https://api.openalex.org"
_FIELDS = (
    "id,display_name,publication_year,primary_location,authorships,doi,"
    "abstract_inverted_index,cited_by_count,best_oa_location,is_retracted,locations,type"
)
_ARXIV_IN_URL = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})", re.IGNORECASE)
_MAX_AUTHORS = 10


class OpenAlexSource:
    name = "openalex"

    def __init__(self, client: httpx.Client | None = None, *, mailto: str | None = None) -> None:
        self._client = client or httpx.Client(
            base_url=BASE_URL, headers={"User-Agent": USER_AGENT}, timeout=30.0
        )
        self._mailto = mailto

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        params: dict[str, str | int] = {
            "search": query,
            "per-page": max(1, min(limit, 50)),
            "filter": "has_abstract:true",
            "select": _FIELDS,
        }
        if self._mailto:
            params["mailto"] = self._mailto
        try:
            data = get_with_retries(self._client, "/works", params).json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SourceError(f"OpenAlex search failed for query={query!r}: {exc}") from exc
        results = data.get("results", []) if isinstance(data, dict) else []
        papers = []
        for item in results:
            try:
                papers.append(parse_work(item, query=query))
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("skipping malformed OpenAlex record: %s", exc)
        return papers

    def search_title(self, title: str, limit: int) -> list[FoundPaper]:
        """Resolve a title lead through the normal works index."""
        return [
            hit.model_copy(update={"queries": (f"title:{title}",)})
            for hit in self.search(title, limit)
        ]


def parse_work(item: dict[str, Any], *, query: str = "") -> FoundPaper:
    """Turn one OpenAlex work into a ``FoundPaper``; raises ``KeyError``/``ValueError``."""
    work_id = str(item["id"]).rsplit("/", 1)[-1]
    title = (item.get("display_name") or "").strip()
    if not title:
        raise ValueError(f"work {work_id} has no title")
    doi = item.get("doi")
    if doi:
        doi = str(doi).removeprefix("https://doi.org/")
    year = item.get("publication_year")
    venue = ((item.get("primary_location") or {}).get("source") or {}).get("display_name")
    authors = tuple(
        a["author"]["display_name"]
        for a in (item.get("authorships") or [])[:_MAX_AUTHORS]
        if (a.get("author") or {}).get("display_name")
    )
    arxiv_id = _find_arxiv_id(item)
    best = item.get("best_oa_location") or {}
    url = best.get("landing_page_url") or (f"https://doi.org/{doi}" if doi else item["id"])
    paper = Paper(
        paper_id=work_id,
        title=title,
        year=int(year) if year else None,
        venue=venue,
        authors=authors,
        doi=doi,
        arxiv_id=arxiv_id,
        peer_reviewed=item.get("type") == "article" and arxiv_id is None,
        is_retracted=bool(item.get("is_retracted")),
        url=url,
    )
    return FoundPaper(
        paper=paper,
        abstract=abstract_from_inverted_index(item.get("abstract_inverted_index")),
        source="openalex",
        pdf_url=best.get("pdf_url") or (f"https://arxiv.org/pdf/{arxiv_id}" if arxiv_id else None),
        cited_by=item.get("cited_by_count"),
        queries=(query,) if query else (),
    )


def abstract_from_inverted_index(index: dict[str, list[int]] | None) -> str:
    """OpenAlex stores abstracts as word -> positions; rebuild the plain text."""
    if not index:
        return ""
    positions = {pos: word for word, places in index.items() for pos in places}
    return " ".join(positions[i] for i in sorted(positions))


def _find_arxiv_id(item: dict[str, Any]) -> str | None:
    for location in item.get("locations") or []:
        for key in ("landing_page_url", "pdf_url"):
            match = _ARXIV_IN_URL.search(str(location.get(key) or ""))
            if match:
                return match.group(1)
    return None
