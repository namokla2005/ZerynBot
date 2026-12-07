"""Offline template and JavaScript contracts; no app, database or Discord calls."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from jinja2 import DictLoader, Environment

ROOT = Path(__file__).resolve().parents[1]
LANGS = ('vi', 'en', 'zh', 'es', 'pt', 'fr')


def render(lang='en', panels=None):
    messages = json.loads((ROOT / 'locales' / f'{lang}.json').read_text(encoding='utf-8'))
    env = Environment(loader=DictLoader({
        'reactionroles.html': (ROOT / 'dashboard/templates/reactionroles.html').read_text(encoding='utf-8'),
        'base_server.html': '{% block head %}{% endblock %}{% block content %}{% endblock %}',
    }), autoescape=True)
    return env.get_template('reactionroles.html').render(
        t=lambda key, **kw: messages.get(key, key).format(**kw),
        panels=panels if panels is not None else [dict(id=7, name='Old', channel_id='8', items=[dict(emoji='🍎', role_id='9')]),
                dict(id=8, name='New', channel_id='8', mode='buttons', items=[dict(emoji='', label='<img onerror=bad>', style='danger', role_id='9')])],
        roles=[dict(id='9', name='<Admin>', color=0)], text_channels=[], emojis=[], guild={}, guild_id='123',
        url_for=lambda *a, **kw: '/static/' + kw['filename'])


def run_js(body, panels=None):
    node = shutil.which('node')
    assert node, 'Node is required for offline dashboard tests'
    scripts = '\n'.join(re.findall(r'<script>(.*?)</script>', render(panels=panels), re.S))
    harness = r'''
const assert = require('node:assert/strict');
class Element {
 constructor(){ this.value=''; this.style={}; this.dataset={guild:'123'}; this.children=[]; this.controls={}; this.classList={add(){},remove(){},contains(){return false},toggle(){}}; }
 set innerHTML(v){this.html=v;this.children=[];this.controls={};
  for(const match of v.matchAll(/<input\b([^>]*)>|<select\b([^>]*)>([\s\S]*?)<\/select>/g)){
   const m = match[1] !== undefined ? [null,'input',match[1],''] : [null,'select',match[2],match[3]];
   const cls=(m[2].match(/class="([^"]*)"/)||[])[1]||'';
   const el=new Element();el.value=((m[2].match(/value="([^"]*)"/)||[])[1]||'').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&quot;/g,'"').replace(/&amp;/g,'&');
   if(m[1]==='select'){const opts=m[3]||'';el.value=((opts.match(/value="([^"]*)" selected/)||opts.match(/value="([^"]*)"/))||[])[1]||'';}
   for(const c of cls.split(' '))this.controls['.'+c]=el;
  }
 }
 get innerHTML(){return this.html||'';}
 querySelector(s){return this.controls[s];}
 appendChild(e){this.children.push(e);return e;}
 addEventListener(){}
 set textContent(v){this.text=String(v);this.children=[];}
 get textContent(){return (this.text||'')+this.children.map(e=>e.textContent||'').join('');}
}
const elements={};const document={getElementById(id){return elements[id] ||= new Element()},querySelectorAll(){return document.getElementById('items-container').children;},createElement(){return new Element()},createTextNode(t){const e=new Element();e.textContent=t;return e;},addEventListener(){}};
const window={location:{reload(){}},setTimeout(){},clearTimeout(){}};
let alerts=[],saved;function alert(t){alerts.push(t)};function confirm(){return true};
function fetch(url,opts){saved=JSON.parse(opts.body);return Promise.resolve({json:()=>Promise.resolve({ok:true})})}
'''
    result = subprocess.run([node, '-e', harness + scripts + '\n' + body], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('mode,emoji,label,accepted', [
    ('buttons', '', 'Label', True), ('buttons', '🍎', '', True),
    ('buttons', '🍎', 'Label', True), ('buttons', '', '', False),
    ('reaction', '', 'Label', False), ('reaction', '🍎', '', True),
    ('buttons', '', 'x' * 81, False),
])
def test_client_validation(mode, emoji, label, accepted):
    run_js(f'''
editPanel(8);document.getElementById('panel-mode').value={json.dumps(mode)};
const row=document.querySelectorAll('.btn-item')[0];
row.querySelector('.item-emoji-input').value={json.dumps(emoji)};
row.querySelector('.item-label-input').value={json.dumps(label)};
savePanel();assert.equal(Boolean(saved),{json.dumps(accepted)});
''')


def test_legacy_26_reactions_roundtrip_and_button_conversion_rejects_without_loss():
    items = [dict(emoji=f'<:choice{i}:{100000000 + i}>', role_id='9') for i in range(26)]
    run_js('''
editPanel(7);
assert.equal(document.getElementById('panel-mode').value,'reaction');
const rows=document.querySelectorAll('.btn-item');
assert.equal(rows.length,26,'loading legacy reactions must not truncate');
assert.deepEqual(alerts,[]);
const snapshot=()=>document.querySelectorAll('.btn-item').map(row=>({
 emoji:row.querySelector('.item-emoji-input').value,
 role_id:row.querySelector('.item-role-select').value,
 label:row.querySelector('.item-label-input').value,
 style:row.querySelector('.item-style-select').value
}));
const before=snapshot();
savePanel();assert.equal(saved.panel.mode,'reaction');
assert.deepEqual(saved.items,before);assert.equal(saved.items.length,26);
saved=undefined;alerts=[];
document.getElementById('panel-mode').value='buttons';updatePreview();
savePanel();assert.equal(saved,undefined);
assert.deepEqual(alerts,[window.I18N.alert_max_items]);
assert.deepEqual(snapshot(),before,'rejected conversion must preserve every row');
addEmojiRow('🍎','9');assert.deepEqual(snapshot(),before);
document.getElementById('panel-mode').value='reaction';updatePreview();
savePanel();assert.deepEqual(saved.items,before);
''', panels=[dict(id=7, name='Legacy 26', channel_id='8', items=items)])


def test_cap_help_only_shown_for_button_mode():
    run_js('''
showEditor();assert.notEqual(document.getElementById('panel-mode-help').style.display,'none');
editPanel(7);assert.equal(document.getElementById('panel-mode-help').style.display,'none');
document.getElementById('panel-mode').value='buttons';updatePreview();
assert.notEqual(document.getElementById('panel-mode-help').style.display,'none');
document.getElementById('panel-mode').value='reaction';updatePreview();
assert.equal(document.getElementById('panel-mode-help').style.display,'none');
''')


def test_max_25_choices_on_add_and_save():
    run_js('''
editPanel(8);for(let i=0;i<30;i++)addEmojiRow('🍎','9');
assert.equal(document.querySelectorAll('.btn-item').length,25);
const rows=document.querySelectorAll('.btn-item');rows.push(rows[0]);
savePanel();assert.equal(saved,undefined);
''')


@pytest.mark.parametrize('style', ['primary', 'secondary', 'success', 'danger'])
def test_button_preview_safe_label_custom_emoji_and_no_counter(style):
    run_js(f'''
editPanel(8);const row=document.querySelectorAll('.btn-item')[0];
row.querySelector('.item-style-select').value={json.dumps(style)};
renderButtonsPreview();let preview=document.getElementById('prev-buttons-row').children[0];
assert.equal(preview.className,'dc-btn dc-btn-{style}');assert.equal(preview.textContent,'<img onerror=bad>');
assert.equal(preview.children.filter(c=>c.src).length,0);
row.querySelector('.item-emoji-input').value='<a:dance:123456789>';
renderButtonsPreview();preview=document.getElementById('prev-buttons-row').children[0];
assert.equal(preview.children[0].src,'https://cdn.discordapp.com/emojis/123456789.gif');
assert.equal(preview.textContent,'<img onerror=bad>');
row.querySelector('.item-label-input').value='';renderButtonsPreview();
assert.equal(document.getElementById('prev-buttons-row').children[0].textContent,'');
document.getElementById('panel-mode').value='reaction';renderButtonsPreview();
assert.equal(document.getElementById('prev-buttons-row').children[0].textContent,' 1');
''')


def test_localized_template_and_bot_keys_all_languages():
    reference = None
    required = {
        'mode_label', 'mode_buttons', 'mode_reaction', 'mode_help', 'resend_help',
        'item_label', 'item_style', 'style_primary', 'style_secondary', 'style_success', 'style_danger',
        'alert_button_required', 'alert_label_length', 'alert_max_items',
        'button_added', 'button_removed', 'button_unavailable', 'button_disabled', 'button_forbidden', 'button_busy', 'button_error',
    }
    for lang in LANGS:
        data = json.loads((ROOT / 'locales' / f'{lang}.json').read_text(encoding='utf-8'))
        assert {'reactionroles.' + k for k in required} <= data.keys()
        assert '{role}' in data['reactionroles.button_added']
        assert '{role}' in data['reactionroles.button_removed']
        if reference is None:
            reference = set(data)
        assert set(data) == reference
        html = render(lang)
        assert not re.search(r'reactionroles\.[a-z_]+', html)
        for raw in ['REACTION ROLES', 'Panel Title', 'Panel Description...', 'Network error.', 'Connection error.', 'Unknown error', 'Delete success!', 'Emoji picker', 'Embed Title', 'Footer text']:
            assert raw not in (ROOT / 'dashboard/templates/reactionroles.html').read_text(encoding='utf-8')


def test_responsive_editor_and_accessible_controls():
    html = render()
    assert 'maxlength="80"' in html
    assert 'aria-label="${escAttr(window.I18N.item_label)}"' in html
    assert 'grid-template-columns: 1fr !important' in html
    assert 'min-width: 0' in html
    assert 'max-width: 100%' in html


def test_mobile_style_picker_uses_full_width_row():
    mobile_css = render().split('@media (max-width: 600px)', 1)[1].split('</style>', 1)[0]
    full_width = re.findall(r'([^{}]+)\{[^{}]*grid-column:\s*1\s*/\s*-1\s*;', mobile_css)
    assert any('.item-style-select' in selector for selector in full_width)


def test_mode_defaults_legacy_and_label_style_roundtrip():
    assert 'id="panel-mode"' in render()
    run_js('''
showEditor();assert.equal(document.getElementById('panel-mode').value,'buttons');
editPanel(7);assert.equal(document.getElementById('panel-mode').value,'reaction');
editPanel(8);assert.equal(document.getElementById('panel-mode').value,'buttons');
const row=document.querySelectorAll('.btn-item')[0];
assert.equal(row.querySelector('.item-label-input').value,'<img onerror=bad>');
assert.equal(row.querySelector('.item-style-select').value,'danger');
savePanel();assert.equal(saved.panel.mode,'buttons');assert.equal(saved.items[0].label,'<img onerror=bad>');assert.equal(saved.items[0].style,'danger');
''')
