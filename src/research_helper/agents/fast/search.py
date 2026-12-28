"""Source selection, per-source throttling and the query cache shared by CLI and web."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import httpx

from research_helper.agents.pipeline import ResearchSettings, _Run
from research_helper.errors import SourceError
from research_helper.providers.base import EvidenceProvider
from research_helper.sources.arxiv import ArxivSource
from research_helper.sources.base import (
    FoundPaper,
    PaperSource,
    merge_found,
    normalize_title,
    rank_papers,
)
from research_helper.sources.openalex import OpenAlexSource
from research_helper.telemetry.tracing import observe

FIRST_PAPERS = 6
EXTRA_PAPERS = 2


class Search:
    """One sequential queue per source. Reuse successful responses within the batch."""

    quality = False
    settings = ResearchSettings(
        max_evidence_chars=8500, max_papers=FIRST_PAPERS + EXTRA_PAPERS, results_per_query=12
    )

    def __init__(self, sources: Sequence[PaperSource]) -> None:
        self.sources = sources
        self.providers: Mapping[str, EvidenceProvider] = {}
        self.resume_at: dict[str, float] = {}
        self.cache: dict[tuple[str, str, int], list[FoundPaper]] = {}

    def fetch(
        self, source: PaperSource, queries: list[str], limit: int
    ) -> tuple[list[FoundPaper], list[str]]:
        hits: list[FoundPaper] = []
        errors = []
        for query in queries:
            key = source.name, query, limit
            try:
                if key not in self.cache:
                    if time.monotonic() < self.resume_at.get(source.name, 0):
                        errors.append(f"{source.name}: cooldown")
                        continue
                    with observe("execute_tool", f"search.{source.name}") as span:
                        rows = source.search(query, limit)
                        span.set_attribute(
                            "scistorm.output_ids", tuple(row.paper.paper_id for row in rows)
                        )
                    if rows:
                        self.cache[key] = rows
                hits.extend(self.cache.get(key, []))
            except SourceError as exc:
                cause = exc.__cause__
                detail = type(cause or exc).__name__
                if isinstance(cause, httpx.HTTPStatusError):
                    status = cause.response.status_code
                    detail = f"HTTP {status}"
                    if status in {401, 403, 429} or status >= 500:
                        retry = cause.response.headers.get("Retry-After", "")
                        delay = int(retry) if retry.isdecimal() and len(retry) <= 8 else 60
                        self.resume_at[source.name] = time.monotonic() + max(60, delay)
                        logging.warning(
                            "%s HTTP %d, pause %ds", source.name, status, max(60, delay)
                        )
                errors.append(f"{source.name}: {detail}")
                break
        return hits, errors

    def find(self, run: _Run, queries: list[str]) -> list[FoundPaper]:
        fresh = []
        for query in queries:
            key = normalize_title(query)
            if key and key not in run.searched:
                run.searched.add(key)
                fresh.append(query)
        if not fresh:
            return []
        for source in self.sources:
            for query in fresh:
                run.guard.check_step("search", {"source": source.name, "query": query})
                run.say(f"Ищу в {source.name}: «{query}»")
        hits = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(
                    copy_context().run, self.fetch, s, fresh, run.settings.results_per_query
                )
                for s in self.sources
            ]
            for job in jobs:
                rows, errors = job.result()
                hits.extend(rows)
                for error in dict.fromkeys(errors):
                    if error not in run.result.warnings:
                        run.warn(error)
        return rank_papers(merge_found(hits), run.question)


class FocusedArxiv(ArxivSource):
    def search(self, query: str, limit: int) -> list[FoundPaper]:
        # A single identifier should also find older papers where it occurs only in the abstract.
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]{1,60}", query):
            return self._search(f'ti:"{query}" OR abs:"{query}"', query, limit)
        return super().search(query, limit)


class QualitySearch(Search):
    """Use the compact evidence path with independent live sources."""

    quality = True


def build_search(*, quality: bool) -> Search:
    """Create one cache per web request or local batch."""
    if quality:
        return QualitySearch([OpenAlexSource(), FocusedArxiv()])
    return Search([OpenAlexSource(), ArxivSource()])
