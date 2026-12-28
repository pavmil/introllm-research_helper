import { byId, el, empty } from './dom.js';
import { renderResult } from './results.js?v=20261228';
import { historyLabel, renderHistoryMetrics, renderTrace } from './trace.js?v=20261228';

const runForm = byId('run-form');
const question = byId('question');
const journalToggle = byId('journal-toggle');
const retryStatus = byId('retry-status');
const resultNav = byId('result-nav');
const emptyTraceState = () => ({ branches: new Set(), details: new Set() });
let runSpans = emptyTraceState();
let savedSpans = emptyTraceState();
const busyStates = new Set(['checking', 'queued', 'running']);
const retryDelays = [2500, 5000, 10000];
const stateCopy = {
  checking: 'Проверяем статус исследования…', unavailable: 'Прогон недоступен.',
  queued: 'В очереди', running: 'Идёт исследование…', complete: 'Исследование завершено',
  partial: 'Прогон остановлен. Доступен частичный отчёт.', failed: 'Прогон завершился ошибкой. Откройте хронологию или журнал.',
};
let runId = sessionStorage.getItem('scistorm.last-run');
let runData;
let displayedResult;
let runRequest = 0;
let statusFailures = 0;
let poll;
let page = 1;
let savedId;
let historyVersion = 0;
let savedVersion = 0;

async function api(url, options) {
  const response = await fetch(url, options);
  if (response.ok) return response.json();
  const payload = await response.json().catch(() => ({}));
  const message = typeof payload.detail === 'string' ? payload.detail : 'Проверьте параметры запроса.';
  throw Object.assign(new Error(message), { status: response.status });
}

function sessionId() {
  let id = sessionStorage.getItem('scistorm.session');
  if (!id) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    id = [...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('');
    sessionStorage.setItem('scistorm.session', id);
  }
  return id;
}

function panel(name) {
  for (const control of resultNav.querySelectorAll('button[data-panel]')) {
    const selected = control.dataset.panel === name;
    control.setAttribute('aria-pressed', String(selected));
    byId(`panel-${control.dataset.panel}`).hidden = !selected;
  }
}

function showJournal(lines) {
  byId('journal-panel').hidden = !journalToggle.checked;
  if (!journalToggle.checked || !lines) return;
  const list = byId('journal-lines');
  const tail = list.scrollHeight - list.scrollTop - list.clientHeight < 10;
  list.replaceChildren(...lines.map((line) => el('li', line)));
  if (tail) list.scrollTop = list.scrollHeight;
}

function showRun(data) {
  byId('run-area').hidden = false;
  retryStatus.hidden = true;
  const busy = busyStates.has(data.state);
  byId('run-submit').disabled = busy;
  byId('provider-options').disabled = busy;
  const profile = byId('profile');
  profile.disabled = busy || profile.options?.length === 1;
  byId('submit-label').textContent = busy ? 'Исследуем…' : 'Исследовать';
  byId('jump-result').hidden = false;
  const text = stateCopy[data.state] + (data.trace_saved === false ? ' Трасса не сохранилась.' : '');
  const note = byId('run-state');
  if (note.textContent !== text) note.textContent = text;
  for (const button of resultNav.querySelectorAll('button[data-panel]')) {
    button.disabled = !data.result && !['report', 'trace'].includes(button.dataset.panel);
  }
  showJournal(data.journal);
  if (data.result && displayedResult !== runId) {
    renderResult(data.result);
    displayedResult = runId;
  } else if (!data.result) {
    byId('panel-report').replaceChildren(empty(busy ? 'Отчёт появится по завершении.' : 'Отчёт недоступен.'));
  }
  if (busy || data !== runData || !byId('panel-trace').firstChild) {
    renderTrace(byId('panel-trace'), data.trace, runSpans);
  }
}

function handleStatusError(error) {
  if (error.status === 404) {
    sessionStorage.removeItem('scistorm.last-run');
    runId = null;
    runData = undefined;
    showRun({ state: 'unavailable' });
    byId('run-state').textContent = error.message;
    return;
  }
  const serverError = error.status >= 500 && error.status < 600;
  const timeout = error.name === 'TimeoutError';
  const temporary = serverError || error.status === 429 || timeout || error.name === 'TypeError';
  let reason = 'Не удалось получить статус исследования.';
  if (error.status) reason = `Ошибка при запросе статуса (HTTP ${error.status}).`;
  if (timeout) reason = 'Сервер не ответил вовремя.';
  if (temporary && statusFailures < retryDelays.length) {
    const delay = retryDelays[statusFailures++];
    byId('run-state').textContent = `${reason} Повторим через ${delay / 1000} с.`;
    poll = setTimeout(loadRun, delay);
    return;
  }
  byId('run-state').textContent = `${reason} Автообновление остановлено. Исследование может продолжаться.`;
  retryStatus.hidden = false;
}

async function loadRun() {
  const id = runId;
  const request = ++runRequest;
  clearTimeout(poll);
  if (!id) return;
  let data;
  try {
    data = await api(`/api/runs/${id}?journal=${journalToggle.checked}`, {
      signal: AbortSignal.timeout(15000),
    });
  } catch (error) {
    if (request === runRequest) handleStatusError(error);
    return;
  }
  if (request !== runRequest) return;
  statusFailures = 0;
  showRun(data);
  runData = data;
  if (busyStates.has(data.state)) poll = setTimeout(loadRun, 900);
}

function requestBody() {
  return {
    question: question.value.trim(),
    model: byId('profile').value || '',
    max_papers: Number(byId('papers').value),
    providers: Array.from(byId('provider-options').querySelectorAll('input:checked'), input => input.value),
    session_id: sessionId(),
  };
}

runForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const error = byId('form-error');
  error.hidden = true;
  byId('run-submit').disabled = true;
  try {
    const input = requestBody();
    if (!input.question) throw new Error('Введите исследовательский вопрос.');
    const started = await api('/api/runs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input),
    });
    runId = started.id;
    statusFailures = 0;
    runData = undefined;
    runSpans = emptyTraceState();
    sessionStorage.setItem('scistorm.last-run', runId);
    panel('report');
    showRun({ state: 'queued', journal: [] });
    loadRun();
  } catch (failure) {
    byId('run-submit').disabled = false;
    error.textContent = failure.message;
    error.hidden = false;
  }
});

async function selectTrace(id) {
  savedId = id;
  const request = ++savedVersion;
  const target = byId('saved-trace');
  savedSpans = emptyTraceState();
  for (const button of byId('trace-list').querySelectorAll('button')) {
    button.setAttribute('aria-pressed', String(button.dataset.trace === id));
  }
  target.replaceChildren(empty(id ? 'Загружаем трассу…' : 'Завершённые прогоны появятся здесь.'));
  if (!id) return;
  try {
    const selected = await api(`/api/traces/${id}`);
    if (request === savedVersion) renderTrace(target, selected.trace, savedSpans, selected);
  } catch (error) {
    if (request === savedVersion) target.replaceChildren(empty(error.message));
  }
}

function showHistory(data) {
  const list = byId('trace-list');
  page = data.page;
  list.replaceChildren();
  for (const trace of data.traces) {
    const [label, caption] = historyLabel(trace);
    const button = el('button', label, 'saved-run');
    button.type = 'button';
    button.dataset.trace = trace.id;
    button.append(el('span', caption));
    button.addEventListener('click', () => selectTrace(trace.id));
    list.append(button);
  }
  byId('history-pages').hidden = data.pages < 2;
  byId('previous-page').disabled = page <= 1;
  byId('next-page').disabled = page >= data.pages;
  byId('page-number').textContent = `${page} / ${data.pages}`;
  byId('history-state').textContent = data.traces.length ? '' : 'Сохранённых прогонов пока нет.';
  renderHistoryMetrics(byId('history-metrics'), data);
  const selected = data.traces.find((trace) => trace.id === savedId) ?? data.traces[0];
  selectTrace(selected?.id);
}

async function loadHistory() {
  const request = ++historyVersion;
  byId('history-state').textContent = 'Загружаем историю…';
  try {
    const data = await api(`/api/traces?page=${page}`);
    if (request === historyVersion) showHistory(data);
  } catch (error) {
    if (request === historyVersion) byId('history-state').textContent = error.message;
  }
}

function navigate() {
  const history = location.hash === '#history';
  byId('research').hidden = history;
  byId('history').hidden = !history;
  byId(history ? 'research-link' : 'history-link').removeAttribute('aria-current');
  byId(history ? 'history-link' : 'research-link').setAttribute('aria-current', 'page');
  if (history) loadHistory();
  window.scrollTo(0, 0);
}

journalToggle.checked = localStorage.getItem('scistorm.show-journal') === 'true';
retryStatus.addEventListener('click', () => {
  statusFailures = 0;
  retryStatus.hidden = true;
  byId('run-state').textContent = stateCopy.checking;
  loadRun();
});
journalToggle.addEventListener('change', () => {
  localStorage.setItem('scistorm.show-journal', String(journalToggle.checked));
  showJournal(runData?.journal);
  if (retryStatus.hidden) loadRun();
});
for (const example of document.querySelectorAll('[data-question]')) {
  example.addEventListener('click', () => { question.value = example.dataset.question; question.focus(); });
}
resultNav.addEventListener('click', (event) => {
  const selected = event.target.closest('button[data-panel]');
  if (selected) panel(selected.dataset.panel);
});
byId('refresh-history').addEventListener('click', loadHistory);
byId('previous-page').addEventListener('click', () => { page -= 1; loadHistory(); });
byId('next-page').addEventListener('click', () => { page += 1; loadHistory(); });
window.addEventListener('hashchange', () => {
  if (location.hash !== '#run-area') navigate();
});
navigate();
if (runId) {
  showRun({ state: 'checking' });
  loadRun();
}
