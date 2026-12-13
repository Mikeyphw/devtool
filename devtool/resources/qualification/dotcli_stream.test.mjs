// Actual published DotCLI JavaScript behavior on Node's VM with an explicit
// DOM/EventSource boundary. Real Chromium transport is a separate mandatory
// gate; these tests cannot substitute for that gate.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { createContext, runInContext } from 'node:vm';

const script = readFileSync('dotcli/web/static/app.js', 'utf8');
const state = (changes = {}) => ({status: 'running', summary: 'summary',
  duration_text: '3 seconds', lines: ['a'], ...changes});

function fixture({ loading = false, absent = false, unsupported = false } = {}) {
  const button = {disabled: false};
  const node = (data = {}) => ({textContent: '', className: '', scrollTop: 0,
    scrollHeight: 100, dataset: {}, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, ...data});
  const nodes = Object.fromEntries(['stream-log', 'stream-status', 'stream-summary',
    'stream-duration', 'stream-finished-at', 'stream-live-region', 'stream-cancel-form'].map(k => [k, node()]));
  nodes['stream-log'].dataset.streamUrl = '/events';
  nodes['stream-log'].textContent = 'old';
  nodes['stream-cancel-form'].querySelector = k => k === 'button' ? button : null;
  if (absent) delete nodes['stream-log'];
  let source, ready;
  class EventSource {
    constructor(url) { assert.equal(url, '/events'); assert.equal(source, undefined); source = this; this.handlers = new Map(); }
    addEventListener(name, callback) { this.handlers.set(name, callback); }
    emit(name, payload) { this.handlers.get(name)({data: JSON.stringify(payload)}); }
    close() { this.closed = true; }
  }
  const document = {readyState: loading ? 'loading' : 'complete', getElementById: id => nodes[id] || null,
    addEventListener(name, callback) { assert.equal(name, 'DOMContentLoaded'); ready = callback; }};
  const context = createContext(unsupported ? {document} : {document, EventSource});
  runInContext(script, context, {filename: 'dotcli/web/static/app.js', timeout: 1000});
  if (loading) { assert.equal(source, undefined); ready(); }
  return {nodes, button, source};
}

test('snapshot replaces previous output, renders literal text, updates status and metadata', () => {
  const {nodes, button, source} = fixture({loading: true});
  source.emit('snapshot', state({lines: ['a', '<b>unsafe</b>']}));
  assert.equal(nodes['stream-log'].textContent, 'a\n<b>unsafe</b>\n');
  assert.equal(nodes['stream-log'].scrollTop, 100);
  assert.equal(nodes['stream-status'].textContent, 'running');
  assert.equal(nodes['stream-status'].className, 'status-pill status-running');
  assert.equal(nodes['stream-status'].attrs['aria-label'], 'Operation status: running');
  assert.equal(nodes['stream-duration'].textContent, '3 seconds');
  assert.equal(nodes['stream-finished-at'].textContent, '—');
  assert.equal(nodes['stream-live-region'].textContent, 'Operation stream connected.');
  assert.equal(button.disabled, false);
});

test('incremental messages preserve lines, including null and numeric values', () => {
  const {nodes, source} = fixture();
  source.emit('snapshot', state());
  source.emit('message', {type: 'line', line: 0});
  source.emit('message', {type: 'line', line: null});
  assert.equal(nodes['stream-log'].textContent, 'a\n0\n\n');
});

for (const type of ['done', 'error']) {
  test(`${type} terminal messages reconcile exact state and cancel control`, () => {
    const {nodes, button, source} = fixture();
    source.emit('snapshot', state());
    const status = type === 'done' ? 'succeeded' : 'failed';
    source.emit('message', {type, line: 'finished', snapshot: state({status,
      summary: 'terminal summary', finished_at: 'end', completed_at: 'end'})});
    assert.equal(nodes['stream-log'].textContent, 'a\nfinished\n');
    assert.equal(nodes['stream-status'].textContent, status);
    assert.equal(nodes['stream-summary'].textContent, 'terminal summary');
    assert.equal(nodes['stream-finished-at'].textContent, 'end');
    assert.equal(nodes['stream-live-region'].textContent, 'terminal summary');
    assert.equal(button.disabled, true);
  });
}

test('transport error keeps operation status and advertises reconnection', () => {
  const {nodes, source} = fixture();
  source.emit('snapshot', state({status: 'running'}));
  source.onerror();
  assert.equal(nodes['stream-status'].textContent, 'running');
  assert.match(nodes['stream-live-region'].textContent, /reconnecting with the last event cursor/);
  source.emit('message', {snapshot: state({cancel_requested: true})});
  assert.equal(nodes['stream-status'].textContent, 'running');
});

test('end closes the EventSource and updates live region', () => {
  const {nodes, source} = fixture();
  source.emit('end', {});
  assert.equal(source.closed, true);
  assert.equal(nodes['stream-live-region'].textContent, 'Operation stream finished.');
});

test('absent stream or unavailable EventSource does not bind a transport', () => {
  assert.equal(fixture({absent: true}).source, undefined);
  assert.equal(fixture({unsupported: true}).source, undefined);
});
