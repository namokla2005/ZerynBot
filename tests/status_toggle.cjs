const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const script = fs.readFileSync(path.join(__dirname, '../dashboard/static/js/main.js'), 'utf8');

function classes(...initial) {
  const values = new Set(initial);
  return {
    contains: value => values.has(value),
    toggle(value, enabled) {
      if (enabled) values.add(value);
      else values.delete(value);
    },
  };
}

function page(initial = false, withDot = true) {
  const requests = [];
  const toasts = [];
  const toggles = ['welcome', 'moderation'].map(module => {
    const card = {classList: classes(initial ? 'mod-on' : 'mod-off')};
    const dot = {classList: classes(initial ? 'on' : 'off')};
    const listeners = {};
    return {
      dataset: {guild: '123', module}, checked: initial, disabled: false, card, dot,
      closest: () => card,
      addEventListener(type, listener) { listeners[type] = listener; },
      change(enabled) { this.checked = enabled; return listeners.change.call(this); },
    };
  });
  const context = {
    document: {
      readyState: 'loading',
      querySelectorAll: selector => selector === '.module-toggle' ? toggles : [],
      querySelector: selector => withDot ? toggles.find(toggle => selector === `.nav-dot-${toggle.dataset.module}`)?.dot : null,
      addEventListener() {},
    },
    window: {addEventListener() {}},
    fetch(url, options) {
      let resolve, reject;
      const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
      requests.push({url, options, resolve, reject});
      return promise;
    },
  };
  vm.createContext(context);
  vm.runInContext(script, context);
  context.showToast = (message, type) => toasts.push({message, type});
  return {toggles, requests, toasts};
}

function assertState(toggle, enabled) {
  assert.equal(toggle.checked, enabled, 'checkbox matches saved state');
  assert.equal(toggle.card.classList.contains('mod-on'), enabled);
  assert.equal(toggle.card.classList.contains('mod-off'), !enabled);
  assert.equal(toggle.dot.classList.contains('on'), enabled);
  assert.equal(toggle.dot.classList.contains('off'), !enabled);
}

test('pending toggle blocks duplicate requests and keeps checkbox consistent', async () => {
  const p = page();
  const toggle = p.toggles[0];
  const first = toggle.change(true);
  const duplicate = toggle.change(false);
  assert.equal(p.requests.length, 1, 'only one request may be pending per toggle');
  assert.equal(toggle.disabled, true, 'disable while request is pending');
  assert.equal(toggle.checked, true, 'duplicate change retains in-flight value');
  assert.deepEqual(JSON.parse(JSON.stringify(p.requests[0].options)), {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{"enabled":true}',
  });
  assert.equal(p.requests[0].url, '/api/guild/123/modules/welcome');
  p.requests[0].resolve({ok: true});
  await Promise.all([first, duplicate]);
  assertState(toggle, true);
  assert.equal(toggle.disabled, false);
  assert.equal(p.toasts.length, 1);
  assert.equal(p.toasts[0].type, 'success');

  const next = toggle.change(false);
  assert.equal(p.requests.length, 2, 'toggle can be used again after completion');
  p.requests[1].resolve({ok: true});
  await next;
  assertState(toggle, false);
  assert.equal(toggle.disabled, false);
  assert.equal(p.toasts[1].type, 'info');
});

for (const initial of [false, true]) {
  for (const failure of ['http', 'network']) {
    test(`${failure} failure restores ${initial} state and allows retry`, async () => {
      const p = page(initial);
      const toggle = p.toggles[0];
      const sending = toggle.change(!initial);
      await toggle.change(initial);
      assert.equal(p.requests.length, 1);
      assert.equal(toggle.disabled, true);
      if (failure === 'http') p.requests[0].resolve({ok: false});
      else p.requests[0].reject(new Error('offline'));
      await sending;
      assertState(toggle, initial);
      assert.equal(toggle.disabled, false);
      assert.equal(p.toasts.length, 1);
      assert.equal(p.toasts[0].type, 'error');

      const retry = toggle.change(!initial);
      assert.equal(p.requests.length, 2);
      p.requests[1].resolve({ok: true});
      await retry;
      assertState(toggle, !initial);
      assert.equal(toggle.disabled, false);
    });
  }
}

test('different modules remain independent when responses arrive in reverse order', async () => {
  const p = page();
  const first = p.toggles[0].change(true);
  assert.equal(p.toggles[1].disabled, false);
  const second = p.toggles[1].change(true);
  assert.equal(p.requests.length, 2);
  p.requests[1].resolve({ok: true});
  await second;
  assertState(p.toggles[1], true);
  assert.equal(p.toggles[1].disabled, false);
  assert.equal(p.toggles[0].disabled, true);
  p.requests[0].resolve({ok: true});
  await first;
  assertState(p.toggles[0], true);
  assert.equal(p.toggles[0].disabled, false);
});

test('successful toggle works without a sidebar dot', async () => {
  const p = page(false, false);
  const toggle = p.toggles[0];
  const sending = toggle.change(true);
  p.requests[0].resolve({ok: true});
  await sending;
  assert.equal(toggle.checked, true);
  assert.equal(toggle.card.classList.contains('mod-on'), true);
  assert.equal(toggle.card.classList.contains('mod-off'), false);
  assert.equal(toggle.disabled, false);
  assert.equal(p.toasts[0].type, 'success');
});
