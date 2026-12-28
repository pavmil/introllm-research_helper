"""One arXiv channel with a shared pool of earlier arXiv abstracts, never earlier answers."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from experiments.fast import runner

from research_helper.agents.fast import grounding as g
from research_helper.agents.fast.search import QualitySearch
from research_helper.sources import FoundPaper, PaperSource, merge_found


def corpus(roots: list[Path]) -> list[FoundPaper]:
    papers: dict[str, FoundPaper] = {}
    for root in roots:
        for path in sorted(root.glob("raw/*.json")):
            for raw in json.loads(path.read_text()).get("after", {}).get("papers", []):
                if raw["source"] != "arxiv":
                    continue
                row = FoundPaper.model_validate({**raw, "queries": []})
                if row.paper.arxiv_id and row.abstract and not row.paper.is_retracted:
                    papers[row.paper.paper_id] = row
    return [papers[key] for key in sorted(papers)]


class _Index:
    def __init__(self, papers: list[FoundPaper]) -> None:
        self.rows = [
            (row, g.terms(row.paper.title), g.terms(row.paper.title + " " + row.abstract))
            for row in papers
        ]

    def lookup(self, query: str, limit: int) -> list[FoundPaper]:
        terms = g.terms(query)
        ranked = []
        for row, title, words in self.rows:
            hits = len(words & terms)
            if terms and not hits and len(terms) > 1:
                continue
            exact_title = bool(g.mentions(row.paper.title, [query]))
            exact = exact_title or bool(g.mentions(row.abstract, [query]))
            if not exact and (hits < 2 or hits * 2 < len(terms)):
                continue
            ranked.append(((exact_title, exact, hits, len(title & terms)), row))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        return [r.model_copy(update={"queries": (query,)}) for _, r in ranked[:limit]]


class FrozenArxiv(QualitySearch):
    """Replay the arXiv subset of a historical corpus with the current verifier."""

    def __init__(self, source: PaperSource, papers: list[FoundPaper]) -> None:
        super().__init__([source])
        self.index = _Index(papers)
        self.failures = 0

    def fetch(
        self, source: PaperSource, queries: list[str], limit: int
    ) -> tuple[list[FoundPaper], list[str]]:
        rows: list[FoundPaper] = []
        errors: list[str] = []
        for query in queries:
            local = self.index.lookup(query, limit)
            # If we already have the title and abstract of the named work, spend no API call.
            anchored = any(g.mentions(r.paper.title.partition(":")[0], [query]) for r in local)
            hits: list[FoundPaper] = []
            if not anchored or not any(c.isupper() for c in query):
                active = time.monotonic() >= self.resume_at.get(source.name, 0)
                hits, warnings = super().fetch(source, [query], limit)
                if warnings:
                    errors.extend(warnings)
                    if active:
                        self.failures += 1
                        # Do not let a network outage consume every question's time allocation.
                        pause = 60 if self.failures < 3 else 36000
                        self.resume_at[source.name] = max(
                            self.resume_at.get(source.name, 0), time.monotonic() + pause
                        )
                elif active:
                    self.failures = 0
            rows.extend(merge_found([*hits, *local]))
            logging.info("arXiv · API/cache %d · local %d", len(hits), len(local))
        return merge_found(rows), list(dict.fromkeys(errors))


def _reserve(root: Path, now: float, deadline: float) -> int:
    if now >= deadline - runner.RESERVE:
        raise SystemExit("Time limit reached")
    for number in (1, 2):
        file = root / f"attempt-{number}.json"
        if not file.exists():
            with file.open("x") as stream:
                json.dump({"start": now, "deadline": deadline}, stream)
            return number
    raise SystemExit("Both attempts already used")
