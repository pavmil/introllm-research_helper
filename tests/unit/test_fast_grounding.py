"""Offline regressions for Fast v2 using invented paper and benchmark names."""

import json
from typing import Any

import httpx
import pytest

from research_helper.agents.fast import grounding as g
from research_helper.agents.fast.profiles import PROFILES
from research_helper.agents.fast.review import review
from research_helper.agents.fast.search import Search
from research_helper.agents.schemas import CoverageTarget
from research_helper.controller import Budget, LoopGuard
from research_helper.errors import SourceError
from research_helper.llm.fake import ScriptedLLM
from research_helper.providers.base import abstract_spans
from research_helper.schemas.ledger import Paper
from research_helper.sources import FoundPaper

QUESTION = "How do RiverNet and Pine-Bench process audio signals?"
ONE = "RiverNet splits the audio signal into short segments."
TWO = "RiverNet filters each segment with a fixed window."
PLAN = {
    "names": ["RiverNet", "Pine-Bench", "Imagined"],
    "clarify": "",
    "aspects": [
        {"heading": "RiverNet processing", "query": "RiverNet audio"},
        {"heading": "Pine-Bench processing", "query": "Pine-Bench audio"},
    ],
    "extra": "audio signal processing",
}


def paper(pid: str, title: str, abstract: str) -> FoundPaper:
    return FoundPaper(paper=Paper(paper_id=pid, title=title), source="fixture", abstract=abstract)


class Fixture:
    name = "fixture"

    def __init__(self) -> None:
        self.queries: list[str] = []

    def search(self, query: str, limit: int) -> list[FoundPaper]:
        self.queries.append(query)
        return [
            paper("F", "OtherDomain", "We propose a new forecasting model for rain."),
            paper("R", "RiverNet: audio", ONE + " " + TWO),
        ]


def finding(text: str, sentence: int = 0, target: int = 1) -> dict[str, Any]:
    return {"text": text, "span_ids": [f"R:0:{sentence}-{sentence}"], "target": target}


def verifier(model: str = "judge") -> ScriptedLLM:
    return ScriptedLLM(
        {
            "verify": [
                {
                    "verdicts": [
                        {"id": i, "label": "SUPPORTS", "reason": "direct"} for i in ("C1", "C2")
                    ]
                }
            ],
            "scope": [{"audits": [{"id": i, "missing": ""} for i in ("C1", "C2")]}],
        },
        model=model,
    )


@pytest.mark.parametrize("profile", ["balanced", "quality"])
def test_profile_checks_question_attribution_and_deduplication(profile: str) -> None:
    src = Fixture()
    generator, judge = PROFILES[profile]
    llm = ScriptedLLM(
        {
            "plan": [PLAN],
            "extract": [
                {
                    "claims": [
                        finding(ONE),
                        finding("2: " + ONE),
                        finding(TWO, 1),
                        finding("Pine-Bench filters each segment with a fixed window.", 1, 2),
                    ],
                    "partial": [],
                }
            ],
        },
        model=generator,
    )
    check = verifier(judge)
    _, result, reached = review(
        QUESTION,
        llm,
        check,
        Search([src]),
        LoopGuard(Budget(max_wall_seconds=60)),
        recovery_seconds=65,
    )
    assert reached
    assert not result.halted
    assert [c.text for c in result.claims] == [ONE, TWO]
    assert (result.model, result.verifier_model) == (generator, judge)
    assert len(llm.calls) == len(check.calls) == 2
    assert src.queries == ["RiverNet", "Pine-Bench", "RiverNet audio"]
    assert llm.calls[1][1][-1].content.count("Paper: RiverNet: audio") == 1
    assert "OtherDomain" not in llm.calls[1][1][-1].content
    for _, messages in check.calls:
        body = messages[-1].content
        assert QUESTION in body
        assert "RiverNet processing" in body
    assert check.calls[1][1][-1].content.count('"abstract"') == 1
    assert result.cited_claim_ids == ["C1", "C2"]


def test_identifiers_and_other_benchmarks() -> None:
    names = g.subjects(QUESTION, [])
    assert names == ["RiverNet", "Pine-Bench"]
    assert g.mentions("RIVERNET2 and Mini-Pine-Bench", names) == []
    assert g.mentions("Pine Bench or Pine‑Bench", names) == ["Pine-Bench"]
    assert not g.attributable(
        "RiverNet is faster than Pine-Bench.", "Speed", names, "RiverNet and Pine-Bench", [ONE]
    )
    assert not g.attributable(ONE, "Pine-Bench", names, "RiverNet", [ONE])
    assert not g.attributable(
        "Our model improves performance.", "Speed", names, "Other", [TWO[10:]]
    )
    assert g.attributable(ONE, "RiverNet", names, "A study of audio", [ONE])
    assert not g.attributable("Pine-Bench detects rain.", "Applications", names, "Other", [ONE])


def test_select_each_subject_and_result_sentence() -> None:
    intro = "Audio processing is becoming increasingly popular."
    a = paper("A", "RiverNet: audio", intro + " " + ONE)
    b = paper("B", "Pine-Bench: audio", "Pine-Bench uses an audio reconstruction task.")
    c = paper("C", "A note about RiverNet", ONE)
    bad = paper("D", "Pine-Bench", ONE)
    bad = bad.model_copy(update={"paper": bad.paper.model_copy(update={"is_retracted": True})})
    target = CoverageTarget(
        heading="Audio", question=QUESTION, query="RiverNet audio", reference=""
    )
    assert g.shortlist([bad, c, a, b], [target], ["RiverNet", "Pine-Bench"], 2) == [a, b]
    assert bad not in g.shortlist([bad, c, a, b], [target], [], 4)
    spans = abstract_spans(a)
    ranked = g.ranked_spans(spans, {"audio"}, ["RiverNet"], set())
    assert ranked[0].span.text == ONE
    assert g.ranked_spans(spans, {"audio"}, ["RiverNet"], {ranked[0].span_id})[0].span.text == intro


def test_keep_numbers_directions_and_drop_headings() -> None:
    assert not g.clean_finding("3: Task performance.", ["Task performance"])
    assert not g.clean_finding("The supplied data [C4] are incomplete.", [])
    assert not g.clean_finding("The provided evidence does not discuss sampling.", [])
    assert g.clean_finding("0.5 points were lost.", []) == "0.5 points were lost."
    assert g.clean_finding("-5 points were lost.", []) == "-5 points were lost."
    assert g.duplicate(ONE, ONE.lower().rstrip("."))
    assert not g.duplicate(ONE, ONE.replace("splits", "does not split"))
    assert not g.duplicate(ONE + " 10%", ONE + " 11%")
    assert not g.duplicate(
        "Alpha outperforms Beta in segment learning.", "Beta outperforms Alpha in segment learning."
    )


@pytest.mark.parametrize(
    "ask",
    [
        "Which instrument and sampling interval did you use?",
        "Какие параметры измерения вы использовали?",
    ],
)
def test_clarify_without_external_calls(ask: str) -> None:
    llm = ScriptedLLM({"plan": [{"names": [], "clarify": ask, "aspects": [], "extra": ""}]})
    src = Fixture()
    check = verifier()
    before, after, reached = review(
        "What was my actual measurement?", llm, check, Search([src]), LoopGuard()
    )
    assert ask in before.report_markdown == after.report_markdown
    assert not reached
    assert not after.halted
    assert not after.cited_claim_ids
    assert not src.queries
    assert not check.calls
    assert len(llm.calls) == 1


def test_no_repeat_when_evidence_unchanged_and_no_findings() -> None:
    llm = ScriptedLLM({"plan": [PLAN], "extract": [{"claims": [], "partial": [1, 2]}]})
    src = Fixture()
    _, result, _ = review(QUESTION, llm, verifier(), Search([src]), LoopGuard())
    assert len(src.queries) == 4
    assert len(llm.calls) == 2
    assert not result.halted


def test_source_cooldown_does_not_leak_request_or_block_cache() -> None:
    class Limited(Fixture):
        def search(self, query: str, limit: int) -> list[FoundPaper]:
            if query == "valid":
                return super().search(query, limit)
            self.queries.append(query)
            try:
                httpx.Response(
                    429,
                    request=httpx.Request("GET", "https://invalid.test/private"),
                    headers={"retry-after": "120"},
                ).raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise SourceError("private query") from exc
            raise AssertionError

    source = Limited()
    search = Search([source])
    saved, errors = search.fetch(source, ["valid", "fail"], 6)
    assert errors == ["fixture: HTTP 429"]
    rows, errors = search.fetch(source, ["next", "valid"], 6)
    assert rows == saved
    assert source.queries == ["valid", "fail"]
    assert errors == ["fixture: cooldown"]
    assert "private" not in json.dumps(errors)


def test_mixed_question_preserves_general_evidence_without_false_attribution() -> None:
    target = CoverageTarget(
        heading="Acoustic features", question=QUESTION, query="acoustic features", reference=""
    )
    method = CoverageTarget(heading="RiverNet", question=QUESTION, query="RiverNet", reference="")
    fact = "Acoustic features include spectral energy in narrow bands."
    row = paper("T", "An acoustic analysis", fact)
    assert g.relevant_papers([row], [method], ["RiverNet"]) == []
    assert g.relevant_papers([row], [method, target], ["RiverNet"]) == [row]
    assert g.attributable(fact, target.heading, ["RiverNet"], row.paper.title, [fact])
    assert not g.attributable(
        "RiverNet uses acoustic features.", target.heading, ["RiverNet"], row.paper.title, [fact]
    )


def test_recheck_budget_after_slow_optional_search() -> None:
    now = 0.0

    class SlowExtra(Fixture):
        def search(self, query: str, limit: int) -> list[FoundPaper]:
            nonlocal now
            if len(self.queries) == 3:
                now += 45.0
            return super().search(query, limit)

    llm = ScriptedLLM({"plan": [PLAN], "extract": [{"claims": [finding(ONE)], "partial": [1]}]})
    guard = LoopGuard(Budget(max_wall_seconds=100), clock=lambda: now)
    source = SlowExtra()
    before, after, _ = review(
        QUESTION, llm, verifier(), Search([source]), guard, recovery_seconds=65, clock=lambda: now
    )
    assert len(source.queries) == 4
    assert len(llm.calls) == 2
    assert before.cited_claim_ids == after.cited_claim_ids == ["C1"]
    assert after.warnings


def test_recovery_reuses_unseen_initial_candidates() -> None:
    class Many(Fixture):
        def search(self, query: str, limit: int) -> list[FoundPaper]:
            if query == "audio signal processing":
                return []
            return [paper(f"R{i}", f"RiverNet paper {i}", ONE) for i in range(8)]

    llm = ScriptedLLM({"plan": [PLAN], "extract": [{"claims": [], "partial": [1, 2]}]})
    before, after, _ = review(QUESTION, llm, verifier(), Search([Many()]), LoopGuard())
    assert len(before.papers) == 6
    assert len(after.papers) == 8
    assert len(llm.calls) == 3
    assert "RiverNet paper 7" in llm.calls[-1][1][-1].content


def test_clarification_cannot_publish_fake_citation() -> None:
    llm = ScriptedLLM(
        {"plan": [{"names": [], "clarify": "Check this result [C1]?", "aspects": [], "extra": ""}]}
    )
    _, after, _ = review(QUESTION, llm, verifier(), Search([Fixture()]), LoopGuard())
    assert after.halted == "LLMOutputError"
    assert "[C1]" not in after.report_markdown


def test_server_cooldown_prevents_immediate_retries() -> None:
    from research_helper.sources.openalex import OpenAlexSource

    calls = []

    def paused(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "3774"})

    with httpx.Client(
        base_url="https://invalid.test", transport=httpx.MockTransport(paused)
    ) as client:
        source = OpenAlexSource(client)
        search = Search([source])
        assert search.fetch(source, ["a", "b"], 3) == ([], ["openalex: HTTP 429"])
        assert search.fetch(source, ["c"], 3) == ([], ["openalex: cooldown"])
        assert len(calls) == 1
