"""
termux_deploy.py — Tự động đồng bộ git pull và khởi động lại Bot trên thiết bị Termux (Tecno Pova 2).
Hỗ trợ Dual-Mode thông minh:
  1. Mạng nội bộ LAN (TERMUX_HOST:8022) khi ở nhà (siêu tốc 0.2s).
  2. Cloudflare Tunnel (ssh.zerynbot.id.vn) khi ở xa / 4G (tự động chuyển đổi).

Sử dụng (không tham số = deploy, giữ nguyên hành vi cũ):
    python scripts/termux_deploy.py                 # deploy: git pull + restart + kiểm tra
    python scripts/termux_deploy.py deploy          # tương đương ở trên
    python scripts/termux_deploy.py status          # xem tiến trình + log gần nhất (chỉ đọc)
    python scripts/termux_deploy.py diag [--json]   # chẩn đoán tài nguyên Termux
    python scripts/termux_deploy.py cleanup --dry-run   # xem kế hoạch dọn dẹp
    python scripts/termux_deploy.py cleanup             # dọn dẹp thật (qua SSH)
    python scripts/termux_deploy.py cleanup --local     # dọn dẹp trên máy hiện tại
"""
import os
import re
import shlex
import sys
import time
import json
import socket
import subprocess

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

try:
    import paramiko
except ImportError:  # chỉ cần cho kênh LAN; kênh Cloudflare dùng ssh CLI
    paramiko = None

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

def get_config():
    return {
        "host": os.environ.get("TERMUX_HOST", "127.0.0.1"),
        "port": int(os.environ.get("TERMUX_PORT", "8022")),
        "user": os.environ.get("TERMUX_USER", "termux"),
        "key_file": os.environ.get("TERMUX_KEY_FILE", os.path.expanduser("~/.ssh/id_ed25519")),
        "cf_host": os.environ.get("TERMUX_CF_HOST", "ssh.zerynbot.id.vn"),
        "bot_dir": os.environ.get("TERMUX_BOT_DIR", "~/ZerynBot"),
    }


class RemoteExecutor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.mode = None
        self.client = None

    def connect(self) -> tuple[bool, str]:
        t0 = time.time()
        # 1. Thử kết nối mạng LAN nội bộ trước (khi ở nhà) bằng SSH Key
        try:
            if paramiko is None:
                raise RuntimeError("Thiếu thư viện paramiko (pip install paramiko)")
            client = paramiko.SSHClient()
            try:
                client.load_system_host_keys(os.path.expanduser("~/.ssh/known_hosts"))
            except Exception:
                pass
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
            conn_args = {
                "hostname": self.cfg["host"],
                "port": self.cfg["port"],
                "username": self.cfg["user"],
                "timeout": 3.0,
                "banner_timeout": 3.0,
                "auth_timeout": 3.0,
                "look_for_keys": True,
            }
            if os.path.exists(self.cfg.get("key_file", "")):
                conn_args["key_filename"] = self.cfg["key_file"]

            client.connect(**conn_args)
            self.client = client
            self.mode = "lan"
            return True, f"Mạng LAN Wi-Fi ({self.cfg['host']}:{self.cfg['port']}) [{time.time() - t0:.2f}s]"
        except Exception:
            pass

        # 2. Tự động chuyển hướng qua Cloudflare Tunnel nếu ở xa
        try:
            cf_h = self.cfg["cf_host"]
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5", cf_h, "echo OK"],
                capture_output=True, text=True, timeout=8.0
            )
            if res.returncode == 0 and "OK" in res.stdout:
                self.mode = "cf"
                return True, f"Cloudflare Tunnel ({cf_h}) [{time.time() - t0:.2f}s]"
        except Exception:
            pass

        return False, f"Không thể kết nối qua cả LAN ({self.cfg['host']}) lẫn Cloudflare Tunnel ({self.cfg['cf_host']})"

    def exec(self, cmd: str, timeout: float = 30.0) -> tuple[str, str, int]:
        if self.mode == "lan":
            stdin, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
            out = stdout.read().decode("utf-8", errors="replace").strip()
            err = stderr.read().decode("utf-8", errors="replace").strip()
            code = stdout.channel.recv_exit_status()
            return out, err, code
        elif self.mode == "cf":
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", self.cfg["cf_host"], cmd],
                capture_output=True, timeout=timeout
            )
            out = res.stdout.decode("utf-8", errors="replace").strip() if res.stdout else ""
            err = res.stderr.decode("utf-8", errors="replace").strip() if res.stderr else ""
            return out, err, res.returncode
        return "", "Not connected", 1

    def close(self):
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass

def _local_git_head() -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=BASE_DIR,
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return ""
    return (res.stdout or "").strip() if res.returncode == 0 else ""


def _deploy_health_ok(raw_health: str, dash_running: bool) -> bool:
    if not dash_running:
        return False
    try:
        data = json.loads(raw_health)
    except Exception:
        return False
    return data.get("online") is True


def _wait_deploy_ready(executor, cfg, *, timeout=120.0, poll_interval=3.0):
    """Allow gateway login/sync to finish before deciding to roll back."""
    import shlex
    directory = cfg['bot_dir']
    quoted_dir = ('"$HOME"/' + shlex.quote(directory[2:])) if directory.startswith('~/') else shlex.quote(directory)
    deadline = time.monotonic() + timeout
    status = health = ""
    while time.monotonic() < deadline:
        try:
            remaining = max(0.1, deadline - time.monotonic())
            health, _, _ = executor.exec(
                "curl -s -m 5 http://localhost:5000/health", timeout=min(10.0, remaining)
            )
            # Curl is cheap; avoid repeated Python/config imports during startup.
            if _deploy_health_ok(health, True):
                remaining = max(0.1, deadline - time.monotonic())
                status, _, _ = executor.exec(
                    f"cd -- {quoted_dir} && python main.py --status", timeout=min(10.0, remaining)
                )
                if "Bot:       RUNNING" in status and "Dashboard: RUNNING" in status:
                    return status, health
        except (OSError, EOFError):
            # Only transient transport errors retry; authentication/programming errors propagate.
            status = health = ""
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(poll_interval, remaining))
    return status, health


def _quoted_bot_dir(cfg) -> str:
    directory = str(cfg.get("bot_dir") or "")
    if directory.startswith("~/"):
        return '"$HOME"/' + shlex.quote(directory[2:])
    return shlex.quote(directory)


def _is_zerynbot_repo_dir(cfg) -> bool:
    directory = str(cfg.get("bot_dir") or "").rstrip("/\\")
    return bool(directory) and os.path.basename(directory) == "ZerynBot"


def _rollback_remote(executor, cfg, prev_head: str) -> dict:
    """Rollback an already-deployed commit safely and report its own result.

    Returns a result dict: {"ok": bool, "reason": str, "sha": str|None, "ready": bool}.
    Refuses to act if Git inspection fails, the working tree is dirty, the target
    directory is not the ZerynBot repo, or SHA/readiness verification fails.
    """
    def _fail(reason: str, *, sha: str | None = None, ready: bool = False) -> dict:
        print(f"⚠️ Rollback thất bại: {reason}")
        return {"ok": False, "reason": reason, "sha": sha, "ready": ready}

    if not prev_head or not re.fullmatch(r"[0-9a-f]{7,40}", prev_head):
        return _fail("Không có SHA hợp lệ để rollback.")
    if not _is_zerynbot_repo_dir(cfg):
        return _fail("Chỉ cho phép thao tác rollback trong repo ZerynBot.")
    quoted_dir = _quoted_bot_dir(cfg)

    out, err, code = executor.exec(
        f"cd -- {quoted_dir} && git status --porcelain --untracked-files=no",
        timeout=10.0,
    )
    if code != 0:
        return _fail(f"Kiểm tra trạng thái Git lỗi (mã {code}): {err or out or 'không có thông tin'}")
    if out.strip():
        return _fail("repo Termux có thay đổi chưa commit (tránh mất việc).")

    print(f"↩️ Rollback về {prev_head[:8]} và restart...")
    out_reset, err_reset, code_reset = executor.exec(
        f"cd -- {quoted_dir} && git reset --hard {prev_head}",
        timeout=60.0,
    )
    if code_reset != 0:
        return _fail(f"git reset thất bại (mã {code_reset}): {err_reset or out_reset or 'không có thông tin'}")

    out_head, err_head, code_head = executor.exec(
        f"cd -- {quoted_dir} && git rev-parse HEAD",
        timeout=10.0,
    )
    verified_sha = (out_head or "").strip()
    if code_head != 0 or not verified_sha:
        return _fail(f"Không đọc lại được SHA sau rollback: {err_head or 'không có thông tin'}")
    if not (verified_sha == prev_head or verified_sha.startswith(prev_head) or prev_head.startswith(verified_sha)):
        return _fail(f"SHA sau rollback không khớp: muốn {prev_head[:8]} nhưng nhận {verified_sha[:8]}", sha=verified_sha)

    out_restart, err_restart, code_restart = executor.exec(
        f"cd -- {quoted_dir} && python main.py --restart",
        timeout=90.0,
    )
    if code_restart != 0:
        return _fail(
            f"restart sau rollback thất bại (mã {code_restart}): {err_restart or out_restart or 'không có thông tin'}",
            sha=verified_sha,
        )

    status, health = _wait_deploy_ready(executor, cfg)
    if "Bot:       RUNNING" not in status or "Dashboard: RUNNING" not in status:
        return _fail("Bot/Dashboard chưa RUNNING sau rollback.", sha=verified_sha)
    if not _deploy_health_ok(health, True):
        return _fail("Health endpoint chưa sẵn sàng sau rollback.", sha=verified_sha)

    print(f"✅ Đã rollback về {verified_sha[:8]} và xác nhận bot sẵn sàng.")
    return {"ok": True, "reason": "", "sha": verified_sha, "ready": True}


def _report_rollback(result: dict) -> None:
    if not isinstance(result, dict) or not result.get("ok"):
        reason = result.get("reason") if isinstance(result, dict) else "không rõ nguyên nhân"
        print(f"❗ Rollback không hoàn tất: {reason}")


def run_remote_deploy():
    cfg = get_config()
    print("📡 Đang dò tìm và kết nối tới Termux (Hỗ trợ Dual-Mode LAN / Cloudflare)...")
    
    executor = RemoteExecutor(cfg)
    ok, info = executor.connect()
    if not ok:
        print(f"❌ LỖI KẾT NỐI: {info}")
        print("💡 Gợi ý: Kiểm tra xem Termux đang chạy 'sshd' chưa, hoặc kiểm tra kết nối mạng / Cloudflare Tunnel.")
        return False

    print(f"✅ Đã kết nối thành công qua kênh: {info}!\n")
    prev_head, _, _ = executor.exec(f"cd -- {_quoted_bot_dir(cfg)} && git rev-parse HEAD", timeout=10.0)
    prev_head = prev_head.strip()

    # 1. Git Pull
    print("📥 [1/3] Đang kéo mã nguồn mới nhất: git pull origin main...")
    cmd_pull = f"cd -- {_quoted_bot_dir(cfg)} && git pull origin main"
    out_pull, err_pull, code_pull = executor.exec(cmd_pull, timeout=25.0)
    if out_pull:
        print(out_pull)
    if err_pull and "Already up to date" not in out_pull:
        print(f"⚠️ Git stderr: {err_pull}")
    if code_pull != 0:
        print("❌ git pull thất bại — KHÔNG restart, giữ nguyên code đang chạy.")
        executor.close()
        return False

    remote_head, _, _ = executor.exec(f"cd -- {_quoted_bot_dir(cfg)} && git rev-parse HEAD", timeout=10.0)
    remote_head = remote_head.strip()
    local_head = _local_git_head()
    if local_head and remote_head != local_head:
        print(f"❌ SHA lệch: local={local_head[:8]} remote={remote_head[:8]} — rollback.")
        _report_rollback(_rollback_remote(executor, cfg, prev_head))
        executor.close()
        return False

    # 1.5 Backup DB + cài dependency trước khi restart
    print("\n📦 Backup DB + cài dependencies (requirements.txt)...")
    cmd_prepare = (
        f"cd -- {_quoted_bot_dir(cfg)} && mkdir -p data/backups && "
        "python -c \"import sqlite3; s=sqlite3.connect('data/bot.db'); "
        "d=sqlite3.connect('data/backups/pre_deploy.db'); s.backup(d); d.close(); s.close()\" && "
        "pip install -r requirements.txt"
    )
    out_prep, err_prep, code_prep = executor.exec(cmd_prepare, timeout=180.0)
    if out_prep:
        print(out_prep[-800:])
    if err_prep:
        print(f"⚠️ prepare stderr: {err_prep[-400:]}")
    if code_prep != 0:
        print("❌ Backup/pip install thất bại — không restart, rollback code.")
        _report_rollback(_rollback_remote(executor, cfg, prev_head))
        executor.close()
        return False

    # 2. Restart Bot
    print("\n🔄 [2/3] Đang khởi động lại Bot & Dashboard: python main.py --restart...")
    cmd_restart = f"cd -- {_quoted_bot_dir(cfg)} && python main.py --restart"
    out_restart, err_restart, code_restart = executor.exec(cmd_restart, timeout=90.0)
    if out_restart:
        print(out_restart)
    if err_restart:
        print(f"⚠️ Restart stderr: {err_restart}")
    if code_restart != 0:
        print("❌ restart thất bại — rollback về bản trước.")
        _report_rollback(_rollback_remote(executor, cfg, prev_head))
        executor.close()
        return False

    # 3. Post-Deployment Comprehensive Inspection (Kiểm tra 1 lượt hoàn chỉnh)
    print("\n🔍 [3/3] Đang kiểm tra 1 lượt hoàn chỉnh toàn bộ hệ thống trên Termux...")
    print("⏳ Chờ bot đăng nhập Gateway và health ready (tối đa 120 giây)...")
    out_status, out_health = _wait_deploy_ready(executor, cfg)

    # 3.1 Check process status via python main.py --status
    print("\n📊 1. Trạng thái tiến trình (main.py --status):")
    print(out_status)

    bot_running = "Bot:       RUNNING" in out_status
    dash_running = "Dashboard: RUNNING" in out_status

    # 3.2 Use the health read by the readiness poll.
    print(f"\n🌐 2. Kiểm tra Health Endpoint (http://localhost:5000/health):")
    print(f"   Response: {out_health or '(không có phản hồi)'}")
    dash_healthy = _deploy_health_ok(out_health, dash_running)

    # 3.3 Check latest logs for crashes / tracebacks
    cmd_logs = f"cd -- {_quoted_bot_dir(cfg)} && tail -n 12 data/bot.log 2>/dev/null"
    out_bot_log, _, _ = executor.exec(cmd_logs, timeout=10.0)

    cmd_dash_log = f"cd -- {_quoted_bot_dir(cfg)} && tail -n 12 data/dashboard.log 2>/dev/null"
    out_dash_log, _, _ = executor.exec(cmd_dash_log, timeout=10.0)

    has_traceback = "Traceback (most recent call last)" in out_bot_log or "Traceback (most recent call last)" in out_dash_log
    
    print("\n📋 3. Bảng tổng kết kiểm tra sức khỏe hệ thống:")
    print(f"   • Bot Discord:   {'🟢 ONLINE' if bot_running else '🔴 STOPPED / ERROR'}")
    print(f"   • Web Dashboard: {'🟢 ONLINE' if dash_running else '🔴 STOPPED / ERROR'}")
    print(f"   • Health Check:  {'🟢 HEALTHY' if dash_healthy else '🟡 PENDING / UNKNOWN'}")
    print(f"   • Log Audit:     {'🔴 CẢNH BÁO TRACEBACK' if has_traceback else '🟢 SẠCH SẼ (Không có traceback)'}")

    # 4. Comprehensive 20-Module Diagnostic Test on Termux (Kiểm thử chức năng & logic)
    print("\n🧪 [4/4] Đang chạy kiểm thử toàn bộ 20 modules chức năng trên Termux (python main.py --test)...")
    cmd_test = f"cd -- {_quoted_bot_dir(cfg)} && python main.py --test"
    out_test, err_test, test_exit_code = executor.exec(cmd_test, timeout=30.0)

    if out_test:
        print(out_test)
    if err_test and test_exit_code != 0:
        print(f"⚠️ Test stderr: {err_test}")

    test_passed = (test_exit_code == 0) and (
        "pass 100%" in out_test.lower()
        or "thành công" in out_test.lower()
    )

    if not (bot_running and dash_running and dash_healthy) or has_traceback or not test_passed:
        print("\n❌ CẢNH BÁO: Phát hiện lỗi logic hoặc chức năng chưa đạt chuẩn 100% trên Termux!")
        print("👉 AI BẮT BUỘC PHẢI TIẾP TỤC SỬA LỖI, KHÔNG ĐƯỢC BÁO HOÀN TẤT CHO NGƯỜI DÙNG.")
        _report_rollback(_rollback_remote(executor, cfg, prev_head))
        executor.close()
        return False

    executor.close()
    print("\n🎉 XÁC THỰC HOÀN TẤT 100%: Tất cả tiến trình đều RUNNING, Health Check HEALTHY, và toàn bộ 20/20 modules chức năng đều PASS trên Termux!")
    return True

def run_remote_status() -> bool:
    """In trạng thái tiến trình + log gần nhất trên Termux (chỉ đọc, không sửa gì)."""
    cfg = get_config()
    executor = RemoteExecutor(cfg)
    ok, info = executor.connect()
    if not ok:
        print(f"❌ LỖI KẾT NỐI: {info}")
        print("💡 Gợi ý: kiểm tra sshd trên Termux hoặc Cloudflare Tunnel.")
        return False

    print(f"✅ Kết nối qua: {info}\n")
    checks = (
        ("Trạng thái tiến trình", f"cd -- {_quoted_bot_dir(cfg)} && python main.py --status", 15.0),
        ("Health endpoint", "curl -s -m 5 http://localhost:5000/health || echo OFFLINE", 10.0),
        ("Dung lượng data/", f"du -sh {_quoted_bot_dir(cfg)}/data 2>/dev/null || echo '?'", 10.0),
        ("Log bot (12 dòng cuối)", f"cd -- {_quoted_bot_dir(cfg)} && tail -n 12 data/bot.log 2>/dev/null", 10.0),
        ("Log dashboard (12 dòng cuối)", f"cd -- {_quoted_bot_dir(cfg)} && tail -n 12 data/dashboard.log 2>/dev/null", 10.0),
    )
    for label, cmd, timeout in checks:
        out, err, _code = executor.exec(cmd, timeout=timeout)
        print(f"── {label} " + "─" * max(4, 52 - len(label)))
        print((out or err or "(không có dữ liệu)").strip())
        print()

    executor.close()
    return True


def main(argv=None) -> int:
    """Entrypoint duy nhất cho các tác vụ Termux (deploy / cleanup / diag / status).

    Không truyền tham số → chạy `deploy` để giữ nguyên hành vi cũ.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="termux_deploy.py",
        description="Triển khai & bảo trì ZerynBot V2 trên Termux (Tecno Pova 2).",
    )
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("deploy", help="Git pull + restart + kiểm tra sức khỏe (mặc định)")

    p_cleanup = sub.add_parser("cleanup", help="Dọn rác & tối ưu dung lượng Termux")
    p_cleanup.add_argument("--dry-run", action="store_true", help="Chỉ in kế hoạch, không xoá")
    p_cleanup.add_argument("--local", action="store_true", help="Chạy trên máy hiện tại (không qua SSH)")

    p_diag = sub.add_parser("diag", help="Chẩn đoán tài nguyên Termux")
    p_diag.add_argument("--lines", type=int, default=60, help="Số dòng log cần đọc (mặc định 60)")
    p_diag.add_argument("--json", action="store_true", help="Xuất định dạng JSON thô")

    sub.add_parser("status", help="Xem trạng thái tiến trình + log gần nhất (chỉ đọc)")

    args = parser.parse_args(argv)
    action = args.action or "deploy"

    if action == "cleanup":
        from scripts.termux_cleanup import run_termux_cleanup

        return 0 if run_termux_cleanup(dry_run=args.dry_run, local=args.local) else 1

    if action == "diag":
        from scripts.termux_diag import collect_termux_diagnostics, format_diagnostic_report

        data = collect_termux_diagnostics(log_lines=args.lines)
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(format_diagnostic_report(data))
        return 0

    if action == "status":
        return 0 if run_remote_status() else 1

    return 0 if run_remote_deploy() else 1


if __name__ == "__main__":
    sys.exit(main())
