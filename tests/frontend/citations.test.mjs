import assert from 'node:assert/strict';
import test from 'node:test';

import { citationGroups, citationMarkers } from '../../src/research_helper/web/static/results.js';

test('references follow first citation of each paper and include only cited claims', () => {
  const first = { claim_id: 'C1', paper_id: 'A' };
  const second = { claim_id: 'C2', paper_id: 'B' };
  const third = { claim_id: 'C3', paper_id: 'B' };
  const unused = { claim_id: 'C4', paper_id: 'B' };
  const result = {
    claims: [first, second, third, unused],
    cited_claim_ids: ['C3', 'C1', 'C2'],
  };
  assert.deepEqual(citationGroups(result), [[third, second], [first]]);
});

test('the first report keeps its own numbering and excludes later findings', () => {
  const a = { claim_id: 'C1', paper_id: 'A' };
  const b = { claim_id: 'C2', paper_id: 'B' };
  const added = { claim_id: 'C3', paper_id: 'B' };
  const result = { claims: [a, b, added], cited_claim_ids: ['C3', 'C1', 'C2'] };
  assert.deepEqual(citationGroups(result, ['C1', 'C2']), [[a], [b]]);
  assert.deepEqual(citationGroups(result), [[added, b], [a]]);
});

test('single, grouped and repeated references keep their positions', () => {
  const text = 'Результат [2], сравнение [1, 2] и повтор [2].';
  const matches = citationMarkers(text, 2);
  assert.deepEqual(matches.map((match) => match[0]), ['[2]', '[1, 2]', '[2]']);
  assert.deepEqual(matches.map((match) => match.index), [10, 25, 41]);
});

test('unknown or malformed numbers are not interactive', () => {
  const text = '[0] [3] [1, 3] [C1] [1–2] [A] [01]';
  assert.deepEqual(citationMarkers(text, 2), []);
  assert.deepEqual(citationMarkers('[1]', 0), []);
});
