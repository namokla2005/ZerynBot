"""Shared Discord reaction-role component payload builder (no I/O)."""

import re
import unicodedata

STYLE_MAP = {'primary': 1, 'secondary': 2, 'success': 3, 'danger': 4}
_CUSTOM_EMOJI = re.compile(r'<(a?):([A-Za-z0-9_]{1,32}):([0-9]{1,20})>')
# Unicode emoji bases, with sequence syntax checked separately below.
_BASE = (r'[\U0001F004\U0001F0CF\U0001F170\U0001F171\U0001F17E\U0001F17F'
         r'\U0001F18E\U0001F191-\U0001F19A\U0001F201\U0001F202\U0001F21A\U0001F22F'
         r'\U0001F232-\U0001F23A\U0001F250\U0001F251'
         r'\U0001F300-\U0001F6FF\U0001F7E0-\U0001F7EB\U0001F7F0'
         r'\U0001F900-\U0001FAFF\u231A\u231B\u2328\u23CF\u23E9-\u23F3\u23F8-\u23FA'
         r'\u2600-\u2604\u260E\u2611\u2614\u2615\u2618\u261D\u2620\u2622\u2623'
         r'\u2626\u262A\u262E\u262F\u2638-\u263A\u2640\u2642\u2648-\u2653'
         r'\u265F\u2660\u2663\u2665\u2666\u2668\u267B\u267E\u267F\u2692-\u2697'
         r'\u2699\u269B\u269C\u26A0\u26A1\u26A7\u26AA\u26AB\u26B0\u26B1'
         r'\u26BD\u26BE\u26C4\u26C5\u26C8\u26CE\u26CF\u26D1\u26D3\u26D4'
         r'\u26E9\u26EA\u26F0-\u26F5\u26F7-\u26FA\u26FD\u2702\u2705\u2708-\u270D'
         r'\u270F\u2712\u2714\u2716\u271D\u2721\u2728\u2733\u2734\u2744\u2747'
         r'\u274C\u274E\u2753-\u2755\u2757\u2763\u2764\u2795-\u2797\u27A1\u27B0\u27BF'
         r'\u2B05-\u2B07\u2B1B\u2B1C\u2B50\u2B55\u00A9\u00AE'
         r'\u203C\u2049\u2122\u2139\u2194-\u2199\u21A9\u21AA'
         r'\u24C2\u25AA\u25AB\u25B6\u25C0\u25FB-\u25FE\u2934\u2935\u3030\u303D\u3297\u3299]')
_UNIT = _BASE + r'\uFE0F?[\U0001F3FB-\U0001F3FF]?'
_UNICODE_EMOJI = re.compile(r'(?:[0-9#*]\uFE0F?\u20E3|[\U0001F1E6-\U0001F1FF]{2}|' + _UNIT + r'(?:\u200D' + _UNIT + r')*(?:[\U000E0020-\U000E007E]+\U000E007F)?)')


def numeric_id(value):
    """Accept actual positive integer identifiers, never bool/float/Unicode digits."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('common.error')
    text = str(value)
    if not re.fullmatch(r'[0-9]{1,20}', text) or int(text) <= 0:
        raise ValueError('common.error')
    return text


def parse_reaction_role_emoji(value):
    """Parse Discord custom markup or one Unicode emoji sequence; reject fake text."""
    if not isinstance(value, str):
        raise ValueError('reactionroles.alert_emoji_required')
    if not value:
        return None
    match = _CUSTOM_EMOJI.fullmatch(value)
    if match:
        return dict(id=numeric_id(match[3]), name=match[2], animated=bool(match[1]))
    if (_UNICODE_EMOJI.fullmatch(value)
            and all(unicodedata.category(c) != 'Cn' for c in value)):
        return {'name': value}
    raise ValueError('reactionroles.alert_emoji_required')


def validate_reaction_role_panel(panel):
    """Validate the same saved/input contract without mutating caller data."""
    if not isinstance(panel, dict) or panel.get('mode', 'reaction') not in ('reaction', 'buttons'):
        raise ValueError('common.error')
    items = panel.get('items', [])
    if not isinstance(items, list) or not items:
        raise ValueError('reactionroles.alert_min_items')
    if panel.get('mode', 'reaction') == 'buttons' and len(items) > 25:
        raise ValueError('common.error')
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('common.error')
        numeric_id(item.get('role_id'))
        label = item.get('label', '')
        style = item.get('style', 'secondary')
        if (not isinstance(label, str) or len(label) > 80
                or not isinstance(style, str) or style not in STYLE_MAP or 'url' in item):
            raise ValueError('common.error')
        emoji = parse_reaction_role_emoji(item.get('emoji', ''))
        if not emoji and (panel.get('mode', 'reaction') == 'reaction' or not label.strip()):
            raise ValueError('reactionroles.alert_emoji_required')
    return panel


def build_reaction_role_components(panel):
    """Build Discord action rows using persisted panel and item identifiers."""
    validate_reaction_role_panel(panel)
    if panel.get('mode', 'reaction') == 'reaction':
        return []
    panel_id = numeric_id(panel.get('id'))
    buttons = []
    for item in panel.get('items', []):
        button = {'type': 2, 'style': STYLE_MAP[item.get('style', 'secondary')],
                  'custom_id': f"rr:{panel_id}:{numeric_id(item.get('id'))}"}
        if item.get('label'):
            button['label'] = item['label']
        if item.get('emoji'):
            button['emoji'] = parse_reaction_role_emoji(item['emoji'])
        buttons.append(button)
    return [{'type': 1, 'components': buttons[i:i + 5]} for i in range(0, len(buttons), 5)]
