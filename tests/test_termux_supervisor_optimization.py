"""Supervisor regression checks: no live services, signals or network."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import shutil
import subprocess
import pytest
import main as m

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which('bash')


def source():
    return (ROOT / 'scripts/watchdog.sh').read_text(encoding='utf-8')


def test_stopall_allows_sequential_watchdog_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(m, 'os', SimpleNamespace(**{**vars(m.os), 'name': 'posix'}))
    monkeypatch.setattr(m, 'FLAG_STOPALL', str(tmp_path / 'stopall.flag'))
    monkeypatch.setattr(m, '_read_pid', lambda _: 777777)
    monkeypatch.setattr(m, '_is_pid_running', lambda _: True)
    monkeypatch.setattr(m, '_pgrep_pid', lambda *_: 888888)
    monkeypatch.setattr(m, 'get_live_bot_pid', lambda: None)
    monkeypatch.setattr(m, 'get_live_dash_pid', lambda: None)
    monkeypatch.setattr(m.subprocess, 'run', Mock())
    stop = Mock(return_value=True)
    monkeypatch.setattr(m, '_kill_gracefully', stop)
    m.stop_services()
    watchdog_calls = [c for c in stop.call_args_list if c.args[1] == 'Watchdog']
    assert len(watchdog_calls) == 2
    # Health, bot and tunnel each have a 3s stop budget, plus bridge startup.
    assert all(c.kwargs['timeout'] >= 30 for c in watchdog_calls)


@pytest.mark.skipif(not BASH, reason='bash required')
def test_watchdog_cleanup_runs_while_bot_is_alive():
    text = source()
    body = text[text.index('    START_TIME='):text.index('    rm -f "$BOT_PID_FILE"', text.index('    START_TIME='))]
    # A foreground shell command defers TERM traps until that command exits.
    assert 'python main.py --bot &' in body
    assert 'wait "$BOT_CHILD_PID"' in body


def test_health_parent_probe_does_not_fork_ps_or_tr():
    text = source()
    loop = text[text.index('health_loop() {'):text.index('# Khởi động health-check')]
    assert 'ps -o ppid=' not in loop
    assert "tr -d ' '" not in loop
    assert loop.count('health_parent_alive || exit 0') == 2


def test_cleanup_is_armed_before_background_services_start():
    text = source()
    assert text.index('trap cleanup_and_exit INT TERM EXIT') < text.index('health_loop &')


@pytest.mark.skipif(not BASH, reason='bash required')
def test_cleanup_is_not_reentered_by_exit_trap():
    text = source()
    end = text.index('trap cleanup_and_exit INT TERM EXIT') + len('trap cleanup_and_exit INT TERM EXIT')
    body = text[text.index('cleanup_and_exit() {'):end]
    harness = '''
HEALTH_PID=777777
BOT_PID_FILE=missing-bot
PID_FILE=missing-watchdog
stop_owned() { echo stop "$1"; }
stop_tunnel() { echo tunnel; }
rm() { :; }
termux-wake-unlock() { :; }
'''
    assert BASH is not None
    result = subprocess.run([BASH, '-c', harness + body + '\ncleanup_and_exit'], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.splitlines() == ['stop 777777', 'tunnel']


@pytest.mark.skipif(not BASH, reason='bash required')
@pytest.mark.parametrize('parent,expected', [('self', 0), ('1', 1), ('999999', 1)])
def test_parent_probe_checks_actual_parent_without_external_commands(parent, expected):
    text = source()
    body = text[text.index('health_parent_alive() {'):text.index('health_loop() {')]
    # Replace only /proc input reading, not the real parsing/comparison logic.
    harness = '''
read() {
    if [ "$1" = "-r" ] && [ "$2" = "stat_line" ]; then
        stat_line="123 (bash ) with spaces) S $PARENT 0 0"; return 0
    fi
    builtin read "$@"
}
'''
    # Redirection remains real, so use a scratch-independent harmless input.
    body = body.replace('"/proc/${BASHPID:-$$}/stat"', '/dev/null')
    assert BASH is not None
    result = subprocess.run([BASH, '-c', harness + ('PARENT=$$\n' if parent == 'self' else f'PARENT={parent}\n') + body + '\nhealth_parent_alive'], capture_output=True, timeout=10)
    assert result.returncode == expected


@pytest.mark.skipif(not BASH, reason='bash required')
def test_parent_probe_external_command_calls_drop_from_two_to_zero():
    assert BASH is not None
    text = source()
    body = text[text.index('health_parent_alive() {'):text.index('health_loop() {')]
    body = body.replace('"/proc/${BASHPID:-$$}/stat"', '/dev/null')
    harness = '''
ps() { echo MOCK_PS >&2; printf ' 1\\n'; }
tr() { echo MOCK_TR >&2; local line; builtin read -r line; printf '%s' "$line"; }
read() {
    if [ "$1" = "-r" ] && [ "$2" = "stat_line" ]; then
        stat_line="123 (bash) S $$ 0 0"; return 0
    fi
    builtin read "$@"
}
'''
    old = subprocess.run([BASH, '-c', harness + '_hp=$(ps -o ppid= -p "${BASHPID:-$$}" | tr -d " ")'], capture_output=True, text=True, timeout=10)
    new = subprocess.run([BASH, '-c', harness + body + '\nhealth_parent_alive'], capture_output=True, text=True, timeout=10)
    assert old.returncode == new.returncode == 0
    assert sorted(old.stderr.splitlines()) == ['MOCK_PS', 'MOCK_TR']
    assert new.stderr == ''


def test_deployment_restart_budget_covers_watchdog_grace(monkeypatch):
    import scripts.termux_deploy as deploy
    sha = 'a' * 40
    calls = []
    def execute(command, timeout):
        calls.append((command, timeout))
        if 'rev-parse HEAD' in command:
            return sha, '', 0
        if 'git status' in command:
            return '', '', 0
        if '--status' in command:
            return 'Bot:       RUNNING\nDashboard: RUNNING', '', 0
        if '/health' in command:
            return '{"online":true}', '', 0
        if '--test' in command:
            return 'pass 100%', '', 0
        return '', '', 0
    executor = SimpleNamespace(connect=lambda: (True, 'mock'), exec=execute, close=lambda: None)
    monkeypatch.setattr(deploy, 'RemoteExecutor', lambda cfg: executor)
    monkeypatch.setattr(deploy, 'get_config', lambda: {'bot_dir': '~/ZerynBot'})
    monkeypatch.setattr(deploy, '_local_git_head', lambda: sha)
    assert deploy.run_remote_deploy() is True
    restart = [timeout for command, timeout in calls if '--restart' in command]
    assert restart and all(timeout >= 60 for timeout in restart)
    calls.clear()
    deploy._rollback_remote(executor, {'bot_dir': '~/ZerynBot'}, sha)
    rollback_restart = [timeout for command, timeout in calls if '--restart' in command]
    assert rollback_restart and all(timeout >= 60 for timeout in rollback_restart)


@pytest.mark.skipif(not BASH, reason='bash required')
def test_cleanup_stops_spawned_bot_before_pid_file_is_written():
    text = source()
    end = text.index('trap cleanup_and_exit INT TERM EXIT') + len('trap cleanup_and_exit INT TERM EXIT')
    body = text[text.index('cleanup_and_exit() {'):end]
    harness = '''
HEALTH_PID=""
BOT_CHILD_PID=888888
BOT_PID_FILE=missing-bot
PID_FILE=missing-watchdog
pid_is() { [ "$1" = 888888 ] && [ "$2" = "main.py --bot" ]; }
stop_owned() { echo stop "$1"; }
stop_tunnel() { echo tunnel; }
rm() { :; }
termux-wake-unlock() { :; }
'''
    assert BASH is not None
    result = subprocess.run([BASH, '-c', harness + body + '\ncleanup_and_exit'], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0
    assert result.stdout.splitlines() == ['stop 888888', 'tunnel']
