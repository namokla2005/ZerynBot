"""Owner-only host telemetry must not expose network identifiers or invent data."""
import json

from conftest import MOCK_USER_ID, login


def test_known_model_shows_marketing_name_without_changing_other_devices():
    import dashboard.host_health as health

    assert health._display_device_model('TECNO LE7') == 'Tecno Pova 2 (TECNO LE7)'
    assert health._display_device_model('Another Model') == 'Another Model'
    assert health._display_device_model(None) is None


def test_host_health_requires_owner(client, monkeypatch):
    import config
    import dashboard.host_health as health

    monkeypatch.setattr(health, '_cached', None)
    monkeypatch.setattr(health, '_cached_at', 0.0)
    monkeypatch.setattr(health, 'collect_host_health', lambda: {'ok': True})
    assert client.get('/api/admin/system/health').status_code == 302
    login(client)
    monkeypatch.setattr(config, 'BOT_OWNER_ID', 'different-owner')
    assert client.get('/api/admin/system/health').status_code == 302
    monkeypatch.setattr(config, 'BOT_OWNER_ID', str(MOCK_USER_ID))
    response = client.get('/api/admin/system/health')
    assert response.status_code == 200
    assert response.get_json()['ok'] is True
    assert 'no-store' in response.headers['Cache-Control']


def test_collector_reports_unavailable_not_fake(monkeypatch, tmp_path):
    import dashboard.host_health as health

    monkeypatch.setattr(health, '_read_text', lambda path: None)
    monkeypatch.setattr(health, '_command', lambda args: None)
    monkeypatch.setattr(health, '_bot_online', lambda: None)
    result = health.collect_host_health()
    assert result['battery']['percent'] is None
    assert result['memory']['total_bytes'] is None
    assert result['cpu']['system_percent'] is None
    assert result['wifi']['rssi'] is None
    assert result['services']['bot_online'] is None
    json.dumps(result, allow_nan=False)


def test_collector_filters_sensitive_wifi_fields(monkeypatch):
    import dashboard.host_health as health

    def fake(args):
        if args == ['termux-wifi-connectioninfo']:
            return json.dumps({'rssi': -47, 'frequency_mhz': 5200, 'link_speed_mbps': 300,
                               'ssid': 'PRIVATE_SSID', 'ip': 'PRIVATE_IP', 'mac_address': 'PRIVATE_MAC'})
        if args == ['termux-battery-status']:
            return json.dumps({'percentage': 77, 'temperature': 27.2, 'voltage': 4100,
                               'current_average': 12, 'status': 'CHARGING', 'health': 'GOOD'})
        return None
    monkeypatch.setattr(health, '_command', fake)
    result = health.collect_host_health()
    assert result['battery']['temperature_c'] == 27.2
    assert result['wifi']['rssi'] == -47
    payload = json.dumps(result)
    assert all(secret not in payload for secret in ('PRIVATE_SSID', 'PRIVATE_IP', 'PRIVATE_MAC'))


def test_bounded_command_failure_is_unavailable(monkeypatch):
    import subprocess
    import dashboard.host_health as health

    def timeout(*args, **kwargs):
        assert kwargs['timeout'] == 3
        assert kwargs.get('shell', False) is False
        raise subprocess.TimeoutExpired(args[0], 3)
    monkeypatch.setattr(health.subprocess, 'run', timeout)
    assert health._command(['termux-battery-status']) is None


def test_collector_cache_avoids_repeated_sensor_calls(monkeypatch):
    import dashboard.host_health as health

    calls = []
    clock = [100.0]
    monkeypatch.setattr(health, '_cached', None)
    monkeypatch.setattr(health, '_cached_at', 0.0)
    monkeypatch.setattr(health.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(health, 'collect_host_health', lambda: calls.append(1) or {'ok': True})
    health.cached_host_health()
    clock[0] += 9
    health.cached_host_health()
    assert len(calls) == 1
    clock[0] += 2
    health.cached_host_health()
    assert len(calls) == 2


def test_concurrent_collector_returns_immediately_when_busy(monkeypatch):
    import dashboard.host_health as health

    monkeypatch.setattr(health, '_cached', {'ok': True, 'updated_at': 'previous'})
    assert health._lock.acquire(blocking=False)
    try:
        assert health.cached_host_health() == {'ok': True, 'updated_at': 'previous'}
        monkeypatch.setattr(health, '_cached', None)
        assert health.cached_host_health() == {'ok': True}
    finally:
        health._lock.release()
