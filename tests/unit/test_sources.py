from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from research_helper.errors import SourceError
from research_helper.schemas.ledger import Paper
from research_helper.sources import (
    ArxivSource,
    FoundPaper,
    OpenAlexSource,
    merge_found,
    rank_papers,
)
from research_helper.sources import arxiv as arxiv_module
from research_helper.sources.base import get_with_retries
from research_helper.sources.openalex import abstract_from_inverted_index, parse_work

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_with_retries.retry, "sleep", lambda _seconds: None)


def _found(paper_id: str, title: str, **kwargs: object) -> FoundPaper:
    paper_fields = {k: kwargs.pop(k) for k in ("arxiv_id", "doi") if k in kwargs}
    return FoundPaper(
        paper=Paper(paper_id=paper_id, title=title, **paper_fields),
        source=str(kwargs.pop("source", "openalex")),
        **kwargs,
    )


@respx.mock
def test_openalex_search_parses_works_and_skips_malformed() -> None:
    body = (FIXTURES / "openalex" / "works_search.json").read_text(encoding="utf-8")
    route = respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(200, text=body)
    )

    papers = OpenAlexSource().search("chain of thought", limit=5)

    assert route.called
    assert route.calls.last.request.url.params["filter"] == "has_abstract:true"
    assert len(papers) == 1
    found = papers[0]
    assert found.paper.paper_id == "W4389000001"
    assert found.paper.arxiv_id == "2201.11903"
    assert found.paper.doi == "10.48550/arxiv.2201.11903"
    assert found.abstract == "Chain-of-thought prompting improves reasoning."
    assert found.queries == ("chain of thought",)
    assert found.pdf_url == "https://arxiv.org/pdf/2201.11903"


@respx.mock
def test_openalex_retries_server_errors_then_succeeds() -> None:
    body = (FIXTURES / "openalex" / "works_search.json").read_text(encoding="utf-8")
    route = respx.get("https://api.openalex.org/works").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, text=body)]
    )
    assert len(OpenAlexSource().search("q", limit=5)) == 1
    assert route.call_count == 2


@respx.mock
def test_openalex_client_error_is_not_retried_and_raises_source_error() -> None:
    route = respx.get("https://api.openalex.org/works").mock(return_value=httpx.Response(400))
    with pytest.raises(SourceError, match="OpenAlex search failed"):
        OpenAlexSource().search("q", limit=5)
    assert route.call_count == 1


def test_abstract_from_inverted_index_handles_empty_and_order() -> None:
    assert abstract_from_inverted_index(None) == ""
    assert abstract_from_inverted_index({"b": [1], "a": [0, 2]}) == "a b a"


def test_parse_work_without_title_raises() -> None:
    with pytest.raises(ValueError, match="no title"):
        parse_work({"id": "https://openalex.org/W1", "display_name": " "})


@respx.mock
def test_arxiv_search_parses_feed_and_drops_entries_without_abstract() -> None:
    body = (FIXTURES / "arxiv" / "query.xml").read_text(encoding="utf-8")
    route = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    papers = ArxivSource(sleep=lambda _s: None).search("tree of thoughts reasoning", limit=3)

    assert route.calls.last.request.url.params["search_query"] == (
        "all:tree AND all:thoughts AND all:reasoning"
    )
    assert [p.paper.paper_id for p in papers] == ["arXiv-2305.10601"]
    paper = papers[0].paper
    assert paper.title == "Tree of Thoughts: Deliberate Problem Solving with Large Language Models"
    assert paper.year == 2023
    assert paper.authors == ("Shunyu Yao", "Dian Yu")
    assert "4% to 74%" in papers[0].abstract


def test_arxiv_spaces_requests_three_seconds_apart() -> None:
    now = [100.0]
    waits: list[float] = []
    source = ArxivSource(clock=lambda: now[0], sleep=waits.append)
    source._wait_turn()
    now[0] += 1.0
    source._wait_turn()
    assert waits == [pytest.approx(2.0)]


def test_arxiv_query_without_significant_words_skips_request() -> None:
    assert ArxivSource().search("what is the", limit=3) == []


def test_arxiv_invalid_xml_raises_source_error() -> None:
    with pytest.raises(SourceError, match="invalid XML"):
        arxiv_module.parse_feed("<feed><entry>", query="q")


def test_merge_found_dedupes_by_arxiv_id_and_title_and_fills_gaps() -> None:
    a = _found("W1", "Attention Is All You Need", arxiv_id="1706.03762", queries=("q1",))
    b = _found(
        "arXiv-1706.03762",
        "Attention is all you need",
        arxiv_id="1706.03762",
        source="arxiv",
        abstract="Transformers.",
        pdf_url="https://arxiv.org/pdf/1706.03762",
        queries=("q2",),
    )
    c = _found("W2", "ATTENTION is all you need!", queries=("q3",))
    d = _found("W3", "Paper without abstract anywhere")

    merged = merge_found([a, b, c, d])

    assert len(merged) == 1
    only = merged[0]
    assert only.paper.paper_id == "W1"
    assert only.abstract == "Transformers."
    assert only.pdf_url == "https://arxiv.org/pdf/1706.03762"
    assert only.queries == ("q1", "q2", "q3")


def test_rank_papers_prefers_multi_query_hits_then_overlap() -> None:
    one = _found("W1", "Unrelated topic", abstract="x", queries=("q1",))
    two = _found("W2", "Retrieval augmented generation", abstract="y", queries=("q1", "q2"))
    three = _found("W3", "Retrieval augmented generation benchmark", abstract="z", queries=("q1",))
    ranked = rank_papers([one, two, three], "Does retrieval augmented generation help?")
    assert [p.paper.paper_id for p in ranked] == ["W2", "W3", "W1"]


@respx.mock
def test_arxiv_search_title_uses_title_fields_and_labels_results() -> None:
    body = (FIXTURES / "arxiv" / "query.xml").read_text(encoding="utf-8")
    route = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    title = "Tree of Thoughts: Deliberate Problem Solving with Large Language Models"
    hits = ArxivSource().search_title(title, limit=2)

    params = route.calls.last.request.url.params
    assert params["search_query"] == (
        "ti:tree AND ti:thoughts AND ti:deliberate AND ti:problem AND ti:solving AND ti:large"
    )
    assert params["max_results"] == "2"
    assert hits[0].queries == (f"title:{title}",)


@respx.mock
def test_arxiv_open_full_text_reads_only_article_paragraphs() -> None:
    abstract = "A paragraph from the article body contains evidence about the experiment. " * 2
    route = respx.get("https://arxiv.org/html/2305.10601").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=f"<nav><p>{'navigation ' * 20}</p></nav><article><p>{abstract}</p></article>",
        )
    )
    source = ArxivSource()
    assert source.read_full_text(Paper(paper_id="W1", title="Study", arxiv_id="2305.10601")) == [
        abstract.strip()
    ]
    assert route.call_count == 1
    assert source.read_full_text(Paper(paper_id="W2", title="Unidentified study")) == []


@respx.mock
def test_arxiv_bibliography_resolves_only_relevant_linked_primary_papers() -> None:
    html = (
        "<article><p>Relevant experimental findings about long context model performance "
        "and training from this empirical study are compared. "
        '<a href="#bib.bib1">Study</a></p><ol>'
        '<li id="bib.bib1"><a href="https://arxiv.org/abs/2305.10601">Paper</a></li>'
        '<li id="bib.bib2"><a href="https://arxiv.org/abs/2301.00001">Unmentioned</a></li>'
        "</ol></article>"
    )
    get_html = respx.get("https://arxiv.org/html/2401.00001").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/html"}, text=html)
    )
    body = (FIXTURES / "arxiv" / "query.xml").read_text(encoding="utf-8")
    find = respx.get("https://export.arxiv.org/api/query").mock(
        return_value=httpx.Response(200, text=body)
    )
    paper = Paper(paper_id="Source", title="Related study", arxiv_id="2401.00001")
    source = ArxivSource(sleep=lambda _: None)
    assert source.read_full_text(paper)
    hits = source.find_cited_papers(paper, "long context training performance", set(), 3)
    assert get_html.call_count == 1
    assert find.calls.last.request.url.params["id_list"] == "2305.10601"
    assert hits[0].queries == ("cited:Source",)
    assert source.find_cited_papers(paper, "long context", {"2305.10601"}, 3) == []
    assert find.call_count == 1
