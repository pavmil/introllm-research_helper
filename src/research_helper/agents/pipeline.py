"""First working version of the research run (T-0007).

Deterministic controller (ADR-0002): plan -> search -> evidence from providers -> expert claims
-> verification -> writer -> render. LLMs propose; code decides what enters the report:
only claims the verifier labels ``SUPPORTS`` can be cited (verify-before-write, ADR-0003).
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import zip_longest

from pydantic import BaseModel, ConfigDict, Field

from research_helper.agents.coverage import coverage_shortlist, matches_reference, rank_for_target
from research_helper.agents.reread import supporting_paragraph
from research_helper.agents.schemas import (
    MAX_METHOD_QUERIES,
    CoverageAnswer,
    CoverageFindings,
    CoveragePlan,
    CoverageTarget,
    DraftClaim,
    ExpertAnswer,
    MethodQueries,
    Perspective,
    ReportSection,
    ResearchPlan,
    ScopeRepairs,
    ScopeReview,
    VerifierScope,
    VerifierVerdict,
    WriterDraft,
    expert_schema,
)
from research_helper.controller.loop_guard import LoopGuard, Usage
from research_helper.errors import AgentHaltError, LLMOutputError, SourceError
from research_helper.llm.client import LLMClient
from research_helper.llm.prompts import PromptTemplate, load_prompt
from research_helper.llm.schema import wire_schema
from research_helper.providers.base import (
    BUILTIN,
    EvidenceProvider,
    EvidenceSpan,
    abstract_spans,
    passages_to_evidence,
    unique_spans,
)
from research_helper.render.report import render_report
from research_helper.schemas.ledger import (
    Claim,
    ModelRef,
    Paper,
    Span,
    TextLevel,
    Verification,
    VerificationLabel,
)
from research_helper.sources.base import (
    CitationPaperSource,
    FoundPaper,
    FullTextPaperSource,
    PaperSource,
    TitlePaperSource,
    dedupe_key,
    merge_found,
    normalize_title,
    rank_papers,
)
from research_helper.telemetry.tracing import observe

logger = logging.getLogger(__name__)

ProgressFn = Callable[[str], None]
_CONFIDENCE_PROB = {"high": 0.9, "medium": 0.7, "low": 0.5}
"""The verifier is an LLM, so its confidence is a coarse label, not a calibrated probability."""
_MAX_SEARCH_QUERIES = 5
_METHOD_RESULT_MULTIPLIER = 2  # A focused list can contain newer variants ahead of the base paper.
_MAX_VERIFIER_ABSTRACT_CHARS = 3000  # Leave room for cited passages and reasoning in a 4k window.
_TITLE_RESULTS = 5
_PAPERS_PER_EVIDENCE_TARGET = 3
_FULL_TEXT_PAPERS = 3
_PARAGRAPHS_PER_TARGET = 3
_FULL_TEXT_SECTION = 10
_RECHECK_TEXT_SECTION = 11
_MAX_PARAGRAPH_CHARS = 1400
_MAX_SCOPE_REPAIRS = 2
_SCOPE_REPAIR_EVIDENCE_CHARS = 20_000
_MISSING_CONDITIONS = "Missing study conditions — "
_FOLLOWUP_PAPERS = 5
_FOLLOWUP_CITATIONS = 3
_CITATION_RECHECKS = 2
_TRANSFER_TERMS = re.compile(r"\b(?:unseen|held[- ]out|out[- ]of[- ]domain|generaliz\w+)\b", re.I)
_NEGATION_OR_CONTRAST = {
    "no",
    "not",
    "never",
    "without",
    "rather",
    "instead",
    "unlike",
    "except",
    "excluding",
}


class ResearchSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_papers: int = Field(default=8, ge=1, le=30)
    perspectives: int = Field(default=2, ge=1, le=5)
    questions_per_perspective: int = Field(default=2, ge=1, le=4)
    max_claims_per_answer: int = Field(default=4, ge=1, le=8)
    results_per_query: int = Field(default=6, ge=1, le=25)
    providers: tuple[str, ...] = ()
    """External providers to ask, in addition to our abstract reader."""
    max_evidence_chars: int = Field(default=30_000, ge=2_000, le=200_000)
    """Evidence budget of one expert prompt (~4 characters per token). The default keeps the
    prompt well inside ``num_ctx`` 16384; ollama silently cuts the start of a longer prompt."""


class ClaimVerdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: str
    label: VerificationLabel
    confidence: str
    reason: str = ""


class StepTrace(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    step: str
    prompt: str = ""
    seconds: float = 0.0
    tokens: int = 0
    note: str = ""


class ResearchResult(BaseModel):
    question: str
    model: str
    settings: ResearchSettings
    verifier_model: str | None = None
    plan: ResearchPlan | None = None
    papers: list[FoundPaper] = Field(default_factory=list)
    evidence: list[EvidenceSpan] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    verdicts: list[ClaimVerdict] = Field(default_factory=list)
    verifications: list[Verification] = Field(default_factory=list)
    report_markdown: str = ""
    cited_claim_ids: list[str] = Field(default_factory=list)
    native_answers: dict[str, str] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    provider_notes: list[str] = Field(default_factory=list)
    """Informational notes of external providers (shown in the UI, not in the report)."""
    halted: str | None = None
    usage: Usage | None = None
    seconds: float = 0.0
    traces: list[StepTrace] = Field(default_factory=list)

    def accepted_claims(self) -> list[Claim]:
        ok = {v.claim_id for v in self.verdicts if v.label is VerificationLabel.SUPPORTS}
        return [c for c in self.claims if c.claim_id in ok]


@dataclass
class Prompts:
    planner: PromptTemplate
    expert: PromptTemplate
    verifier: PromptTemplate
    writer: PromptTemplate
    verifier_scope: PromptTemplate | None = None
    method_search: PromptTemplate | None = None
    verifier_scope_review: PromptTemplate | None = None
    coverage_plan: PromptTemplate | None = None
    coverage_expert: PromptTemplate | None = None
    repair_scope: PromptTemplate | None = None
    repair_reread: PromptTemplate | None = None
    coverage_followup: PromptTemplate | None = None
    coverage_outcome: PromptTemplate | None = None

    @classmethod
    def load(cls, version: str | None = None) -> Prompts:
        """Load current prompts, or one explicit historical version for every role."""
        common_version = "v1" if version is None else version
        return cls(
            planner=load_prompt(f"mvp/planner.{common_version}"),
            expert=load_prompt(f"mvp/expert.{common_version}"),
            verifier=load_prompt(f"mvp/verifier.{version or 'v2'}"),
            writer=load_prompt(f"mvp/writer.{common_version}"),
            verifier_scope=load_prompt("mvp/verifier_scope.v1") if version is None else None,
            method_search=load_prompt("mvp/search_methods.v1") if version is None else None,
            verifier_scope_review=(
                load_prompt("mvp/verifier_scope_review.v1") if version is None else None
            ),
            coverage_plan=load_prompt("mvp/coverage_plan.v2") if version is None else None,
            coverage_expert=load_prompt("mvp/expert_coverage.v2") if version is None else None,
            repair_scope=load_prompt("mvp/repair_scope.v1") if version is None else None,
            repair_reread=load_prompt("mvp/repair_scope.v2") if version is None else None,
            coverage_followup=load_prompt("mvp/coverage_followup.v1") if version is None else None,
            coverage_outcome=load_prompt("mvp/coverage_outcome.v1") if version is None else None,
        )


@dataclass
class _Run:
    """Mutable state of one run; the controller is the only writer."""

    question: str
    settings: ResearchSettings
    llm: LLMClient
    verifier_llm: LLMClient
    guard: LoopGuard
    prompts: Prompts
    progress: ProgressFn
    result: ResearchResult
    clock: Callable[[], float]
    search_sources: tuple[str, ...] = ()
    paper_index: dict[str, FoundPaper] = field(default_factory=dict)
    targets: list[CoverageTarget] = field(default_factory=list)
    target_claims: dict[int, dict[str, bool]] = field(default_factory=dict)
    discovery: list[FoundPaper] = field(default_factory=list)
    searched: set[str] = field(default_factory=set)
    reread_claims: list[str] = field(default_factory=list)

    def say(self, message: str) -> None:
        logger.info(message)
        self.progress(message)

    def warn(self, message: str) -> None:
        logger.warning(message)
        self.result.warnings.append(message)
        self.progress(f"⚠️ {message}")


def run_research(
    question: str,
    settings: ResearchSettings,
    *,
    llm: LLMClient,
    verifier_llm: LLMClient | None = None,
    sources: Sequence[PaperSource],
    providers: Mapping[str, EvidenceProvider] | None = None,
    guard: LoopGuard,
    prompts: Prompts | None = None,
    on_progress: ProgressFn | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ResearchResult:
    """Run one research question end to end and always return a result.

    Budget and loop halts (``AgentHaltError``) are caught here, the only place allowed to, and
    turn into ``result.halted`` with a partial report built from what was verified so far.
    Without a dedicated verifier client, the generation client also verifies claims.
    """
    started = clock()
    judge = llm if verifier_llm is None else verifier_llm
    run = _Run(
        question=question.strip(),
        search_sources=tuple(source.name for source in sources),
        settings=settings,
        llm=llm,
        verifier_llm=judge,
        guard=guard,
        prompts=prompts or Prompts.load(),
        progress=on_progress or (lambda _message: None),
        result=ResearchResult(
            question=question.strip(),
            model=llm.model,
            settings=settings,
            verifier_model=judge.model,
        ),
        clock=clock,
    )
    draft: WriterDraft | None = None
    try:
        plan = _plan(run)
        run.result.plan = plan
        with observe("phase", "Планирование поиска"):
            methods = _method_queries(run) if sources else []
            run.targets = _coverage_targets(run, methods)
        with observe("phase", "Поиск статей") as span:
            _discover(run, plan, sources, methods)
            span.set_attribute("scistorm.output_ids", tuple(run.paper_index))
        with observe("phase", "Сбор фрагментов") as span:
            _collect_evidence(run, providers or {}, sources)
            span.set_attribute("scistorm.output_ids", tuple(e.span_id for e in run.result.evidence))
        with observe("phase", "Извлечение утверждений") as span:
            if run.targets and run.prompts.coverage_expert is not None:
                _extract_coverage_claims(run, run.prompts.coverage_expert)
            else:
                _extract_claims(run, plan)
            span.set_attribute("scistorm.output_ids", tuple(c.claim_id for c in run.result.claims))
        with observe("phase", "Проверка утверждений"):
            _verify_claims(run)
        if run.targets and run.prompts.coverage_expert is not None:
            with observe("phase", "Дополнительный поиск и проверка"):
                _repair_scope_claims(run)
                _follow_up_coverage(run, sources)
                rechecked = _recheck_citations(run, sources)
                repairable = rechecked | _unresolved_followup_claims(run, rechecked)
                if repairable:
                    _repair_scope_claims(run, repairable)
                _check_followup_outcome(run)
            draft = _coverage_draft(run)
        else:
            draft = _write(run, plan)
    except AgentHaltError as exc:
        run.result.halted = str(exc)
        with observe("phase", "Остановка LoopGuard") as span:
            span.set_attribute("scistorm.halt_type", type(exc).__name__)
            span.set_attribute("scistorm.decision_reason", str(exc))
        run.warn(f"прогон остановлен LoopGuard: {exc}")
    with observe("phase", "Рендеринг отчёта") as span:
        _render(run, draft)
        span.set_attribute("scistorm.input_ids", tuple(run.result.cited_claim_ids))
    run.result.usage = guard.usage()
    run.result.seconds = clock() - started
    run.say(f"Готово за {run.result.seconds:.0f} с")
    return run.result


def _llm_step[T: BaseModel](
    run: _Run,
    step: str,
    prompt: PromptTemplate,
    schema: type[T],
    payload: Mapping[str, str],
    *,
    json_schema: dict[str, object] | None = None,
    client: LLMClient | None = None,
    **values: str,
) -> T:
    client = run.llm if client is None else client
    with observe(
        "invoke_agent",
        step,
        attributes={
            "gen_ai.request.model": client.model,
            "gen_ai.prompt.name": prompt.name,
            "scistorm.prompt_version": prompt.name,
        },
    ) as span:
        run.guard.check_step(step, dict(payload))
        reply = client.complete_json(
            prompt.render(**values),
            schema,
            prompt=prompt.name,
            json_schema=json_schema if json_schema is not None else wire_schema(schema),
        )
        span.set_attribute("gen_ai.usage.input_tokens", reply.prompt_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", reply.completion_tokens)
        span.set_attribute("gen_ai.response.model", reply.model)
        span.set_attribute("scistorm.repaired", reply.repaired)
        if not reply.usage_recorded:
            run.guard.record_llm_call(tokens=reply.tokens, cost_usd=0.0)
    run.result.traces.append(
        StepTrace(
            step=step,
            prompt=prompt.name,
            seconds=reply.seconds,
            tokens=reply.tokens,
            note="repaired" if reply.repaired else "",
        )
    )
    return reply.value


def _plan(run: _Run) -> ResearchPlan:
    s = run.settings
    run.say("Планирую перспективы и поисковые запросы…")
    try:
        plan = _llm_step(
            run,
            "plan",
            run.prompts.planner,
            ResearchPlan,
            {"question": run.question},
            question=run.question,
            perspectives=str(s.perspectives),
            questions=str(s.questions_per_perspective),
        )
    except LLMOutputError as exc:
        run.warn(f"план не получился, ищу по самому вопросу: {exc}")
        plan = ResearchPlan(
            perspectives=[Perspective(name="Общий обзор", questions=[run.question])],
            search_queries=[run.question],
        )
    perspectives = [
        p.model_copy(update={"questions": p.questions[: s.questions_per_perspective]})
        for p in plan.perspectives[: s.perspectives]
    ]
    plan = plan.model_copy(update={"perspectives": perspectives})
    run.say(
        "Перспективы: "
        + "; ".join(p.name for p in plan.perspectives)
        + " · запросы: "
        + "; ".join(plan.search_queries[:_MAX_SEARCH_QUERIES])
    )
    return plan


def _method_queries(run: _Run) -> list[str]:
    prompt = run.prompts.method_search
    if prompt is None:
        return []
    try:
        result = _llm_step(
            run,
            "plan_method_search",
            prompt,
            MethodQueries,
            {"question": run.question},
            question=run.question,
            limit=str(MAX_METHOD_QUERIES),
        )
    except LLMOutputError as exc:
        run.warn(f"отдельные запросы по методам не получились: {exc}")
        return []
    return [q.strip() for q in result.queries if normalize_title(q)]


def _coverage_targets(run: _Run, methods: list[str]) -> list[CoverageTarget]:
    prompt = run.prompts.coverage_plan
    if prompt is None:
        return []
    try:
        result = _llm_step(
            run,
            "plan_coverage",
            prompt,
            CoveragePlan,
            {"question": run.question},
            question=run.question,
            methods=" · ".join(methods) or "No independent leads",
        )
    except LLMOutputError as exc:
        run.warn(f"план по частям вопроса не получился: {exc}")
        return []
    targets: dict[str, CoverageTarget] = {}
    for candidate in result.targets:
        name = normalize_title(candidate.query)
        if name:
            targets.setdefault(
                name, candidate.model_copy(update={"query": candidate.query.strip()})
            )
    run.say("Части вопроса · " + " · ".join(t.heading for t in targets.values()))
    return list(targets.values())


def _discover(
    run: _Run, plan: ResearchPlan, sources: Sequence[PaperSource], supplemental: list[str]
) -> None:
    broad = list(dict.fromkeys(plan.search_queries[:_MAX_SEARCH_QUERIES]))
    methods = [target.query for target in run.targets] + supplemental
    # Keep the exact broad queries. Reuse an existing request if it also names a method.
    query_by_name = {normalize_title(q): q for q in reversed(broad)}
    focused = list(dict.fromkeys(query_by_name.setdefault(normalize_title(q), q) for q in methods))
    queries = list(dict.fromkeys(broad + focused))
    if focused:
        run.say("Отдельные запросы по методам · " + " · ".join(focused))
    hits: list[FoundPaper] = []
    seen: set[str] = set()
    for source in sources:
        for query in queries:
            run.guard.check_step("search", {"source": source.name, "query": query})
            run.say(f"Ищу в {source.name}: «{query}»")
            limit = run.settings.results_per_query
            if query in focused:
                limit *= _METHOD_RESULT_MULTIPLIER
            try:
                with observe("execute_tool", f"search.{source.name}") as span:
                    found = source.search(query, limit)
                    span.set_attribute(
                        "scistorm.output_ids", tuple(p.paper.paper_id for p in found)
                    )
            except SourceError as exc:
                run.warn(f"{source.name} не ответил на «{query}»: {exc}")
                continue
            hits += found
            if run.targets:
                new_papers = {p.paper.paper_id for p in found} - seen
                run.guard.record_progress(len(new_papers))
                seen.update(new_papers)
    if run.targets:
        hits += _find_title_leads(run, sources, hits)
    ranked = rank_papers(merge_found(hits), run.question)
    run.discovery = ranked
    if run.targets:
        effective = [
            t.model_copy(update={"query": query_by_name[normalize_title(t.query)]})
            for t in run.targets
        ]
        backup_queries = list(
            dict.fromkeys(query_by_name[normalize_title(q)] for q in supplemental)
        )
        ordered = _select_papers(ranked, backup_queries, len(ranked))
        selected = coverage_shortlist(ordered, effective, run.settings.max_papers)
    else:
        selected = _select_papers(ranked, focused, run.settings.max_papers)
    run.result.papers = selected
    run.paper_index = {p.paper.paper_id: p for p in selected}
    run.guard.record_progress(len(selected))
    run.say(f"Отобрано статей: {len(selected)} из {len(hits)} найденных")


def _find_title_leads(
    run: _Run, sources: Sequence[PaperSource], hits: list[FoundPaper]
) -> list[FoundPaper]:
    title_sources = sorted(
        (source for source in sources if isinstance(source, TitlePaperSource)),
        key=lambda source: source.name != "arxiv",
    )
    found: list[FoundPaper] = []
    attempted: set[str] = set()
    for target in run.targets:
        reference = target.reference.strip()
        name = normalize_title(reference)
        if not name or name in attempted:
            continue
        attempted.add(name)
        if any(p.abstract and normalize_title(p.paper.title) == name for p in hits):
            continue
        for source in title_sources:
            run.guard.check_step("search_title", {"source": source.name, "title": reference})
            run.say(f"Ищу первоисточник в {source.name}: «{reference}»")
            try:
                with observe("execute_tool", f"search_title.{source.name}") as span:
                    matches = [
                        p
                        for p in source.search_title(reference, _TITLE_RESULTS)
                        if p.abstract and matches_reference(p.paper.title, reference)
                    ]
                    span.set_attribute(
                        "scistorm.output_ids", tuple(p.paper.paper_id for p in matches)
                    )
            except SourceError as exc:
                run.warn(f"{source.name} не проверил название «{reference}»: {exc}")
                continue
            if matches:
                found.extend(matches)
                run.guard.record_progress(len(matches))
                break
    return found


def _select_papers(ranked: list[FoundPaper], methods: list[str], limit: int) -> list[FoundPaper]:
    selected: dict[str, FoundPaper] = {}
    for query in methods[: max(1, limit // 2)]:
        name = normalize_title(query)
        hits = (
            p
            for p in ranked
            if query in p.queries and f" {name} " in f" {normalize_title(p.paper.title)} "
        )
        best = max(
            hits,
            key=lambda p: (
                normalize_title(p.paper.title.partition(":")[0]) == name,
                p.cited_by or 0,
            ),
            default=None,
        )
        if best is not None:
            selected[best.paper.paper_id] = best
    combined = list(selected.values()) + [p for p in ranked if p.paper.paper_id not in selected]
    return combined[:limit]


def _collect_evidence(
    run: _Run, providers: Mapping[str, EvidenceProvider], sources: Sequence[PaperSource]
) -> None:
    evidence = [span for paper in run.result.papers for span in abstract_spans(paper)]
    reader = next((s for s in sources if isinstance(s, FullTextPaperSource)), None)
    if run.targets and reader is not None:
        evidence = _read_primary_articles(run, reader) + evidence
    evidence += _external_evidence(run, providers, bounded=False)
    collected = unique_spans(evidence)
    run.result.evidence = select_evidence(
        collected, run.settings.max_evidence_chars, cost=lambda e: len(_evidence_line(run, e))
    )
    if len(run.result.evidence) < len(collected):
        run.warn(
            f"в контекст эксперта вошло {len(run.result.evidence)} из {len(collected)} фрагментов "
            f"(лимит {run.settings.max_evidence_chars} символов)"
        )
    run.say(f"Фрагментов доказательств всего: {len(run.result.evidence)}")


def _external_evidence(
    run: _Run, providers: Mapping[str, EvidenceProvider], *, bounded: bool
) -> list[EvidenceSpan]:
    """Collect source passages once, keeping the native answers out of the evidence ledger."""
    evidence: list[EvidenceSpan] = []
    for name in run.settings.providers:
        provider = providers.get(name)
        if provider is None:
            run.warn(f"провайдер {name} не настроен")
            continue
        run.guard.check_step("provider", {"name": name})
        run.say(f"Спрашиваю {name}… (это может занять несколько минут)")
        try:
            with observe("execute_tool", f"collect.{name}") as span:
                reply = provider.collect(run.question, run.result.papers)
                span.set_attribute("scistorm.output_count", len(reply.passages))
                if reply.calls:
                    span.set_attribute("gen_ai.provider.name", "openrouter")
                    span.set_attribute("scistorm.llm_calls", len(reply.calls))
                    span.set_attribute(
                        "gen_ai.usage.input_tokens", sum(call.input_tokens for call in reply.calls)
                    )
                    span.set_attribute(
                        "gen_ai.usage.output_tokens",
                        sum(call.output_tokens for call in reply.calls),
                    )
                    costs = [call.cost_usd for call in reply.calls if call.cost_usd is not None]
                    if costs:
                        span.set_attribute("scistorm.cost_usd", sum(costs))
                    if len(costs) != len(reply.calls):
                        span.set_attribute("scistorm.incomplete_cost", True)
                    for call in reply.calls:
                        run.guard.record_llm_call(
                            tokens=call.input_tokens + call.output_tokens,
                            cost_usd=call.cost_usd or 0,
                        )
        except SourceError as exc:
            run.warn(f"{name}: {exc}")
            continue
        spans, new_papers = passages_to_evidence(reply, run.result.papers)
        if bounded:
            available = max(0, run.settings.max_papers - len(run.result.papers))
            new_papers = new_papers[:available]
            allowed = set(run.paper_index) | {p.paper.paper_id for p in new_papers}
            spans = [e for e in spans if e.span.paper_id in allowed]
        run.result.papers += new_papers
        run.paper_index.update({p.paper.paper_id: p for p in new_papers})
        evidence += spans
        if reply.answer:
            run.result.native_answers[name] = reply.answer
        run.result.provider_notes += [f"{name}: {note}" for note in reply.notes]
        run.guard.record_progress(len(spans))
        run.say(f"{name}: {len(spans)} фрагментов за {reply.seconds:.0f} с")
    return evidence


def _read_primary_articles(run: _Run, reader: FullTextPaperSource) -> list[EvidenceSpan]:
    candidates: dict[str, FoundPaper] = {}
    eligible = [p for p in run.result.papers if p.paper.arxiv_id]
    for target in run.targets:
        ranked = rank_for_target(eligible, target)
        if ranked:
            p = ranked[0]
            candidates.setdefault(p.paper.paper_id, p)
    by_article: list[list[EvidenceSpan]] = []
    for paper_id, found in list(candidates.items())[:_FULL_TEXT_PAPERS]:
        run.guard.check_step("read_full_text", {"paper": paper_id})
        try:
            with observe("execute_tool", "read_full_text") as span:
                span.set_attribute("scistorm.input_ids", (paper_id,))
                paragraphs = reader.read_full_text(found.paper)
                span.set_attribute("scistorm.output_count", len(paragraphs))
        except SourceError as exc:
            run.warn(f"полный текст «{found.paper.title}» недоступен: {exc}")
            continue
        if paragraphs:
            abstract = normalize_title(found.abstract)
            passages = [p for p in paragraphs if normalize_title(p) not in abstract]
            by_article.append(_article_spans(paper_id, passages, run.targets))
    balanced = [item for group in zip_longest(*by_article) for item in group if item is not None]
    evidence = select_evidence(
        balanced, run.settings.max_evidence_chars // 3, cost=lambda e: len(_evidence_line(run, e))
    )
    if evidence:
        run.guard.record_progress(len(evidence))
        run.say(f"Фрагментов из открытых полных текстов: {len(evidence)}")
    return evidence


def _article_spans(
    paper_id: str, paragraphs: Sequence[str], targets: Sequence[CoverageTarget]
) -> list[EvidenceSpan]:
    words = [set(normalize_title(p).split()) for p in paragraphs]
    chosen: set[int] = set()
    for target in targets:
        query = {
            w for w in normalize_title(target.question + " " + target.query).split() if len(w) >= 5
        }
        ranked = sorted(
            range(len(words)), key=lambda index: len(query & words[index]), reverse=True
        )
        chosen.update(i for i in ranked[:_PARAGRAPHS_PER_TARGET] if query & words[i])
    return [
        EvidenceSpan(
            span=Span(
                paper_id=paper_id,
                section_idx=_FULL_TEXT_SECTION,
                sent_start=index,
                sent_end=index,
                section_path="arXiv HTML",
                text=paragraphs[index][:_MAX_PARAGRAPH_CHARS],
            ),
            provider=BUILTIN,
        )
        for index in sorted(chosen)
    ]


def select_evidence(
    evidence: Sequence[EvidenceSpan], max_chars: int, *, cost: Callable[[EvidenceSpan], int]
) -> list[EvidenceSpan]:
    """Fit evidence into a prompt budget, taking turns between sources.

    Sources take turns in the order they first appear (our abstracts first), each in its own
    order, so one verbose provider cannot crowd out the others. An item that does not fit is
    skipped and smaller ones may still fit. The result keeps the original order.
    """
    groups: dict[str, list[EvidenceSpan]] = {}
    for item in evidence:
        groups.setdefault(item.provider, []).append(item)
    chosen: set[str] = set()
    used = 0
    for round_items in zip_longest(*groups.values()):
        for item in round_items:
            if item is None:
                continue
            size = cost(item)
            if used + size <= max_chars:
                chosen.add(item.span_id)
                used += size
    return [item for item in evidence if item.span_id in chosen]


def _evidence_line(run: _Run, item: EvidenceSpan) -> str:
    paper = run.paper_index[item.span.paper_id].paper
    year = f", {paper.year}" if paper.year else ""
    return f"[{item.span_id}] ({paper.title}{year}; via {item.provider}) {item.span.text}"


def _evidence_block(run: _Run) -> str:
    return "\n".join(_evidence_line(run, item) for item in run.result.evidence)


def _extract_claims(run: _Run, plan: ResearchPlan) -> None:
    if not run.result.evidence:
        run.warn("нет ни одного фрагмента доказательств — утверждать нечего")
        return
    allowed = [e.span_id for e in run.result.evidence]
    schema = expert_schema(allowed)
    block = _evidence_block(run)
    seen_texts: set[str] = set()
    for p_idx, perspective in enumerate(plan.perspectives):
        for q_idx, sub_question in enumerate(perspective.questions):
            run.say(f"Эксперт отвечает ({perspective.name}): {sub_question}")
            try:
                answer = _llm_step(
                    run,
                    "expert",
                    run.prompts.expert,
                    ExpertAnswer,
                    {"perspective": str(p_idx), "question": str(q_idx)},
                    json_schema=schema,
                    evidence=block,
                    question=run.question,
                    perspective=f"{perspective.name}: {perspective.focus}",
                    sub_question=sub_question,
                    max_claims=str(run.settings.max_claims_per_answer),
                )
            except LLMOutputError as exc:
                run.warn(f"эксперт не дал валидный ответ на «{sub_question}»: {exc}")
                continue
            for draft in answer.claims[: run.settings.max_claims_per_answer]:
                claim = _to_claim(run, draft.text, draft.span_ids, f"p{p_idx}")
                if claim is not None and claim.text.lower() not in seen_texts:
                    seen_texts.add(claim.text.lower())
                    run.result.claims.append(claim)
    run.say(f"Утверждений-кандидатов: {len(run.result.claims)}")


def _extract_coverage_claims(run: _Run, prompt: PromptTemplate) -> None:
    spans_by_paper: dict[str, list[EvidenceSpan]] = {}
    for span in run.result.evidence:
        spans_by_paper.setdefault(span.span.paper_id, []).append(span)
    if not spans_by_paper:
        run.warn("нет ни одного фрагмента доказательств — утверждать нечего")
        return
    available = [p for p in run.result.papers if p.paper.paper_id in spans_by_paper]
    seen: dict[str, str] = {}
    for index, target in enumerate(run.targets):
        rank = rank_for_target(available, target)[:_PAPERS_PER_EVIDENCE_TARGET]
        evidence = [s for p in rank for s in spans_by_paper[p.paper.paper_id]]
        chosen = select_evidence(
            evidence, run.settings.max_evidence_chars, cost=lambda e: len(_evidence_line(run, e))
        )
        if not chosen:
            continue
        allowed = {e.span_id for e in chosen}
        run.say(f"Эксперт проверяет покрытие: {target.heading}")
        try:
            answer = _llm_step(
                run,
                "expert_coverage",
                prompt,
                CoverageAnswer,
                {"target": str(index)},
                json_schema=expert_schema(sorted(allowed), CoverageAnswer),
                question=run.question,
                sub_question=target.question,
                evidence="\n".join(_evidence_line(run, item) for item in chosen),
                max_claims=str(run.settings.max_claims_per_answer),
            )
        except LLMOutputError as exc:
            run.warn(f"эксперт не дал валидный ответ по «{target.heading}»: {exc}")
            continue
        target_ids = run.target_claims.setdefault(index, {})
        for draft in answer.claims[: run.settings.max_claims_per_answer]:
            if not set(draft.span_ids) <= allowed:
                continue
            claim = _to_claim(run, draft.text, draft.span_ids, None, prompt=prompt)
            if claim is None or set(claim.span_ids) != set(draft.span_ids):
                continue
            key = claim.text.casefold()
            if key not in seen:
                run.result.claims.append(claim)
                seen[key] = claim.claim_id
            claim_id = seen[key]
            target_ids[claim_id] = draft.direct or target_ids.get(claim_id, False)
    run.say(f"Утверждений-кандидатов: {len(run.result.claims)}")


def _to_claim(
    run: _Run,
    text: str,
    span_ids: list[str],
    perspective_id: str | None,
    *,
    prompt: PromptTemplate | None = None,
) -> Claim | None:
    known = {e.span_id for e in run.result.evidence}
    ids = [s for s in dict.fromkeys(span_ids) if s in known]
    if not ids:
        return None
    paper_id = ids[0].rsplit(":", 2)[0]
    same_paper = tuple(s for s in ids if s.startswith(f"{paper_id}:"))
    return Claim(
        claim_id=f"C{len(run.result.claims) + 1}",
        text=" ".join(text.split()),
        paper_id=paper_id,
        span_ids=same_paper,
        perspective_id=perspective_id,
        produced_by=ModelRef(
            model=run.llm.model, prompt_version=(prompt or run.prompts.expert).name
        ),
    )


def _review_scope(
    run: _Run,
    prompt: PromptTemplate,
    claim: Claim,
    fragments: str,
    abstract: str,
    missing: list[str],
) -> list[str]:
    missing = [c for c in missing if not _has_stated_condition(claim.text, c)]
    if not missing:
        return []
    review = _llm_step(
        run,
        "review_scope",
        prompt,
        ScopeReview,
        {"claim": claim.claim_id},
        client=run.verifier_llm,
        claim=claim.text,
        fragments=fragments,
        abstract=abstract or "Unavailable.",
        proposed=json.dumps(dict(enumerate(missing)), ensure_ascii=False),
    )
    passages = [normalize_title(text) for text in [abstract, *fragments.splitlines()]]
    confirmed: dict[int, str] = {}
    for omission in review.confirmed:
        quote = normalize_title(omission.source_quote)
        if (
            omission.index < len(missing)
            and quote
            and any(f" {quote} " in f" {passage} " for passage in passages)
        ):
            condition = missing[omission.index]
            confirmed[omission.index] = f"{condition} ({omission.effect})"
    return list(confirmed.values())


def _has_stated_condition(claim: str, condition: str) -> bool:
    """Recognize a literal affirmed condition before asking the judge again."""
    phrase = normalize_title(condition).split()
    if len(phrase) < 2:
        return False
    for clause in re.split(r"(?<!\d)[.;!?]|[;!?]", claim):
        words = normalize_title(clause).split()
        for start in range(len(words) - len(phrase) + 1):
            end = start + len(phrase)
            if words[start:end] != phrase:
                continue
            context = words[max(0, start - 4) : start] + words[end : end + 4]
            if not set(context) & _NEGATION_OR_CONTRAST:
                return True
    return False


def _verify_claim(run: _Run, claim: Claim, fragments: str) -> tuple[VerifierVerdict, str]:
    prompt = run.prompts.verifier
    found = run.paper_index[claim.paper_id]
    paper = found.paper
    try:
        verdict = _llm_step(
            run,
            "verify",
            prompt,
            VerifierVerdict,
            {"claim": claim.claim_id},
            client=run.verifier_llm,
            claim=claim.text,
            title=paper.title,
            authors=", ".join(paper.authors) or "Unavailable",
            year=str(paper.year) if paper.year is not None else "Unavailable",
            fragments=fragments,
        )
        scope_prompt = run.prompts.verifier_scope
        if verdict.label == "SUPPORTS" and scope_prompt is not None:
            prompt = scope_prompt
            abstract = found.abstract[:_MAX_VERIFIER_ABSTRACT_CHARS]
            scope = _llm_step(
                run,
                "verify_scope",
                prompt,
                VerifierScope,
                {"claim": claim.claim_id},
                client=run.verifier_llm,
                claim=claim.text,
                fragments=fragments,
                abstract=abstract or "Unavailable.",
            )
            missing = scope.missing_conditions
            if missing and run.prompts.verifier_scope_review is not None:
                prompt = run.prompts.verifier_scope_review
                missing = _review_scope(run, prompt, claim, fragments, abstract, missing)
            if missing:
                reason = _MISSING_CONDITIONS + ", ".join(missing)
                verdict = VerifierVerdict(label="NEI", confidence=verdict.confidence, reason=reason)
    except LLMOutputError as exc:
        verdict = VerifierVerdict(label="NEI", confidence="low", reason=f"verifier error: {exc}")
    return verdict, prompt.name


def _verify_claims(run: _Run) -> None:
    spans = {e.span_id: e.span.text for e in run.result.evidence}
    if run.result.claims:
        run.say(f"Проверяю утверждения ({run.verifier_llm.model})…")
    for claim in run.result.claims:
        _verify_and_record(run, claim, spans)
    accepted = len(run.result.accepted_claims())
    run.say(f"Проверено: подтверждено {accepted} из {len(run.result.claims)}")


def _verify_and_record(run: _Run, claim: Claim, spans: Mapping[str, str]) -> VerificationLabel:
    fragments = "\n".join(f"[{sid}] {spans[sid]}" for sid in claim.span_ids)
    with observe(
        "phase",
        f"Проверка {claim.claim_id}",
        attributes={"scistorm.input_ids": (claim.claim_id, *claim.span_ids)},
    ) as span:
        verdict, prompt = _verify_claim(run, claim, fragments)
        span.set_attribute("scistorm.eval.label", verdict.label)
        span.set_attribute("scistorm.eval.confidence", verdict.confidence)
    verifier = ModelRef(model=run.verifier_llm.model, prompt_version=prompt)
    label = VerificationLabel(verdict.label)
    run.result.verdicts.append(
        ClaimVerdict(
            claim_id=claim.claim_id,
            label=label,
            confidence=verdict.confidence,
            reason=verdict.reason,
        )
    )
    run.result.verifications += [
        Verification(
            claim_id=claim.claim_id,
            span_id=sid,
            label=label,
            prob=_CONFIDENCE_PROB[verdict.confidence],
            verifier=verifier,
        )
        for sid in claim.span_ids
    ]
    if label is VerificationLabel.SUPPORTS or run.prompts.verifier_scope_review is not None:
        run.guard.record_progress(1)
    return label


def _repair_scope_claims(run: _Run, selected: set[str] | None = None) -> None:
    prompt = run.prompts.repair_reread if selected else run.prompts.repair_scope
    failed = {
        v.claim_id: v.reason.removeprefix(_MISSING_CONDITIONS)
        for v in run.result.verdicts
        if v.label is VerificationLabel.NEI
        and (
            v.reason.startswith(_MISSING_CONDITIONS)
            if selected is None
            else v.claim_id in selected and not v.reason.startswith("verifier error")
        )
    }
    if prompt is None or not failed or not run.targets:
        return
    originals = {c.claim_id: c for c in run.result.claims if c.claim_id in failed}
    candidate_papers = {c.paper_id for c in originals.values()}
    cited_ids = {sid for c in originals.values() for sid in c.span_ids}
    evidence = [e for e in run.result.evidence if e.span.paper_id in candidate_papers]
    evidence.sort(key=lambda e: (e.span_id not in cited_ids, e.span.section_idx != 0))
    chosen = select_evidence(
        evidence, _SCOPE_REPAIR_EVIDENCE_CHARS, cost=lambda e: len(_evidence_line(run, e))
    )
    spans = {e.span_id: e.span.text for e in chosen}
    candidates = "\n".join(
        f"[{id_}] {claim.text}\nConditions: {failed[id_]}" for id_, claim in originals.items()
    )
    run.say("Уточняю условия у утверждений, важных для ответа…")
    try:
        repairs = _llm_step(
            run,
            "repair_scope",
            prompt,
            ScopeRepairs,
            {"candidates": ",".join(originals)},
            question=run.question,
            limit=str(_MAX_SCOPE_REPAIRS),
            candidates=candidates,
            targets="\n".join(f"{i}. {t.heading}" for i, t in enumerate(run.targets, 1)),
            evidence="\n".join(_evidence_line(run, e) for e in chosen),
        )
    except LLMOutputError as exc:
        run.warn(f"уточнение условий не получилось: {exc}")
        return
    seen = {claim.text.casefold() for claim in run.result.claims}
    repaired: set[str] = set()
    for revised in repairs.revisions:
        original = originals.get(revised.claim_id)
        if (
            original is None
            or revised.target > len(run.targets)
            or not set(revised.span_ids) <= spans.keys()
        ):
            continue
        claim = _to_claim(
            run, revised.text, revised.span_ids, original.perspective_id, prompt=prompt
        )
        if (
            claim is None
            or claim.paper_id != original.paper_id
            or set(claim.span_ids) != set(revised.span_ids)
            or claim.text.casefold() in seen
        ):
            continue
        seen.add(claim.text.casefold())
        run.result.claims.append(claim)
        if _verify_and_record(run, claim, spans) is VerificationLabel.SUPPORTS:
            repaired.add(original.claim_id)
            if selected:
                _place_reread_claim(run, claim)
            else:
                run.target_claims.setdefault(revised.target - 1, {})[claim.claim_id] = (
                    revised.direct
                )
    if selected:
        _recover_short_quotes(run, [c for id_, c in originals.items() if id_ not in repaired])


def _unresolved_followup_claims(run: _Run, rechecked: set[str]) -> set[str]:
    """Let the final repair handle newly discovered gaps, across distinct sources."""
    rejected = {
        v.claim_id: v.reason
        for v in run.result.verdicts
        if v.label is VerificationLabel.NEI and not v.reason.startswith("verifier error")
    }
    already_rechecked = {
        (c.paper_id, c.text.casefold()) for c in run.result.claims if c.claim_id in rechecked
    }
    candidates = [
        c
        for c in run.result.claims
        if c.claim_id in rejected
        and (c.paper_id, c.text.casefold()) not in already_rechecked
        and (c.produced_by.prompt_version or "").startswith("mvp/coverage_followup")
    ]
    candidates.sort(key=lambda c: not rejected[c.claim_id].startswith(_MISSING_CONDITIONS))
    by_paper: dict[str, str] = {}
    for candidate in candidates:
        by_paper.setdefault(candidate.paper_id, candidate.claim_id)
    return set(list(by_paper.values())[:_MAX_SCOPE_REPAIRS])


def _recover_short_quotes(run: _Run, originals: Sequence[Claim]) -> None:
    """Keep a directly stated component when a broader repair is still unsupported."""
    spans = {e.span_id: e.span.text for e in run.result.evidence}
    accepted = {id_ for c in run.result.accepted_claims() for id_ in c.span_ids}
    for original in originals:
        terms = set(normalize_title(original.text).split())
        short = [
            id_
            for id_ in original.span_ids
            if id_ not in accepted and 8 <= len(spans[id_].split()) <= 25
        ]
        if not short:
            continue
        best = max(short, key=lambda id_: len(terms & set(normalize_title(spans[id_]).split())))
        draft = _to_claim(
            run,
            f"The study states “{spans[best].strip()}”",
            [best],
            None,
            prompt=run.prompts.repair_reread,
        )
        if draft is None:
            continue
        run.result.claims.append(draft)
        if _verify_and_record(run, draft, spans) is VerificationLabel.SUPPORTS:
            accepted.add(best)
            _place_reread_claim(run, draft)


def _follow_up_coverage(run: _Run, sources: Sequence[PaperSource]) -> None:
    prompt = run.prompts.coverage_followup
    accepted = {claim.claim_id: claim for claim in run.result.accepted_claims()}
    already_covered = {
        i
        for i, labels in run.target_claims.items()
        if any(direct and id_ in accepted for id_, direct in labels.items())
    }
    if prompt is None:
        return
    # A supported claim in every section does not rule out unused primary evidence.
    papers = _followup_sources(run, sources, accepted)
    if not papers:
        return
    evidence = [span for paper in papers for span in abstract_spans(paper)]
    spans = {e.span_id: e.span.text for e in evidence}
    targets = "\n".join(
        f"{i + 1}. {target.heading}"
        + (" (a finding already exists)" if i in already_covered else "")
        for i, target in enumerate(run.targets)
    )
    run.say("Проверяю, что могут добавить ещё не использованные первоисточники…")
    try:
        response = _llm_step(
            run,
            "coverage_followup",
            prompt,
            CoverageFindings,
            {"question": run.question},
            json_schema=expert_schema(list(spans), CoverageFindings),
            question=run.question,
            targets=targets,
            findings="\n".join(c.text for c in accepted.values()),
            evidence="\n".join(_evidence_line(run, e) for e in evidence),
        )
    except LLMOutputError as exc:
        run.warn(f"дополнительное извлечение не получилось: {exc}")
        return
    seen = {claim.text.casefold() for claim in run.result.claims}
    for draft in response.claims:
        if draft.target > len(run.targets) or not set(draft.span_ids) <= spans.keys():
            continue
        claim = _to_claim(run, draft.text, draft.span_ids, None, prompt=prompt)
        if (
            claim is None
            or set(claim.span_ids) != set(draft.span_ids)
            or claim.text.casefold() in seen
        ):
            continue
        seen.add(claim.text.casefold())
        run.result.claims.append(claim)
        if _verify_and_record(run, claim, spans) is VerificationLabel.SUPPORTS:
            run.target_claims.setdefault(draft.target - 1, {})[claim.claim_id] = draft.direct


def _followup_sources(
    run: _Run, sources: Sequence[PaperSource], accepted: Mapping[str, Claim]
) -> list[FoundPaper]:
    papers = run.result.papers
    claimed = {claim.paper_id for claim in run.result.claims}
    unrepresented = [p for p in papers if p.paper.paper_id not in claimed]
    keep_one = len(unrepresented) > 1 or len(papers) < run.settings.max_papers
    held = unrepresented[:1] if keep_one else []
    replaceable = unrepresented[len(held) :]
    available = len(replaceable) + run.settings.max_papers - len(papers)
    query = {w for w in normalize_title(run.question).split() if len(w) >= 5}
    known = {dedupe_key(p) for p in papers}
    leading = [
        p
        for p in run.discovery
        if dedupe_key(p) not in known
        and p.cited_by
        and len(query & set(normalize_title(p.paper.title + " " + p.abstract).split())) >= 2
    ]
    top = sorted(leading, key=lambda paper: paper.cited_by or 0, reverse=True)[:1]
    method_heads = [
        " " + name + " "
        for target in run.targets
        if 1 < len((name := normalize_title(target.heading)).split()) <= 4
    ]
    foundational: list[FoundPaper] = []
    for candidate in run.discovery:
        title = normalize_title(candidate.paper.title)
        if dedupe_key(candidate) in known or len(query & set(title.split())) < 2:
            continue
        if any(heading in f" {title} " for heading in method_heads):
            foundational.append(candidate)
    if foundational:
        top.append(min(foundational, key=lambda p: (p.paper.year is None, p.paper.year or 0)))
    citations = _find_recovery_citations(run, sources, accepted) if available > 0 else []
    extras = [p for p in merge_found(top[:1] + citations + top[1:]) if dedupe_key(p) not in known]
    extras = extras[: max(0, min(available, _FOLLOWUP_PAPERS - len(held)))]
    if not extras and not held:
        held = unrepresented[:1]
    remove_count = max(0, len(papers) + len(extras) - run.settings.max_papers)
    displaced = {p.paper.paper_id for p in replaceable[::-1][:remove_count]}
    run.result.papers = [p for p in papers if p.paper.paper_id not in displaced] + extras
    run.paper_index = {p.paper.paper_id: p for p in run.result.papers}
    run.result.evidence = unique_spans(
        [e for e in run.result.evidence if e.span.paper_id not in displaced]
        + [e for paper in held + extras for e in abstract_spans(paper)]
    )
    return held + extras


def _find_recovery_citations(
    run: _Run, sources: Sequence[PaperSource], accepted: Mapping[str, Claim]
) -> list[FoundPaper]:
    source = next((s for s in sources if isinstance(s, CitationPaperSource)), None)
    if source is None or not accepted:
        return []
    counts = Counter(c.paper_id for c in accepted.values())
    seed = next(
        (
            run.paper_index[id_].paper
            for id_, _ in counts.most_common()
            if run.paper_index[id_].paper.arxiv_id
        ),
        None,
    )
    if seed is None:
        return []
    excluded = {p.paper.arxiv_id or "" for p in run.result.papers}
    run.guard.check_step("search_citations", {"paper": seed.paper_id})
    try:
        with observe("execute_tool", f"search_citations.{source.name}") as span:
            span.set_attribute("scistorm.input_ids", (seed.paper_id,))
            found = source.find_cited_papers(seed, run.question, excluded, _FOLLOWUP_CITATIONS)
            span.set_attribute("scistorm.output_ids", tuple(p.paper.paper_id for p in found))
            return found
    except SourceError as exc:
        run.warn(f"ссылки из «{seed.title}» не удалось разрешить: {exc}")
        return []


def _recheck_citations(run: _Run, sources: Sequence[PaperSource]) -> set[str]:
    """Recheck a stated-condition refusal or an incomplete citation from the same paper."""
    verdicts = {v.claim_id: v for v in run.result.verdicts if v.label is VerificationLabel.NEI}
    accepted_papers = {claim.paper_id for claim in run.result.accepted_claims()}
    literal: list[Claim] = []
    weak: list[Claim] = []
    for candidate in run.result.claims:
        verdict = verdicts.get(candidate.claim_id)
        if verdict is None:
            continue
        if verdict.reason.startswith(_MISSING_CONDITIONS):
            conditions = re.findall(
                r"(?:^|\), )([^()]+?) \(", verdict.reason.removeprefix(_MISSING_CONDITIONS)
            )
            if any(_has_stated_condition(candidate.text, c) for c in conditions):
                literal.append(candidate)
        elif candidate.paper_id in accepted_papers and not verdict.reason.startswith(
            "verifier error"
        ):
            weak.append(candidate)
    weak.sort(
        key=lambda c: not (c.produced_by.prompt_version or "").startswith("mvp/coverage_followup")
    )
    reader = next((source for source in sources if isinstance(source, FullTextPaperSource)), None)
    spans = {e.span_id: e.span.text for e in run.result.evidence}
    rechecked: set[str] = set()
    for original in (literal + weak)[:_CITATION_RECHECKS]:
        ids = list(original.span_ids)
        if original not in literal:
            if reader is None:
                continue
            extra = _reread_span(run, reader, original, spans)
            if extra is None:
                continue
            if extra.span_id in ids:
                continue
            if extra.span_id not in spans:
                run.result.evidence.append(extra)
                spans[extra.span_id] = extra.span.text
            ids = [*ids[:2], extra.span_id]
        claim = _to_claim(run, original.text, ids, original.perspective_id)
        if claim is None:
            continue
        run.say(f"Перепроверяю фрагменты для {original.claim_id}…")
        run.result.claims.append(claim.model_copy(update={"produced_by": original.produced_by}))
        rechecked.add(claim.claim_id)
        if _verify_and_record(run, claim, spans) is VerificationLabel.SUPPORTS:
            _place_reread_claim(run, claim)
    return rechecked


def _reread_span(
    run: _Run, reader: FullTextPaperSource, claim: Claim, spans: Mapping[str, str]
) -> EvidenceSpan | None:
    paper = run.paper_index[claim.paper_id].paper
    if not paper.arxiv_id:
        return None
    run.guard.check_step("reread_source", {"claim": claim.claim_id})
    try:
        with observe("execute_tool", "reread_source") as span:
            span.set_attribute("scistorm.input_ids", (claim.claim_id, paper.paper_id))
            paragraphs = reader.read_full_text(paper)
            span.set_attribute("scistorm.output_count", len(paragraphs))
    except SourceError as exc:
        run.warn(f"не удалось пересмотреть «{paper.title}»: {exc}")
        return None
    chosen = supporting_paragraph(
        claim.text,
        [spans[id_] for id_ in claim.span_ids],
        [p[:_MAX_PARAGRAPH_CHARS] for p in paragraphs],
    )
    if chosen is None:
        return None
    index, text = chosen
    return EvidenceSpan(
        span=Span(
            paper_id=claim.paper_id,
            section_idx=_RECHECK_TEXT_SECTION,
            sent_start=index,
            sent_end=index,
            section_path="arXiv HTML",
            text=text,
        ),
        provider=BUILTIN,
    )


def _place_reread_claim(run: _Run, claim: Claim) -> None:
    text = f" {normalize_title(claim.text)} "
    for index, target in enumerate(run.targets):
        heading = normalize_title(target.heading)
        if heading and f" {heading} " in text:
            run.target_claims.setdefault(index, {})[claim.claim_id] = True
            return
    run.reread_claims.append(claim.claim_id)


def _check_followup_outcome(run: _Run) -> None:
    prompt = run.prompts.coverage_outcome
    accepted = {c.claim_id: c for c in run.result.accepted_claims()}
    late = {
        c.paper_id
        for c in accepted.values()
        if (c.produced_by.prompt_version or "").startswith("mvp/coverage_followup")
    }
    if prompt is None or not late:
        return
    candidate = max((run.paper_index[id_] for id_ in sorted(late)), key=lambda p: p.cited_by or 0)
    if not candidate.cited_by:
        return
    evidence = [
        e
        for e in run.result.evidence
        if e.span.paper_id == candidate.paper.paper_id and e.span.section_idx == 0
    ]
    if not evidence:
        return
    spans = {e.span_id: e.span.text for e in evidence}
    existing = "\n".join(
        c.text for c in accepted.values() if c.paper_id == candidate.paper.paper_id
    )
    run.say("Сверяю, какие результаты первоисточника ещё не отражены…")
    try:
        reply = _llm_step(
            run,
            "coverage_outcome",
            prompt,
            ExpertAnswer,
            {"paper": candidate.paper.paper_id},
            json_schema=expert_schema(list(spans)),
            question=run.question,
            findings=existing,
            evidence="\n".join(_evidence_line(run, e) for e in evidence),
        )
    except LLMOutputError as exc:
        run.warn(f"уточнение результатов не получилось: {exc}")
        return
    fallback = _uncited_transfer_statement(evidence, accepted.values())
    proposed = reply.claims[0] if reply.claims else fallback
    if proposed is None:
        return
    if not set(proposed.span_ids) <= spans.keys():
        return
    claim = _to_claim(run, proposed.text, proposed.span_ids, None, prompt=prompt)
    if claim is None or claim.text.casefold() in {c.text.casefold() for c in accepted.values()}:
        return
    run.result.claims.append(claim)
    if _verify_and_record(run, claim, spans) is VerificationLabel.SUPPORTS:
        _place_reread_claim(run, claim)


def _uncited_transfer_statement(
    evidence: Sequence[EvidenceSpan], accepted: Iterable[Claim]
) -> DraftClaim | None:
    cited_ids = {id_ for claim in accepted for id_ in claim.span_ids}
    for item in evidence:
        passage = item.span.text.strip()
        if (
            item.span_id not in cited_ids
            and len(passage.split()) <= 25
            and _TRANSFER_TERMS.search(passage)
        ):
            return DraftClaim(text=f"The study states “{passage}”", span_ids=[item.span_id])
    return None


def _write(run: _Run, plan: ResearchPlan) -> WriterDraft | None:
    accepted = run.result.accepted_claims()
    if not accepted:
        return None
    perspectives = {f"p{i}": p.name for i, p in enumerate(plan.perspectives)}
    lines = []
    for claim in accepted:
        paper = run.paper_index[claim.paper_id].paper
        year = f", {paper.year}" if paper.year else ""
        group = perspectives.get(claim.perspective_id or "", "")
        lines.append(f"[{claim.claim_id}] ({group}) {claim.text} — {paper.title}{year}")
    run.say("Пишу отчёт по проверенным утверждениям…")
    try:
        return _llm_step(
            run,
            "write",
            run.prompts.writer,
            WriterDraft,
            {"claims": ",".join(c.claim_id for c in accepted)},
            question=run.question,
            claims="\n".join(lines),
        )
    except LLMOutputError as exc:
        run.warn(f"writer не справился, показываю список утверждений: {exc}")
        return None


def _verified_findings(run: _Run) -> str:
    return (
        "\n".join(
            claim.text
            for claim in run.result.accepted_claims()
            if _matches_requested_scope(run, claim)
        )
        or "(none)"
    )


def _coverage_draft(run: _Run) -> WriterDraft:
    accepted = {claim.claim_id: claim for claim in run.result.accepted_claims()}
    ru = bool(re.search("[а-яё]", run.question, re.IGNORECASE))
    missing = (
        "По этой части вопроса подтверждённых данных недостаточно."
        if ru
        else "The verified sources did not answer this part of the question."
    )
    context_label = "Смежные результаты" if ru else "Related evidence"
    outline: list[ReportSection] = []
    summary: list[str] = []

    def cited(claim: Claim) -> str:
        return f"{claim.text.rstrip('.')} [{claim.claim_id}]."

    for index, target in enumerate(run.targets):
        labels = run.target_claims.get(index, {})
        direct = [
            cited(accepted[id_])
            for id_, direct in labels.items()
            if direct and id_ in accepted and _matches_requested_scope(run, accepted[id_])
        ]
        context = [
            cited(accepted[id_])
            for id_, direct in labels.items()
            if id_ in accepted
            and _matches_publication_scope(run, accepted[id_])
            and (not direct or not _matches_requested_scope(run, accepted[id_]))
        ]
        body = ["\n".join(f"- {fact}" for fact in direct)] if direct else [missing]
        if context:
            body += [f"**{context_label}**", "\n".join(f"- {fact}" for fact in context)]
        if direct:
            summary.append(direct[0])
        elif index == 0:
            summary.append(missing)
        outline.append(ReportSection(heading=target.heading, text="\n\n".join(body)))
    additional = [
        cited(accepted[id_])
        for id_ in run.reread_claims
        if id_ in accepted and _matches_publication_scope(run, accepted[id_])
    ]
    if additional:
        heading = "Другие подтверждённые результаты" if ru else "Additional verified findings"
        outline.append(
            ReportSection(heading=heading, text="\n".join(f"- {fact}" for fact in additional))
        )
        if summary == [missing]:
            summary.extend(additional[:1])
    run.say("Собираю отчёт из подтверждённых утверждений по частям вопроса…")
    return WriterDraft(tldr=" ".join(dict.fromkeys(summary[:2])) or missing, sections=outline)


def _matches_requested_scope(run: _Run, claim: Claim) -> bool:
    """Keep results outside explicit publication and minimum-scale filters contextual."""
    question = run.question
    if not _matches_publication_scope(run, claim):
        return False
    boundary = re.search(r"\b(\d+(?:\.\d+)?)\s*[Bb]\s*\+\s*(?:parameter|model)", question)
    if boundary:
        reported = re.findall(r"\b(\d+(?:\.\d+)?)\s*(?:[Bb]\b|billion\b)", claim.text)
        if not any(float(size) >= float(boundary[1]) for size in reported):
            return False
    return True


def _matches_publication_scope(run: _Run, claim: Claim) -> bool:
    peer_review = re.search(
        r"\b(?:what|which|any)\s+peer[- ]reviewed\s+(?:studies|papers|work|research)\b",
        run.question,
        re.IGNORECASE,
    )
    return peer_review is None or run.paper_index[claim.paper_id].paper.peer_reviewed


def _render(run: _Run, draft: WriterDraft | None) -> None:
    accepted = {c.claim_id: c for c in run.result.accepted_claims()}
    papers: dict[str, Paper] = {pid: fp.paper for pid, fp in run.paper_index.items()}
    report = render_report(
        question=run.question,
        draft=draft,
        claims=accepted,
        papers=papers,
        limitations=_limitations(run),
    )
    run.result.report_markdown = report.markdown
    run.result.cited_claim_ids = list(report.cited_claim_ids)
    if report.dropped_markers:
        run.result.warnings.append(
            "writer сослался на непроверенные или несуществующие утверждения, ссылки убраны: "
            + ", ".join(report.dropped_markers)
        )


def _limitations(run: _Run) -> list[str]:
    r = run.result
    full_text = any(
        e.provider == "paperqa" or e.span.section_path == "arXiv HTML" for e in r.evidence
    ) or any(p.paper.text_level is TextLevel.FULL for p in r.papers)
    rejected = len(r.claims) - len(r.accepted_claims())
    items = [
        f"Найдено статей: {len(r.papers)}; фрагментов: {len(r.evidence)}; "
        f"утверждений: {len(r.claims)}, из них не подтвердились проверкой: {rejected}.",
        f"Внутренняя проверка утверждений выполнена моделью {run.verifier_llm.model}.",
    ]
    if any(e.provider in {"storm", "openscholar", "paperqa"} for e in r.evidence):
        items.append(
            "Использованы аннотации и фрагменты внешних систем. "
            "Доступность полных текстов зависит от источника."
        )
    elif not full_text:
        items.append("Работаем по аннотациям статей: детали методов и результатов могут теряться.")
    else:
        items.append("Аннотации дополнены выбранными фрагментами доступных полных текстов.")
    providers = list(dict.fromkeys(e.provider for e in r.evidence))
    if not providers:
        providers = ["нет фрагментов"]
    labels = {"arxiv": "arXiv", "openalex": "OpenAlex"}
    search = " и ".join(labels.get(name, name) for name in run.search_sources)
    items.append(f"Источники доказательств: {', '.join(providers)}. Поиск: {search or 'отключён'}.")
    if r.halted:
        items.append(f"Прогон остановлен досрочно: {r.halted}")
    items += [f"Предупреждение: {w}" for w in r.warnings]
    return items
