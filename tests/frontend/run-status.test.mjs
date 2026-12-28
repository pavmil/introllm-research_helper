import assert from 'node:assert/strict';
import test from 'node:test';

// Load the real form handlers with a saved run and deterministic responses and timers.
async function restore(t, responses) {
  const elements = new Map();
  const storage = new Map([['scistorm.last-run', 'saved']]);
  const requests = [];
  let timer;
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, {
      addEventListener(event, handler) { this[event] = handler; },
      setAttribute() {}, removeAttribute() {}, replaceChildren() {},
      querySelectorAll: () => [],
    });
    return elements.get(id);
  };
  const globals = {
    document: { getElementById: element, createElement: () => ({}), querySelectorAll: () => [] },
    location: { hash: '' },
    window: { addEventListener() {}, scrollTo() {}, matchMedia: () => ({ matches: false }) },
    sessionStorage: {
      getItem: key => storage.get(key),
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    localStorage: { getItem: () => null, setItem() {} },
  };
  for (const [key, value] of Object.entries(globals)) {
    globalThis[key] = value;
    t.after(() => { delete globalThis[key]; });
  }
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push(url);
    assert.ok(options.signal);
    const next = await responses.shift();
    if (next instanceof Error) throw next;
    return typeof next === 'number'
      ? Response.json({ detail: 'Прогон не найден.' }, { status: next })
      : Response.json({ state: next });
  });
  t.mock.method(globalThis, 'setTimeout', (callback, delay) => { timer = { callback, delay }; });
  t.mock.method(globalThis, 'clearTimeout', () => { timer = undefined; });
  await import(`../../src/research_helper/web/static/app.js?case=${encodeURIComponent(t.name)}`);
  await new Promise(resolve => setImmediate(resolve));
  return {
    element, requests, storage,
    async tick(delay) {
      assert.equal(timer?.delay, delay);
      if (timer) await timer.callback();
    },
  };
}

test('new runs send the selected services, including an explicit empty list', async (t) => {
  const app = await restore(t, [404]);
  const submitted = [];
  const models = [];
  let state = 'running';
  const options = app.element('provider-options');
  const checkboxes = ['storm', 'paperqa', 'openscholar'].map(value => ({ value, checked: true }));
  options.querySelectorAll = selector => {
    assert.equal(selector, 'input:checked');
    return checkboxes.filter(input => input.checked);
  };
  app.element('question').value = 'How does RAG work?';
  app.element('papers').value = '8';
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    if (url === '/api/runs') {
      submitted.push(JSON.parse(request.body).providers);
      models.push(JSON.parse(request.body).model);
      return Response.json({ id: 'new' }, { status: 202 });
    }
    return Response.json({ state });
  });
  const submit = async () => {
    await app.element('run-form').submit({ preventDefault() {} });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(options.disabled, true);
  };
  app.element('profile').value = 'qwen3:8b';
  checkboxes[1].checked = false;
  await submit();
  state = 'failed';
  await app.tick(900);
  assert.equal(options.disabled, false);
  assert.equal(submitted.length, 1);
  assert.equal(app.element('profile').disabled, false);
  app.element('profile').value = '';
  for (const input of checkboxes) input.checked = false;
  state = 'running';
  await submit();
  assert.deepEqual(submitted, [['storm', 'openscholar'], []]);
  assert.deepEqual(models, ['qwen3:8b', '']);
});

test('persistent HTTP 500 stops after three retries and manual recovery checks the same run', async (t) => {
  const app = await restore(t, [500, 500, 500, 500, 'running']);
  for (const delay of [2500, 5000, 10000]) await app.tick(delay);
  await app.tick(undefined);
  assert.equal(app.requests.length, 4);
  assert.match(app.element('run-state').textContent, /HTTP 500.*остановлено/);
  assert.equal(app.element('retry-status').hidden, false);
  app.element('journal-toggle').change();
  assert.equal(app.requests.length, 4);
  app.element('retry-status').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(app.requests, Array(5).fill('/api/runs/saved?journal=false'));
  assert.equal(app.element('retry-status').hidden, true);
  assert.match(app.element('run-state').textContent, /Идёт исследование/);
});

test('a successful poll resets the retry sequence and a terminal state stops polling', async (t) => {
  const app = await restore(t, [new TypeError('offline'), 'running', 503, 'failed']);
  for (const delay of [2500, 900, 2500]) await app.tick(delay);
  await app.tick(undefined);
  assert.match(app.element('run-state').textContent, /завершился ошибкой/);
  assert.equal(app.element('run-submit').disabled, false);
});

test('a missing saved run shows the error immediately and clears the old ID', async (t) => {
  const app = await restore(t, [404]);
  await app.tick(undefined);
  assert.equal(app.element('run-area').hidden, false);
  assert.equal(app.element('run-state').textContent, 'Прогон не найден.');
  assert.equal(app.storage.has('scistorm.last-run'), false);
  assert.equal(app.element('run-submit').disabled, false);
});

test('a timeout is retryable, but a rejected request needs manual action', async (t) => {
  const app = await restore(t, [new DOMException('timeout', 'TimeoutError'), 403]);
  assert.match(app.element('run-state').textContent, /не ответил вовремя/);
  await app.tick(2500);
  await app.tick(undefined);
  assert.match(app.element('run-state').textContent, /HTTP 403.*остановлено/);
  assert.equal(app.element('retry-status').hidden, false);
});

test('a late error cannot restart polling after a newer response has finished the run', async (t) => {
  const old = Promise.withResolvers();
  const app = await restore(t, [old.promise, 'failed']);
  app.element('journal-toggle').checked = true;
  app.element('journal-toggle').change();
  await new Promise(resolve => setImmediate(resolve));
  old.resolve(500);
  await new Promise(resolve => setImmediate(resolve));
  await app.tick(undefined);
  assert.match(app.element('run-state').textContent, /завершился ошибкой/);
});
