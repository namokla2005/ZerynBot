"""Server Status configuration; Discord channel IDs remain worker-owned."""
import json

from flask import Blueprint, flash, redirect, render_template, request, session, url_for

from cache import cache
from i18n import tr

from database.conn import _connect_sync
from dashboard.web_helpers import _server_ctx, guild_access_required

bp = Blueprint('server_status', __name__)
METRICS = ('members', 'bots', 'channels', 'categories', 'voice')


def _config(raw, lang='vi'):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    metrics = value.get('metrics')
    if not isinstance(metrics, dict):
        metrics = {}
    return {**value, 'position': value.get('position', 'top'), 'metrics': {
        key: {'enabled': key in ('members', 'bots'), 'label': tr(lang, f'server_status.{key}', default=key.title()), **(metrics[key] if isinstance(metrics.get(key), dict) else {})}
        for key in METRICS}}


def _save(guild_id, enabled, position, labels, selected):
    # Reserve the writer before reading: worker ID writes cannot interleave.
    with _connect_sync() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('INSERT OR IGNORE INTO guilds (guild_id) VALUES (?)', (guild_id,))
        raw = conn.execute('SELECT server_status_config FROM guilds WHERE guild_id = ?', (guild_id,)).fetchone()[0]
        try:
            config = json.loads(raw)
        except (TypeError, ValueError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        metrics = config.get('metrics')
        if not isinstance(metrics, dict):
            metrics = {}
        config['metrics'] = metrics
        config.setdefault('category_id', None)
        config['position'] = position
        for key in METRICS:
            item = metrics.get(key)
            if not isinstance(item, dict):
                item = {}
            metrics[key] = item
            item.setdefault('channel_id', None)
            item.update(enabled=key in selected, label=labels[key])
        conn.execute('UPDATE guilds SET server_status_enabled = ?, server_status_config = ? WHERE guild_id = ?',
                     (int(enabled), json.dumps(config, ensure_ascii=False), guild_id))
    cache.delete(f'settings:{guild_id}')
    cache.delete(f'modules:{guild_id}')


@bp.route('/dashboard/<guild_id>/server-status', methods=['GET', 'POST'])
@guild_access_required
def server_status(guild_id):
    if request.method == 'POST':
        labels = {key: request.form.get(f'{key}_label', '').strip() for key in METRICS}
        position = request.form.get('position', 'top')
        if position not in ('top', 'bottom') or any(
                not label or len(label) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in label)
                for label in labels.values()):
            return tr(session.get('ui_lang', 'vi'), 'server_status.invalid',
                      default='Choose top or bottom and enter labels of 1–80 characters without control characters.'), 400
        _save(guild_id, request.form.get('enabled') == '1', position,
              labels, {key for key in METRICS if request.form.get(f'{key}_enabled') == '1'})
        flash(tr(session.get('ui_lang', 'vi'), 'server_status.saved', default='Server Status settings saved.'), 'success')
        return redirect(url_for('server_status.server_status', guild_id=guild_id))
    with _connect_sync() as conn:
        row = conn.execute('SELECT server_status_enabled, server_status_config FROM guilds WHERE guild_id = ?', (guild_id,)).fetchone()
    enabled, raw = row if row else (0, '{}')
    return render_template('server_status.html', **_server_ctx(
        guild_id, 'server_status', enabled=bool(enabled), status_config=_config(raw, session.get('ui_lang', 'vi')), metric_keys=METRICS))
