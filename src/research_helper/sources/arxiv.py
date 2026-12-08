"""arXiv API search (Atom feed, parsed with defusedxml; no key needed).

arXiv asks API clients to wait about 3 seconds between requests, so the source spaces calls.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import httpx
from defusedxml import ElementTree

from research_helper.errors import SourceError
from research_helper.parsing.arxiv_html import ArticleParagraphs
from research_helper.schemas.ledger import Paper, TextLevel
from research_helper.sources.base import USER_AGENT, FoundPaper, get_with_retries

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

BASE_URL = "https://export.arxiv.org"
MIN_INTERVAL_SECONDS = 3.0
"""arXiv API terms: no more than one request every three seconds."""
_NS = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
_ID = re.compile(r"arxiv\.org/abs/(?P<id>\S+?)(?:v\d+)?$")
_STOPWORDS = frozenset(
    {
        *("the", "a", "an", "of", "for", "and", "or", "in", "on", "to", "with", "by"),
        *("is", "are", "what", "which", "how", "does", "do", "vs", "versus", "when"),
        *("why", "than", "from", "at", "as", "be", "can", "between"),
    }
)
_MAX_TERMS = 4
_MAX_AUTHORS = 10
_HTML_ID = re.compile(r"\d{4}\.\d{4,5}(?:v\d+)?")
_MAX_HTML_BYTES = 3_000_000
_CACHED_HTML_ARTICLES = 4


class ArxivSource:
    name = "arxiv"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client or httpx.Client(
            base_url=BASE_URL, headers={"User-Agent": USER_AGENT}, timeout=30.0
        )
        self._clock = clock
        self._sleep = sleep
        self._last_call: float | None = None
        self._articles: dict[str, ArticleParagraphs] = {}

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        return self._search(build_search_query(query), query, limit)

    def search_title(self, title: str, limit: int) -> list[FoundPaper]:
        """Search by the distinctive words of a title in the title field."""
        words = re.findall(r"[A-Za-z0-9]+", title.lower())
        terms = list(dict.fromkeys(w for w in words if len(w) > 2 and w not in _STOPWORDS))
        query = " AND ".join(f"ti:{word}" for word in terms[:6])
        return self._search(query, f"title:{title}", limit)

    def read_full_text(self, paper: Paper) -> list[str]:
        """Read a size-bounded open HTML rendering using its arXiv identifier."""
        article = self._article(paper)
        return article.paragraphs if article else []

    def find_cited_papers(
        self, paper: Paper, question: str, excluded: set[str], limit: int
    ) -> list[FoundPaper]:
        """Resolve related bibliography entries by IDs obtained from arXiv itself."""
        article = self._article(paper)
        ids = article.related_ids(question, excluded, limit) if article else []
        if not ids:
            return []
        self._wait_turn()
        try:
            reply = get_with_retries(self._client, "/api/query", {"id_list": ",".join(ids)})
        except httpx.HTTPError as exc:
            raise SourceError(
                f"arXiv bibliography lookup failed for {paper.paper_id}: {exc}"
            ) from exc
        hits = {
            p.paper.arxiv_id: p for p in parse_feed(reply.text, query=f"cited:{paper.paper_id}")
        }
        return [hits[id_] for id_ in ids if id_ in hits]

    def _article(self, paper: Paper) -> ArticleParagraphs | None:
        id_ = paper.arxiv_id or ""
        if not _HTML_ID.fullmatch(id_):
            return None
        if id_ in self._articles:
            return self._articles[id_]
        self._wait_turn()
        try:
            with self._client.stream("GET", f"https://arxiv.org/html/{id_}", timeout=15) as reply:
                if reply.status_code in {404, 406} or reply.is_redirect:
                    return None
                reply.raise_for_status()
                if "text/html" not in reply.headers.get("content-type", ""):
                    return None
                content = bytearray()
                for chunk in reply.iter_bytes(chunk_size=65_536):
                    content.extend(chunk)
                    if len(content) > _MAX_HTML_BYTES:
                        return None
        except httpx.HTTPError as exc:
            raise SourceError(f"arXiv HTML failed for {id_}: {exc}") from exc
        parser = ArticleParagraphs()
        parser.feed(content.decode("utf-8", errors="replace"))
        parser.close()
        if len(self._articles) >= _CACHED_HTML_ARTICLES:
            self._articles.pop(next(iter(self._articles)))
        self._articles[id_] = parser
        return parser

    def _search(self, search_query: str, query: str, limit: int) -> list[FoundPaper]:
        if not search_query:
            return []
        self._wait_turn()
        params: dict[str, str | int] = {
            "search_query": search_query,
            "max_results": max(1, min(limit, 50)),
            "sortBy": "relevance",
        }
        try:
            response = get_with_retries(self._client, "/api/query", params)
        except httpx.HTTPError as exc:
            raise SourceError(f"arXiv search failed for query={query!r}: {exc}") from exc
        return parse_feed(response.text, query=query)

    def _wait_turn(self) -> None:
        now = self._clock()
        if self._last_call is not None:
            wait = MIN_INTERVAL_SECONDS - (now - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._clock()


def build_search_query(query: str) -> str:
    """AND of the first significant words: arXiv's search has no relevance-ranked free text."""
    words = [w for w in re.findall(r"[A-Za-z0-9-]+", query) if w.lower() not in _STOPWORDS]
    words = [w for w in words if len(w) > 2][:_MAX_TERMS]
    return " AND ".join(f"all:{w}" for w in words)


def parse_feed(xml_text: str, *, query: str = "") -> list[FoundPaper]:
    """Parse an arXiv Atom feed; raises ``SourceError`` if it is not valid XML."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise SourceError(f"arXiv returned invalid XML for query={query!r}") from exc
    papers = []
    for entry in root.findall("a:entry", _NS):
        found = _parse_entry(entry, query)
        if found is not None:
            papers.append(found)
    return papers


def _parse_entry(entry: Element, query: str) -> FoundPaper | None:
    match = _ID.search(_text(entry, "a:id"))
    title = " ".join(_text(entry, "a:title").split())
    abstract = " ".join(_text(entry, "a:summary").split())
    if match is None or not title or not abstract:
        return None
    arxiv_id = match.group("id")
    published = _text(entry, "a:published")
    names = (_text(a, "a:name") for a in entry.findall("a:author", _NS)[:_MAX_AUTHORS])
    authors = tuple(name for name in names if name)
    doi = _text(entry, "arxiv:doi") or None
    paper = Paper(
        paper_id=f"arXiv-{arxiv_id.replace('/', '_')}",
        title=title,
        year=int(published[:4]) if published[:4].isdigit() else None,
        venue="arXiv",
        authors=authors,
        doi=doi,
        arxiv_id=arxiv_id,
        text_level=TextLevel.ABSTRACT,
        url=f"https://arxiv.org/abs/{arxiv_id}",
    )
    return FoundPaper(
        paper=paper,
        abstract=abstract,
        source="arxiv",
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
        queries=(query,) if query else (),
    )


def _text(element: Element, path: str) -> str:
    found = element.find(path, _NS)
    return (found.text or "").strip() if found is not None else ""
