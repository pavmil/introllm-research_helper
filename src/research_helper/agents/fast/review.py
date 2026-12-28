"""Compact, source-grounded review using the existing ledger, guard and renderer."""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from research_helper.agents import pipeline as p
from research_helper.agents.schemas import (
    CoverageTarget,
    DraftClaim,
    Perspective,
    ResearchPlan,
    VerifierVerdict,
)
from research_helper.controller import LoopGuard
from research_helper.errors import AgentHaltError, LLMOutputError, SourceError
from research_helper.llm.client import LLMClient
from research_helper.llm.prompts import load_prompt
from research_helper.llm.schema import wire_schema
from research_helper.providers.base import EvidenceProvider, abstract_spans, unique_spans
from research_helper.schemas.ledger import Claim, ModelRef, Verification, VerificationLabel
from research_helper.sources.arxiv import ArxivSource
from research_helper.sources.base import (
    FoundPaper,
    PaperSource,
    dedupe_key,
    merge_found,
    normalize_title,
    rank_papers,
)
from research_helper.telemetry.tracing import observe

from . import grounding as g

PLAN = load_prompt("fast/plan.v2")
EXTRACT = load_prompt("fast/extract.v2")
LEAN_PLAN = load_prompt("fast/plan.v3")
LEAN_EXTRACT = load_prompt("fast/extract.v3")
QUALITY_PLAN = load_prompt("fast/plan.v4")
QUALITY_EXTRACT = load_prompt("fast/extract.v4")
QUALITY_VERIFY = load_prompt("fast/verify.v3")
QUALITY_SCOPE = load_prompt("fast/scope.v3")
VERIFY = load_prompt("fast/verify.v2")
SCOPE = load_prompt("fast/scope.v2")
# Keep room for structured output and reasoning in the 4096-token verifier window.
BATCH_BYTES = 6400
FIRST_PAPERS = 6
EXTRA_PAPERS = 2
RECOVERY = 65  # Do not begin optional recovery close to the question deadline.


class Aspect(BaseModel):
    heading: str = Field(min_length=1, max_length=100)
    query: str = Field(min_length=2, max_length=100)


class Plan(BaseModel):
    names: list[str] = Field(default_factory=list, max_length=3)
    clarify: str = Field(default="", max_length=240)
    aspects: list[Aspect] = Field(max_length=3)
    extra: str = Field(max_length=100)


class _Decision(BaseModel):
    action: Literal["research", "clarify", "insufficient"]
    reply: str = Field(max_length=420)
    names: list[str] = Field(max_length=3)
    aspects: list[Aspect] = Field(max_length=3)
    extra: str = Field(max_length=100)


@dataclass
class _FastRun(p._Run):
    names: list[str] = field(default_factory=list)
    clarification: str = ""
    quality: bool = False
    compact: bool = False
    insufficient: bool = False
    shown: set[str] = field(default_factory=set)
    rejected: list[str] = field(default_factory=list)


class Finding(DraftClaim):
    target: int = Field(ge=1, le=3)
    text: str = Field(min_length=10, max_length=400)
    span_ids: list[str] = Field(min_length=1, max_length=2)


class Findings(BaseModel):
    claims: list[Finding] = Field(max_length=4)
    partial: list[int] = Field(max_length=3)


class Check(VerifierVerdict):
    id: str
    reason: str


class Checks(BaseModel):
    verdicts: list[Check] = Field(max_length=4)


class Audit(BaseModel):
    id: str
    missing: str


class Audits(BaseModel):
    audits: list[Audit] = Field(max_length=4)


class Search:
    """One sequential queue per source. Reuse successful responses within the batch."""

    quality = False
    compact = False
    settings = p.ResearchSettings(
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

    def find(self, run: _FastRun, queries: list[str]) -> list[FoundPaper]:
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
    compact = True


def _add(run: _FastRun, papers: list[FoundPaper], maximum: int) -> None:
    known = {dedupe_key(row) for row in run.result.papers}
    titles = {normalize_title(row.paper.title) for row in run.result.papers}
    for row in papers:
        if len(run.result.papers) >= maximum:
            break
        pid = row.paper.paper_id
        title = normalize_title(row.paper.title)
        if (
            row.paper.is_retracted
            or pid in run.paper_index
            or dedupe_key(row) in known
            or title in titles
        ):
            continue
        known.add(dedupe_key(row))
        titles.add(title)
        run.paper_index[pid] = row
        run.result.papers.append(row)
        run.result.evidence.extend(abstract_spans(row))
        run.guard.record_progress()


def _extract(run: _FastRun, targets: list[int], *, retry: bool) -> tuple[list[Claim], list[int]]:
    papers = run.result.papers[::-1] if retry else run.result.papers
    focus = [run.targets[i - 1] for i in targets]
    topic = g.terms(run.question + " " + " ".join(t.query for t in focus))
    names = g.mentions(" ".join(t.heading for t in focus), run.names) or run.names
    papers = g.relevant_papers(papers, focus, run.names)
    groups = [
        g.ranked_spans(
            [e for e in run.result.evidence if e.span.paper_id == r.paper.paper_id],
            topic,
            names,
            run.shown,
        )
        for r in papers
    ]
    spans = [s for group in zip_longest(*groups) for s in group if s is not None]
    # Group by paper and write each title only once. Keep original IDs and sentence order.
    headers = {
        r.paper.paper_id: f"Paper: {r.paper.title} ({r.paper.year or 'n/a'})" for r in papers
    }
    space = run.settings.max_evidence_chars - sum(len(h) + 1 for h in headers.values())
    chosen = p.select_evidence(spans, space, cost=lambda e: len(e.span_id) + len(e.span.text) + 4)
    if not chosen:
        run.say("Нет подходящих фрагментов по запрошенным объектам")
        return [], []
    ids = {e.span_id for e in chosen}
    cited = {sid for c in run.result.accepted_claims() for sid in c.span_ids}
    unused = any(
        e.span_id not in cited and topic.intersection(g.terms(e.span.text)) for e in chosen
    )
    if (
        retry
        and ids <= run.shown
        and (run.compact or (not run.rejected and not (cited and unused)))
    ):
        run.say("Дополнительных фрагментов нет, повторное извлечение пропущено")
        return [], []
    run.shown.update(ids)
    # Short references are local to one extraction. Only real ledger IDs leave this step.
    aliases = {sid: f"S{i}" if run.compact else sid for i, sid in enumerate(sorted(ids), 1)}
    original = {value: key for key, value in aliases.items()}
    lines = []
    for pid, header in headers.items():
        subset = [e for e in run.result.evidence if e.span.paper_id == pid and e.span_id in ids]
        if subset:
            lines.append(header)
            lines.extend(f"[{aliases[e.span_id]}] {e.span.text}" for e in subset)
    schema = wire_schema(Findings)
    if retry:
        # Spend the optional pass on the two highest priority gaps only.
        schema["properties"]["claims"]["maxItems"] = 2
    props = schema["properties"]["claims"]["items"]["properties"]
    props["span_ids"]["items"] = {"type": "string", "enum": sorted(original)}
    props["target"]["enum"] = targets
    reply = p._llm_step(
        run,
        "fast_recovery" if retry else "fast_extract",
        QUALITY_EXTRACT if run.quality else LEAN_EXTRACT if run.compact else EXTRACT,
        Findings,
        {"targets": str(targets)},
        json_schema=schema,
        question=run.question,
        targets=json.dumps({i: run.targets[i - 1].heading for i in targets}, ensure_ascii=False),
        previous=p._verified_findings(run) + "\nIssues to correct: " + " | ".join(run.rejected[:4]),
        maximum="two" if retry else "four",
        evidence="\n".join(lines),
    )
    if retry:
        reply = reply.model_copy(update={"claims": reply.claims[:2]})
    if run.compact:
        resolved = [
            c.model_copy(update={"span_ids": [original[sid] for sid in c.span_ids]})
            for c in reply.claims
            if all(sid in original for sid in c.span_ids)
        ]
        reply = reply.model_copy(update={"claims": resolved})
    return _admit(run, reply, targets, ids), reply.partial


def _admit(run: _FastRun, reply: Findings, targets: list[int], ids: set[str]) -> list[Claim]:
    seen = list(run.result.accepted_claims())
    spans = {e.span_id: e.span.text for e in run.result.evidence}
    headings = [t.heading for t in run.targets]
    added = []
    for draft in reply.claims:
        text = g.clean_finding(draft.text, headings)
        if not text or draft.target not in targets or not set(draft.span_ids) <= ids:
            continue
        claim = p._to_claim(
            run,
            text,
            draft.span_ids,
            None,
            prompt=QUALITY_EXTRACT if run.quality else LEAN_EXTRACT if run.compact else EXTRACT,
        )
        if claim is None or set(claim.span_ids) != set(draft.span_ids):
            continue
        if not p._matches_requested_scope(run, claim):
            continue
        if any(
            c.text.casefold() == claim.text.casefold()
            or (c.paper_id == claim.paper_id and g.duplicate(c.text, claim.text))
            for c in seen
        ):
            continue
        if run.quality and not g.preserves_quantities(text, [spans[s] for s in claim.span_ids]):
            run.rejected.append(f"{claim.paper_id}: check numeric units and upper/lower bounds")
            run.say(f"Пропущен тезис с несовпадающей величиной или границей, раздел {draft.target}")
            continue
        if not g.attributable(
            claim.text,
            headings[draft.target - 1] + " " + run.targets[draft.target - 1].query,
            run.names,
            run.paper_index[claim.paper_id].paper.title,
            [spans[s] for s in claim.span_ids],
        ):
            run.say(f"Пропущен тезис без привязки к методу, раздел {draft.target}")
            continue
        seen.append(claim)
        run.result.claims.append(claim)
        run.target_claims.setdefault(draft.target - 1, {})[claim.claim_id] = True
        added.append(claim)
    return added


def _batches(run: _FastRun, claims: list[Claim], *, scope: bool) -> list[list[dict[str, object]]]:
    spans = {e.span_id: e.span.text for e in run.result.evidence}
    groups: list[list[dict[str, object]]] = []
    used = 0
    included: set[str] = set()
    for claim in claims:
        source = run.paper_index[claim.paper_id]
        aspect = next(
            run.targets[i].heading for i, ids in run.target_claims.items() if claim.claim_id in ids
        )
        item: dict[str, object] = {
            "id": claim.claim_id,
            "claim": claim.text,
            "aspect": aspect,
            "title": source.paper.title,
        }
        if scope:
            item["paper_id"] = claim.paper_id
            # Provider-only papers may have a source excerpt but no indexed abstract.
            abstract = source.abstract or " ".join(
                e.span.text for e in run.result.evidence if e.span.paper_id == claim.paper_id
            )
            item["abstract"] = abstract[:3000]
        else:
            item.update(
                year=source.paper.year,
                fragments=[spans[s] for s in claim.span_ids],
            )
        size = len(json.dumps(item, ensure_ascii=False).encode()) + 2
        if scope and claim.paper_id in included:
            brief = {key: value for key, value in item.items() if key != "abstract"}
            shorter = len(json.dumps(brief, ensure_ascii=False).encode()) + 2
            if used + shorter <= BATCH_BYTES:
                item, size = brief, shorter
        if size > BATCH_BYTES:
            run.warn(f"{claim.claim_id}: превышен контекст проверки")
            continue
        if not groups or used + size > BATCH_BYTES:
            groups.append([])
            included.clear()
            used = 0
        included.add(claim.paper_id)
        groups[-1].append(item)
        used += size
    return groups


def _verify(run: _FastRun, claims: list[Claim]) -> None:
    verify = QUALITY_VERIFY if run.quality else VERIFY
    checks: dict[str, Check] = {}
    audits: dict[str, str] = {}
    for batch in _batches(run, claims, scope=False):
        keys = {str(row["id"]) for row in batch}
        reply = p._llm_step(
            run,
            "fast_verify",
            verify,
            Checks,
            {"ids": str(sorted(keys))},
            client=run.verifier_llm,
            question=run.question,
            items=json.dumps(batch, ensure_ascii=False),
        )
        counts = Counter(v.id for v in reply.verdicts)
        checks.update({v.id: v for v in reply.verdicts if v.id in keys and counts[v.id] == 1})
    supported = [
        c for c in claims if c.claim_id in checks and checks[c.claim_id].label == "SUPPORTS"
    ]
    for batch in _batches(run, supported, scope=True):
        keys = {str(row["id"]) for row in batch}
        review = p._llm_step(
            run,
            "fast_scope",
            QUALITY_SCOPE if run.quality else SCOPE,
            Audits,
            {"ids": str(sorted(keys))},
            client=run.verifier_llm,
            question=run.question,
            items=json.dumps(batch, ensure_ascii=False),
        )
        audit_counts = Counter(a.id for a in review.audits)
        audits.update(
            {a.id: a.missing for a in review.audits if a.id in keys and audit_counts[a.id] == 1}
        )
    for claim in claims:
        v = checks.get(claim.claim_id)
        if v is None:
            v = Check(id=claim.claim_id, label="NEI", reason="No unique verdict", confidence="low")
        if v.label == "SUPPORTS" and audits.get(v.id) != "":
            v = Check(
                id=v.id, label="NEI", reason=audits.get(v.id, "No unique audit"), confidence="low"
            )
        if v.label != "SUPPORTS":
            run.rejected.append(f"{claim.paper_id}: {v.reason[:120]}")
        label = VerificationLabel(v.label)
        run.result.verdicts.append(
            p.ClaimVerdict(claim_id=v.id, label=label, confidence=v.confidence, reason=v.reason)
        )
        ref = ModelRef(model=run.verifier_llm.model, prompt_version=verify.name)
        for sid in claim.span_ids:
            run.result.verifications.append(
                Verification(
                    claim_id=v.id,
                    span_id=sid,
                    label=label,
                    verifier=ref,
                    prob=p._CONFIDENCE_PROB[v.confidence],
                )
            )
        if v.label == "SUPPORTS":
            run.guard.record_progress()


def _start(run: _FastRun, search: Search) -> tuple[str, list[int]]:
    if run.compact:
        decision = p._llm_step(
            run,
            "fast_plan",
            QUALITY_PLAN if run.quality else LEAN_PLAN,
            _Decision,
            {"question": run.question},
            question=run.question,
        )
        if decision.action != "research":
            text = " ".join(decision.reply.split())
            if not text or any(c in text for c in "[]<>") or "://" in text:
                raise LLMOutputError("Invalid request for information")
            run.insufficient = decision.action == "insufficient"
            run.clarification = (
                text if run.insufficient or text.endswith("?") else text.rstrip(".") + "?"
            )
            run.say(f"Decision: {decision.action}")
            return "", []
        plan = Plan(names=decision.names, aspects=decision.aspects, extra=decision.extra)
    else:
        schema = wire_schema(Plan)
        schema["required"] = list(schema["properties"])
        plan = p._llm_step(
            run,
            "fast_plan",
            PLAN,
            Plan,
            {"question": run.question},
            question=run.question,
            json_schema=schema,
        )
    if plan.clarify.strip() and not plan.aspects:
        followup = " ".join(plan.clarify.split())
        if not followup.endswith("?") or any(c in followup for c in "[]<>:/"):
            raise LLMOutputError("Invalid clarification")
        run.clarification = followup
        return "", []
    queries = [a.query.strip() for a in plan.aspects]
    if not queries or any(not normalize_title(q) for q in queries):
        raise LLMOutputError("Invalid English query")
    run.names = g.subjects(run.question, plan.names)
    initial = g.searches(run.names, queries)
    run.say("Запросы первого прохода: " + " | ".join(initial))
    run.targets = [
        CoverageTarget(heading=a.heading, question=run.question, query=q, reference="")
        for a, q in zip(plan.aspects, queries, strict=True)
    ]
    run.result.plan = ResearchPlan(
        search_queries=initial,
        perspectives=[Perspective(name=a.heading, questions=[run.question]) for a in plan.aspects],
    )
    run.say("Запрашиваю статьи по аспектам вопроса")
    found = search.find(run, initial)
    run.discovery = g.shortlist(found, run.targets, run.names, len(found))
    first_limit = max(1, run.settings.max_papers - EXTRA_PAPERS)
    _add(run, run.discovery, first_limit)
    if run.settings.providers:
        with observe("phase", "Внешние источники"):
            passages = p._external_evidence(run, search.providers, bounded=True)
            run.result.evidence = unique_spans([*run.result.evidence, *passages])
    targets = list(range(1, len(run.targets) + 1))
    run.say(f"Отобрано статей: {len(run.result.papers)}. Извлекаю тезисы")
    candidates, partial = _extract(run, targets, retry=False)
    run.say(f"Проверяю тезисы: {len(candidates)}")
    _verify(run, candidates)
    verified = {c.claim_id for c in run.result.accepted_claims()}
    gaps = [
        i
        for i in targets
        if i in partial or not verified.intersection(run.target_claims.get(i - 1, {}))
    ]
    gaps.sort(key=lambda i: bool(verified.intersection(run.target_claims.get(i - 1, {}))))
    fallback = [queries[i - 1] for i in gaps] + [plan.extra]
    extra = next((q for q in fallback if normalize_title(q) not in run.searched and q.strip()), "")
    return extra, gaps


def review(
    question: str,
    writer: LLMClient,
    judge: LLMClient,
    search: Search,
    guard: LoopGuard,
    *,
    clock: Callable[[], float] = time.monotonic,
    recovery_seconds: float = 0,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[p.ResearchResult, p.ResearchResult, bool]:
    """Run a bounded paired review. Unverified drafts can never reach the renderer."""
    started = clock()
    settings = search.settings
    run = _FastRun(
        question=question.strip(),
        compact=search.compact,
        quality=search.quality,
        search_sources=tuple(source.name for source in search.sources),
        settings=settings,
        llm=writer,
        verifier_llm=judge,
        guard=guard,
        prompts=p.Prompts.load(),
        progress=on_progress or (lambda _: None),
        clock=clock,
        result=p.ResearchResult(
            question=question.strip(),
            model=writer.model,
            verifier_model=judge.model,
            settings=settings,
        ),
    )

    def snapshot() -> p.ResearchResult:
        shadow = replace(run, result=run.result.model_copy(deep=True))
        if run.clarification:
            title = (
                "Уточнение"
                if any("а" <= c <= "я" for c in run.question.lower())
                else "Clarification"
            )
            if run.insufficient:
                title = (
                    "Недостаточно данных" if title == "Уточнение" else "Insufficient information"
                )
            shadow.result.report_markdown = f"## {title}\n\n{run.clarification}"
        else:
            draft = p._coverage_draft(shadow) if run.targets else None
            if draft and shadow.result.accepted_claims():
                # Do not lead with the missing-data placeholder when a later aspect has evidence.
                direct = [
                    section.text.splitlines()[0][2:]
                    for section in draft.sections
                    if section.text.startswith("- ")
                ]
                if direct:
                    draft = draft.model_copy(update={"tldr": " ".join(dict.fromkeys(direct[:2]))})
            p._render(shadow, draft)
        shadow.result.usage = guard.usage()
        shadow.result.seconds = clock() - started
        return shadow.result

    before = None
    reached = False
    try:
        with observe("phase", "Первый проход"):
            extra, gaps = _start(run, search)
        before = snapshot()
        reached = not run.clarification
        run.say(f"Пробелов по результатам проверки: {len(gaps)}")
        # Estimate a complete extra extraction and verification from this machine's first pass.
        first_cost = sum(t.seconds for t in before.traces if t.step != "fast_plan")
        required = max(recovery_seconds, first_cost) if recovery_seconds else 0
        if gaps and guard.budget.max_wall_seconds - guard.usage().wall_seconds >= required:
            guard.check_step("fast_gap", {"gaps": str(gaps)})
            focus = [run.targets[i - 1] for i in (gaps[:2] if run.compact else gaps)]
            names = g.mentions(" ".join(t.heading for t in focus), run.names) or run.names
            if len(run.result.papers) >= settings.max_papers:
                extra = ""
            # The critic can reuse the first-pass pool before asking for another network call.
            if run.compact:
                remaining = [
                    row for row in run.discovery if row.paper.paper_id not in run.paper_index
                ]
                topics = g.terms(" ".join(t.query for t in focus))
                candidates_local = g.relevant_papers(remaining, focus, names)
                if run.quality and names:
                    # A paper for one missing subject cannot close another subject's gap.
                    if all(
                        any(g.mentions(r.paper.title, [n]) for r in candidates_local) for n in names
                    ):
                        extra = ""
                elif any(
                    g.mentions(row.paper.title, names)
                    or (topics and topics <= g.terms(row.paper.title + " " + row.abstract))
                    for row in candidates_local
                ):
                    extra = ""
                channel = "+".join(run.search_sources) if extra else "локальные фрагменты"
                run.say(f"Дополнительная проверка разделов {gaps[:2]} · {channel}")
            fresh = search.find(run, [extra]) if extra else []
            candidates_pool = merge_found([*fresh, *run.discovery])
            _add(
                run,
                g.shortlist(candidates_pool, focus, names, len(candidates_pool)),
                settings.max_papers,
            )
            if guard.budget.max_wall_seconds - guard.usage().wall_seconds >= required:
                candidates, _ = _extract(run, gaps[:2], retry=True)
                _verify(run, candidates)
            else:
                run.warn("Недостаточно времени на повторное извлечение")
        elif gaps:
            run.warn("Недостаточно времени на дополнительный поиск")
    except (AgentHaltError, LLMOutputError, SourceError) as exc:
        run.result.halted = type(exc).__name__
        run.warn(f"Остановка: {run.result.halted}")
    after = snapshot()
    return before or after, after, reached
