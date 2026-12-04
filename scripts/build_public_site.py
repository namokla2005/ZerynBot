#!/usr/bin/env python3
"""Render anonymous public pages without Flask, config, dotenv or database imports.

Run locally with Python + Jinja2, then commit public_site/dist. Vercel only serves
those bytes. See public_site/README.md for the edge routing contract.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ('vi', 'en', 'zh', 'es', 'pt', 'fr')
PAGES = {'/': 'landing.html', '/docs': 'docs.html', '/tos': 'tos.html', '/privacy': 'privacy.html'}
CANONICAL = 'https://zerynbot.id.vn'
# Public, checked-in defaults only. Never read deployment environment/config.
PUBLIC_LINKS = {
    'SUPPORT_SERVER_URL': 'https://discord.gg/VPybhdNbXC',
    'FACEBOOK_URL': 'https://www.facebook.com/profile.php?id=61592623300909',
    'DEV_DISCORD_URL': 'https://discord.gg/VPybhdNbXC',
}
ROUTES = {
    'public.index': '/', 'public.docs_page': '/docs', 'public.tos': '/tos',
    'public.privacy': '/privacy', 'guild.home': '/dashboard',
    'public.login': '/login', 'public.invite': '/invite',
    'support.support_page': '/support',
}
ASSET_EXTENSIONS = {'.css', '.js', '.png', '.jpg', '.jpeg', '.svg', '.webp', '.gif', '.ico', '.woff', '.woff2', '.ttf'}
# Only known textual formats are normalized; binary assets remain byte-exact.
TEXT_EXTENSIONS = {'.py', '.html', '.json', '.css', '.js', '.svg'}


def _canonical_bytes(path: Path) -> bytes:
    """Ignore Git's LF/CRLF checkout conversion, not real content changes."""
    data = path.read_bytes()
    return data.replace(b'\r\n', b'\n') if path.suffix.lower() in TEXT_EXTENSIONS else data


def _load_catalog():
    # Load the pure catalog by filename: importing dashboard could initialize Flask.
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location('_public_commands_catalog', ROOT / 'dashboard/commands_catalog.py')
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module.get_localized_commands_data


def build_site(output: Path) -> dict:
    output = Path(output)
    locales = {code: json.loads((ROOT / 'locales' / f'{code}.json').read_text(encoding='utf-8')) for code in LOCALES}
    languages = {code: f"{data.get('lang.flag', '')} {data.get('lang.name', code.upper())}".strip() for code, data in sorted(locales.items())}
    catalog = _load_catalog()
    # The catalog's only late import is the safe, standalone i18n module.
    sys.path.insert(0, str(ROOT))
    try:
        commands = {code: catalog(code) for code in LOCALES}
    finally:
        sys.path.pop(0)
    env = Environment(loader=FileSystemLoader(ROOT / 'dashboard/templates'), autoescape=select_autoescape(['html']), undefined=StrictUndefined)
    files = {}
    for code in LOCALES:
        def translate(key, default=None, **kwargs):
            value = locales[code].get(key, locales['vi'].get(key, default if default is not None else key))
            if kwargs:
                try:
                    return value.format(**kwargs)
                except (KeyError, IndexError, ValueError):
                    for name, val in kwargs.items():
                        value = value.replace('{' + name + '}', str(val))
            return value
        for route, template in PAGES.items():
            def url_for(endpoint, **values):
                if endpoint == 'static':
                    return '/static/' + values['filename']
                if endpoint == 'public.set_ui_language':
                    lang = values['lang_code']
                    if lang not in LOCALES:
                        raise ValueError('Unsupported public locale')
                    return f'/public-language/{lang}?next={route}'
                return ROUTES[endpoint]  # fail closed for newly added unknown routes
            html = env.get_template(template).render(
                t=translate, available_languages=languages, current_ui_lang=code,
                session={}, url_for=url_for, invite_url='/invite',
                commands_data=commands[code], total_count=sum(len(cat['commands']) for cat in commands[code]),
                **PUBLIC_LINKS,
            )
            # Jinja control blocks leave indentation-only lines; remove that
            # generated whitespace without changing source templates or text lines.
            html = '\n'.join(line if line.strip() else '' for line in html.split('\n'))
            # Metadata only: keep frozen legal templates and every layout/script intact.
            html = html.replace('</head>', f'  <link rel="canonical" href="{CANONICAL}{route}">\n</head>', 1)
            relative = (Path(code) / route.lstrip('/') / 'index.html').as_posix()
            files[relative] = html.encode('utf-8')
    for source in sorted((ROOT / 'dashboard/static').rglob('*')):
        if source.is_file() and source.suffix.lower() in ASSET_EXTENSIONS and not any(part.startswith('.') for part in source.relative_to(ROOT / 'dashboard/static').parts):
            if source.is_symlink():
                raise ValueError(f'Symlink asset is not permitted: {source.name}')
            files['static/' + source.relative_to(ROOT / 'dashboard/static').as_posix()] = _canonical_bytes(source)
    inputs = [ROOT / 'scripts/build_public_site.py', ROOT / 'commands_data.py', ROOT / 'dashboard/commands_catalog.py', ROOT / 'i18n.py']
    inputs += sorted((ROOT / 'dashboard/templates').rglob('*.html'))
    inputs += [ROOT / 'locales' / f'{code}.json' for code in LOCALES]
    inputs += [ROOT / 'dashboard/static' / name.removeprefix('static/') for name in files if name.startswith('static/')]
    manifest = {'schema': 1, 'canonical_origin': CANONICAL, 'locales': list(LOCALES), 'pages': list(PAGES), 'inputs': {p.relative_to(ROOT).as_posix(): hashlib.sha256(_canonical_bytes(p)).hexdigest() for p in sorted(inputs)}, 'files': {name: {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)} for name, data in sorted(files.items())}}
    files['manifest.json'] = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')
    output.mkdir(parents=True, exist_ok=True)
    # Delete only obsolete generated files; never delete arbitrary output roots.
    existing_manifest = output / 'manifest.json'
    if existing_manifest.exists():
        previous = json.loads(existing_manifest.read_text(encoding='utf-8'))
        for name in previous['files']:
            target = output / name
            if target.resolve().is_relative_to(output.resolve()) and name not in files:
                target.unlink(missing_ok=True)
    for name, data in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return manifest


def check_site(output: Path) -> list[str]:
    """Rebuild in scratch; compare canonical text and exact binary bytes."""
    scratch = Path(os.environ.get('TMPDIR', str(Path.home() / 'AppData/Local/hermes/cache/scratch')))
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='zeryn-public-check-', dir=scratch) as directory:
        expected = Path(directory) / 'dist'
        build_site(expected)
        expected_files = {p.relative_to(expected).as_posix(): p.read_bytes() for p in expected.rglob('*') if p.is_file()}
        actual_files = {p.relative_to(output).as_posix(): _canonical_bytes(p) for p in output.rglob('*') if p.is_file()}
        return sorted(name for name in expected_files.keys() | actual_files.keys() if expected_files.get(name) != actual_files.get(name))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'public_site/dist')
    parser.add_argument('--check', action='store_true', help='Fail if committed output differs from a fresh offline export')
    args = parser.parse_args()
    if args.check:
        changed = check_site(args.output)
        if changed:
            print('Stale public export; run python scripts/build_public_site.py:\n' + '\n'.join(changed))
            return 1
        print('Public export is fresh (all bytes and input hashes match).')
        return 0
    manifest = build_site(args.output)
    print(f"Exported {len(manifest['files'])} files ({sum(item['bytes'] for item in manifest['files'].values())} bytes), plus manifest.json")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
