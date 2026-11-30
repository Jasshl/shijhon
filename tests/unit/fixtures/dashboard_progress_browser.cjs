// progress.js against a small stand-in DOM: which element has focus after a region is
// replaced. (tests/client/test_progress_keyboard.py does the same with a real keyboard.)
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class HTMLElement {
  constructor(tag, attrs = {}, children = []) {
    this.tagName = tag.toUpperCase(); this.attrs = {...attrs}; this.children = []; this.parent = null;
    this.text = ''; this.listeners = {}; this.doc = null;
    for (const child of children) {
      if (typeof child === 'string') this.text += child; else { child.parent = this; this.children.push(child); }
    }
  }
  get id() { return this.attrs.id ?? ''; }
  get dataset() { return {liveEvery: this.attrs['data-live-every']}; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
  get hidden() { return 'hidden' in this.attrs; }
  set hidden(value) { if (value) this.attrs.hidden = ''; else delete this.attrs.hidden; }
  get open() { return 'open' in this.attrs; }
  set open(value) { if (value) this.attrs.open = ''; else delete this.attrs.open; }
  hasAttribute(name) { return name in this.attrs; }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  one(selector) {
    const match = /^([a-z]*)((?:\[[^\]]+\])*)$/.exec(selector.trim());
    if (match[1] && match[1] !== this.tagName.toLowerCase()) return false;
    return [...match[2].matchAll(/\[([^\]]+)\]/g)].every(([, name]) => name in this.attrs);
  }
  matches(selector) { return selector.split(',').some(part => this.one(part)); }
  all() { return this.children.flatMap(child => [child, ...child.all()]); }
  querySelectorAll(selector) { return this.all().filter(el => el.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  contains(other) { for (let el = other; el; el = el.parent) if (el === this) return true; return false; }
  closest(selector) { for (let el = this; el; el = el.parent) if (el.matches(selector)) return el; return null; }
  replaceWith(other) {
    const at = this.parent.children.indexOf(this);
    this.parent.children[at] = other; other.parent = this.parent; this.parent = null;
    // A browser drops the focus of an element that left the page.
    if (this.doc.activeElement && this.contains(this.doc.activeElement)) this.doc.activeElement = this.doc.body;
  }
  focus() { this.doc.activeElement = this; }
  dispatchEvent() {}
  addEventListener(name, callback) { this.listeners[name] = callback; }
}
const h = (tag, attrs, ...children) => new HTMLElement(tag, attrs, children);

function page(body) {
  const doc = {
    body, activeElement: body, hidden: false, listeners: {},
    querySelectorAll: selector => body.querySelectorAll(selector),
    getElementById: id => body.all().find(el => el.id === id) ?? null,
    adoptNode(node) { for (const el of [node, ...node.all()]) el.doc = doc; return node; },
    addEventListener(name, callback) { doc.listeners[name] = callback; },
  };
  for (const el of [body, ...body.all()]) el.doc = doc;
  return doc;
}

async function refreshed(body, fresh) {
  const doc = page(body), timers = [];
  let asked = 0;
  const context = {
    document: doc, HTMLElement, URL, location: {href: 'http://dashboard.test/shijhon/downloads'},
    CustomEvent: class {}, DOMParser: class { parseFromString() { return page(fresh()); } },
    setTimeout: callback => { timers.push(callback); return timers.length; }, clearTimeout() {},
    fetch: async url => { asked += 1; assert.equal(new URL(url).searchParams.get('part'), 'progress'); return {ok: true, redirected: false, text: async () => ''}; },
  };
  vm.runInNewContext(fs.readFileSync(path.join(process.argv[2], 'progress.js'), 'utf8'), context);
  return {doc, step: async () => { await timers.shift()(); }, asked: () => asked};
}

const region = (count, ...more) => h('div', {}, h('section', {id: 'progress', 'data-live': '', 'data-running': ''},
  h('p', {role: 'status'}, `${count} of 9 songs`),
  h('form', {action: '/shijhon/downloads/7/cancel'}, h('button', {name: 'act', value: 'cancel'}, 'Cancel')),
  h('form', {action: '/shijhon/downloads/8/cancel'}, h('button', {name: 'act', value: 'cancel'}, `Cancel (${9 - count} left)`)),
  h('a', {href: '/shijhon/downloads/7'}, 'Details'),
  h('details', {}, h('summary', {}, 'Songs that failed'), h('p', {}, 'None.')),
  ...more));
const status = doc => doc.getElementById('progress').querySelector('p[role]').textContent;

(async () => {
  // A button keeps the focus, and the status goes on changing.
  let count = 1;
  let live = await refreshed(region(1), () => region(++count));
  const button = () => live.doc.getElementById('progress').querySelectorAll('button');
  button()[0].focus();
  await live.step();
  assert.equal(status(live.doc), '2 of 9 songs');
  assert.equal(live.doc.activeElement, button()[0], 'the same button of the new region has the focus');
  // ... also a second button that does the same at another address, whose words changed.
  button()[1].focus();
  await live.step();
  assert.equal(status(live.doc), '3 of 9 songs');
  assert.equal(live.doc.activeElement, button()[1]);
  assert.equal(live.doc.activeElement.textContent, 'Cancel (6 left)');
  // A link and a folded part's summary too; the folded part stays open.
  const link = () => live.doc.getElementById('progress').querySelector('a[href]');
  link().focus();
  await live.step();
  assert.equal(live.doc.activeElement, link());
  const summary = () => live.doc.getElementById('progress').querySelector('summary');
  summary().parent.open = true;
  summary().focus();
  await live.step();
  assert.equal(live.doc.activeElement, summary());
  assert.equal(summary().parent.open, true);
  assert.equal(status(live.doc), '5 of 9 songs');

  // A control that is gone hands the focus to the region, not to the top of the page.
  live = await refreshed(region(1, h('button', {name: 'act', value: 'pause'}, 'Pause')), () => region(2));
  live.doc.getElementById('progress').querySelector('button[value]').focus();
  live.doc.getElementById('progress').all().find(el => el.getAttribute('value') === 'pause').focus();
  await live.step();
  const now = live.doc.getElementById('progress');
  assert.equal(live.doc.activeElement, now);
  assert.equal(now.getAttribute('tabindex'), '-1');
  await live.step();  // ... and it stays there over the next refresh
  assert.equal(live.doc.activeElement, live.doc.getElementById('progress'));
  assert.equal(status(live.doc), '2 of 9 songs');

  // A field in use keeps its region as it is (what was typed stays).
  live = await refreshed(region(1, h('input', {name: 'note'})), () => region(2, h('input', {name: 'note'})));
  const field = live.doc.getElementById('progress').querySelector('input');
  field.focus();
  await live.step();
  assert.equal(live.doc.activeElement, field);
  assert.equal(status(live.doc), '1 of 9 songs');
  assert.equal(live.asked(), 1);

  // Several rows whose buttons do the same (one address, one name): when a row goes, the
  // place a button had is another row's, so the region takes the focus instead.
  const rows = names => h('div', {}, h('section', {id: 'progress', 'data-live': '', 'data-running': ''},
    ...names.map(name => h('form', {action: '/shijhon/downloads/retry'},
      h('p', {}, name), h('button', {name: 'act', value: 'retry'}, 'Retry')))));
  let listed = ['One', 'Two', 'Three'];
  live = await refreshed(rows(listed), () => rows(listed));
  const retry = () => live.doc.getElementById('progress').querySelectorAll('button');
  retry()[1].focus();
  await live.step();
  assert.equal(live.doc.activeElement, retry()[1], 'as many rows as before: the same place');
  listed = ['Two', 'Three'];
  await live.step();
  assert.equal(live.doc.activeElement, live.doc.getElementById('progress'), 'a row went: not another row');

  // Focus outside the region is not touched.
  const outside = h('button', {}, 'Elsewhere');
  const body = region(1); body.children.push(outside); outside.parent = body;
  live = await refreshed(body, () => region(2));
  outside.focus();
  await live.step();
  assert.equal(live.doc.activeElement, outside);
  assert.equal(status(live.doc), '2 of 9 songs');
})().catch(error => { console.error(error); process.exitCode = 1; });
