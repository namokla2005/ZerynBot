# -*- coding: utf-8 -*-
"""Watchdog giám sát cloudflared — trước đây tunnel chết thì web tắt im lặng.

Test chạy CHÍNH các hàm trong scripts/watchdog.sh (không phải bản copy), trong một
sandbox with mocked launches, sleeps, ownership bridge and signals. No real tunnel
or foreign process is launched or stopped.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(not BASH, reason="cần bash (Termux/CI Linux)")


def _functions() -> str:
    script = (ROOT / "scripts" / "watchdog.sh").read_text(encoding="utf-8").replace("\r\n", "\n")
    start = script.index("pid_role() {")
    end = script.index("# ─── Đảm bảo duy nhất 1 watchdog chạy")
    return script[start:end]


def _tunnel_vars() -> str:
    """Lấy đúng các biến TUNNEL_* từ script thật (đừng chép tay: đổi tên là test lạc)."""
    script = (ROOT / "scripts" / "watchdog.sh").read_text(encoding="utf-8").replace("\r\n", "\n")
    start = script.index('TUNNEL_PID_FILE="data/cloudflared.pid"')
    end = script.index("STOPALL_FLAG=")
    return script[start:end]


@pytest.fixture()
def sandbox(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "fake-cloudflared"
    # Only command -v sees this sentinel. The launch fake must intercept it.
    fake.write_bytes(b"#!/bin/sh\nexit 97\n")
    fake.chmod(0o755)
    (tmp_path / ".env").write_text("CLOUDFLARED_TOKEN=tok-abc-123\n")
    return tmp_path


def _run(sandbox, body: str) -> subprocess.CompletedProcess:
    script = (
        f'cd "{sandbox.as_posix()}"\n'
        f'export PATH="{sandbox.as_posix()}/bin:$PATH"\n'
        f'export CLOUDFLARED_BIN="{sandbox.as_posix()}/bin/fake-cloudflared"\n'
        'unset CLOUDFLARED_TOKEN\n'
        + _tunnel_vars()
        + "\n"
        + _functions()
        + r'''
# Keep the real shell functions, but never import the live lifecycle module in a
# child interpreter, start a service, or send a signal. Registry = fake identity.
python() {
    [ "$1" = "-c" ] || return 90
    printf '%s:%s\n' "$3" "$4" >> data/bridge.calls
    [ "$4" = tunnel ] || return 91
    [ -f data/owned.identity ] || return 1
    [ "$3" = "$(cat data/owned.identity)" ] || return 1
    case "$2" in
        *main._owned_process_identity*) return 0 ;;
        *main._kill_gracefully*)
            printf '%s:%s:%s\n' "$3" "$4" "$5" >> data/stopped.calls
            rm -f data/owned.identity
            return 0 ;;
        *) return 92 ;;
    esac
}
nohup() {
    [ "$1" = env ] && [ "$2" = "TUNNEL_TOKEN=tok-abc-123" ] &&
    [ "$3" = "$CLOUDFLARED_BIN" ] && [ "$4" = tunnel ] && [ "$5" = run ] || return 93
    # The background shell job terminates immediately; it is not a real service.
    printf '%s\n' "$BASHPID" > data/owned.identity
    printf 'launch\n' >> data/launch.calls
}
sleep() { wait; }
kill() { printf 'FORBIDDEN_SIGNAL\n' >> data/unsafe.calls; return 94; }
'''
        + "\n"
        + body
    )
    assert BASH is not None
    result = subprocess.run([BASH, "-c", script], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
    assert not (sandbox / "data" / "unsafe.calls").exists(), "real signal path attempted"
    return result


# ─── Guard nguồn ─────────────────────────────────────────────────────────────

def test_token_never_goes_through_argv():
    """`ps` đọc được command line của mọi tiến trình; token phải đi qua ENV."""
    src = (ROOT / "scripts" / "watchdog.sh").read_text(encoding="utf-8")
    assert "--token" not in src, "token trên command line là lộ cho mọi app cùng máy"
    assert "TUNNEL_TOKEN=" in src


def test_watchdog_owns_a_tunnel_pid_file():
    src = (ROOT / "scripts" / "watchdog.sh").read_text(encoding="utf-8")
    assert "TUNNEL_PID_FILE" in src
    assert src.count("ensure_tunnel") >= 4, "phải gọi ở khởi động + mỗi vòng health + khi thất bại"


# ─── Hành vi (chạy hàm thật trong bash) ──────────────────────────────────────

@needs_bash
def test_ensure_tunnel_starts_once_and_adopts_its_own_pid(sandbox):
    r = _run(sandbox, """
ensure_tunnel
pid1=$(cat data/cloudflared.pid)
pid_is "$pid1" cloudflared || { echo "KHONG_PHAI_TUNNEL"; exit 3; }
ensure_tunnel                       # lan 2 KHONG duoc spawn them
pid2=$(cat data/cloudflared.pid)
echo "pid1=$pid1 pid2=$pid2"
""")
    assert r.returncode == 0, r.stderr
    assert "pid1=" in r.stdout and "pid2=" in r.stdout
    assert (sandbox / "data" / "launch.calls").read_text().splitlines() == ["launch"]
    pid1 = r.stdout.split("pid1=")[1].split()[0]
    pid2 = r.stdout.split("pid2=")[1].strip()
    assert pid1 == pid2, f"lần gọi thứ hai đã spawn thêm cloudflared: {pid1} -> {pid2}"


@needs_bash
def test_path_binary_is_resolved_before_launch(sandbox):
    r = _run(sandbox, r'''
export PATH="$PWD/bin:$PATH"
export CLOUDFLARED_BIN=fake-cloudflared
nohup() {
    case "$3" in
        /*|?:/*) ;;
        *) echo RELATIVE_BINARY >&2; return 96 ;;
    esac
    [ "${3##*/}" = fake-cloudflared ] || return 97
    printf '%s\n' "$BASHPID" > data/owned.identity
    printf 'launch\n' >> data/launch.calls
}
ensure_tunnel || exit 8
ensure_tunnel || exit 9
''')
    assert r.returncode == 0, r.stderr
    assert (sandbox / "data/launch.calls").read_text().splitlines() == ["launch"]


@needs_bash
def test_foreign_pid_is_not_mistaken_for_the_tunnel(sandbox):
    """Sau reboot, PID trong file có thể là tiến trình khác — phải spawn tunnel mới."""
    r = _run(sandbox, """
foreign=424242                     # synthetic foreign PID, never a live process
printf '%s\n' "$foreign" > data/cloudflared.pid
ensure_tunnel
new=$(cat data/cloudflared.pid)
[ "$new" != "$foreign" ] || { echo "VAN_DUNG_PID_LA"; exit 4; }
pid_is "$new" cloudflared && echo "OK_DA_TAO_TUNNEL"
""")
    assert r.returncode == 0, r.stderr
    assert "OK_DA_TAO_TUNNEL" in r.stdout


@needs_bash
def test_stop_tunnel_kills_only_the_tunnel(sandbox):
    r = _run(sandbox, """
ensure_tunnel
tpid=$(cat data/cloudflared.pid)
stop_tunnel
[ -f data/cloudflared.pid ] && { echo "PID_FILE_CON"; exit 5; }
pid_is "$tpid" cloudflared && { echo "TUNNEL_VAN_SONG"; exit 6; }
echo "DA_DUNG"
""")
    assert r.returncode == 0, r.stderr
    assert "DA_DUNG" in r.stdout
    stopped = (sandbox / "data" / "stopped.calls").read_text().splitlines()
    assert len(stopped) == 1 and stopped[0].endswith(":tunnel:3")
    assert not (sandbox / "data" / "owned.identity").exists()


@needs_bash
def test_stop_tunnel_rejects_foreign_pid(sandbox):
    r = _run(sandbox, '''
printf '424242\\n' > data/cloudflared.pid
stop_tunnel
[ ! -f data/cloudflared.pid ] || exit 7
''')
    assert r.returncode == 0, r.stderr
    assert not (sandbox / "data" / "stopped.calls").exists()
    assert not (sandbox / "data" / "launch.calls").exists()


@needs_bash
def test_missing_token_fails_loudly_instead_of_looping(sandbox):
    (sandbox / ".env").write_text("")           # không có token
    r = _run(sandbox, "ensure_tunnel; echo rc=$?")
    assert "CLOUDFLARED_TOKEN" in r.stdout, r.stdout
    assert "rc=1" in r.stdout, "thiếu token phải trả 1 để caller biết không dựng được"


@needs_bash
def test_token_reader_handles_crlf_and_quotes(sandbox):
    (sandbox / ".env").write_text(
        'OTHER=1\r\nCLOUDFLARED_TOKEN="tok-crlf-999"\r\n'
    )
    r = _run(sandbox, 'v=$(cloudflared_token); echo "[$v]"')
    assert r.returncode == 0, r.stderr
    assert "[tok-crlf-999]" in r.stdout, r.stdout
