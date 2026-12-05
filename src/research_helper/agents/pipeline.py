"""First working version of the research run (T-0007).

Deterministic controller (ADR-0002): plan -> search -> evidence from providers -> expert claims
-> verification -> writer -> render. LLMs propose; code decides what enters the report:
only claims the verifier labels ``SUPPORTS`` can be cited (verify-before-write, ADR-0003).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import zip_longest

from pydantic import BaseModel, ConfigDict, Field

from research_helper.agents.schemas import (
    ExpertAnswer,
    Perspective,
    ResearchPlan,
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
    TextLevel,
    Verification,
    VerificationLabel,
)
from research_helper.sources.base import FoundPaper, PaperSource, merge_found, rank_papers
from research_helper.telemetry.tracing import observe

logger = logging.getLogger(__name__)

ProgressFn = Callable[[str], None]
_CONFIDENCE_PROB = {"high": 0.9, "medium": 0.7, "low": 0.5}
"""The verifier is an LLM, so its confidence is a coarse label, not a calibrated probability."""
_MAX_SEARCH_QUERIES = 5
_MAX_VERIFIER_ABSTRACT_CHARS = 3000  # Leave room for cited passages and reasoning in a 4k window.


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

    @classmethod
    def load(cls, version: str | None = None) -> Prompts:
        """Load current prompts, or one explicit historical version for every role."""
        common_version = "v1" if version is None else version
        return cls(
            planner=load_prompt(f"mvp/planner.{common_version}"),
            expert=load_prompt(f"mvp/expert.{common_version}"),
            verifier=load_prompt(f"mvp/verifier.{common_version}"),
            writer=load_prompt(f"mvp/writer.{common_version}"),
            verifier_scope=load_prompt("mvp/verifier_scope.v1") if version is None else None,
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
    paper_index: dict[str, FoundPaper] = field(default_factory=dict)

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
        with observe("phase", "Поиск статей") as span:
            _discover(run, plan, sources)
            span.set_attribute("scistorm.output_ids", tuple(run.paper_index))
        with observe("phase", "Сбор фрагментов") as span:
            _collect_evidence(run, providers or {})
            span.set_attribute("scistorm.output_ids", tuple(e.span_id for e in run.result.evidence))
        with observe("phase", "Извлечение утверждений") as span:
            _extract_claims(run, plan)
            span.set_attribute("scistorm.output_ids", tuple(c.claim_id for c in run.result.claims))
        with observe("phase", "Проверка утверждений"):
            _verify_claims(run)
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


def _discover(run: _Run, plan: ResearchPlan, sources: Sequence[PaperSource]) -> None:
    queries = list(dict.fromkeys(plan.search_queries[:_MAX_SEARCH_QUERIES]))
    hits: list[FoundPaper] = []
    for source in sources:
        for query in queries:
            run.guard.check_step("search", {"source": source.name, "query": query})
            run.say(f"Ищу в {source.name}: «{query}»")
            try:
                with observe("execute_tool", f"search.{source.name}") as span:
                    found = source.search(query, run.settings.results_per_query)
                    span.set_attribute(
                        "scistorm.output_ids", tuple(p.paper.paper_id for p in found)
                    )
                    hits += found
            except SourceError as exc:
                run.warn(f"{source.name} не ответил на «{query}»: {exc}")
    ranked = rank_papers(merge_found(hits), run.question)[: run.settings.max_papers]
    run.result.papers = ranked
    run.paper_index = {p.paper.paper_id: p for p in ranked}
    run.guard.record_progress(len(ranked))
    run.say(f"Отобрано статей: {len(ranked)} из {len(hits)} найденных")


def _collect_evidence(run: _Run, providers: Mapping[str, EvidenceProvider]) -> None:
    evidence = [span for paper in run.result.papers for span in abstract_spans(paper)]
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
        except SourceError as exc:
            run.warn(f"{name}: {exc}")
            continue
        spans, new_papers = passages_to_evidence(reply, run.result.papers)
        run.result.papers += new_papers
        run.paper_index.update({p.paper.paper_id: p for p in new_papers})
        evidence += spans
        if reply.answer:
            run.result.native_answers[name] = reply.answer
        run.result.provider_notes += [f"{name}: {note}" for note in reply.notes]
        run.guard.record_progress(len(spans))
        run.say(f"{name}: {len(spans)} фрагментов за {reply.seconds:.0f} с")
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


def _to_claim(run: _Run, text: str, span_ids: list[str], perspective_id: str) -> Claim | None:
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
        produced_by=ModelRef(model=run.llm.model, prompt_version=run.prompts.expert.name),
    )


def _verify_claim(run: _Run, claim: Claim, fragments: str) -> tuple[VerifierVerdict, str]:
    prompt = run.prompts.verifier
    try:
        verdict = _llm_step(
            run,
            "verify",
            prompt,
            VerifierVerdict,
            {"claim": claim.claim_id},
            client=run.verifier_llm,
            claim=claim.text,
            fragments=fragments,
        )
        scope_prompt = run.prompts.verifier_scope
        if verdict.label == "SUPPORTS" and scope_prompt is not None:
            prompt = scope_prompt
            abstract = run.paper_index[claim.paper_id].abstract[:_MAX_VERIFIER_ABSTRACT_CHARS]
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
            if scope.missing_conditions:
                reason = "Missing study conditions — " + ", ".join(scope.missing_conditions)
                verdict = VerifierVerdict(label="NEI", confidence=verdict.confidence, reason=reason)
    except LLMOutputError as exc:
        verdict = VerifierVerdict(label="NEI", confidence="low", reason=f"verifier error: {exc}")
    return verdict, prompt.name


def _verify_claims(run: _Run) -> None:
    spans = {e.span_id: e.span for e in run.result.evidence}
    model = run.verifier_llm.model
    if run.result.claims:
        run.say(f"Проверяю утверждения ({model})…")
    for claim in run.result.claims:
        fragments = "\n".join(f"[{sid}] {spans[sid].text}" for sid in claim.span_ids)
        with observe(
            "phase",
            f"Проверка {claim.claim_id}",
            attributes={
                "scistorm.input_ids": (claim.claim_id, *claim.span_ids),
            },
        ) as span:
            verdict, prompt = _verify_claim(run, claim, fragments)
            span.set_attribute("scistorm.eval.label", verdict.label)
            span.set_attribute("scistorm.eval.confidence", verdict.confidence)
        verifier = ModelRef(model=model, prompt_version=prompt)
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
        if label is VerificationLabel.SUPPORTS:
            run.guard.record_progress(1)
    accepted = len(run.result.accepted_claims())
    run.say(f"Проверено: подтверждено {accepted} из {len(run.result.claims)}")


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
    full_text = any(e.provider == "paperqa" for e in r.evidence) or any(
        p.paper.text_level is TextLevel.FULL for p in r.papers
    )
    rejected = len(r.claims) - len(r.accepted_claims())
    items = [
        f"Найдено статей: {len(r.papers)}; фрагментов: {len(r.evidence)}; "
        f"утверждений: {len(r.claims)}, из них не подтвердились проверкой: {rejected}.",
        f"Утверждения проверяла та же локальная модель ({r.model}), а не независимый судья.",
    ]
    if not full_text:
        items.append("Работаем по аннотациям статей: детали методов и результатов могут теряться.")
    providers = [BUILTIN, *r.settings.providers]
    items.append(f"Источники доказательств: {', '.join(providers)}; поиск — OpenAlex и arXiv.")
    if r.halted:
        items.append(f"Прогон остановлен досрочно: {r.halted}")
    items += [f"Предупреждение: {w}" for w in r.warnings]
    return items
