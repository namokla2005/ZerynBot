"""
conn.py — Tầng kết nối SQLite dùng chung cho cả package `database`.

Đây là NƠI DUY NHẤT giữ `DB_PATH`. Mọi module con import `_connect_sync` /
`_connect_async` / `get_db_path` từ đây, nên test (và CLI) chỉ cần gọi
`database.set_db_path(...)` một lần là toàn bộ package dùng DB mới — không thể
xảy ra chuyện module con giữ bản sao DB_PATH rồi ghi nhầm vào DB production.
"""

import os
import sqlite3  # Core SQLite engine
import logging
import sys
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Dict, Optional

import aiosqlite

logger = logging.getLogger("ZerynBot.Database")

# ─── Path setup ────────────────────────────────────────────────────────────────
# conn.py nằm ở v2/database/conn.py → BASE_DIR phải là v2/ (2 cấp dirname)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH  = os.path.join(BASE_DIR, "data", "bot.db")

# ─── PRAGMA tuning cho thiết bị RAM thấp (Tecno Pova 2 — 6GB) ───────────────────
# Các PRAGMA dưới đây là PER-CONNECTION (SQLite không lưu vào file DB), nên mọi
# kết nối đều phải đi qua helper bên dưới mới có hiệu lực. Package có ~190 chỗ
# mở kết nối → tập trung về 2 helper thay vì gọi sqlite/aiosqlite trực tiếp.
DB_CACHE_SIZE_KB = -8000            # ≈ 8MB page cache (mặc định SQLite chỉ ~2MB)
DB_MMAP_BYTES = 64 * 1024 * 1024    # 64MB memory-map (virtual, không chiếm RAM thật)
DB_BUSY_TIMEOUT_MS = 15000
# PRAGMA foreign_keys cũng là PER-CONNECTION và MẶC ĐỊNH = OFF. Schema khai báo
# FOREIGN KEY ở 4 bảng (music_playlist_tracks, ticket_buttons, reaction_roles_items,
# reaction_roles) nhưng nếu không bật thì đó chỉ là trang trí: xóa playlist/panel
# sẽ để lại hàng đợi mồ côi vĩnh viễn.
VACUUM_FREELIST_THRESHOLD = 0.15    # chỉ VACUUM khi >= 15% page là rác

_DB_PRAGMA_SCRIPT = (
    "PRAGMA foreign_keys=ON;"
    "PRAGMA synchronous=NORMAL;"
    f"PRAGMA cache_size={DB_CACHE_SIZE_KB};"
    "PRAGMA temp_store=MEMORY;"
    f"PRAGMA mmap_size={DB_MMAP_BYTES};"
)

def get_db_path() -> str:
    """Trả về đường dẫn file DB hiện hành.

    LUÔN đọc qua hàm này ở mọi nơi mở kết nối: sau khi tách `database.py`
    thành package, biến `DB_PATH` chỉ còn tồn tại ở MỘT chỗ (module gốc) nên
    test/bot không thể vô tình trỏ sang DB thật chỉ vì module con giữ bản sao.
    """
    return DB_PATH

def set_db_path(path: str) -> None:
    """Đổi file DB cho toàn bộ package (test, CLI, multi-DB).

    Đây là API DUY NHẤT nên dùng. Ngoài việc đổi `conn.DB_PATH`, hàm còn đồng
    bộ thuộc tính `database.DB_PATH` (nếu package đã import) để code cũ đọc
    `database.DB_PATH` vẫn thấy giá trị đúng — tránh hai nguồn sự thật.
    """
    global DB_PATH
    DB_PATH = str(path)
    pkg = sys.modules.get(__package__ or "database")
    if pkg is not None:
        setattr(pkg, "DB_PATH", DB_PATH)

def _row_to_dict(row: sqlite3.Row) -> Dict:
    return dict(row)

class _ClosingConnection(sqlite3.Connection):
    """Kết nối TỰ ĐÓNG khi khối `with` kết thúc.

    `sqlite3.Connection.__exit__` chỉ commit/rollback — nó KHÔNG close. Toàn bộ ~83 chỗ
    `with _connect_sync() as db:` trong package này vì thế phó mặc file descriptor cho
    GC: trên Termux (bot 24/7 + 4 thread Waitress phục vụ dashboard) số fd mở là không
    xác định, và khi chạm trần thì lỗi đến dạng "too many open files" ở một nơi random,
    cực khó truy nguyên.
    """

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            try:
                self.close()
            except Exception:
                pass


def _connect_sync(timeout: Optional[float] = None):
    """Mở kết nối SQLite (sync) đã áp PRAGMA tối ưu.

    `timeout` là nguồn duy nhất quyết định busy_timeout (SQLite tự đặt
    busy_timeout = timeout * 1000 khi connect); mặc định lấy DB_BUSY_TIMEOUT_MS
    để caller truyền thời gian chờ riêng không bị PRAGMA cố định ghi đè.

    DB_PATH được đọc tại thời điểm gọi (không cache) để giữ nguyên khả năng
    monkeypatch database.DB_PATH trong test. Trả về `_ClosingConnection`: dùng trong
    `with` thì đóng fd ngay, gọi thô (tester.py) thì vẫn là connection bình thường.
    """
    if timeout is None:
        timeout = DB_BUSY_TIMEOUT_MS / 1000.0
    conn = sqlite3.connect(get_db_path(), timeout=timeout, factory=_ClosingConnection)
    try:
        conn.executescript(_DB_PRAGMA_SCRIPT)
    except Exception:
        pass
    return conn

@asynccontextmanager
async def _connect_async(timeout: Optional[float] = None):
    """Async context manager mở aiosqlite connection + áp PRAGMA tối ưu.

    Dùng executescript để chỉ tốn 1 lần chuyển thread của aiosqlite thay vì 5.
    `timeout` có cùng semantics với _connect_sync.
    """
    if timeout is None:
        timeout = DB_BUSY_TIMEOUT_MS / 1000.0
    async with aiosqlite.connect(get_db_path(), timeout=timeout) as db:
        try:
            await db.executescript(_DB_PRAGMA_SCRIPT)
        except Exception:
            pass
        yield db

@contextmanager
def get_db_connection():
    """Context manager mở và đóng tường minh kết nối SQLite, an toàn 100% không rò rỉ file descriptors."""
    conn = None
    try:
        conn = _connect_sync()   # helper đã set busy_timeout/synchronous/cache_size...
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
