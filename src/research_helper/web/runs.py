"""Run the synchronous research pipeline off the web server's request threads."""

from __future__ import annotations

import logging
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Lock
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from research_helper.agents.pipeline import ResearchResult, ResearchSettings
from research_helper.telemetry.history import TraceHistory
from research_helper.telemetry.tracing import TraceCapture, TraceRecord
from research_helper.ui.backend import UIBackend

logger = logging.getLogger(__name__)
Provider = Literal["storm", "paperqa", "openscholar"]
State = Literal["queued", "running", "complete", "partial", "failed"]
_ACTIVE: tuple[State, ...] = ("queued", "running")
_MAX_ACTIVE = 8
_MAX_FINISHED = 32
_JOURNAL_LINES = 300


class RunInput(BaseModel):
    """The research form's input, with the same limits as the pipeline."""

    model_config = ConfigDict(extra="forbid")
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
    ]
    model: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] = ""
    max_papers: int = Field(default=8, ge=1, le=30)
    perspectives: int = Field(default=2, ge=1, le=5)
    questions_per_perspective: int = Field(default=2, ge=1, le=4)
    providers: tuple[Provider, ...] = ()
    session_id: UUID = Field(default_factory=uuid4)

    def settings(self) -> ResearchSettings:
        return ResearchSettings(
            max_papers=self.max_papers,
            perspectives=self.perspectives,
            questions_per_perspective=self.questions_per_perspective,
            providers=tuple(dict.fromkeys(self.providers)),
        )


@dataclass
class _Job:
    owner: str
    state: State = "queued"
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=_JOURNAL_LINES))
    trace: TraceRecord | None = None
    result: ResearchResult | None = None
    trace_saved: bool | None = None


@dataclass(frozen=True)
class RunSnapshot:
    state: State
    journal: tuple[str, ...] | None
    trace: TraceRecord | None
    result: ResearchResult | None
    trace_saved: bool | None


class QueueBusy(Exception):
    """A browser already has an active job or the waiting queue is full."""


class RunQueue:
    """One worker per instance, with bounded waiting jobs and bounded result retention."""

    def __init__(self, backend: UIBackend, history: TraceHistory) -> None:
        self._backend = backend
        self._history = history
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="research")
        self._jobs: dict[str, _Job] = {}
        self._finished: deque[str] = deque()

    def close(self) -> None:
        """Stop accepting work and cancel jobs that have not started."""
        self._executor.shutdown(wait=False, cancel_futures=True)

    def start(self, owner: str, inputs: RunInput) -> str:
        """Queue the browser's next turn and return its opaque job ID."""
        with self._lock:
            active = [job for job in self._jobs.values() if job.state in _ACTIVE]
            if len(active) >= _MAX_ACTIVE or any(job.owner == owner for job in active):
                raise QueueBusy
            run_id = uuid4().hex
            job = self._jobs[run_id] = _Job(owner)
            self._executor.submit(self._run, run_id, job, inputs)
            return run_id

    def snapshot(self, owner: str, run_id: str, include_journal: bool) -> RunSnapshot | None:
        """Copy the currently visible state of a browser's own run."""
        with self._lock:
            job = self._jobs.get(run_id)
            if job is None or job.owner != owner:
                return None
            return RunSnapshot(
                job.state,
                tuple(job.lines) if include_journal else None,
                job.trace,
                job.result,
                job.trace_saved,
            )

    def _run(self, run_id: str, job: _Job, inputs: RunInput) -> None:
        def log(message: str) -> None:
            with self._lock:
                job.lines.append(message)

        def update(trace: TraceRecord) -> None:
            with self._lock:
                job.trace = trace

        with self._lock:
            job.state = "running"
        result = None
        state: State = "failed"
        try:
            capture = TraceCapture(inputs.session_id.hex, update)
            with capture.turn(inputs.model or self._backend.default_model) as root:
                result = self._backend.run(inputs.question, inputs.settings(), inputs.model, log)
                if result.usage:
                    root.set_attribute("scistorm.steps", result.usage.steps)
                if result.halted:
                    root.set_attribute("scistorm.halted", True)
            state = "partial" if result.halted else "complete"
        except Exception:
            logger.exception("Research run failed")
        finally:
            saved = self._save_trace(job)
            with self._lock:
                job.result = result
                job.state = state
                job.trace_saved = saved
                self._finished.append(run_id)
                if len(self._finished) > _MAX_FINISHED:
                    del self._jobs[self._finished.popleft()]

    def _save_trace(self, job: _Job) -> bool:
        if job.trace is None:
            return False
        try:
            self._history.save(job.owner, job.trace)
        except (OSError, sqlite3.Error):
            logger.exception("Unable to save trace")
            return False
        return True
