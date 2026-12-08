export const byId = (id) => document.getElementById(id);

export function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

export function empty(message) {
  return el('p', message, 'subtle');
}

const decimal = new Intl.NumberFormat('ru', { maximumFractionDigits: 2 });
const money = new Intl.NumberFormat('ru', { maximumFractionDigits: 6 });

export function value(number, unit = '') {
  if (number === null || number === undefined) return '—';
  return `${(unit === ' $' ? money : decimal).format(number)}${unit}`;
}

export function metrics(items) {
  const list = el('dl', undefined, 'metrics');
  for (const [label, value] of items) {
    const item = el('div');
    item.append(el('dt', label), el('dd', value));
    list.append(item);
  }
  return list;
}

export function linkedTitle(title, url) {
  if (!url || !/^https?:\/\//i.test(url)) return el('span', title);
  const link = el('a', title);
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}

export function detail(label, content, className) {
  const node = el('details', undefined, className);
  node.append(el('summary', label), content);
  return node;
}
