"""Render Gradio trace timelines with accessible native detail controls."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from html import escape
from time import time_ns
from typing import Any

from research_helper.telemetry.history import Distribution, Totals, summarize, totals
from research_helper.telemetry.tracing import SpanRecord, TraceRecord

EMPTY_TIMELINE = '<p class="trace-empty">Трасса появится после запуска исследования.</p>'
_STATUS = {"running": "Выполняется", "complete": "Завершён", "error": "Ошибка"}
TRACE_CSS = """
.trace-inspector { --trace-text: var(--body-text-color);
  --trace-muted: var(--body-text-color-subdued);
  --trace-border: var(--border-color-primary); --trace-surface: var(--background-fill-secondary);
  color: var(--trace-text); font-size: 0.88rem; font-variant-numeric: tabular-nums; }
.trace-inspector h3 { font-size: 1rem; margin: 0 0 .4rem; }
.trace-meta { color: var(--trace-muted); overflow-wrap: anywhere; margin: 0 0 .8rem; }
.trace-facts { display: flex; flex-wrap: wrap; gap: .45rem 1.25rem;
  padding: .65rem 0; margin: 0 0 .65rem; border-block: 1px solid var(--trace-border); }
.trace-facts div { min-width: 6rem; } .trace-facts dt { color: var(--trace-muted); }
.trace-facts dd { margin: 0; font-weight: 600; }
.trace-scroll { overflow: auto; max-height: 67vh; border: 1px solid var(--trace-border);
  border-radius: .5rem; } .trace-scroll:focus-visible { outline: 2px solid #3187a8; }
.trace-table { width: 100%; min-width: 650px; border-collapse: collapse; table-layout: fixed; }
.trace-table col:first-child { width: 34%; }
.trace-table col:last-child { width: 7rem; }
.trace-table th, .trace-table td { text-align: left; padding: .3rem .6rem;
  border-bottom: 1px solid var(--trace-border); vertical-align: top; }
.trace-table thead th { position: sticky; top: 0; z-index: 1; background: var(--trace-surface); }
.trace-table details { padding-left: min(calc(var(--trace-depth) * .75rem), 5rem); }
.trace-table summary { cursor: pointer; min-height: 2rem; padding-block: .25rem;
  overflow-wrap: anywhere; }
.trace-table summary:focus-visible { outline: 2px solid #3187a8; border-radius: .2rem; }
.trace-table dl { margin: .25rem 0 .55rem; overflow-wrap: anywhere; }
.trace-table dd { margin: 0 0 .3rem; } .trace-table dt { color: var(--trace-muted); }
.trace-table tbody tr:hover { background: var(--trace-surface); }
.trace-axis, .trace-track { position: relative; display: block; width: 100%; }
.trace-axis { display: flex; justify-content: space-between; gap: .3rem; }
.trace-track { margin-top: .5rem; height: .95rem;
  background: repeating-linear-gradient(to right, var(--trace-border) 0 1px, transparent 1px 25%); }
.trace-bar { position: absolute; top: .15rem; height: .65rem; background: #3187a8;
  border-radius: 2px; min-width: 2px; }
.trace-bar.error { background: #bb5060; }
.trace-bar.running { border: 1px dashed #3187a8; background: transparent; }
.trace-phase .trace-bar.complete { background: #608077; }
.trace-status { font-size: .75rem; color: var(--trace-muted); display: block; }
.trace-paths { overflow-wrap: anywhere; } .trace-paths summary { cursor: pointer; }
.trace-empty { color: var(--body-text-color-subdued); padding: .75rem 0; }
@media (max-width: 640px) {
  .trace-table { min-width: 0; }
  .trace-table col:first-child { width: 45%; }
  .trace-table col:last-child { width: 23%; }
  .trace-table th, .trace-table td { padding-inline: .35rem; overflow-wrap: anywhere; }
  .trace-table details { padding-left: min(calc(var(--trace-depth) * .35rem), 1rem); }
  .trace-axis span:not(:first-child):not(:last-child) { display: none; }
  .trace-status { font-size: .68rem; }
}
"""


def _fmt(value: float | None, unit: str = "", precision: int = 2) -> str:
    return "—" if value is None else f"{value:,.{precision}f}{unit}".replace(",", " ")


def _facts(facts: Sequence[tuple[str, str]]) -> str:
    return (
        '<dl class="trace-facts">'
        + "".join(
            f"<div><dt>{escape(label)}</dt><dd>{escape(value)}</dd></div>" for label, value in facts
        )
        + "</dl>"
    )


def _evals(evaluations: dict[str, int]) -> str:
    return " · ".join(f"{label} {count}" for label, count in sorted(evaluations.items())) or "—"


def _cost(usage: Totals) -> str:
    value = _fmt(usage.cost_usd, " $", 4)
    return f"{value} (частично)" if usage.incomplete_cost and usage.cost_usd is not None else value


def _usage_facts(usage: Totals) -> list[tuple[str, str]]:
    return [
        ("Модели", ", ".join(usage.models) or "—"),
        ("Промпты", ", ".join(usage.prompts) or "—"),
        (
            "Токены вход / выход",
            f"{_fmt(usage.input_tokens, precision=0)} / {_fmt(usage.output_tokens, precision=0)}",
        ),
        ("Стоимость", _cost(usage)),
        ("Оценки verifier", _evals(usage.evaluations)),
    ]


def _ordered(trace: TraceRecord) -> Iterator[tuple[SpanRecord, int]]:
    children: dict[str | None, list[SpanRecord]] = defaultdict(list)
    for span in trace.spans:
        children[span.parent_id].append(span)

    def walk(parent: str | None, depth: int) -> Iterator[tuple[SpanRecord, int]]:
        for span in sorted(children[parent], key=lambda item: item.start_ns):
            yield span, depth
            yield from walk(span.id, depth + 1)

    return walk(None, 0)


def _span_details(span: SpanRecord) -> str:
    names = {
        "gen_ai.provider.name": "Провайдер",
        "gen_ai.request.model": "Модель",
        "gen_ai.response.model": "Модель ответа",
        "scistorm.prompt_version": "Версия промпта",
        "gen_ai.usage.input_tokens": "Входные токены",
        "gen_ai.usage.output_tokens": "Выходные токены",
        "scistorm.cost_usd": "Стоимость ($)",
        "scistorm.ttft_seconds": "TTFT (с)",
        "scistorm.eval.label": "Оценка verifier",
        "scistorm.eval.confidence": "Уверенность",
        "scistorm.input_ids": "Входные ID",
        "scistorm.output_ids": "Выходные ID",
        "scistorm.repair": "Попытка исправления",
        "scistorm.halt_type": "Причина остановки",
        "scistorm.decision_reason": "Решение LoopGuard",
        "error.type": "Тип ошибки",
        "http.response.status_code": "HTTP",
    }
    fields: list[tuple[str, Any]] = [("Span ID", span.id)]
    fields.extend(
        (label, span.attributes[key]) for key, label in names.items() if key in span.attributes
    )
    return (
        "<dl>"
        + "".join(f"<dt>{escape(k)}</dt><dd>{escape(str(v))}</dd>" for k, v in fields)
        + "</dl>"
    )


def _row(span: SpanRecord, depth: int, start: int, end: int) -> str:
    window = max(1, end - start)
    left = min(100, max(0, (span.start_ns - start) / window * 100))
    width = min(100 - left, max(0, ((span.end_ns or end) - span.start_ns) / window * 100))
    phase = ' class="trace-phase"' if "gen_ai.operation.name" not in span.attributes else ""
    status = _STATUS[span.status]
    if span.attributes.get("scistorm.halted") or "scistorm.halt_type" in span.attributes:
        status = "Остановлен"
    duration = _fmt(span.seconds, " с")
    return (
        f'<tr{phase}><td><details style="--trace-depth:{depth}">'
        f"<summary>{escape(span.name)}</summary>{_span_details(span)}</details></td>"
        '<td><div class="trace-track" aria-hidden="true">'
        f'<span class="trace-bar {span.status}" style="left:{left:.5f}%;width:{width:.5f}%">'
        f'</span></div><span class="sr-only">Начало через {(span.start_ns - start) / 1e9:.2f} с'
        f'</span></td><td>{duration}<span class="trace-status">{status}</span></td></tr>'
    )


def timeline(trace: TraceRecord | None, *, session: Sequence[TraceRecord] = ()) -> str:
    """Show parent-child relationships and actual span timing on one shared scale."""
    if trace is None:
        return EMPTY_TIMELINE
    started = trace.root.start_ns
    end = trace.root.end_ns or time_ns()
    runtime = trace.root.seconds if trace.root.seconds is not None else (end - started) / 1e9
    ticks = "".join(f"<span>{runtime * i / 4:.1f} с</span>" for i in range(5))
    rows = "".join(_row(span, depth, started, end) for span, depth in _ordered(trace))
    session_summary = ""
    if session:
        session_summary = "<details><summary>Диалог · " + str(len(session)) + " ходов</summary>"
        usage = totals(session)
        session_summary += (
            _facts([("Время обработки", _fmt(usage.seconds, " с")), *_usage_facts(usage)])
            + "</details>"
        )
    return (
        '<section class="trace-inspector"><h3>Хронология прогона</h3>'
        f'<p class="trace-meta">Trace <code>{escape(trace.id)}</code> · '
        f"Session <code>{escape(trace.session_id)}</code></p>"
        + _facts([("Время", _fmt(runtime, " с")), *_usage_facts(totals([trace]))])
        + session_summary
        + '<div class="trace-scroll" tabindex="0" role="region" aria-label="Шкала длительности">'
        '<table class="trace-table" aria-label="Дерево спанов"><colgroup><col><col><col></colgroup>'
        '<thead><tr><th scope="col">Шаг</th><th scope="col">'
        f'<div class="trace-axis">{ticks}</div></th><th scope="col">Время</th>'
        f"</tr></thead><tbody>{rows}</tbody></table></div></section>"
    )


def trace_label(trace: TraceRecord) -> str:
    """Provide a timezone-aware timestamp and a short trace identifier."""
    started = datetime.fromtimestamp(trace.root.start_ns / 1e9, tz=UTC)
    return f"{started:%Y-%m-%d %H:%M:%S} UTC · {trace.id[:8]} · {_STATUS[trace.root.status]}"


def _percentiles(metric: Distribution, unit: str = " с", precision: int = 2) -> str:
    return (
        f"{_fmt(metric.p50, unit, precision)} / {_fmt(metric.p95, unit, precision)}"
        f" · n={metric.count}"
    )


def history_metrics(traces: Sequence[TraceRecord], *, authenticated: bool) -> str:
    """Present observed metrics with their sample scope and denominators."""
    if not traces:
        return '<p class="trace-empty">Сохранённых прогонов пока нет.</p>'
    data = summarize(traces)
    scope = "пользователя" if authenticated else "этого браузера"
    paths = "".join(
        f"<li>{count} × {escape(' → '.join(path) or 'Нет шагов')}</li>"
        for path, count in sorted(data.paths.items(), key=lambda item: -item[1])
    )
    return (
        '<section class="trace-inspector"><h3>Метрики истории</h3>'
        f'<p class="trace-meta">{len(traces)} последних прогонов {scope} · p50 / p95</p>'
        + _facts(
            [
                ("Прогон", _percentiles(data.latency)),
                ("Вызов LLM", _percentiles(data.llm_latency)),
                ("TTFT", _percentiles(data.ttft)),
                ("Шагов на задачу", _percentiles(data.steps, "", 0)),
                ("Ошибка прогона", f"{data.failed_runs} / {len(traces)}"),
                ("Ошибки шагов", str(data.step_errors)),
                ("Ошибки инструментов", f"{data.tool_errors} / {data.tools}"),
                ("Остановки · цикл / бюджет", f"{data.loop_stops} / {data.budget_stops}"),
                ("Восстановлено ответов", str(data.repaired)),
                (
                    "Измеренная стоимость запроса",
                    _percentiles(data.known_cost_per_request, " $", 4),
                ),
                (f"Известная стоимость {scope}", _cost(data.usage)),
                ("Оценки verifier", _evals(data.usage.evaluations)),
            ]
        )
        + f'<details class="trace-paths"><summary>Траектории · {len(data.paths)}</summary>'
        f"<ul>{paths}</ul></details></section>"
    )
