import ast

from scripts.i18n_audit import ROOT, Visitor


def test_audit_handles_uninitialized_uppercase_annotation():
    visitor = Visitor(ROOT / 'bot/cogs/lang.py')
    visitor.visit(ast.parse('CONFIG: str\nTITLE: str = "Tiếng Việt"'))
    assert any(f['role'] == 'CATALOG' and f['text'] == 'Tiếng Việt' for f in visitor.findings)
