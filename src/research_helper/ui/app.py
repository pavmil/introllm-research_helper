"""Gradio interface for trying the system (T-0007).

The UI is a thin shell over ``run_research``: it collects settings, streams progress lines from
a worker thread and shows the report, the verdict of every claim, the evidence, the papers and
the native answers of external providers. Everything it needs comes through ``UIBackend``, so
tests run it without ollama or network.
"""

from __future__ import annotations

import logging
import queue
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_hex
from typing import Any
from uuid import uuid4

import gradio as gr
from gradio.components.base import Component

from research_helper.agents.pipeline import ProgressFn, ResearchResult, ResearchSettings
from research_helper.providers.base import EXTERNAL_PROVIDERS
from research_helper.schemas.ledger import VerificationLabel
from research_helper.telemetry.history import TraceHistory
from research_helper.telemetry.tracing import TraceCapture, TraceRecord
from research_helper.ui.trace_view import EMPTY_TIMELINE, history_metrics, timeline, trace_label

logger = logging.getLogger(__name__)

Runner = Callable[[str, ResearchSettings, str, ProgressFn], ResearchResult]
"""(question, settings, model name, progress callback) -> result."""

EXAMPLES = [
    "Does chain-of-thought prompting help small language models (under 10B parameters)?",
    "Long context vs retrieval-augmented generation: when does each win?",
    "Какие методы снижают self-preference bias у LLM-as-a-judge?",
]
_VERDICT_RU = {
    VerificationLabel.SUPPORTS: "✅ подтверждено",
    VerificationLabel.REFUTES: "❌ опровергнуто",
    VerificationLabel.NEI: "⚪ не хватает данных",
}
_LOG_LINES = 14
PROVIDER_LABELS = {
    "storm": "STORM · ~13 мин",
    "paperqa": "PaperQA2 · ~3–4 мин",
    "openscholar": "OpenScholar · ~1,5 мин",
}
"""Checkbox labels with the time each provider adds on an M4 / 32 GB (docs/INSTALL.md)."""
_BROWSER_ID = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class UIBackend:
    run: Runner
    list_models: Callable[[], list[str]]
    provider_status: Callable[[], dict[str, bool]]
    default_model: str
    verifier_model: str | None = None
    history: TraceHistory | None = None


Outputs = tuple[Any, ...]


def build_app(backend: UIBackend) -> gr.Blocks:
    """Build the Gradio app; call ``.launch()`` on the result to serve it."""
    models = list(dict.fromkeys([backend.default_model, *backend.list_models()]))
    # Local research tool: no usage analytics sent to Gradio's servers.
    app = gr.Blocks(title="SciStorm — исследование по статьям", analytics_enabled=False)
    with app:
        gr.Markdown(
            "# SciStorm v0\n"
            "Вопрос → поиск статей (OpenAlex, arXiv) → утверждения со ссылками на фрагменты → "
            "проверка каждого утверждения → отчёт только из подтверждённого. "
            "Модели работают через Ollama. При настроенном резерве возможен вызов OpenRouter. "
            "Один прогон — несколько минут."
        )
        with gr.Row():
            question = gr.Textbox(
                label="Исследовательский вопрос",
                lines=2,
                scale=4,
                placeholder="Например: помогает ли chain-of-thought маленьким моделям?",
            )
            run_button = gr.Button(
                "Исследовать", variant="primary", scale=1, interactive=backend.history is None
            )
        gr.Examples(examples=EXAMPLES, inputs=question)
        with gr.Accordion("Настройки", open=False):
            with gr.Row():
                model = gr.Dropdown(
                    choices=models,
                    value=backend.default_model,
                    label="Модель генерации",
                    allow_custom_value=True,
                )
                max_papers = gr.Slider(3, 20, value=8, step=1, label="Статей")
                perspectives = gr.Slider(1, 4, value=2, step=1, label="Перспектив")
                questions = gr.Slider(1, 3, value=2, step=1, label="Вопросов на перспективу")
            if backend.verifier_model:
                gr.Markdown(f"Проверка утверждений · `{backend.verifier_model}`")
            with gr.Row():
                providers = gr.CheckboxGroup(
                    choices=[(PROVIDER_LABELS.get(n, n), n) for n in EXTERNAL_PROVIDERS],
                    value=[],
                    label="Внешние системы (идут по очереди; время — на M4 / 32 ГБ)",
                )
                status = gr.Markdown(_status_line(backend.provider_status()))
                refresh = gr.Button("Проверить сервисы", size="sm")
        progress = gr.Markdown("")
        with gr.Tabs():
            with gr.Tab("Отчёт"):
                report = gr.Markdown("")
            with gr.Tab("Утверждения"):
                claims = gr.Dataframe(
                    headers=CLAIM_HEADERS, datatype="str", wrap=True, interactive=False
                )
            with gr.Tab("Фрагменты"):
                evidence = gr.Dataframe(
                    headers=EVIDENCE_HEADERS, datatype="str", wrap=True, interactive=False
                )
            with gr.Tab("Статьи"):
                papers = gr.Dataframe(
                    headers=PAPER_HEADERS, datatype="markdown", wrap=True, interactive=False
                )
            with gr.Tab("Ответы внешних систем"):
                native = gr.Markdown("")
            with gr.Tab("Статистика"):
                stats = gr.Markdown("")
            if backend.history is not None:
                with gr.Tab("Хронология"):
                    live = gr.HTML(EMPTY_TIMELINE)
                with gr.Tab("История трасс") as saved_tab:
                    with gr.Row():
                        saved = gr.Dropdown(label="Сохранённый прогон", choices=[], scale=4)
                        page = gr.Number(
                            label="Страница",
                            value=1,
                            minimum=1,
                            precision=0,
                            scale=1,
                            visible=False,
                        )
                        refresh_traces = gr.Button("Обновить", scale=1)
                    pagination = gr.Markdown("")
                    metrics = gr.HTML(history_metrics([], authenticated=False))
                    historical = gr.HTML("")

        refresh.click(lambda: _status_line(backend.provider_status()), outputs=status)
        inputs: list[Component] = [question, model, max_papers, perspectives, questions, providers]
        outputs = [progress, report, claims, evidence, papers, native, stats]
        if backend.history is not None:
            history = backend.history
            session = gr.State(lambda: uuid4().hex)
            # BrowserState's encryption is client-side. The random value is the browser's
            # bearer capability; the stable key lets it survive a server restart.
            storage_key = "scistorm.trace-owner.v1"
            browser = gr.BrowserState(storage_key=storage_key, secret=storage_key)
            inputs.extend([session, browser])
            outputs.append(live)
            app.load(_initialize_browser, inputs=browser, outputs=[browser, run_button])
            for event in (saved_tab.select, refresh_traces.click, page.submit):
                event(
                    _history_handler(history),
                    inputs=[browser, saved, page],
                    outputs=[saved, page, pagination, metrics, historical],
                    api_visibility="private",
                )
            saved.input(
                _history_detail(history),
                inputs=[browser, saved],
                outputs=historical,
                api_visibility="private",
            )
        run_button.click(
            make_handler(backend),
            inputs=inputs,
            outputs=outputs,
            api_visibility="undocumented" if backend.history is not None else "public",
        )
    return app


def make_handler(backend: UIBackend) -> Callable[..., Iterator[Outputs]]:
    """The click handler: streams progress, then fills every output."""

    def handle(
        question: str,
        model: str,
        max_papers: float,
        perspectives: float,
        questions: float,
        providers: list[str],
        session_id: str | None = None,
        browser_id: str | None = None,
        request: gr.Request | None = None,
    ) -> Iterator[Outputs]:
        history = backend.history
        has_trace = history is not None
        if not question or not question.strip():
            yield _only_progress("Введите вопрос.", has_trace=has_trace)
            return
        settings = ResearchSettings(
            max_papers=int(max_papers),
            perspectives=int(perspectives),
            questions_per_perspective=int(questions),
            providers=tuple(providers or ()),
        )
        lines: queue.Queue[str | TraceRecord | None] = queue.Queue()
        box: dict[str, Any] = {}
        latest: TraceRecord | None = None
        owner = _trace_owner(browser_id, request)

        def capture_update(record: TraceRecord) -> None:
            nonlocal latest
            latest = record
            lines.put(record)

        def work() -> None:
            try:
                if history is None:
                    box["result"] = backend.run(question, settings, model, lines.put)
                else:
                    capture = TraceCapture(session_id or uuid4().hex, capture_update)
                    with capture.turn(model or backend.default_model) as root:
                        result = backend.run(question, settings, model, lines.put)
                        box["result"] = result
                        if result.usage:
                            root.set_attribute("scistorm.steps", result.usage.steps)
                        if result.halted:
                            root.set_attribute("scistorm.halted", True)
            except Exception as exc:  # UI boundary: show the error instead of a dead spinner
                logger.exception("research run failed")
                box["error"] = exc
            finally:
                if history is not None and latest is not None and owner is not None:
                    try:
                        history.save(owner, latest)
                    except (OSError, sqlite3.Error):
                        logger.exception("trace history is unavailable")
                        lines.put("⚠️ История трасс недоступна.")
                lines.put(None)

        threading.Thread(target=work, daemon=True).start()
        log: list[str] = []
        while (item := lines.get()) is not None:
            trace_html = None
            if isinstance(item, TraceRecord):
                trace_html = timeline(item)
            else:
                log.append(item)
            yield _only_progress(
                _log_markdown(log, running=True), has_trace=has_trace, trace_html=trace_html
            )
        if "error" in box:
            yield _only_progress(
                _log_markdown([*log, f"❌ Ошибка: {box['error']}"], running=False),
                has_trace=has_trace,
                trace_html=timeline(latest) if has_trace else None,
            )
            return
        result: ResearchResult = box["result"]
        yield (
            _log_markdown(log, running=False),
            result.report_markdown,
            claim_rows(result),
            evidence_rows(result),
            paper_rows(result),
            native_markdown(result),
            stats_markdown(result),
            *((timeline(latest),) if has_trace else ()),
        )

    return handle


def _only_progress(text: str, *, has_trace: bool = False, trace_html: str | None = None) -> Outputs:
    result = (text, *(gr.skip() for _ in range(6)))
    return (*result, trace_html if trace_html is not None else gr.skip()) if has_trace else result


def _initialize_browser(value: Any) -> tuple[str, dict[str, Any]]:
    token = value if isinstance(value, str) and _BROWSER_ID.fullmatch(value) else token_hex(32)
    return token, gr.update(interactive=True)


def _trace_owner(browser_id: str | None, request: gr.Request | None) -> str | None:
    if request is not None and request.username:
        return "user:" + sha256(request.username.encode()).hexdigest()
    if isinstance(browser_id, str) and _BROWSER_ID.fullmatch(browser_id):
        return "browser:" + sha256(browser_id.encode()).hexdigest()
    return None


def _history_detail(history: TraceHistory) -> Callable[..., str]:
    def show(browser_id: str | None, trace_id: str | None, request: gr.Request) -> str:
        owner = _trace_owner(browser_id, request)
        if not owner or not trace_id:
            return ""
        try:
            trace = history.get(owner, trace_id)
            if trace is None:
                return "<p>Прогон недоступен.</p>"
            session = history.session(owner, trace.session_id)
        except (OSError, sqlite3.Error):
            return "<p>История трасс недоступна.</p>"
        return timeline(trace, session=session)

    return show


def _history_handler(history: TraceHistory) -> Callable[..., Outputs]:
    detail = _history_detail(history)

    def load(
        browser_id: str | None, selected: str | None, page: int | None, request: gr.Request
    ) -> Outputs:
        owner = _trace_owner(browser_id, request)
        try:
            records, current, pages = history.page(owner, page or 1) if owner else ([], 1, 1)
            window = history.recent(owner) if owner else []
        except (OSError, sqlite3.Error):
            return (
                gr.update(choices=[], value=None),
                gr.skip(),
                "",
                "<p>История трасс недоступна.</p>",
                "",
            )
        choices = [(trace_label(record), record.id) for record in records]
        if selected not in {record.id for record in records}:
            selected = records[0].id if records else None
        return (
            gr.update(choices=choices, value=selected),
            gr.update(value=current, visible=pages > 1),
            f"Страница {current} из {pages}" if pages > 1 else "",
            history_metrics(window, authenticated=bool(request and request.username)),
            detail(browser_id, selected, request),
        )

    return load


def _log_markdown(lines: list[str], *, running: bool) -> str:
    shown = lines[-_LOG_LINES:]
    head = "⏳ **Идёт исследование…**" if running else "**Журнал прогона**"
    return head + "\n\n" + "\n".join(f"- {line}" for line in shown)


def _status_line(status: dict[str, bool]) -> str:
    if not status:
        return "Внешние системы не настроены."
    marks = " · ".join(f"{name} {'🟢' if up else '⚪'}" for name, up in status.items())
    return f"Сервисы: {marks}  \n⚪ — не запущен (`make providers`, см. docs/INSTALL.md)"


CLAIM_HEADERS = ["ID", "Утверждение", "Вердикт", "Уверенность", "Статья", "Источник", "Почему"]
EVIDENCE_HEADERS = ["ID фрагмента", "Источник", "Статья", "Текст"]
PAPER_HEADERS = ["№", "Статья", "Год", "Где", "Нашёл"]


def claim_rows(result: ResearchResult) -> list[list[str]]:
    verdicts = {v.claim_id: v for v in result.verdicts}
    titles = {p.paper.paper_id: p.paper.title for p in result.papers}
    providers = {e.span_id: e.provider for e in result.evidence}
    rows = []
    for claim in result.claims:
        verdict = verdicts.get(claim.claim_id)
        rows.append(
            [
                claim.claim_id + (" 📌" if claim.claim_id in result.cited_claim_ids else ""),
                claim.text,
                _VERDICT_RU[verdict.label] if verdict else "—",
                verdict.confidence if verdict else "—",
                titles.get(claim.paper_id, claim.paper_id),
                ", ".join(sorted({providers.get(s, "?") for s in claim.span_ids})),
                verdict.reason if verdict else "",
            ]
        )
    return rows


def evidence_rows(result: ResearchResult) -> list[list[str]]:
    titles = {p.paper.paper_id: p.paper.title for p in result.papers}
    return [
        [e.span_id, e.provider, titles.get(e.span.paper_id, e.span.paper_id), e.span.text]
        for e in result.evidence
    ]


def paper_rows(result: ResearchResult) -> list[list[str]]:
    rows = []
    for i, found in enumerate(result.papers, start=1):
        paper = found.paper
        title = f"[{paper.title}]({paper.url})" if paper.url else paper.title
        rows.append([str(i), title, str(paper.year or ""), paper.venue or "", found.source])
    return rows


def native_markdown(result: ResearchResult) -> str:
    if not result.native_answers:
        return "Внешние системы в этом прогоне не запускались или не дали ответа."
    parts = [
        "Это собственные ответы систем, **без нашей проверки**. Их фрагменты прошли через "
        "общий verifier и попали в отчёт, только если подтвердились."
    ]
    for name, answer in result.native_answers.items():
        parts.append(f"## {name}\n\n{answer}")
    return "\n\n".join(parts)


def stats_markdown(result: ResearchResult) -> str:
    usage = result.usage
    accepted = len(result.accepted_claims())
    lines = [
        f"- Генерация · `{result.model}`",
        f"- Проверка утверждений · `{result.verifier_model or result.model}`",
        f"- Время: {result.seconds:.0f} с",
        f"- Статей: {len(result.papers)}, фрагментов: {len(result.evidence)}",
        f"- Утверждений: {len(result.claims)}, подтверждено: {accepted}, "
        f"в отчёте: {len(result.cited_claim_ids)}",
    ]
    if usage is not None:
        lines.append(
            f"- Вызовов LLM: {usage.llm_calls}, токенов: {usage.tokens:,}".replace(",", " ")
        )
    if result.halted:
        lines.append(f"- ⛔ Остановлено LoopGuard: {result.halted}")
    if result.warnings:
        lines += ["", "**Предупреждения**", *[f"- {w}" for w in result.warnings]]
    if result.provider_notes:
        lines += ["", "**Заметки внешних систем**", *[f"- {n}" for n in result.provider_notes]]
    slow = sorted(result.traces, key=lambda t: t.seconds, reverse=True)[:5]
    if slow:
        lines += ["", "**Самые долгие шаги**"]
        lines += [f"- {t.step} ({t.prompt}): {t.seconds:.0f} с, {t.tokens} ток." for t in slow]
    return "\n".join(lines)
