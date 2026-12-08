import assert from 'node:assert/strict';
import test from 'node:test';

import { timelineRows } from '../../src/research_helper/web/static/trace.js';

const root = { id: 'root', parent_id: null };
const plan = { id: 'plan', parent_id: 'root' };
const model = { id: 'model', parent_id: 'plan' };
const search = { id: 'search', parent_id: 'root' };
const spans = [root, plan, model, search];

test('a new trace shows only its roots', () => {
  assert.deepEqual(timelineRows(spans, new Set()), [[root, 0, true]]);
});

test('opening branches reveals one level at a time in trace order', () => {
  const branches = new Set(['root']);
  assert.deepEqual(timelineRows(spans, branches), [
    [root, 0, true], [plan, 1, true], [search, 1, false],
  ]);

  branches.add('plan');
  assert.deepEqual(timelineRows(spans, branches), [
    [root, 0, true], [plan, 1, true], [model, 2, false], [search, 1, false],
  ]);

  branches.delete('root');
  assert.deepEqual(timelineRows(spans, branches), [[root, 0, true]]);
});

test('the tree handles empty snapshots and spans whose parent is absent', () => {
  const branches = new Set();
  assert.deepEqual(timelineRows([], branches), []);
  assert.deepEqual(timelineRows([plan, model], branches), [[plan, 0, true]]);
});

test('a live update reveals new children only in an open branch', () => {
  const branches = new Set(['root']);
  assert.deepEqual(timelineRows([root, plan], branches), [
    [root, 0, true], [plan, 1, false],
  ]);
  assert.deepEqual(timelineRows(spans, branches), [
    [root, 0, true], [plan, 1, true], [search, 1, false],
  ]);
});
