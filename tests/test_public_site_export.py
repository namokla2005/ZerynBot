"""Offline public export contract; never start Flask or touch the live database."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def exporter():
    path = ROOT / 'scripts/build_public_site.py'
    assert path.is_file(), 'public exporter has not been implemented'
    spec = importlib.util.spec_from_file_location('public_export', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_exports_all_locales_from_real_templates(tmp_path):
    module = exporter()
    manifest = module.build_site(tmp_path / 'dist')
    assert manifest['locales'] == ['vi', 'en', 'zh', 'es', 'pt', 'fr']
    for lang in manifest['locales']:
        for page in ['', 'docs', 'tos', 'privacy']:
            path = tmp_path / 'dist' / lang / page / 'index.html'
            text = path.read_text(encoding='utf-8')
            assert f'<html lang="{lang}"' in text
            assert '{{' not in text
            assert '<link rel="canonical" href="https://zerynbot.id.vn/' in text
    assert len(list((tmp_path / 'dist').rglob('*.html'))) == 24


def test_check_detects_tampering_and_unexpected_files(tmp_path):
    module = exporter()
    output = tmp_path / 'dist'
    module.build_site(output)
    assert module.check_site(output) == []
    page = output / 'en/docs/index.html'
    page.write_text('stale', encoding='utf-8')
    assert 'en/docs/index.html' in module.check_site(output)
    (output / 'unexpected.txt').write_text('not generated', encoding='utf-8')
    assert 'unexpected.txt' in module.check_site(output)


def test_manifest_tracks_all_public_source_inputs(tmp_path):
    manifest = exporter().build_site(tmp_path / 'dist')
    inputs = manifest['inputs']
    for name in ['dashboard/templates/landing.html', 'dashboard/templates/docs.html',
                 'dashboard/templates/tos.html', 'dashboard/templates/privacy.html',
                 'locales/en.json', 'commands_data.py', 'dashboard/commands_catalog.py',
                 'i18n.py', 'scripts/build_public_site.py']:
        assert name in inputs


def test_anonymous_links_locale_isolation_and_assets(tmp_path):
    import hashlib
    import json
    from html.parser import HTMLParser
    module = exporter()
    output = tmp_path / 'dist'
    manifest = module.build_site(output)
    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = []
            self.commands = []
        def handle_starttag(self, tag, attrs):
            self.links.extend(value for key, value in attrs if key in ('src', 'href') and value)
            click = dict(attrs).get('onclick', '')
            if click.startswith('openModal('):
                self.commands.append(json.loads(click[len('openModal('):-1]))
    for lang in module.LOCALES:
        for route in module.PAGES:
            text = (output / lang / route.lstrip('/') / 'index.html').read_text(encoding='utf-8')
            parser = Links()
            parser.feed(text)
            for code in module.LOCALES:
                assert f'/public-language/{code}?next={route}' in parser.links
            assert '/login' in parser.links
            assert '/logout' not in parser.links
            assert '/ui/language/' not in text
            for link in parser.links:
                if link.startswith('/static/'):
                    asset = output / link.split('?', 1)[0].lstrip('/')
                    assert asset.is_file(), link
            if route in ('/tos', '/privacy'):
                assert '/static/css/theme_legal.css?v=1.0' in parser.links
                assert '/static/js/theme.js?v=18.0' not in parser.links
            else:
                assert '/dashboard' in parser.links
                assert '/support' in parser.links
                assert '/static/js/theme.js?v=18.0' in parser.links
            if route == '/docs':
                assert len(parser.commands) > 100
                localized = module._load_catalog()(lang)
                assert parser.commands == [cmd for cat in localized for cmd in cat['commands']]
    for name, metadata in manifest['files'].items():
        data = (output / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == metadata['sha256']
        if name.startswith('static/'):
            source = ROOT / 'dashboard' / name
            expected = source.read_bytes()
            if source.suffix.lower() in {'.css', '.js', '.svg'}:
                expected = expected.replace(b'\r\n', b'\n')
            assert data == expected
    assert set(p.suffix for p in output.rglob('*') if p.is_file()) <= {'.html', '.json', '.css', '.js', '.png'}


def test_export_does_not_import_runtime_or_open_private_files(tmp_path):
    import os
    import subprocess
    import sys
    code = '''
import importlib.abc, runpy, sys
from pathlib import Path
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        assert fullname.split('.')[0] not in {'config', 'database', 'dotenv', 'flask'}, fullname
        assert fullname not in {'dashboard.app', 'dashboard.app_factory'}, fullname
sys.meta_path.insert(0, Guard())
def audit(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        name = str(args[0]).lower().replace(chr(92), '/')
        assert not name.endswith(('.db', '.sqlite', '.sqlite3', '.log')), name
        assert '/.env' not in name and not name.endswith('/config.py'), name
sys.addaudithook(audit)
sys.argv = ['build_public_site.py', '--output', sys.argv[1]]
runpy.run_path('scripts/build_public_site.py', run_name='__main__')
'''
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path / 'dist')], cwd=ROOT,
                            env={k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_committed_export_is_fresh():
    assert exporter().check_site(ROOT / 'public_site/dist') == []


def test_vercel_is_static_only():
    import json
    config = json.loads((ROOT / 'public_site/vercel.json').read_text(encoding='utf-8'))
    assert config['framework'] is None
    assert config['outputDirectory'] == 'dist'
    assert config['buildCommand'] == config['installCommand'] == ''
    assert 'functions' not in config and 'rewrites' not in config


def test_export_is_portable_between_lf_and_crlf_checkouts(tmp_path):
    import shutil
    module = exporter()
    root = tmp_path / 'source'
    for directory in ['dashboard/templates', 'dashboard/static', 'locales']:
        shutil.copytree(ROOT / directory, root / directory)
    for name in ['scripts/build_public_site.py', 'commands_data.py', 'dashboard/commands_catalog.py', 'i18n.py']:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    # Include textual SVG and binary fonts/images containing CRLF byte sequences.
    static = root / 'dashboard/static'
    (static / 'portability.svg').write_bytes(b'<svg>\r\n</svg>\r\n')
    binary = b'\x00\xff\r\n\x80\r\x00\n'
    for name in ['portability.png', 'portability.woff2']:
        (static / name).write_bytes(binary)
    module.ROOT = root
    text_suffixes = {'.py', '.html', '.json', '.css', '.js', '.svg'}

    def checkout_line_endings(directory, ending):
        for path in directory.rglob('*'):
            if path.is_file() and path.suffix.lower() in text_suffixes:
                path.write_bytes(path.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', ending))

    output = tmp_path / 'dist'
    checkout_line_endings(root, b'\r\n')
    module.build_site(output)
    original = {p.relative_to(output): p.read_bytes() for p in output.rglob('*') if p.is_file()}
    # Equivalent Linux checkout: only line endings change, not logical content.
    checkout_line_endings(root, b'\n')
    assert module.check_site(output) == []
    fresh = tmp_path / 'fresh'
    module.build_site(fresh)
    assert original == {p.relative_to(fresh): p.read_bytes() for p in fresh.rglob('*') if p.is_file()}
    for name in ['portability.png', 'portability.woff2']:
        assert (fresh / 'static' / name).read_bytes() == binary
    assert (fresh / 'static/portability.svg').read_bytes() == b'<svg>\n</svg>\n'
    # Equivalent Windows checkout includes generated text, including manifest.json.
    checkout_line_endings(root, b'\r\n')
    checkout_line_endings(output, b'\r\n')
    assert module.check_site(output) == []
    asset = static / 'portability.svg'
    asset.write_bytes(asset.read_bytes().replace(b'<svg>', b'<svg id="changed">'))
    assert {'manifest.json', 'static/portability.svg'} <= set(module.check_site(output))
    asset.write_bytes(b'<svg>\r\n</svg>\r\n')
    (static / 'portability.png').write_bytes(binary + b'changed')
    assert {'manifest.json', 'static/portability.png'} <= set(module.check_site(output))


def test_source_only_change_marks_export_stale(tmp_path):
    import shutil
    module = exporter()
    # Copy only public inputs into scratch, never config, .env, data or logs.
    root = tmp_path / 'source'
    for directory in ['dashboard/templates', 'dashboard/static', 'locales']:
        shutil.copytree(ROOT / directory, root / directory)
    for name in ['scripts/build_public_site.py', 'commands_data.py', 'dashboard/commands_catalog.py', 'i18n.py']:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    module.ROOT = root
    output = tmp_path / 'dist'
    module.build_site(output)
    assert module.check_site(output) == []
    # A comment-only change produces the same HTML but must still fail freshness.
    source = root / 'dashboard/templates/landing.html'
    source.write_text(source.read_text(encoding='utf-8') + '{# freshness sentinel #}', encoding='utf-8')
    assert 'manifest.json' in module.check_site(output)
