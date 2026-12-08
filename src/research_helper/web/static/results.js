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

function renderClaims(result, papers) {
  const decisions = new Map(result.verdicts.map((decision) => [decision.claim_id, decision]));
  const fragments = new Map(result.evidence.map((item) => [spanId(item), item]));
  const cited = new Set(result.cited_claim_ids);
  const list = el('div', undefined, 'evidence-list');
  for (const claim of result.claims) {
    const item = el('article', undefined, 'entry');
    const decision = decisions.get(claim.claim_id);
    const modifier = decision?.label === 'REFUTES' ? ' error' : decision?.label === 'NEI' ? ' partial' : '';
    const label = el('span', verdicts[decision?.label] || 'Ожидает проверки', `status-chip${modifier}`);
    const summary = el('p', undefined, 'meta');
    summary.append(label);
    if (cited.has(claim.claim_id)) summary.append('В отчёте');
    item.append(el('p', claim.text), summary);
    if (decision?.reason) item.append(el('p', decision.reason, 'meta'));
    const proof = el('div');
    for (const id of claim.span_ids) {
      const fragment = fragments.get(id);
      if (fragment) proof.append(excerpt(fragment, papers.get(fragment.span.paper_id)));
    }
    if (proof.children.length) item.append(detail('Показать доказательства', proof));
    list.append(item);
  }
  byId('panel-claims').replaceChildren(el('h3', 'Утверждения'),
    list.children.length ? list : empty('Утверждения не найдены.'));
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

function renderProviders(result) {
  const list = el('div', undefined, 'evidence-list');
  for (const [name, html] of Object.entries(result.provider_html)) {
    const article = el('article', undefined, 'entry');
    article.append(el('h3', providerNames[name] || name));
    const text = el('div', undefined, 'prose');
    text.innerHTML = html; // FastAPI renders Markdown with raw HTML and images disabled.
    article.append(text);
    list.append(article);
  }
  byId('panel-providers').replaceChildren(el('h3', 'Ответы внешних систем'),
    list.children.length ? list : empty('Внешние системы не вернули ответ.'));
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
  byId('panel-report').innerHTML = result.report_html; // Same sanitized renderer as provider answers.
  const papers = new Map(result.papers.map((item) => [item.paper.paper_id, item.paper]));
  renderClaims(result, papers);
  renderEvidence(result, papers);
  renderPapers(result);
  renderProviders(result);
  renderStatistics(result);
}
