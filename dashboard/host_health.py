"""Read-only, bounded host telemetry for the owner-only admin dashboard.

Only explicitly selected fields leave this module. Missing Android permissions,
missing Termux:API and unsupported metrics are represented as None, never zero.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import platform
import shutil
import subprocess
import threading
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CACHE_SECONDS = 10.0
_lock = threading.Lock()
_cached = None
_cached_at = 0.0


def _read_text(path):
    try:
        with open(path, encoding='utf-8') as stream:
            return stream.read(65536)
    except (OSError, UnicodeError):
        return None


def _command(args):
    """Run a fixed argument list with a short timeout; no shell or user input."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=3, check=True)
        return result.stdout[:65536]
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _json_command(args):
    raw = _command(args)
    try:
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _memory_info():
    data = {}
    for line in (_read_text('/proc/meminfo') or '').splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            data[parts[0].rstrip(':')] = int(parts[1]) * 1024
    total, available = data.get('MemTotal'), data.get('MemAvailable')
    if not total or available is None or available > total:
        total = available = used = percent = None
    else:
        used = total - available
        percent = round(100 * used / total, 1)
    swap_total, swap_free = data.get('SwapTotal'), data.get('SwapFree')
    swap_used = swap_total - swap_free if swap_total is not None and swap_free is not None and swap_free <= swap_total else None
    return {'total_bytes': total, 'available_bytes': available, 'used_bytes': used,
            'percent': percent, 'swap_total_bytes': swap_total, 'swap_used_bytes': swap_used}


def _bot_online():
    from dashboard.blueprints.public import _health_is_fresh
    path = os.environ.get('ZERYN_HEALTH_FILE') or os.path.join(_ROOT, 'data', 'health.json')
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or 'online' not in data:
            return None
        return bool(data['online']) and _health_is_fresh(data)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def _display_device_model(value):
    """Keep Android's model identifier visible alongside its known retail name."""
    if value and value.strip().upper() == 'TECNO LE7':
        return 'Tecno Pova 2 (TECNO LE7)'
    return value


def collect_host_health():
    battery = _json_command(['termux-battery-status'])
    wifi = _json_command(['termux-wifi-connectioninfo'])
    model = _command(['getprop', 'ro.product.model'])
    android = _command(['getprop', 'ro.build.version.release'])
    def safe_string(value):
        return value.strip()[:100] if isinstance(value, str) and value.strip() else None
    try:
        uptime = round(time.clock_gettime(time.CLOCK_BOOTTIME))
    except (AttributeError, OSError):
        uptime = None
    try:
        disk = shutil.disk_usage(os.path.expanduser('~'))
        storage = {'total_bytes': disk.total, 'used_bytes': disk.used, 'free_bytes': disk.free,
                   'percent': round(disk.used * 100 / disk.total, 1) if disk.total else None}
    except OSError:
        storage = {'total_bytes': None, 'used_bytes': None, 'free_bytes': None, 'percent': None}
    frequencies = []
    for index in range(min(os.cpu_count() or 0, 256)):
        raw = _read_text(f'/sys/devices/system/cpu/cpu{index}/cpufreq/scaling_cur_freq')
        value = _number(raw.strip()) if raw else None
        if value is not None and value > 0:
            frequencies.append(value / 1000)
    percent = _number(battery.get('percentage'))
    if percent is not None and not 0 <= percent <= 100:
        percent = None
    return {
        'ok': True,
        'updated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'host': {'model': _display_device_model(safe_string(model)), 'android': safe_string(android),
                 'architecture': platform.machine() or None, 'uptime_seconds': uptime},
        'battery': {'percent': percent, 'status': safe_string(battery.get('status')),
                    'health': safe_string(battery.get('health')),
                    'temperature_c': _number(battery.get('temperature')),
                    'voltage_mv': _number(battery.get('voltage')),
                    'current_ua': _number(battery.get('current_average'))},
        'memory': _memory_info(),
        'storage': storage,
        'cpu': {'cores': os.cpu_count(), 'frequency_mhz': round(sum(frequencies) / len(frequencies)) if frequencies else None,
                'system_percent': None},
        'wifi': {'rssi': _number(wifi.get('rssi')), 'frequency_mhz': _number(wifi.get('frequency_mhz')),
                 'link_speed_mbps': _number(wifi.get('link_speed_mbps'))},
        'services': {'bot_online': _bot_online(), 'dashboard_online': True},
    }


def cached_host_health():
    global _cached, _cached_at
    # Only one request may perform the relatively slow Android API reads. Other
    # simultaneous requests receive the last sample (or an empty sample) rather
    # than occupying all dashboard workers waiting for the collector lock.
    if not _lock.acquire(blocking=False):
        return _cached if _cached is not None else {'ok': True}
    try:
        now = time.monotonic()
        if _cached is None or now - _cached_at >= _CACHE_SECONDS:
            _cached = collect_host_health()
            _cached_at = time.monotonic()
        return _cached
    finally:
        _lock.release()
