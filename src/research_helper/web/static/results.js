import { byId, detail, el, empty, linkedTitle, metrics, value } from './dom.js';

const verdicts = { SUPPORTS: 'Подтверждено', REFUTES: 'Опровергнуто', NEI: 'Мало данных' };
const providerNames = { builtin: 'Встроенный поиск', openalex: 'OpenAlex', arxiv: 'arXiv',
  storm: 'STORM', paperqa: 'PaperQA2', openscholar: 'OpenScholar' };

function excerpt(evidence, paper) {
  const entry = el('div', undefined, 'entry');
  if (paper) entry.append(linkedTitle(paper.title, paper.url));
  const meta = [evidence.span.section_path, providerNames[evidence.provider] || evidence.provider].filter(Boolean);
  entry.append(el('p', meta.join(' · '), 'meta'), el('blockquote', evidence.span.text));
  return entry;
}

function spanId(item) {
  const s = item.span;
  return `${s.paper_id}:${s.section_idx}:${s.sent_start}-${s.sent_end}`;
}

function claimEntry(claim, context, inCitation = false) {
  const item = el('article', undefined, 'entry');
  const decision = context.decisions.get(claim.claim_id);
  const modifier = decision?.label === 'REFUTES' ? ' error' : decision?.label === 'NEI' ? ' partial' : '';
  const label = el('span', verdicts[decision?.label] || 'Ожидает проверки', `status-chip${modifier}`);
  const summary = el('p', undefined, 'meta');
  summary.append(label);
  if (!inCitation && context.cited.has(claim.claim_id)) summary.append('В отчёте');
  item.append(el('p', claim.text), summary);
  if (decision?.reason) item.append(el('p', decision.reason, 'meta'));
  const proof = el('div');
  for (const id of claim.span_ids) {
    const fragment = context.fragments.get(id);
    if (fragment) proof.append(excerpt(fragment, inCitation ? null : context.papers.get(fragment.span.paper_id)));
  }
  if (proof.children.length) item.append(inCitation ? proof : detail('Показать доказательства', proof));
  return item;
}

function renderClaims(result, context) {
  const list = el('div', undefined, 'evidence-list');
  for (const claim of result.claims) list.append(claimEntry(claim, context));
  byId('panel-claims').replaceChildren(el('h3', 'Утверждения'),
    list.children.length ? list : empty('Утверждения не найдены.'));
}

// The report numbers distinct papers in order of first citation, not individual claims.
export function citationGroups(result, citedIds = result.cited_claim_ids) {
  const claims = new Map(result.claims.map((claim) => [claim.claim_id, claim]));
  const groups = new Map();
  for (const id of citedIds) {
    const claim = claims.get(id);
    if (!claim) continue;
    if (!groups.has(claim.paper_id)) groups.set(claim.paper_id, []);
    groups.get(claim.paper_id).push(claim);
  }
  return [...groups.values()];
}

function openCitation(number, claims, context) {
  const dialog = byId('citation-dialog');
  byId('citation-title').textContent = `Источник [${number}]`;
  const paper = context.papers.get(claims[0].paper_id);
  const title = el('h3');
  if (paper) title.append(linkedTitle(paper.title, paper.url));
  else title.textContent = 'Сведения о статье недоступны';
  const items = claims.map((claim) => claimEntry(claim, context, true));
  byId('citation-content').replaceChildren(title, ...items);
  dialog.showModal();
  dialog.scrollTop = 0;
}

export function citationMarkers(text, count) {
  return [...text.matchAll(/\[([1-9]\d*(?:,\s*[1-9]\d*)*)\]/g)]
    .filter((match) => match[1].split(',').every((number) => Number(number) <= count));
}

function linkCitations(report, groups, context) {
  if (!groups.length) return;
  const walker = document.createTreeWalker(report, NodeFilter.SHOW_TEXT);
  const nodes = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.parentElement.matches('.first-report > summary')) break;
    if (node.parentElement.matches('h2') && ['Ограничения', 'Источники'].includes(node.data)) break;
    if (!node.parentElement.closest('a, code, pre, h1, h2, h3, h4, h5, h6')) nodes.push(node);
  }
  for (const node of nodes) {
    const markers = citationMarkers(node.data, groups.length);
    if (!markers.length) continue;
    const content = document.createDocumentFragment();
    let offset = 0;
    for (const match of markers) {
      content.append(node.data.slice(offset, match.index));
      const numbers = match[1].split(',');
      const citation = el('span', undefined, 'citation-ref');
      if (numbers.length > 1) citation.append('[');
      for (const [index, raw] of numbers.entries()) {
        const number = Number(raw);
        if (index) citation.append(', ');
        const button = el('button', numbers.length === 1 ? match[0] : String(number), 'citation');
        button.type = 'button';
        button.setAttribute('aria-haspopup', 'dialog');
        button.setAttribute('aria-label', `Открыть источник [${number}]`);
        button.addEventListener('click', () => openCitation(number, groups[number - 1], context));
        citation.append(button);
      }
      if (numbers.length > 1) citation.append(']');
      offset = match.index + match[0].length;
      if (/[.,;:!?]/.test(node.data[offset])) citation.append(node.data[offset++]);
      content.append(citation);
    }
    content.append(node.data.slice(offset));
    node.replaceWith(content);
  }
}

function renderEvidence(result, papers) {
  const list = el('div', undefined, 'evidence-list');
  for (const evidence of result.evidence) list.append(excerpt(evidence, papers.get(evidence.span.paper_id)));
  byId('panel-evidence').replaceChildren(el('h3', 'Фрагменты'),
    list.children.length ? list : empty('Фрагменты не найдены.'));
}

function renderPapers(result) {
  const list = el('div', undefined, 'evidence-list');
  for (const { paper, source, abstract } of result.papers) {
    const item = el('article', undefined, 'entry');
    item.append(linkedTitle(paper.title, paper.url));
    const metadata = [paper.authors?.slice(0, 3).join(', '), paper.year, paper.venue, providerNames[source] || source];
    item.append(el('p', [...new Set(metadata.filter(Boolean))].join(' · '), 'meta'));
    if (abstract) item.append(detail('Аннотация', el('p', abstract)));
    list.append(item);
  }
  byId('panel-papers').replaceChildren(el('h3', 'Статьи'),
    list.children.length ? list : empty('Статьи не найдены.'));
}

function renderStatistics(result) {
  const stats = byId('panel-stats');
  stats.replaceChildren(el('h3', 'Статистика прогона'), metrics([
    ['Длительность', value(result.seconds, ' с')], ['Модель', result.model],
    ['Verifier', result.verifier_model || result.model], ['Шаги', value(result.usage?.steps)],
    ['Вызовы LLM', value(result.usage?.llm_calls)], ['Токены', value(result.usage?.tokens)],
    ['Статьи', result.papers.length], ['Фрагменты', result.evidence.length],
    ['Утверждения', result.claims.length], ['В отчёте', result.cited_claim_ids.length],
  ]));
  for (const [title, lines] of [['Предупреждения', result.warnings], ['Заметки систем', result.provider_notes]]) {
    if (!lines.length) continue;
    const list = el('ul');
    for (const line of lines) list.append(el('li', line));
    stats.append(detail(title, list));
  }
}

export function renderResult(result) {
  const report = byId('panel-report');
  report.innerHTML = result.report_html; // FastAPI renders Markdown with raw HTML and images disabled.
  const papers = new Map(result.papers.map((item) => [item.paper.paper_id, item.paper]));
  const context = {
    papers,
    decisions: new Map(result.verdicts.map((decision) => [decision.claim_id, decision])),
    fragments: new Map(result.evidence.map((item) => [spanId(item), item])),
    cited: new Set(result.cited_claim_ids),
  };
  renderClaims(result, context);
  linkCitations(report, citationGroups(result), context);
  const first = report.querySelector('[data-first-claims]');
  if (first) {
    const ids = first.dataset.firstClaims.split(' ').filter(Boolean);
    linkCitations(first, citationGroups(result, ids), context);
  }
  renderEvidence(result, papers);
  renderPapers(result);
  renderStatistics(result);
}
