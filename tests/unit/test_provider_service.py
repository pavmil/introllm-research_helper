"""The shared provider-service plumbing (``baselines/_service.py``) and its wire contract."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from typing import Any

import _service
import httpx
import pytest

from research_helper.config import OllamaSettings
from research_helper.errors import SourceError
from research_helper.providers.base import HttpEvidenceProvider, passages_to_evidence
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper


def _serve(run: _service.RunFn) -> Iterator[str]:
    server = _service.make_server("fake", run, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://{host!s}:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _ok_run(request: dict[str, Any]) -> dict[str, Any]:
    paper = request["papers"][0]
    return {
        "answer": f"native answer to {request['question']}",
        "passages": [
            _service.passage("A sentence from the paper.", title=paper["title"], paper_id="W1"),
            _service.passage("From elsewhere.", title="Other paper", url="https://x/2"),
        ],
        "notes": ["one note"],
    }


def _failing_run(request: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError("model crashed")


@pytest.fixture
def ok_url() -> Iterator[str]:
    yield from _serve(_ok_run)


@pytest.fixture
def failing_url() -> Iterator[str]:
    yield from _serve(_failing_run)


def _found() -> list[FoundPaper]:
    paper = Paper(paper_id="W1", title="Paper One", year=2024, url="https://x/1")
    return [FoundPaper(paper=paper, abstract="Abstract one.", source="openalex")]


def test_core_client_talks_to_the_service(ok_url: str) -> None:
    provider = HttpEvidenceProvider("fake", ok_url, OllamaSettings())
    assert provider.is_up()

    reply = provider.collect("Q?", _found())

    assert reply.provider == "fake"
    assert reply.answer == "native answer to Q?"
    assert reply.notes == ["one note"]
    assert reply.seconds >= 0
    spans, new_papers = passages_to_evidence(reply, _found())
    assert [s.span.paper_id for s in spans[:1]] == ["W1"]
    assert [p.paper.title for p in new_papers] == ["Other paper"]


def test_run_failure_becomes_a_source_error(failing_url: str) -> None:
    provider = HttpEvidenceProvider("fake", failing_url, OllamaSettings())
    with pytest.raises(SourceError, match="model crashed"):
        provider.collect("Q?", _found())


def test_bad_requests_and_paths(ok_url: str) -> None:
    with httpx.Client(base_url=ok_url) as http:
        assert http.get("/health").json() == {"status": "ok", "provider": "fake", "busy": False}
        assert http.get("/nope").status_code == httpx.codes.NOT_FOUND
        assert http.post("/nope", json={}).status_code == httpx.codes.NOT_FOUND
        missing = http.post("/run", json={"papers": []})
        assert missing.status_code == httpx.codes.BAD_REQUEST
        assert "question" in missing.json()["error"]
        broken = http.post(
            "/run", content=b"{not json", headers={"Content-Type": "application/json"}
        )
        assert broken.status_code == httpx.codes.BAD_REQUEST


def test_chunk_text_keeps_sentences_whole() -> None:
    text = "First sentence here. Second one is here. " + "Long " * 40 + "end."
    chunks = _service.chunk_text(text, max_chars=45)
    assert chunks[0] == "First sentence here. Second one is here."
    assert chunks[1].startswith("Long")
    assert chunks[1].endswith("end.")
    assert _service.chunk_text("   ") == []


def test_abstract_from_inverted_index() -> None:
    assert _service.abstract_from_inverted_index({"world": [1], "hello": [0]}) == "hello world"
    assert _service.abstract_from_inverted_index(None) == ""


def test_search_openalex_parses_works() -> None:
    works = {
        "results": [
            {
                "id": "https://openalex.org/W42",
                "display_name": " A Paper ",
                "publication_year": 2025,
                "doi": None,
                "cited_by_count": 7,
                "abstract_inverted_index": {"Abstract": [0], "text.": [1]},
            },
            {"id": "https://openalex.org/W43", "display_name": "No abstract"},
        ]
    }
    seen: list[str] = []

    def fetch(url: str, timeout: float) -> bytes:
        seen.append(url)
        return json.dumps(works).encode()

    papers = _service.search_openalex("chain of thought", 3, fetch=fetch)

    assert "search=chain+of+thought" in seen[0]
    assert "per-page=3" in seen[0]
    assert papers == [
        {
            "paper_id": "W42",
            "title": "A Paper",
            "abstract": "Abstract text.",
            "year": 2025,
            "url": "https://openalex.org/W42",
            "cited_by": 7,
        }
    ]
    assert _service.paper_url({"paper_id": "W9"}) == "https://openalex.org/W9"


def test_fetch_refuses_plain_http() -> None:
    with pytest.raises(ValueError, match="non-https"):
        _service._fetch("http://example.org", 1.0)
