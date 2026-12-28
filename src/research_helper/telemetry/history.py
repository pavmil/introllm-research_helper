"""Persist completed trace trees and compute metrics over a bounded history query."""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from math import ceil
from pathlib import Path

from pydantic import BaseModel

from research_helper.telemetry.tracing import SpanRecord, TraceRecord

DEFAULT_HISTORY_PATH = Path("data/traces.sqlite3")
HISTORY_LIMIT = 500
PAGE_SIZE = 50


class TraceHistory:
    """Store local run metadata and scope reads by the owner from the web session."""

    def __init__(self, path: Path = DEFAULT_HISTORY_PATH) -> None:
        self.path = path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            with connection:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS traces_v1 (
                        id TEXT PRIMARY KEY, owner TEXT NOT NULL, started_ns INTEGER NOT NULL,
                        payload TEXT NOT NULL
                    )
                    """)
                connection.execute("""
                    CREATE INDEX IF NOT EXISTS traces_v1_owner_started
                    ON traces_v1(owner, started_ns DESC)
                    """)
                yield connection
        finally:
            connection.close()

    def save(self, owner: str, record: TraceRecord) -> None:
        """Insert a completed turn atomically, allowing repeated delivery."""
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO traces_v1 VALUES (?, ?, ?, ?)",
                (record.id, owner, record.root.start_ns, record.model_dump_json()),
            )

    def recent(self, owner: str) -> list[TraceRecord]:
        """Return the owner's recent runs, newest first."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM traces_v1 WHERE owner = ? "
                "ORDER BY started_ns DESC, id LIMIT ?",
                (owner, HISTORY_LIMIT),
            ).fetchall()
        return [TraceRecord.model_validate_json(payload) for (payload,) in rows]

    def get(self, owner: str, trace_id: str) -> TraceRecord | None:
        """Load a trace only when it belongs to the caller's scope."""
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM traces_v1 WHERE owner = ? AND id = ?",
                (owner, trace_id),
            ).fetchone()
        return TraceRecord.model_validate_json(row[0]) if row else None

    def page(self, owner: str, page: int) -> tuple[list[TraceRecord], int, int]:
        """List saved turns with one-based pagination, independent of the metrics window."""
        with self._connect() as db:
            count = db.execute("SELECT COUNT(*) FROM traces_v1 WHERE owner = ?", (owner,))
            pages = max(1, ceil(count.fetchone()[0] / PAGE_SIZE))
            current = min(max(page, 1), pages)
            rows = db.execute(
                "SELECT payload FROM traces_v1 WHERE owner = ? "
                "ORDER BY started_ns DESC, id LIMIT ? OFFSET ?",
                (owner, PAGE_SIZE, (current - 1) * PAGE_SIZE),
            ).fetchall()
        return [TraceRecord.model_validate_json(payload) for (payload,) in rows], current, pages

    def session(self, owner: str, session_id: str) -> list[TraceRecord]:
        """Load every saved turn of the owner's conversation."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT payload FROM traces_v1 WHERE owner = ? "
                "AND json_extract(payload, '$.session_id') = ? ORDER BY started_ns, id",
                (owner, session_id),
            ).fetchall()
        return [TraceRecord.model_validate_json(payload) for (payload,) in rows]


class Totals(BaseModel):
    """Summarize measured totals for a run or session."""

    models: tuple[str, ...]
    prompts: tuple[str, ...]
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    incomplete_cost: bool
    seconds: float | None
    evaluations: dict[str, int]


def _number(span: SpanRecord, key: str) -> float | int | None:
    value = span.attributes.get(key)
    return value if isinstance(value, (float, int)) and not isinstance(value, bool) else None


def _sum(spans: Sequence[SpanRecord], key: str) -> float | None:
    values = [v for span in spans if (v := _number(span, key)) is not None]
    return sum(values) if values else None


def _operation(span: SpanRecord) -> str:
    return str(span.attributes.get("gen_ai.operation.name", ""))


def _token_spans(trace: TraceRecord) -> list[SpanRecord]:
    # Ollama attempts provide the most precise counts. An agent's totals are a fallback
    # for compatible LLM clients that do not emit chat spans.
    chat_parents = {span.parent_id for span in trace.spans if _operation(span) == "chat"}
    return [
        span
        for span in trace.spans
        if _operation(span) == "chat"
        or (_operation(span) == "invoke_agent" and span.parent_id and span.id not in chat_parents)
    ]


def totals(traces: Sequence[TraceRecord]) -> Totals:
    """Compute usage once per underlying call, and retain missing measurement information."""
    spans = [span for trace in traces for span in trace.spans]
    calls = [span for trace in traces for span in _token_spans(trace)]
    tools = [span for span in spans if _operation(span) == "execute_tool"]
    metered = [*calls, *(span for span in tools if "scistorm.llm_calls" in span.attributes)]
    evals = Counter(
        str(span.attributes["scistorm.eval.label"])
        for span in spans
        if "scistorm.eval.label" in span.attributes
    )
    return Totals(
        models=tuple(
            sorted(
                {
                    str(s.attributes["gen_ai.request.model"])
                    for s in spans
                    if s.attributes.get("gen_ai.request.model")
                }
            )
        ),
        prompts=tuple(
            sorted(
                {
                    str(s.attributes["scistorm.prompt_version"])
                    for s in spans
                    if s.attributes.get("scistorm.prompt_version")
                }
            )
        ),
        input_tokens=_sum(metered, "gen_ai.usage.input_tokens"),
        output_tokens=_sum(metered, "gen_ai.usage.output_tokens"),
        cost_usd=_sum([*calls, *tools], "scistorm.cost_usd"),
        incomplete_cost=any(
            _number(s, "scistorm.cost_usd") is None or s.attributes.get("scistorm.incomplete_cost")
            for s in [*calls, *tools]
        ),
        seconds=sum(t.root.seconds or 0 for t in traces) if traces else None,
        evaluations=dict(evals),
    )


class Distribution(BaseModel):
    """Observed nearest-rank percentiles and sample count."""

    count: int
    p50: float | None
    p95: float | None


def distribution(values: Sequence[float]) -> Distribution:
    """Compute nearest-rank percentiles for observed values only."""
    ordered = sorted(values)
    n = len(ordered)
    return Distribution(
        count=n,
        p50=ordered[ceil(n * 0.5) - 1] if n else None,
        p95=ordered[ceil(n * 0.95) - 1] if n else None,
    )


class HistoryMetrics(BaseModel):
    """Metrics over the trace owners and time window represented by the query."""

    latency: Distribution
    llm_latency: Distribution
    ttft: Distribution
    steps: Distribution
    known_cost_per_request: Distribution
    failed_runs: int
    step_errors: int
    tool_errors: int
    tools: int
    loop_stops: int
    budget_stops: int
    repaired: int
    paths: dict[tuple[str, ...], int]
    usage: Totals


def summarize(traces: Sequence[TraceRecord]) -> HistoryMetrics:
    """Aggregate a set of completed traces for the history dashboard."""
    spans = [span for trace in traces for span in trace.spans]
    chats = [s for s in spans if _operation(s) == "chat"]
    tools = [s for s in spans if _operation(s) == "execute_tool"]
    errors = [s for s in spans if s.status == "error"]
    stops = Counter(str(s.attributes.get("scistorm.halt_type", "")) for s in spans)
    costs = [v for trace in traces if (v := totals([trace]).cost_usd) is not None]
    paths = Counter(
        tuple(s.name for s in trace.spans[1:] if _operation(s) in {"invoke_agent", "execute_tool"})
        for trace in traces
    )
    return HistoryMetrics(
        latency=distribution([v for t in traces if (v := t.root.seconds) is not None]),
        llm_latency=distribution([v for s in chats if (v := s.seconds) is not None]),
        ttft=distribution(
            [v for s in chats if (v := _number(s, "scistorm.ttft_seconds")) is not None]
        ),
        steps=distribution(
            [v for t in traces if (v := _number(t.root, "scistorm.steps")) is not None]
        ),
        known_cost_per_request=distribution(costs),
        failed_runs=sum(t.root.status == "error" for t in traces),
        step_errors=sum(s.parent_id is not None for s in errors),
        tool_errors=sum(s.status == "error" for s in tools),
        tools=len(tools),
        loop_stops=stops["LoopDetectedError"],
        budget_stops=stops["BudgetExceededError"],
        repaired=sum(s.attributes.get("scistorm.repaired") is True for s in spans),
        paths=dict(paths),
        usage=totals(traces),
    )
