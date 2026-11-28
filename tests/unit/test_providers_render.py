from __future__ import annotations

import json

import httpx
import pytest
import respx

from research_helper.agents.schemas import ReportSection, WriterDraft
from research_helper.config import OllamaSettings
from research_helper.errors import SourceError
from research_helper.providers import (
    HttpEvidenceProvider,
    ProviderPassage,
    ProviderReply,
    abstract_spans,
    passages_to_evidence,
)
from research_helper.providers.base import split_sentences
from research_helper.render import render_report
from research_helper.schemas.ledger import Claim, ModelRef, Paper
from research_helper.sources import FoundPaper

URL = "http://storm.test"


def _paper(paper_id: str, title: str, abstract: str = "") -> FoundPaper:
    return FoundPaper(
        paper=Paper(paper_id=paper_id, title=title, year=2024, authors=("A. Author",)),
        abstract=abstract,
        source="openalex",
    )


def test_split_sentences_glues_short_pieces() -> None:
    text = "Models improve accuracy by 5%. On GSM8K. Results hold across three model sizes."
    assert split_sentences(text) == [
        "Models improve accuracy by 5%. On GSM8K.",
        "Results hold across three model sizes.",
    ]


def test_abstract_spans_ids_follow_ledger_format() -> None:
    spans = abstract_spans(
        _paper("W1", "T", "First sentence is long enough. Second sentence is long enough too.")
    )
    assert [s.span_id for s in spans] == ["W1:0:0-0", "W1:0:1-1"]
    assert {s.provider for s in spans} == {"builtin"}


def test_passages_map_by_id_then_title_and_create_unknown_papers() -> None:
    papers = [_paper("W1", "Known Paper"), _paper("W2", "Other Paper")]
    reply = ProviderReply(
        provider="paperqa",
        passages=[
            ProviderPassage(paper_id="W1", text="by id"),
            ProviderPassage(title="other paper", text="by title"),
            ProviderPassage(title="Web Page", url="https://example.org/x", text="new"),
            ProviderPassage(paper_id="W1", text="second from W1"),
        ],
    )
    spans, new = passages_to_evidence(reply, papers)
    assert [s.span_id for s in spans][:2] == ["W1:2:0-0", "W2:2:0-0"]
    assert spans[3].span_id == "W1:2:1-1"
    assert len(new) == 1
    assert new[0].paper.paper_id.startswith("paperqa-")
    assert spans[2].span.paper_id == new[0].paper.paper_id


@respx.mock
def test_http_provider_sends_papers_and_llm_endpoint() -> None:
    route = respx.post(f"{URL}/run").mock(
        return_value=httpx.Response(
            200, json={"provider": "storm", "answer": "native", "passages": [{"text": "t"}]}
        )
    )
    provider = HttpEvidenceProvider("storm", URL, OllamaSettings(model="qwen3:8b"))
    reply = provider.collect("Q?", [_paper("W1", "T", "abstract")])
    assert reply.answer == "native"
    body = json.loads(route.calls.last.request.content)
    assert body["question"] == "Q?"
    assert body["papers"][0]["paper_id"] == "W1"
    assert body["llm"]["model"] == "qwen3:8b"


@respx.mock
@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(500, text="boom"), "failed: boom"),
        (httpx.ConnectError("refused"), "make providers"),
        (httpx.Response(200, json={"passages": "nope"}), "invalid reply"),
    ],
)
def test_http_provider_errors_become_source_errors(
    response: httpx.Response | Exception, message: str
) -> None:
    respx.post(f"{URL}/run").mock(side_effect=[response])
    provider = HttpEvidenceProvider("storm", URL, OllamaSettings())
    with pytest.raises(SourceError, match=message):
        provider.collect("Q?", [])


@respx.mock
def test_http_provider_health() -> None:
    respx.get(f"{URL}/health").mock(
        side_effect=[httpx.Response(200, json={}), httpx.ConnectError("down")]
    )
    provider = HttpEvidenceProvider("storm", URL, OllamaSettings())
    assert provider.is_up()
    assert not provider.is_up()


def _claim(claim_id: str, paper_id: str) -> Claim:
    return Claim(
        claim_id=claim_id,
        text=f"claim {claim_id} text",
        paper_id=paper_id,
        span_ids=(f"{paper_id}:0:0-0",),
        produced_by=ModelRef(model="m"),
    )


PAPERS = {
    "W1": Paper(paper_id="W1", title="First", year=2023, authors=("A", "B", "C", "D"), url="u1"),
    "W2": Paper(paper_id="W2", title="Second", venue="ACL"),
}


def test_render_numbers_references_by_first_citation_and_drops_unknown_ids() -> None:
    draft = WriterDraft(
        tldr="Finding [C2] and more [C1, C3].",
        sections=[ReportSection(heading="Results", text="Same paper again [C2] [C9].")],
        open_questions=["Unclear [C7]"],
    )
    claims = {c.claim_id: c for c in (_claim("C1", "W1"), _claim("C2", "W2"), _claim("C3", "W1"))}

    report = render_report(
        question="Q?", draft=draft, claims=claims, papers=PAPERS, limitations=["lim"]
    )

    md = report.markdown
    assert "Finding [1] and more [2]." in md
    assert "Same paper again [1]." in md
    assert "Unclear" in md
    assert "[C" not in md
    assert report.dropped_markers == ("C9", "C7")
    assert report.cited_claim_ids == ("C2", "C1", "C3")
    assert "1. Second. *ACL*." in md
    assert "2. A, B, C et al. (2023). [First](u1)." in md
    assert "- lim" in md


def test_render_without_draft_lists_claims_and_without_claims_says_insufficient() -> None:
    claims = {"C1": _claim("C1", "W1")}
    bullets = render_report(question="Q", draft=None, claims=claims, papers=PAPERS, limitations=[])
    assert "- claim C1 text [1]" in bullets.markdown
    empty = render_report(question="Q", draft=None, claims={}, papers=PAPERS, limitations=[])
    assert "Недостаточно данных" in empty.markdown
    assert "## Источники" not in empty.markdown
