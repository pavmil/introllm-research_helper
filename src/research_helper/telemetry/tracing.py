"""Capture one OTel trace per research turn without recording prompt or response bodies."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import time_ns
from typing import Literal

import httpx
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.trace import INVALID_SPAN, SpanKind, Status, StatusCode
from opentelemetry.trace import Span as OTSpan
from opentelemetry.util.types import Attributes
from pydantic import BaseModel, ConfigDict

type RecordedValue = str | int | float | bool | tuple[str, ...]


def _record_attributes(attributes: Attributes) -> dict[str, RecordedValue]:
    values: dict[str, RecordedValue] = {}
    for key, value in (attributes or {}).items():
        if isinstance(value, (str, bool, int, float)):
            values[key] = value
        elif isinstance(value, (tuple, list)):
            values[key] = tuple(str(item) for item in value)
    return values


class SpanRecord(BaseModel):
    """The metadata needed to display one span and aggregate its measurements."""

    model_config = ConfigDict(frozen=True)

    id: str
    parent_id: str | None
    name: str
    start_ns: int
    end_ns: int | None = None
    status: Literal["running", "complete", "error"] = "running"
    attributes: dict[str, RecordedValue]

    @property
    def seconds(self) -> float | None:
        return None if self.end_ns is None else (self.end_ns - self.start_ns) / 1e9


class TraceRecord(BaseModel):
    """A turn linked to its conversation and trace tree."""

    id: str
    session_id: str
    spans: tuple[SpanRecord, ...]

    @property
    def root(self) -> SpanRecord:
        return self.spans[0]


class _CaptureProcessor(SpanProcessor):
    def __init__(self, capture: TraceCapture) -> None:
        self.capture = capture

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        self.capture.update(span)

    def on_end(self, span: ReadableSpan) -> None:
        self.capture.update(span)


class TraceCapture:
    """Collect a synchronous turn using a dedicated SDK tracer provider and processor."""

    def __init__(self, session_id: str, emit: Callable[[TraceRecord], None]) -> None:
        self.session_id = session_id
        self.emit = emit
        self.records: dict[str, SpanRecord] = {}
        self._lock = Lock()
        self.trace_id = ""
        provider = TracerProvider(
            resource=Resource.create({"service.name": "scistorm"}), shutdown_on_exit=False
        )
        provider.add_span_processor(_CaptureProcessor(self))
        self.tracer = provider.get_tracer("research_helper.telemetry")

    @contextmanager
    def turn(self, model: str) -> Iterator[OTSpan]:
        """Start a root span and activate tracing in the current worker."""
        token = _active.set(self)
        try:
            with observe(
                "invoke_agent",
                "SciStorm",
                attributes={"gen_ai.request.model": model},
                context=Context(),
            ) as span:
                yield span
        finally:
            _active.reset(token)

    def update(self, span: ReadableSpan) -> None:
        """Publish an immutable snapshot when a span starts or ends."""
        with self._lock:
            self._update(span)

    def _update(self, span: ReadableSpan) -> None:
        ctx = span.get_span_context()
        if ctx is None:
            return
        self.trace_id = f"{ctx.trace_id:032x}"
        span_id = f"{ctx.span_id:016x}"
        status: Literal["running", "complete", "error"] = "running"
        if span.end_time is not None:
            status = "error" if span.status.status_code is StatusCode.ERROR else "complete"
        self.records[span_id] = SpanRecord(
            id=span_id,
            parent_id=f"{span.parent.span_id:016x}" if span.parent else None,
            name=span.name,
            start_ns=span.start_time or time_ns(),
            end_ns=span.end_time,
            status=status,
            attributes=_record_attributes(span.attributes),
        )
        self.emit(
            TraceRecord(
                id=self.trace_id, session_id=self.session_id, spans=tuple(self.records.values())
            )
        )


_active: ContextVar[TraceCapture | None] = ContextVar("scistorm_trace", default=None)
_LABELS = {"invoke_agent": "gen_ai.agent.name", "execute_tool": "gen_ai.tool.name"}


def tracing_active() -> bool:
    """Whether the current turn is being recorded."""
    return _active.get() is not None


@contextmanager
def observe(
    operation: str,
    label: str,
    *,
    attributes: Attributes = None,
    context: Context | None = None,
) -> Iterator[OTSpan]:
    """Track a step and capture only the type of any exception it raises."""
    capture = _active.get()
    if capture is None:
        yield INVALID_SPAN
        return
    attrs = {"gen_ai.conversation.id": capture.session_id, **(attributes or {})}
    if operation != "phase":
        attrs["gen_ai.operation.name"] = operation
    if operation in _LABELS:
        attrs[_LABELS[operation]] = label
    name = label if operation == "phase" else f"{operation} {label}"
    with capture.tracer.start_as_current_span(
        name,
        context=context,
        kind=SpanKind.CLIENT if operation == "chat" else SpanKind.INTERNAL,
        attributes=attrs,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except Exception as exc:
            span.set_attribute("error.type", type(exc).__name__)
            if isinstance(exc.__cause__, httpx.HTTPStatusError):
                span.set_attribute("http.response.status_code", exc.__cause__.response.status_code)
            span.set_status(Status(StatusCode.ERROR))
            raise
