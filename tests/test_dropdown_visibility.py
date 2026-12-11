"""Static picker contracts; real-browser geometry/hit-tests run separately."""
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
CSS = ROOT / 'dashboard/static/css/style.css'
POPOVER = '.custom-select-dropdown[popover]'
FALLBACK = 'html.no-picker-popover .card:has(.custom-select-wrapper.open)'


def rules():
    text = re.sub(r'/\*.*?\*/', '', CSS.read_text(encoding='utf-8'), flags=re.S)
    return re.findall(r'([^{}]+)\{([^{}]*)\}', text)


def declarations(selector):
    bodies = [body for selectors, body in rules()
              if selector in [part.strip() for part in selectors.split(',')]]
    assert bodies, f'Missing shared picker rule: {selector}'
    return dict(re.findall(r'([\w-]+)\s*:\s*([^;]+);', '\n'.join(bodies)))


@pytest.mark.parametrize('name,expected', [
    ('position', 'fixed'), ('margin', '0'), ('inset', 'auto'),
    ('max-height', '250px'), ('overflow', 'auto'),
    ('background', 'var(--bg-body)'), ('opacity', '1'),
    ('animation', 'none'), ('transition', 'none'),
    ('border', '1px solid var(--border)'), ('box-shadow', 'var(--shadow)'),
])
def test_top_layer_panel_contract(name, expected):
    assert declarations(POPOVER).get(name) == expected


def test_open_popover_overrides_page_local_display_none():
    assert declarations(POPOVER + ':popover-open')['display'] == 'block'


def test_position_and_width_are_assigned_by_javascript():
    panel = declarations(POPOVER)
    assert not {'width', 'top', 'left', 'right', 'bottom'} & panel.keys()


def test_fallback_only_relaxes_the_open_picker_card():
    host = declarations(FALLBACK)
    assert host['contain'] == 'none'
    assert host['overflow'] == 'visible'
    modal_z = int(declarations('.modal-overlay')['z-index'])
    assert 0 < int(host['z-index']) < modal_z
    for selector, body in rules():
        if '.card' in selector and re.search(r'contain\s*:\s*none\s*;', body):
            assert selector.strip() == FALLBACK


def test_fallback_panel_is_opaque_without_repositioning():
    panel = declarations('html.no-picker-popover .custom-select-wrapper.open .custom-select-dropdown')
    assert panel['background'] == 'var(--bg-body)'
    assert panel['opacity'] == '1'
    assert not {'position', 'inset', 'top', 'left', 'width'} & panel.keys()


def test_closed_cards_keep_paint_optimization():
    assert declarations('.card')['contain'] == 'paint'


def test_popup_background_token_is_solid_in_both_themes():
    for selector in (':root', '[data-theme="dark"]'):
        assert re.fullmatch(r'#[0-9a-fA-F]{6}', declarations(selector)['--bg-body'])


def test_native_selects_are_not_hidden():
    for selectors, body in rules():
        for selector in selectors.split(','):
            if re.search(r'(?<![\w-])select(?![\w-])', selector):
                assert not re.search(r'display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0\s*;', body)


def test_legal_pages_keep_their_frozen_stylesheet():
    legal_css = (ROOT / 'dashboard/static/css/theme_legal.css').read_text(encoding='utf-8')
    assert 'no-picker-popover' not in legal_css
    assert '.custom-select-dropdown[popover]' not in legal_css
    for name in ('tos.html', 'privacy.html'):
        template = (ROOT / 'dashboard/templates' / name).read_text(encoding='utf-8')
        assert 'theme_legal.css' in template
        assert "filename='css/style.css'" not in template
