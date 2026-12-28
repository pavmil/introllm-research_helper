import { detail, el, empty, metrics, value } from './dom.js';

const statuses = {
  running: 'Выполняется', complete: 'Завершён', error: 'Ошибка', partial: 'Остановлен',
};
const roles = {
  fast_plan: 'План исследования', fast_extract: 'Извлечение утверждений',
  fast_verify: 'Проверка цитат', fast_scope: 'Проверка условий',
  fast_recovery: 'Дополнительное извлечение',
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

export function timelineRows(spans, branches) {
  const ids = new Set(spans.map((span) => span.id));
  const children = new Map();
  for (const span of spans) {
    const parent = ids.has(span.parent_id) ? span.parent_id : null;
    const siblings = children.get(parent) || [];
    siblings.push(span);
    children.set(parent, siblings);
  }
  const rows = [];
  function walk(parent, depth) {
    for (const span of children.get(parent) || []) {
      rows.push([span, depth, children.has(span.id)]);
      if (branches.has(span.id)) walk(span.id, depth + 1);
    }
  }
  walk(null, 0);
  return rows;
}

function spanButton(span, control, title, expanded, refresh) {
  const button = el('button', control === 'details' ? title : undefined, `span-${control}`);
  button.type = 'button';
  button.dataset.span = span.id;
  button.dataset.control = control;
  button.setAttribute('aria-label', `${control === 'branch' ? 'Вложенные шаги' : 'Детали'} · ${title}`);
  button.setAttribute('aria-expanded', String(expanded.has(span.id)));
  button.addEventListener('click', () => {
    if (!expanded.delete(span.id)) expanded.add(span.id);
    refresh();
  });
  return button;
}

function spanRows(span, depth, hasChildren, start, end, state, refresh) {
  const tableRow = el('tr');
  const cell = el('td');
  const title = spanTitle(span);
  const label = el('div', undefined, 'span-label');
  label.style.setProperty('--depth', depth);
  label.append(
    hasChildren ? spanButton(span, 'branch', title, state.branches, refresh) : el('span'),
    spanButton(span, 'details', title, state.details, refresh),
  );
  cell.append(label);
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

  if (!state.details.has(span.id)) return [tableRow];
  return [tableRow, spanDetail(span, offset)];
}

function spanDetail(span, offset) {
  const infoRow = el('tr');
  const info = el('td', undefined, 'span-detail');
  info.colSpan = 3;
  const facts = [['Начало', value(offset / billion, ' с')]];
  for (const [key, label] of Object.entries(properties)) {
    const data = span.attributes[key];
    if (data !== undefined) facts.push([label, typeof data === 'boolean' ? (data ? 'Да' : 'Нет') : String(data)]);
  }
  info.append(metrics(facts));
  infoRow.append(info);
  return infoRow;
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

function focusedControl(target) {
  const active = document.activeElement;
  if (!target.contains(active) || !active.dataset.span) return null;
  return `[data-span="${CSS.escape(active.dataset.span)}"][data-control="${active.dataset.control}"]`;
}

export function renderTrace(target, trace, state, summary) {
  if (!trace?.spans.length) {
    target.replaceChildren(empty('Трасса появится после начала прогона.'));
    return;
  }
  const focused = focusedControl(target);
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
  function refreshRows() {
    const control = focusedControl(body);
    const rows = timelineRows(trace.spans, state.branches)
      .flatMap(([span, depth, hasChildren]) => spanRows(span, depth, hasChildren, start, end, state, refreshRows));
    body.replaceChildren(...rows);
    if (control) body.querySelector(control)?.focus({ preventScroll: true });
  }
  refreshRows();
  table.append(definitions, head, body);
  view.append(table);
  target.replaceChildren(view);
  if (focused) target.querySelector(focused)?.focus({ preventScroll: true });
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
