"""Paragraphs from the article body of arXiv's open HTML rendering."""

from __future__ import annotations

import re
from collections import defaultdict
from html.parser import HTMLParser

_MIN_PARAGRAPH_CHARS = 100
_ARXIV_REFERENCE = re.compile(
    r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?"
)
_COMMON = set(
    [
        "this",
        "that",
        "these",
        "with",
        "from",
        "have",
        "into",
        "where",
        "when",
        "what",
        "using",
        "tuning",
        "large",
        "model",
        "models",
        "study",
    ]
)


class ArticleParagraphs(HTMLParser):
    """Keep natural-language paragraphs inside the article element."""

    def __init__(self) -> None:
        super().__init__()
        self.paragraphs: list[str] = []
        self._article = False
        self._pieces: list[str] | None = None
        self._bibliography_id: str | None = None
        self._links: dict[str, str] = {}
        self._mentioned: set[str] = set()
        self._paragraph_links: list[tuple[str, set[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "article":
            self._article = True
        elif tag == "li" and self._article:
            id_ = dict(attrs).get("id") or ""
            if id_.startswith("bib."):
                self._bibliography_id = id_
        elif tag == "p" and self._article:
            self._pieces = []
            self._mentioned = set()
        elif tag == "a" and self._article:
            href = dict(attrs).get("href") or ""
            external = _ARXIV_REFERENCE.fullmatch(href)
            if self._bibliography_id and external:
                self._links[self._bibliography_id] = external[1]
            elif self._pieces is not None and href.startswith("#bib."):
                self._mentioned.add(href[1:])

    def handle_endtag(self, tag: str) -> None:
        if tag == "article":
            self._article = False
        elif tag == "li":
            self._bibliography_id = None
        elif tag == "p" and self._pieces is not None:
            paragraph = " ".join("".join(self._pieces).split())
            self._pieces = None
            if len(paragraph) >= _MIN_PARAGRAPH_CHARS:
                self.paragraphs.append(paragraph)
                self._paragraph_links.append((paragraph, self._mentioned))

    def handle_data(self, data: str) -> None:
        if self._pieces is not None:
            self._pieces.append(data)

    def related_ids(self, query: str, excluded: set[str], limit: int) -> list[str]:
        """Rank linked primary papers by discussion in relevant paragraphs."""
        words = _keywords(query)
        appearances: dict[str, list[float]] = defaultdict(list)
        for paragraph, anchors in self._paragraph_links:
            overlap = len(words & _keywords(paragraph))
            if not overlap or not anchors:
                continue
            ids = {self._links[a] for a in anchors if a in self._links} - excluded
            for id_ in sorted(ids):
                appearances[id_].append(overlap / len(anchors) ** 0.35)
        return sorted(
            appearances,
            key=lambda id_: sum(sorted(appearances[id_], reverse=True)[:3]),
            reverse=True,
        )[:limit]


def _keywords(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", text.lower()) if len(word) >= 4} - _COMMON
