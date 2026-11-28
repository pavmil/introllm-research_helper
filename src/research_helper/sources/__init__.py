"""External sources: OpenAlex and arXiv search (T-0007); Semantic Scholar, PMC and the
record/replay cache come later (design-doc §6).
"""

from research_helper.sources.arxiv import ArxivSource
from research_helper.sources.base import FoundPaper, PaperSource, merge_found, rank_papers
from research_helper.sources.openalex import OpenAlexSource

__all__ = [
    "ArxivSource",
    "FoundPaper",
    "OpenAlexSource",
    "PaperSource",
    "merge_found",
    "rank_papers",
]
