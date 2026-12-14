const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, '../dashboard/templates/support.html'), 'utf8');
const script = html.match(/<script>\s*(const THREAD_ID[\s\S]+?)<\/script>/)[1]
  .replace(/{{[^}]+}}/g, tag => tag.includes('messages[') ? '99' : tag.includes('tojson') ? '"translated"' : 'fixture');

class Element {
  children = [];
  style = {};
  value = '';
  focus() {}
  addEventListener() {}
  setAttribute(key, value) { this[key] = String(value); }
  appendChild(child) { this.insertBefore(child, null); }
  insertBefore(child, before) {
    child.remove();
    child.parent = this;
    this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, child);
  }
  remove() {
    if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
}

const response = (data, ok = true) => ({ok, json: async () => data});
const success = () => response({ok:true, message_id:101});
const messages = [{id:100, sender_type:'admin', content:'staff'}, {id:101, sender_type:'user', content:'hello'}];
function page(post = success, rows = messages, gate) {
  const nodes = {};
  const get = id => nodes[id] ??= new Element();
  const thread = get('chat-messages');
  const cursors = [];
  const ctx = {
    window: new Element(),
    AbortSignal,
    document: {getElementById:get, createElement:()=>new Element(), querySelectorAll:()=>[],
      querySelector:q=>thread.children.find(el=>q === `[data-msg-id="${el['data-msg-id']}"]`)},
    setInterval(fn, ms) { assert.equal(ms, 3000); ctx.tick = fn; },
    async fetch(url, options) {
      if (url === '/api/support/send') return post(options);
      const cursor = Number(new URL(url, 'https://example.invalid').searchParams.get('after_id'));
      cursors.push(cursor);
      if (gate) await gate;
      return response({ok:true, messages:rows.filter(m=>m.id > cursor).slice(0,50)});
    }
  };
  vm.runInNewContext(script, ctx);
  const input = get('chat-input');
  input.value = ' hello ';
  return {get, input, cursors, send:ctx.sendMessage, tick:ctx.tick,
    ids:()=>thread.children.map(el=>Number(el['data-msg-id']))};
}

test('staff 100 before own 101, one copy each', async () => {
  const p = page();
  await p.send();
  await p.tick();
  await p.tick();
  assert.deepEqual(p.cursors, [99,101]);
  assert.deepEqual(p.ids(), [100,101]);
});

test('in-flight poll resolves before POST', async () => {
  const post = Promise.withResolvers(), poll = Promise.withResolvers();
  const p = page(()=>post.promise, messages, poll.promise);
  const reading = p.tick();
  const sending = p.send();
  poll.resolve();
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(p.ids().length <= 2);
  post.resolve(success());
  await Promise.all([reading, sending]);
  assert.deepEqual(p.ids(), [100,101]);
});

test('timer drains 50-row pages sequentially while own message is pending', async () => {
  const rows = Array.from({length:102}, (_,i)=>({id:100+i, sender_type:'admin', content:'staff'}));
  rows[101] = {...messages[1], id:201};
  const p = page(()=>response({ok:true,message_id:201}), rows);
  await p.send();
  await Promise.all([p.tick(),p.tick()]);
  await p.tick();
  await p.tick();
  assert.deepEqual(p.cursors, [99,149,199]);
  assert.deepEqual(p.ids(), rows.map(m=>m.id));
});

for (const [name, fail] of Object.entries({api:()=>response({ok:false}), http:()=>response({ok:false},false),
  network:()=>Promise.reject(Error('offline')), malformed:()=>response({ok:true})})) {
  test(`${name} failure restores input and allows retry`, async () => {
    let first = true;
    const p = page(()=>first ? fail() : success());
    await p.send();
    assert.equal(p.input.value, ' hello ');
    assert.deepEqual(p.ids(), []);
    assert.equal(p.get('typing-indicator').style.display, 'none');
    assert.ok(p.get('send-error').textContent);
    first = false;
    await p.send();
    assert.equal(p.get('send-error').textContent, '');
    assert.deepEqual(p.ids(), [101]);
  });
}

test('newer draft survives failed POST', async () => {
  const p = page(()=>response({ok:false}));
  const sending = p.send();
  p.input.value = 'new draft';
  await sending;
  assert.equal(p.input.value, 'new draft');
  assert.match(p.get('send-error').textContent, /hello/);
  assert.deepEqual(p.ids(), []);
});
