"""Discord self-test reports should be compact without losing diagnostics."""
import tester


def test_suite_details_use_inline_columns_and_keep_all_data():
    records = [
        {'name': '1. Database', 'ok': True, 'ms': 12.3, 'asserts': 4,
         'note': 'WAL is active', 'error': ''},
        {'name': '2. Audio', 'ok': False, 'ms': 23.4, 'asserts': 0,
         'note': 'Audio error', 'error': 'RuntimeError: missing dependency\ntrace'},
    ]
    assert hasattr(tester, '_format_suite_fields'), 'Missing compact suite formatter'
    fields = tester._format_suite_fields(records)
    assert len(fields) == len(records)
    assert all(field.get('inline') is True for field in fields)
    output = '\n'.join(field['name'] + ' ' + field['value'] for field in fields)
    for text in ('Database', 'Audio', '12.3', '23.4', '4', 'WAL is active', 'Audio error', 'RuntimeError: missing dependency'):
        assert text in output


def test_database_counts_use_columns_and_keep_every_row():
    rows = {f'table_{i:02d}': i for i in range(23)}
    assert hasattr(tester, '_format_database_columns'), 'Missing compact database formatter'
    fields = tester._format_database_columns(rows)
    assert 2 <= len(fields) <= 3
    assert all(field.get('inline') is True for field in fields)
    output = '\n'.join(field['value'] for field in fields)
    for name, count in rows.items():
        assert f'`{name}` = {count:,}' in output
    assert all(0 < len(field['value']) <= 1024 for field in fields)


def test_database_formatter_never_emits_empty_column():
    rows = {"pad_" + "x" * 1200: 1}
    fields = tester._format_database_columns(rows)
    assert all(field['value'].strip() for field in fields)
    output = "\n".join(field['value'] for field in fields)
    assert "`pad_" in output
    assert "` = 1" in output
    assert all(len(line) <= 1000 for line in output.splitlines())
