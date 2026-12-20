"""Regression tests for dashboard audit follow-ups (WEBX1-3, WEBX2-2, WEB-6, WEB-7, WEBX1-4).

Offline Flask test client + temporary SQLite DB. Template rendering and POST
handlers are both exercised; the admin support race is exercised with a tiny
Node VM harness when `node` is available.
"""
import json
import re
import shutil
import subprocess
import sqlite3

import pytest
from werkzeug.datastructures import MultiDict

from conftest import MOCK_GUILD_ID as GID, MOCK_USER_ID, authed_client, login

ROLE = '222222222222222222'
ROLE2 = '333333333333333333'
CHANNEL = '444444444444444444'
UNSYNCED_ROLE = '888888888888888888'
UNSYNCED_CHANNEL = '999999999999999999'
BASE = f'/dashboard/{GID}'


@pytest.fixture()
def dashboard(client, temp_db, monkeypatch):
    import database as db
    from cache import cache
    from dashboard import auth

    monkeypatch.setattr(auth.config, 'TOKEN', '')
    monkeypatch.setattr(auth, '_guild_roles_cache', {})
    monkeypatch.setattr(auth, '_channel_cache', {})
    snapshot = {
        'bot_in_guild': True, 'bot_top_role_pos': 5,
        'bot_permissions': {'administrator': True, 'bitfield': 8},
        'roles': [
            {'id': ROLE, 'name': 'Cake', 'position': 1, 'permissions': '0'},
            {'id': ROLE2, 'name': 'Pie', 'position': 2, 'permissions': '0'},
        ],
    }
    monkeypatch.setattr(auth, 'get_guild_live_structure', lambda *a, **k: snapshot)
    monkeypatch.setattr(auth, 'get_actor_guild_authority', lambda *a, **k: {'is_owner': True, 'bitfield': 8})
    monkeypatch.setattr(auth, 'get_guild_channel_ids', lambda gid: {
        str(c['channel_id']) for c in db.get_guild_channels(gid)
    })
    monkeypatch.setattr(auth, 'get_guild_roles', lambda gid, include_everyone=False: [
        {'id': str(r['role_id']), 'name': r['role_name']}
        for r in db.get_guild_roles(gid)
        if include_everyone or r['role_name'] != '@everyone'
    ])
    client.environ_base['HTTP_X_CSRF_TOKEN'] = authed_client(client)
    cache.clear()
    yield db
    cache.clear()


def _seed_synced(dashboard, with_roles=True):
    with sqlite3.connect(dashboard.get_db_path()) as conn:
        conn.execute('INSERT INTO guild_channels(guild_id, channel_id, channel_name, channel_type) '
                     'VALUES (?,?,?,?)', (GID, CHANNEL, 'general', 0))
        if with_roles:
            conn.executemany(
                'INSERT INTO guild_roles(guild_id, role_id, role_name, color_hex, position) VALUES (?,?,?,?,?)',
                [(GID, ROLE, 'Cake', '#00abcd', 1), (GID, ROLE2, 'Pie', '#123456', 2)],
            )


# ─── WEBX2-2: Verify / AutoMod must not erase unsynced saved IDs ───────────────

def test_verify_save_keeps_unsynced_ids_and_requires_explicit_clear(client, dashboard):
    _seed_synced(dashboard)
    dashboard.upsert_verify_settings(
        GID, channel_id=UNSYNCED_CHANNEL, verified_role_id=UNSYNCED_ROLE,
        pending_role_id=ROLE, log_channel_id=CHANNEL, verify_text='old',
    )
    page = client.get(BASE + '/verify')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert UNSYNCED_ROLE in html and UNSYNCED_CHANNEL in html  # rendered in settings JSON
    assert 'chip-unsynced' in html and 'UNSYNCED_TEXT' in html
    assert "__clear" in html

    # Unrelated field edit: unsynced fields are absent from POST -> keep old values.
    resp = client.post(BASE + '/verify', data={
        'verify_text': 'new text', 'button_label': 'Go', 'enabled': '1',
    })
    assert resp.status_code == 302
    saved = dashboard.get_verify_settings(GID)
    assert saved['verify_text'] == 'new text'
    assert saved['channel_id'] == UNSYNCED_CHANNEL
    assert saved['verified_role_id'] == UNSYNCED_ROLE
    assert saved['pending_role_id'] == ROLE
    assert saved['log_channel_id'] == CHANNEL

    # Explicit clear marker is the only way to delete a saved selection.
    resp = client.post(BASE + '/verify', data={
        'verify_text': 'new text', 'verified_role_id__clear': '1', 'channel_id__clear': '1',
    })
    assert resp.status_code == 302
    saved = dashboard.get_verify_settings(GID)
    assert saved['verified_role_id'] is None
    assert saved['channel_id'] is None
    assert saved['pending_role_id'] == ROLE

    # A valid newly selected value is accepted.
    resp = client.post(BASE + '/verify', data={'verified_role_id': ROLE2, 'channel_id': CHANNEL})
    assert resp.status_code == 302
    saved = dashboard.get_verify_settings(GID)
    assert saved['verified_role_id'] == ROLE2
    assert saved['channel_id'] == CHANNEL


def test_automod_save_keeps_unsynced_ids_and_lists(client, dashboard):
    _seed_synced(dashboard)
    dashboard.upsert_automod_settings(
        GID, bad_words=['old'], immune_roles=[UNSYNCED_ROLE],
        spam_allowed_channels=[UNSYNCED_CHANNEL],
        notify_role_id=UNSYNCED_ROLE, log_channel_id=UNSYNCED_CHANNEL,
    )
    page = client.get(BASE + '/automod')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert UNSYNCED_ROLE in html and UNSYNCED_CHANNEL in html
    assert 'chip-unsynced' in html and 'UNSYNCED_TEXT' in html

    # Edit bad words only; ID fields absent -> entire saved lists/IDs preserved.
    resp = client.post(BASE + '/automod', data={
        'bad_words': 'new', 'immune_roles__clear': '', 'spam_enabled': '1',
    })
    assert resp.status_code == 302
    saved = dashboard.get_automod_settings(GID)
    assert saved['bad_words'] == ['new']
    assert saved['immune_roles'] == [UNSYNCED_ROLE]
    assert saved['spam_allowed_channels'] == [UNSYNCED_CHANNEL]
    assert saved['notify_role_id'] == UNSYNCED_ROLE
    assert saved['log_channel_id'] == UNSYNCED_CHANNEL

    # Explicit clear markers split clearing from missing/unsynced fields.
    resp = client.post(BASE + '/automod', data={
        'bad_words': 'new',
        'immune_roles__clear': '1', 'spam_allowed_channels__clear': '1',
        'notify_role_id__clear': '1', 'log_channel_id__clear': '1',
    })
    assert resp.status_code == 302
    saved = dashboard.get_automod_settings(GID)
    assert saved['immune_roles'] == []
    assert saved['spam_allowed_channels'] == []
    assert saved['notify_role_id'] is None
    assert saved['log_channel_id'] is None

    # Selecting valid synced values replaces the stored lists.
    resp = client.post(BASE + '/automod', data=MultiDict([
        ('immune_roles', ROLE), ('spam_allowed_channels', CHANNEL),
        ('notify_role_id', ROLE2), ('log_channel_id', CHANNEL),
    ]))
    assert resp.status_code == 302
    saved = dashboard.get_automod_settings(GID)
    assert saved['immune_roles'] == [ROLE]
    assert saved['spam_allowed_channels'] == [CHANNEL]
    assert saved['notify_role_id'] == ROLE2
    assert saved['log_channel_id'] == CHANNEL


# ─── WEB-6: duplicate level milestones ────────────────────────────────────────

def test_leveling_duplicate_milestone_is_not_silently_dropped(client, dashboard):
    _seed_synced(dashboard)
    dashboard.set_level_roles(GID, {5: ROLE})
    template = client.get(BASE + '/leveling').get_data(as_text=True)
    assert 'select[name="level_role_${lvl}"]' in template
    assert 'input[name="level_role_${lvl}"]' not in template

    resp = client.post(BASE + '/leveling', data=MultiDict([
        ('message_xp_min', '15'), ('message_xp_max', '25'), ('voice_xp', '10'),
        ('level_role_5', ROLE), ('level_role_5', ROLE2),
    ]))
    assert resp.status_code == 400
    assert resp.get_json()['error'] == 'duplicate_level_role'
    # Nothing was overwritten or dropped.
    assert dashboard.get_level_roles(GID) == {5: ROLE}

    # Same level submitted twice with the same role is deduped and saves both levels.
    resp = client.post(BASE + '/leveling', data=MultiDict([
        ('message_xp_min', '15'), ('message_xp_max', '25'), ('voice_xp', '10'),
        ('level_role_5', ROLE), ('level_role_5', ROLE), ('level_role_10', ROLE2),
    ]))
    assert resp.status_code == 302
    assert dashboard.get_level_roles(GID) == {5: ROLE, 10: ROLE2}


# ─── WEB-7: birthday gift is wallet, not bank ─────────────────────────────────

def test_birthday_ui_and_locales_describe_wallet(client, dashboard):
    _seed_synced(dashboard)
    html = client.get(BASE + '/birthday').get_data(as_text=True)
    lowered = html.lower()
    assert 'bank' not in lowered
    assert 'ngân hàng' not in lowered
    assert 'ví' in lowered

    locales = ('vi', 'en', 'zh', 'es', 'pt', 'fr')
    keys = ('birthday.gift_coins', 'birthday.rewards_desc')
    bank_words = re.compile(r'\bbank\b|banco|banque|bancaria|银行|ngân hàng|tài khoản ngân hàng', re.I)
    wallet_words = re.compile(r'ví|wallet|billetera|portefeuille|carteira|钱包', re.I)
    for lang in locales:
        with open(f'locales/{lang}.json', encoding='utf-8') as fh:
            data = json.load(fh)
        for key in keys:
            assert key in data, (lang, key)
            assert not bank_words.search(data[key]), (lang, key, data[key])
            assert wallet_words.search(data[key]), (lang, key, data[key])

    # Saving the birthday form still works after label-only change.
    resp = client.post(BASE + '/birthday', data={'gift_coins': '500', 'gift_xp': '50'})
    assert resp.status_code == 302
    saved = dashboard.get_birthday_settings_sync(GID)
    assert (saved['gift_coins'], saved['gift_xp']) == (500, 50)


# ─── WEBX1-4: channel auto-reply switch must not disable AI module ────────────

def test_ai_channel_switch_keeps_module_enabled_and_module_action_controls_it(client, dashboard):
    _seed_synced(dashboard)
    dashboard.set_module(GID, 'ai', True)
    dashboard.update_ai_settings(GID, 1, CHANNEL, 'friendly', '', 1, 1, 5, '')

    # Uncheck "Kênh Chat AI Tự Động" while keeping /ask and /summarize on.
    resp = client.post(BASE + '/ai', data={
        'allow_ask': '1', 'allow_summarize': '1', 'ai_channel_id': CHANNEL,
        'personality_preset': 'friendly', 'rate_limit': '5',
    })
    assert resp.status_code == 302
    settings = dashboard.get_ai_settings(GID)
    assert settings['enabled'] == 0
    assert settings['allow_ask'] == 1 and settings['allow_summarize'] == 1
    assert dashboard.get_guild_modules(GID)['ai'] is True

    # Explicit module-management action is what toggles guild_modules.
    resp = client.post(BASE + '/ai', data={'module_action': 'disable'})
    assert resp.status_code == 302
    assert dashboard.get_guild_modules(GID)['ai'] is False
    # Module action returns early: AI settings were not touched.
    assert dashboard.get_ai_settings(GID)['allow_ask'] == 1

    html = client.get(BASE + '/ai').get_data(as_text=True)
    assert 'id="ai-module-card" data-module-enabled="0"' in html
    assert 'ai-module-card' in html and 'value="enable"' in html

    resp = client.post(BASE + '/ai', data={'module_action': 'enable'})
    assert resp.status_code == 302
    assert dashboard.get_guild_modules(GID)['ai'] is True
    assert 'value="disable"' in client.get(BASE + '/ai').get_data(as_text=True)


# ─── WEBX1-3: admin support selection/session guard ───────────────────────────

def test_admin_support_template_renders_guarded_client_script(client, temp_db, monkeypatch):
    import config
    import database as db

    monkeypatch.setattr(config, 'BOT_OWNER_ID', int(MOCK_USER_ID))
    login(client, user_id=MOCK_USER_ID)
    db.get_or_create_support_thread('7001', 'Alice')
    page = client.get('/admin/support')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'activeThreadSeq' in html and 'AbortController' in html
    assert 'isCurrentSelection(' in html and 'historyMatchesSelection()' in html
    assert 'loadedThreadId' in html and 'loadedThreadSeq' in html
    # Guard exists after awaits in history/status/reply/poll paths.
    assert html.count('isCurrentSelection(') >= 8


def test_admin_support_late_thread_a_response_cannot_replace_thread_b(client, temp_db, monkeypatch):
    import config
    import database as db

    monkeypatch.setattr(config, 'BOT_OWNER_ID', int(MOCK_USER_ID))
    login(client, user_id=MOCK_USER_ID)
    html = client.get('/admin/support').get_data(as_text=True)
    script = html[html.index('<script>\n    const CSRF_TOKEN') if '<script>\n    const CSRF_TOKEN' in html
                  else html.index('<script>', html.index('<script>\n    const CSRF_TOKEN') - 1):]
    # Extract the main script containing selectThread/logic.
    match = re.search(r'<script>\s*(const CSRF_TOKEN[\s\S]*?)</script>', html)
    assert match, 'main admin support script not found'
    script = match.group(1)

    node = shutil.which('node')
    if not node:
        pytest.skip('node runtime not available for JS race harness')

    harness = r'''
const vm = require('node:vm');
const fs = require('node:fs');
const script = fs.readFileSync(process.argv[2], 'utf8');

class ClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  add(c) { this.set.add(c); }
  remove(c) { this.set.delete(c); }
  toggle(c) { this.set.has(c) ? this.set.delete(c) : this.set.add(c); }
  contains(c) { return this.set.has(c); }
}
class Element {
  constructor(tag='div') {
    this.tagName = tag; this.children = []; this.style = {}; this.dataset = {};
    this.classList = new ClassList(this); this.attrs = {}; this.value = '';
    this.disabled = false; this.textContent = ''; this._innerHTML = '';
    this.title = ''; this.src = '';
  }
  set innerHTML(v) { this._innerHTML = String(v); this.children = []; }
  get innerHTML() { return this._innerHTML; }
  addEventListener() {}
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  appendChild(c) { c.parent = this; this.children.push(c); return c; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    if (sel === '.custom-option') return [];
    return [];
  }
  focus() {}
}
const nodes = {};
const get = id => nodes[id] ??= new Element();
let threadItems = [];
const chat = get('admin-chat-messages');
const doc = {
  getElementById: get,
  createElement: tag => new Element(tag),
  querySelectorAll: sel => sel === '.thread-item' ? threadItems : [],
  querySelector: sel => {
    if (sel === '.btn-admin-send') return get('send-btn');
    const threadMatch = sel.match(/^\.thread-item\[data-thread-id="(.+)"\]$/);
    if (threadMatch) return threadItems.find(el => el.dataset.threadId === threadMatch[1]) || null;
    const msgMatch = sel.match(/^\[data-msg-id="(.+)"\]$/);
    if (msgMatch) {
      const stack = [...chat.children];
      while (stack.length) {
        const el = stack.shift();
        if (el.attrs && el.attrs['data-msg-id'] === msgMatch[1]) return el;
        stack.push(...(el.children || []));
      }
    }
    return null;
  }
};
const requests = [];
const pendingA = Promise.withResolvers();
const response = (data, ok = true) => ({ ok, json: async () => data });
const ctx = {
  AbortController, AbortSignal, console,
  document: doc,
  setInterval() {},
  fetch(url, options = {}) {
    requests.push({ url: String(url), body: options.body || '' });
    const u = new URL(String(url), 'https://example.invalid');
    if (u.pathname.includes('/messages')) {
      const tid = u.pathname.split('/thread/')[1].split('/')[0];
      if (tid === 'A') return pendingA.promise;
      return Promise.resolve(response({ ok: true, messages: [
        { id: 2, sender_type: 'user', sender_name: 'B', content: 'msg B', created_at: '2026-01-01T10:00:00' }
      ] }));
    }
    return Promise.resolve(response({ ok: true, message_id: 99 }));
  }
};
vm.runInNewContext(script, ctx);

const allText = el => (el._innerHTML || '') + ' ' + (el.textContent || '') + ' ' +
  (el.children || []).map(allText).join(' ');

(async () => {
  threadItems = [new Element('div'), new Element('div')];
  threadItems[0].dataset.threadId = 'A';
  threadItems[1].dataset.threadId = 'B';
  ctx.selectThread('A', 'Alice', '1', '', 'open', threadItems[0]);
  ctx.selectThread('B', 'Bob', '2', '', 'open', threadItems[1]);
  await new Promise(r => setImmediate(r));
  if (!allText(chat).includes('msg B')) throw new Error('thread B history did not load');
  // B loaded -> send is allowed.
  get('admin-reply-input').value = 'reply to B';
  await ctx.sendAdminReply({ preventDefault() {} });
  if (!requests.some(r => r.url.includes('/thread/B/reply'))) throw new Error('reply to B was blocked');

  // Now select C (still loading) and try to send: must be blocked, and late A must not overwrite B.
  const pendingC = Promise.withResolvers();
  const originalFetch = ctx.fetch;
  ctx.fetch = (url, options = {}) => {
    requests.push({ url: String(url), body: options.body || '' });
    if (String(url).includes('/thread/C/messages')) return pendingC.promise;
    return originalFetch(url, options);
  };
  ctx.selectThread('C', 'Carol', '3', '', 'open', threadItems[0]);
  get('admin-reply-input').value = 'should not send';
  await ctx.sendAdminReply({ preventDefault() {} });
  if (requests.some(r => r.url.includes('/thread/C/reply'))) throw new Error('reply sent while history did not match');

  pendingA.resolve(response({ ok: true, messages: [
    { id: 1, sender_type: 'user', sender_name: 'Alice', content: 'msg A', created_at: '2026-01-01T09:00:00' }
  ] }));
  await new Promise(r => setImmediate(r));
  if (allText(chat).includes('msg A')) throw new Error('late A response overwrote displayed history');
  pendingC.resolve(response({ ok: true, messages: [
    { id: 3, sender_type: 'user', sender_name: 'Carol', content: 'msg C', created_at: '2026-01-01T11:00:00' }
  ] }));
  await new Promise(r => setImmediate(r));
  if (!allText(chat).includes('msg C')) throw new Error('thread C history did not load after guard');
  console.log('OK');
})().catch(err => { console.error(err.stack || err); process.exit(1); });
'''
    tmp = client.application  # keep reference; write harness under pytest tmp via subprocess input? use tempfile
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        sp = Path(d) / 'admin_support.js'
        hp = Path(d) / 'harness.js'
        sp.write_text(script, encoding='utf-8')
        hp.write_text(harness, encoding='utf-8')
        proc = subprocess.run([node, str(hp), str(sp)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert 'OK' in proc.stdout
