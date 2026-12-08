import { detail, el, empty, metrics, value } from './dom.js';

const statuses = {
  running: 'Выполняется', complete: 'Завершён', error: 'Ошибка', partial: 'Остановлен',
};
const roles = {
  plan: 'План исследования', methods: 'Поисковые запросы по методам',
  expert: 'Извлечение утверждений', expert_coverage: 'Проверка покрытия',
  verify: 'Проверка цитаты', verify_scope: 'Проверка условий',
  write: 'Подготовка отчёта', coverage_plan: 'План покрытия',
  coverage_followup: 'Дополнительные доказательства', SciStorm: 'Исследование',
};
const properties = {
  'gen_ai.provider.name': 'Провайдер', 'gen_ai.request.model': 'Модель',
  'gen_ai.response.model': 'Модель ответа', 'scistorm.prompt_version': 'Версия промпта',
  'gen_ai.usage.input_tokens': 'Входные токены', 'gen_ai.usage.output_tokens': 'Выходные токены',
  'scistorm.cost_usd': 'Стоимость, $', 'scistorm.ttft_seconds': 'TTFT, с',
  'scistorm.eval.label': 'Оценка', 'scistorm.eval.confidence': 'Уверенность',
  'http.response.status_code': 'HTTP-статус', 'error.type': 'Тип ошибки',
  'scistorm.decision_reason': 'Причина', 'scistorm.output_count': 'Результаты',
  'scistorm.repair': 'Повтор для исправления', 'scistorm.repaired': 'Ответ исправлен',
};
const billion = 1e9;

function spanTitle(span) {
  const [operation, ...parts] = span.name.split(' ');
  const label = parts.join(' ');
  if (operation === 'invoke_agent') return roles[label] || label.replaceAll('_', ' ');
  if (operation === 'chat') return `Вызов модели · ${label}`;
  if (operation === 'execute_tool') {
    const [tool, source] = label.split('.');
    const toolName = { search: 'Поиск', search_title: 'Поиск по названию',
      search_citations: 'Проверка ссылок', collect: 'Сбор фрагментов',
      read_full_text: 'Чтение полного текста', reread_source: 'Повторное чтение' }[tool] || tool;
    return source ? `${toolName} · ${source}` : toolName;
  }
  return span.name.replace(/^Проверка C\d+$/, 'Проверка утверждения');
}

function timelineRows(spans) {
  const children = new Map();
  for (const span of spans) {
    const siblings = children.get(span.parent_id) || [];
    siblings.push(span);
    children.set(span.parent_id, siblings);
  }
  const rows = [];
  function walk(parent, depth) {
    for (const span of children.get(parent) || []) {
      rows.push([span, depth]);
      walk(span.id, depth + 1);
    }
  }
  walk(null, 0);
  return rows;
}

function spanRows(span, depth, start, end, expanded) {
  const tableRow = el('tr');
  const cell = el('td');
  const button = el('button', spanTitle(span));
  button.type = 'button';
  button.setAttribute('aria-label', spanTitle(span));
  button.dataset.span = span.id;
  button.style.setProperty('--depth', depth);
  button.setAttribute('aria-expanded', String(expanded.has(span.id)));
  cell.append(button);
  const timeCell = el('td');
  const track = el('div', undefined, 'track');
  const phase = !span.attributes['gen_ai.operation.name'] ? ' phase' : '';
  const bar = el('span', undefined, `bar ${span.status}${phase}`);
  const window = Math.max(end - start, 1);
  const offset = Math.max(0, span.start_ns - start);
  bar.style.left = `${Math.min(100, 100 * offset / window)}%`;
  bar.style.width = `${100 * Math.max(0, (span.end_ns ?? end) - span.start_ns) / window}%`;
  track.title = `Начало через ${value(offset / billion, ' с')}`;
  track.append(bar);
  timeCell.append(track);
  const seconds = span.end_ns === null ? null : (span.end_ns - span.start_ns) / billion;
  const duration = el('td', value(seconds, ' с'));
  const halted = span.attributes['scistorm.halted'] || span.attributes['scistorm.halt_type'];
  duration.append(el('small', halted ? statuses.partial : statuses[span.status]));
  tableRow.append(cell, timeCell, duration);

  const infoRow = el('tr');
  infoRow.hidden = !expanded.has(span.id);
  const info = el('td', undefined, 'span-detail');
  info.colSpan = 3;
  const facts = [['Начало', value(offset / billion, ' с')]];
  for (const [key, label] of Object.entries(properties)) {
    const data = span.attributes[key];
    if (data !== undefined) facts.push([label, typeof data === 'boolean' ? (data ? 'Да' : 'Нет') : String(data)]);
  }
  info.append(metrics(facts));
  infoRow.append(info);
  button.addEventListener('click', () => {
    if (expanded.delete(span.id)) infoRow.hidden = true;
    else { expanded.add(span.id); infoRow.hidden = false; }
    button.setAttribute('aria-expanded', String(!infoRow.hidden));
  });
  return [tableRow, infoRow];
}

function tokens(usage) {
  return `${value(usage.input_tokens)} / ${value(usage.output_tokens)}`;
}

function cost(usage) {
  return value(usage.cost_usd, ' $') + (usage.incomplete_cost && usage.cost_usd !== null ? ' (частично)' : '');
}

function evaluation(usage) {
  const labels = { SUPPORTS: 'Подтверждено', REFUTES: 'Опровергнуто', NEI: 'Мало данных' };
  return Object.entries(usage.evaluations).map(([label, count]) => `${labels[label] || label} ${count}`).join(' · ') || '—';
}

function usageFacts(usage) {
  return [['Токены вход / выход', tokens(usage)], ['Стоимость', cost(usage)],
    ['Модели', usage.models.join(' · ') || '—'], ['Версии промптов', usage.prompts.join(' · ') || '—'],
    ['Проверка утверждений', evaluation(usage)]];
}

export function renderTrace(target, trace, expanded, summary) {
  if (!trace?.spans.length) {
    target.replaceChildren(empty('Трасса появится после начала прогона.'));
    return;
  }
  const focused = target.contains(document.activeElement) ? document.activeElement.dataset.span : null;
  const root = trace.spans[0];
  const start = root.start_ns;
  const end = root.end_ns ?? Date.now() * 1e6;
  const range = Math.max(0, end - start) / billion;
  const view = el('div', undefined, 'trace-view');
  view.append(el('h3', 'Хронология прогона', 'trace-heading'));
  if (summary) {
    view.append(metrics([['Длительность', value(summary.usage.seconds, ' с')], ...usageFacts(summary.usage)]));
    view.append(detail(`Диалог · ходов: ${summary.session_count}`, metrics(usageFacts(summary.session))));
  }
  const table = el('table', undefined, 'trace-grid');
  table.setAttribute('aria-label', 'Дерево спанов');
  const definitions = el('colgroup');
  definitions.append(el('col'), el('col'), el('col'));
  const head = el('thead');
  const heading = el('tr');
  const axis = el('div', undefined, 'axis');
  for (let tick = 0; tick <= 4; tick += 1) axis.append(el('span', value(range * tick / 4, ' с')));
  const timeHeading = el('th');
  timeHeading.append(axis);
  heading.append(el('th', 'Шаг'), timeHeading, el('th', 'Время'));
  head.append(heading);
  const body = el('tbody');
  for (const [span, depth] of timelineRows(trace.spans)) {
    body.append(...spanRows(span, depth, start, end, expanded));
  }
  table.append(definitions, head, body);
  view.append(table);
  target.replaceChildren(view);
  if (focused) target.querySelector(`[data-span="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
}

function percentiles(m, unit = ' с') {
  return m.count ? `${value(m.p50, unit)} / ${value(m.p95, unit)} · n=${m.count}` : '—';
}

export function renderHistoryMetrics(target, history) {
  const m = history.metrics;
  if (!history.count) { target.replaceChildren(); return; }
  const title = el('h2', 'Метрики');
  const subtitle = empty(`Последние прогоны: ${history.count} · p50 / p95`);
  const facts = metrics([
    ['Длительность прогона', percentiles(m.latency)], ['Длительность вызова LLM', percentiles(m.llm_latency)],
    ['TTFT', percentiles(m.ttft)], ['Шагов на задачу', percentiles(m.steps, '')],
    ['Ошибки прогонов', `${m.failed_runs} / ${history.count}`], ['Ошибки шагов', m.step_errors],
    ['Ошибки инструментов', `${m.tool_errors} / ${m.tools}`], ['Остановки · цикл / бюджет', `${m.loop_stops} / ${m.budget_stops}`],
    ['Восстановлено ответов', m.repaired], ['Стоимость запроса', percentiles(m.known_cost_per_request, ' $')],
    ['Стоимость этого браузера', cost(m.usage)], ['Оценки', evaluation(m.usage)],
  ]);
  const paths = el('ol');
  for (const path of history.trajectories) {
    const names = path.steps.map((name) => spanTitle({ name }));
    paths.append(el('li', `${path.count} × ${names.join(' → ') || 'Без шагов'}`));
  }
  target.replaceChildren(title, subtitle, facts, detail('Распределение траекторий', paths, 'trajectories'));
}

export function historyLabel(trace) {
  const date = new Date(trace.started_ns / 1e6);
  return [new Intl.DateTimeFormat('ru', {
    day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit', second: '2-digit',
  }).format(date), `${statuses[trace.status]} · ${value(trace.seconds, ' с')}`];
}
