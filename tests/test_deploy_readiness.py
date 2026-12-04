import json
import pytest
from types import SimpleNamespace
import scripts.termux_deploy as deploy


def test_readiness_waits_through_gateway_startup(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(deploy.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(deploy.time, 'sleep', lambda duration: clock.__setitem__(0, clock[0] + duration))
    calls = []
    def remote(command, timeout):
        calls.append(command)
        if '--status' in command:
            return 'Bot:       RUNNING (PID 7)\nDashboard: RUNNING (PID 8)', '', 0
        return json.dumps({'online': clock[0] >= 12}), '', 0
    status, health = deploy._wait_deploy_ready(SimpleNamespace(exec=remote), {'bot_dir': '~/ZerynBot'}, timeout=30, poll_interval=3)
    assert deploy._deploy_health_ok(health, 'Dashboard: RUNNING' in status)
    assert clock[0] == 12
    assert len(calls) > 2
    assert sum('--status' in command for command in calls) == 1


def test_readiness_timeout_does_not_accept_live_dashboard_alone(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(deploy.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(deploy.time, 'sleep', lambda duration: clock.__setitem__(0, clock[0] + duration))
    def remote(command, timeout):
        if '--status' in command:
            return 'Bot:       STOPPED\nDashboard: RUNNING (PID 8)', '', 0
        return '{"online":false}', '', 0
    status, health = deploy._wait_deploy_ready(SimpleNamespace(exec=remote), {'bot_dir': '~/ZerynBot'}, timeout=9, poll_interval=3)
    assert clock[0] == 9
    assert status == ''  # No Python status imports while health remains unready.
    assert not deploy._deploy_health_ok(health, True)


@pytest.mark.parametrize('directory', ['~/ZerynBot', '~/bad; echo injected', '/srv/bad; echo injected'])
def test_readiness_quotes_directory_and_requires_both_processes(monkeypatch, directory):
    import shlex
    clock = [0.0]
    monkeypatch.setattr(deploy.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(deploy.time, 'sleep', lambda duration: clock.__setitem__(0, clock[0] + duration))
    commands = []
    def remote(command, timeout):
        commands.append(command)
        if '--status' in command:
            return 'Bot:       STOPPED\nDashboard: RUNNING', '', 0
        return '{"online":true}', '', 0
    status, _ = deploy._wait_deploy_ready(SimpleNamespace(exec=remote), {'bot_dir': directory}, timeout=3, poll_interval=3)
    assert 'STOPPED' in status
    expected = '"$HOME"/' + shlex.quote(directory[2:]) if directory.startswith('~/') else shlex.quote(directory)
    assert f'cd -- {expected} && python main.py --status' in commands


def test_readiness_propagates_nontransport_errors():
    def remote(command, timeout):
        raise RuntimeError('invalid SSH setup')
    with pytest.raises(RuntimeError, match='invalid SSH setup'):
        deploy._wait_deploy_ready(SimpleNamespace(exec=remote), {'bot_dir': '~/ZerynBot'})
