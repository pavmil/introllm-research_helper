"""HTTP API and static assets for the SciStorm research workspace."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from html import escape
from os import getenv
from pathlib import Path
from secrets import token_hex
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from markdown_it import MarkdownIt

from research_helper.agents.fast.profiles import BALANCED_MODEL
from research_helper.agents.pipeline import ResearchResult
from research_helper.config import load_budget, load_models_config
from research_helper.providers.base import EXTERNAL_PROVIDERS
from research_helper.telemetry.history import TraceHistory, summarize, totals
from research_helper.telemetry.tracing import TraceRecord
from research_helper.ui.backend import (
    UI_BUDGET_PROFILE,
    QualityResult,
    UIBackend,
    web_backend_from_config,
)
from research_helper.web.runs import QueueBusy, RunInput, RunQueue

_STATIC = Path(__file__).with_name("static")
_COOKIE = "scistorm_browser"
_TOKEN = re.compile(r"[a-f0-9]{64}")
_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")


def _backend() -> UIBackend:
    config = load_models_config()
    endpoint = getenv("SCISTORM_OLLAMA_URL")
    updates: dict[str, Any] = {
        "providers": {
            name: getenv(f"SCISTORM_{name.upper()}_URL", url)
            for name, url in config.providers.items()
        },
    }
    if endpoint:
        updates["ollama"] = config.ollama.model_copy(update={"base_url": endpoint})
        if config.ollama_verifier:
            updates["ollama_verifier"] = config.ollama_verifier.model_copy(
                update={"base_url": endpoint}
            )
    return web_backend_from_config(
        config.model_copy(update=updates), load_budget(UI_BUDGET_PROFILE), TraceHistory()
    )


def _report_html(result: ResearchResult) -> str:
    report = str(_MARKDOWN.render(result.report_markdown))
    if not isinstance(result, QualityResult):
        return report
    before = result.before
    ids = escape(" ".join(before.cited_claim_ids))
    return (
        report
        + '<details class="first-report"><summary>Отчёт до дополнительной проверки</summary>'
        + f'<section data-first-claims="{ids}">{_MARKDOWN.render(before.report_markdown)}</section>'
        + "</details>"
    )


def _owner(request: Request, response: Response) -> str:
    value = request.cookies.get(_COOKIE, "")
    if not _TOKEN.fullmatch(value):
        value = token_hex(32)
        response.set_cookie(
            _COOKIE,
            value,
            max_age=31536000,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    response.headers["Cache-Control"] = "no-store"
    return "browser:" + sha256(value.encode()).hexdigest()


Owner = Annotated[str, Depends(_owner)]
_NOT_FOUND = "Прогон не найден или недоступен в этом браузере."


def _trace_heading(trace: TraceRecord) -> dict[str, Any]:
    return {
        "id": trace.id,
        "started_ns": trace.root.start_ns,
        "seconds": trace.root.seconds,
        "model": trace.root.attributes.get("gen_ai.request.model"),
        "status": "partial" if trace.root.attributes.get("scistorm.halted") else trace.root.status,
    }


def create_app(backend: UIBackend | None = None) -> FastAPI:
    """Create the web app, allowing an offline pipeline to be injected for tests."""
    use_providers = backend is None and getenv("SCISTORM_LLM_MODE") == "openrouter"
    backend = _backend() if backend is None else backend
    history = backend.history or TraceHistory()
    queue = RunQueue(backend, history)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        queue.close()

    app = FastAPI(title="SciStorm", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=_STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> HTMLResponse:
        page = (_STATIC / "index.html").read_text(encoding="utf-8")
        if use_providers:
            page = page.replace('<select id="profile">', '<select id="profile" disabled>')
        else:
            option = f'<option value="{escape(BALANCED_MODEL)}">Balanced · быстрый</option>'
            page = page.replace("<!-- balanced-option -->", option)
        response = HTMLResponse(
            page.replace(" data-provider-default", " checked" if use_providers else "")
        )
        _owner(request, response)
        return response

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/config")
    def configuration(owner: Owner) -> dict[str, Any]:
        return {
            "model": backend.default_model,
            "models": list(dict.fromkeys([backend.default_model, *backend.list_models()])),
            "verifier": backend.verifier_model,
            "providers": list(EXTERNAL_PROVIDERS),
        }

    @app.get("/api/providers")
    def providers(owner: Owner) -> dict[str, bool]:
        return backend.provider_status()

    @app.post("/api/runs", status_code=202)
    def start(inputs: RunInput, owner: Owner) -> dict[str, str]:
        if use_providers and "providers" not in inputs.model_fields_set:
            inputs = inputs.model_copy(update={"providers": EXTERNAL_PROVIDERS})
        try:
            return {"id": queue.start(owner, inputs)}
        except QueueBusy as exc:
            raise HTTPException(409, "Прогон уже выполняется или очередь занята.") from exc

    @app.get("/api/runs/{run_id}")
    def run(run_id: str, owner: Owner, journal: bool = False) -> dict[str, Any]:
        snapshot = queue.snapshot(owner, run_id, journal)
        if snapshot is None:
            raise HTTPException(404, _NOT_FOUND)
        response: dict[str, Any] = {
            "state": snapshot.state,
            "trace": snapshot.trace,
            "trace_saved": snapshot.trace_saved,
        }
        if snapshot.journal is not None:
            response["journal"] = snapshot.journal
        if snapshot.result is not None:
            result = snapshot.result
            response["result"] = result.model_dump(
                mode="json",
                exclude={"report_markdown", "native_answers", "verifications", "traces"},
            )
            response["result"]["report_html"] = _report_html(result)
            response["result"]["provider_html"] = {
                name: _MARKDOWN.render(answer) for name, answer in result.native_answers.items()
            }
        return response

    @app.get("/api/traces")
    def trace_index(owner: Owner, page: Annotated[int, Query(ge=1)] = 1) -> dict[str, Any]:
        try:
            records, current, pages = history.page(owner, page)
            window = history.recent(owner)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "История трасс недоступна.") from exc
        stats = summarize(window)
        return {
            "traces": [_trace_heading(trace) for trace in records],
            "page": current,
            "pages": pages,
            "count": len(window),
            "metrics": stats.model_dump(exclude={"paths"}),
            "trajectories": [
                {"steps": steps, "count": count}
                for steps, count in sorted(stats.paths.items(), key=lambda item: -item[1])
            ],
        }

    @app.get("/api/traces/{trace_id}")
    def saved_trace(trace_id: str, owner: Owner) -> dict[str, Any]:
        try:
            trace = history.get(owner, trace_id)
            if trace is None:
                raise HTTPException(404, _NOT_FOUND)
            session = history.session(owner, trace.session_id)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "История трасс недоступна.") from exc
        return {
            "trace": trace,
            "usage": totals([trace]),
            "session": totals(session),
            "session_count": len(session),
        }

    return app
