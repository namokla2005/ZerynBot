"""Lifecycle isolation: every process, signal, and selector is mocked."""
from types import SimpleNamespace
from unittest.mock import Mock
import signal
import pytest
import main as m

_REAL_SNAPSHOT = m._process_snapshot


@pytest.fixture(autouse=True)
def no_live_processes(monkeypatch, tmp_path):
    monkeypatch.setattr(m, 'os', SimpleNamespace(**{**vars(m.os), 'name': 'posix'}))
    monkeypatch.setattr(m.os, 'kill', Mock(side_effect=AssertionError('live signal forbidden')))
    monkeypatch.setattr(m.subprocess, 'run', Mock(side_effect=AssertionError('live subprocess forbidden')))
    monkeypatch.setattr(m.subprocess, 'check_output', Mock(side_effect=AssertionError('live selector forbidden')))
    monkeypatch.setattr(m, '_process_snapshot', lambda _: None)
    monkeypatch.setattr(m.os, 'pidfd_open', None, raising=False)
    monkeypatch.setattr(m.subprocess, 'Popen', Mock(side_effect=AssertionError('live launch forbidden')))
    for name in ('PID_DIR', 'PID_BOT', 'PID_DASH', 'PID_WATCHDOG', 'FLAG_STOPALL'):
        monkeypatch.setattr(m, name, str(tmp_path / name))


def test_stale_pid_is_not_a_bot(monkeypatch):
    monkeypatch.setattr(m, '_read_pid', lambda _: 777777)
    monkeypatch.setattr(m, '_is_pid_running', lambda _: True)
    monkeypatch.setattr(m, '_pgrep_pid', lambda *a, **k: None)
    monkeypatch.setattr(m, '_process_snapshot', lambda _: ('birth', '/other', ['python', 'main.py', '--bot']), raising=False)
    assert m.get_live_bot_pid() is None


@pytest.mark.parametrize('cwd,argv,role,owned', [
    ('own', ['python', 'main.py', '--bot'], 'bot', True),
    ('own', ['python3.12', 'main.py', '--sync'], 'bot', True),
    ('other', ['python', 'main.py', '--bot'], 'bot', False),
    ('own', ['python', '../other/main.py', '--bot'], 'bot', False),
    ('own', ['python', 'main.py', '--dashboard'], 'bot', False),
    ('own', ['python', '-c', 'main.py --bot'], 'bot', False),
    ('own', ['vim', 'main.py', '--bot'], 'bot', False),
    ('own', ['bash', 'scripts/watchdog.sh'], 'watchdog', True),
    ('other', ['bash', 'scripts/watchdog.sh'], 'watchdog', False),
    ('own', ['bash', '../other/watchdog.sh'], 'watchdog', False),
    ('own', ['bash', '-c', 'scripts/watchdog.sh'], 'watchdog', False),
])
def test_exact_process_identity(monkeypatch, cwd, argv, role, owned):
    directory = m.BASE_DIR if cwd == 'own' else m.os.path.join(m.BASE_DIR, '../other')
    monkeypatch.setattr(m, '_process_snapshot', lambda _: ('birth', directory, argv), raising=False)
    assert bool(m._owned_process_identity(777777, role)) is owned


def test_pid_reuse_before_term_never_signals(monkeypatch):
    monkeypatch.setattr(m, '_is_pid_running', lambda _: True)
    snapshots = iter(['old', 'new'])
    monkeypatch.setattr(m, '_owned_process_identity', lambda *a: next(snapshots, 'new'), raising=False)
    assert m._kill_gracefully(777777, 'Bot', timeout=0) is False
    m.os.kill.assert_not_called()


def test_pid_reuse_after_term_never_escalates(monkeypatch):
    kill = Mock()
    monkeypatch.setattr(m.os, 'kill', kill)
    monkeypatch.setattr(m, '_is_pid_running', lambda _: True)
    snapshots = iter(['old', 'old', 'new'])
    monkeypatch.setattr(m, '_owned_process_identity', lambda *a: next(snapshots, 'new'), raising=False)
    assert m._kill_gracefully(777777, 'Bot', timeout=0) is False
    assert kill.call_args_list == [((777777, signal.SIGTERM),)]


def test_owned_bot_terminates(monkeypatch):
    kill = Mock()
    monkeypatch.setattr(m.os, 'kill', kill)
    monkeypatch.setattr(m, '_owned_process_identity', lambda *a: 'birth', raising=False)
    monkeypatch.setattr(m, '_is_pid_running', Mock(side_effect=[True, False, False]))
    assert m._kill_gracefully(777777, 'Bot', timeout=0)
    assert kill.call_args_list == [((777777, signal.SIGTERM),)]


def test_stopall_has_no_broad_watchdog_selector(monkeypatch):
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=''))
    select = Mock(return_value='777777\n')
    monkeypatch.setattr(m.subprocess, 'run', run)
    monkeypatch.setattr(m.subprocess, 'check_output', select)
    monkeypatch.setattr(m, '_read_pid', lambda _: None)
    monkeypatch.setattr(m, 'get_live_bot_pid', lambda: None)
    monkeypatch.setattr(m, 'get_live_dash_pid', lambda: None)
    m.stop_services()
    select.assert_not_called()
    assert not any('pgrep' in str(call) for call in run.call_args_list)
    m.os.kill.assert_not_called()


def test_start_uses_absolute_paths_and_owned_cwd(monkeypatch, tmp_path):
    monkeypatch.setattr(m, '_enforce_file_security', lambda: None)
    monkeypatch.setattr(m, '_pgrep_pid', lambda *a, **k: None)
    monkeypatch.setattr(m.subprocess, 'run', Mock())
    monkeypatch.setattr(m.time, 'sleep', lambda _: None)
    popen = Mock(return_value=SimpleNamespace(pid=777777))
    monkeypatch.setattr(m.subprocess, 'Popen', popen)
    m.start_all()
    for call in popen.call_args_list:
        assert isinstance(call.args[0], list)
        assert call.kwargs.get('cwd') == m.BASE_DIR
        assert not call.kwargs.get('shell')
        assert m.os.path.isabs(call.args[0][1])


def test_watchdog_has_no_unvalidated_signals_or_broad_child_scan():
    from pathlib import Path
    source = (Path(m.BASE_DIR) / 'scripts/watchdog.sh').read_text(encoding='utf-8')
    assert 'pgrep -P' not in source
    assert 'kill -9' not in source
    assert 'kill -15' not in source
    assert '_owned_process_identity' in source
    assert '_kill_gracefully' in source


def test_linux_signals_use_pinned_process_handle(monkeypatch):
    opened = Mock(return_value=123)
    closed = Mock()
    sent = Mock()
    monkeypatch.setattr(m.os, 'pidfd_open', opened, raising=False)
    monkeypatch.setattr(m.os, 'close', closed)
    monkeypatch.setattr(m.signal, 'pidfd_send_signal', sent, raising=False)
    monkeypatch.setattr(m, '_owned_process_identity', lambda *a: 'birth')
    monkeypatch.setattr(m, '_is_pid_running', Mock(side_effect=[True, False, False]))
    assert m._kill_gracefully(777777, 'Bot', timeout=0)
    opened.assert_called_once_with(777777, 0)
    sent.assert_called_once_with(123, signal.SIGTERM)
    closed.assert_called_once_with(123)
    m.os.kill.assert_not_called()


@pytest.mark.parametrize('pid', [None, 0, -1, True, '777777'])
def test_snapshot_rejects_invalid_pids_without_io(pid):
    # Exercise the unpatched implementation: invalid identifiers stop before I/O.
    assert _REAL_SNAPSHOT(pid) is None


def test_discovery_skips_foreign_watchdogs(monkeypatch):
    monkeypatch.setattr(m.os, 'listdir', lambda _: ['777777', '888888', 'self'])
    monkeypatch.setattr(m, '_process_snapshot', lambda pid: (
        'birth', m.BASE_DIR if pid == 888888 else m.os.path.join(m.BASE_DIR, '../other'),
        ['bash', 'scripts/watchdog.sh']))
    assert m._pgrep_pid('watchdog.sh') == 888888


def test_stale_health_pid_rejected(monkeypatch, tmp_path):
    import json
    monkeypatch.setattr(m, 'PID_DIR', str(tmp_path))
    (tmp_path / 'health.json').write_text(json.dumps({'pid': 777777}))
    monkeypatch.setattr(m, '_pgrep_pid', lambda *a: None)
    monkeypatch.setattr(m, '_owned_process_identity', lambda *a: None)
    assert m.get_live_bot_pid() is None


def test_windows_owned_process_uses_birth_checked_psutil(monkeypatch):
    import sys
    monkeypatch.setattr(m.os, 'name', 'nt')
    proc = Mock()
    proc.create_time.return_value = 123.0
    fake = SimpleNamespace(Process=Mock(return_value=proc), TimeoutExpired=type('TimeoutExpired', (Exception,), {}))
    monkeypatch.setitem(sys.modules, 'psutil', fake)
    monkeypatch.setattr(m, '_owned_process_identity', lambda *a: (123.0, m.BASE_DIR, ('python', 'main.py', '--bot')))
    monkeypatch.setattr(m, '_is_pid_running', lambda _: True)
    assert m._kill_gracefully(777777, 'Bot')
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once()
    proc.kill.assert_not_called()
    m.os.kill.assert_not_called()
