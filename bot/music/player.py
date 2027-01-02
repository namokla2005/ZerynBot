"""
player.py — `Track` và `MusicPlayer`: vòng đời phát nhạc của MỘT guild.

Tách từ `bot/cogs/music.py` (Giai đoạn 3.1). Đây là phần "nóng" nhất của cog
nhạc: auto-recovery 403, preload, inactivity auto-leave, autoplay, resume sau
khi voice reconnect. Code được DI CHUYỂN NGUYÊN VẸN, không sửa logic.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import random
import re
import time
from collections import deque

import discord

from cache import cache
from database import async_get_guild_settings, async_increment_stat
from i18n import tr
import taskbag

try:
    from emojis import e, embed_title, partial
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, embed_title, partial

from .config import (
    AUDIO_FRAME_SECONDS,
    FFMPEG_OPTS_COPY,
    FFMPEG_OPTS_ENCODE,
    FAST_FAIL_LIMIT,
    FAST_FAIL_SECONDS,
    INACTIVITY_TIMEOUT,
    MAX_PLAYERS,
    STALL_CHECK_SECONDS,
    STALL_CLEANUP_TIMEOUT_SECONDS,
    STALL_TIMEOUT_SECONDS,
    SKIP_CALLBACK_TIMEOUT_SECONDS,
    _lower_process_priority,
    get_ffmpeg_before,
    load_opus_library,
)
from .embeds import _format_queue_duration, _make_np_embed
from .extractor import (
    _compact_song_info,
    _extract_stream_expire,
    _find_related_track_sync,
    _fmt_duration,
    _get_best_thumbnail,
    _get_stream_acodec,
    _get_stream_url,
    clean_youtube_query,
    extract_info,
)
from .views import MusicControlView

log = logging.getLogger("BotV2.Music")

HISTORY_LIMIT = 20
VOLUME_REAPPLY_DEBOUNCE_SECONDS = 0.25
EMBED_UPDATE_DEBOUNCE_SECONDS = 0.35
PROGRESS_REFRESH_SECONDS = 15.0


_music_state_pending = {}
_music_state_workers = {}


def persist_music_state(guild_id, *, loop_mode=0, autoplay=False, shuffle=False):
    """Serialize background writes per guild in the order they were requested."""
    if guild_id is None:
        return
    guild_key = str(guild_id)
    fields = {
        "music_loop_mode": int(loop_mode or 0) % 3,
        "music_autoplay": int(bool(autoplay)),
        "music_shuffle": int(bool(shuffle)),
    }
    pending = _music_state_pending.get(guild_key)
    worker = _music_state_workers.get(guild_key)
    if pending is not None and worker is not None and not worker.done():
        pending.append(fields)
        return
    pending = deque([fields])
    _music_state_pending[guild_key] = pending

    async def _write():
        try:
            import database
            while pending:
                next_fields = pending.popleft()
                try:
                    write_task = asyncio.get_running_loop().run_in_executor(
                        None, functools.partial(database.upsert_guild, guild_key, **next_fields)
                    )
                    # Cancelling to_thread does not stop its thread. Wait for the
                    # actual write before allowing the next snapshot to commit.
                    while True:
                        try:
                            await asyncio.shield(write_task)
                            break
                        except asyncio.CancelledError:
                            if write_task.cancelled():
                                raise
                            continue
                except Exception as exc:
                    log.warning("[Music] persist_music_state failed guild=%s: %s", guild_key, exc)
        finally:
            if _music_state_pending.get(guild_key) is pending:
                del _music_state_pending[guild_key]

    try:
        worker = taskbag.spawn(_write())
        if worker is None:
            del _music_state_pending[guild_key]
            return
        _music_state_workers[guild_key] = worker

        def _cleanup(completed):
            if _music_state_workers.get(guild_key) is completed:
                _music_state_workers.pop(guild_key, None)
                if _music_state_pending.get(guild_key) is pending:
                    _music_state_pending.pop(guild_key, None)

        worker.add_done_callback(_cleanup)
    except Exception as exc:
        _music_state_pending.pop(guild_key, None)
        _music_state_workers.pop(guild_key, None)
        log.debug("[Music] persist_music_state spawn failed guild=%s: %s", guild_key, exc)


class Track:
    __slots__ = ("duration", "requester", "stream_expire", "stream_url", "thumbnail", "title", "uploader", "url", "is_opus", "recovery_attempts", "is_live", "is_direct_stream")

    def __init__(self, info: dict, requester: discord.Member | None = None):
        self.title         = info.get("title", "Unknown")
        self.url           = info.get("webpage_url") or info.get("url", "")
        # stream_url chỉ được nạp nếu đã trích xuất stream audio thực sự (từ _compact_song_info hoặc formats)
        stream_url = info.get("stream_url")
        if not stream_url and info.get("formats"):
            stream_url = _get_stream_url(info)
        if stream_url and any(domain in stream_url.lower() for domain in ("youtube.com", "youtu.be", "soundcloud.com", "spotify.com")):
            stream_url = None
        self.stream_url    = stream_url
        self.stream_expire = _extract_stream_expire(self.stream_url, info)
        self.duration      = info.get("duration")
        self.uploader      = info.get("uploader") or info.get("channel") or "—"
        self.thumbnail     = info.get("thumbnail") or _get_best_thumbnail(info)
        self.requester     = requester
        # Xác định opus chính xác theo acodec (fallback heuristic nếu không tìm thấy format)
        self.is_opus       = bool(info.get("is_opus")) if "is_opus" in info else (_get_stream_acodec(info, self.stream_url) == "opus")
        self.recovery_attempts = 0
        self.is_direct_stream = False
        self.is_live       = bool(
            info.get("is_live")
            or info.get("live_status") == "is_live"
            or (self.duration is not None and self.duration <= 0)
        )


    def _apply_resolved_info(self, info: dict):
        """Hydrate deferred metadata without replacing this listening/request object."""
        if self.is_direct_stream:
            return  # Direct radio owns its label/live state and stream URL.
        self.stream_url = info.get("stream_url") or _get_stream_url(info)
        self.stream_expire = _extract_stream_expire(self.stream_url, info)
        self.is_opus = bool(info["is_opus"]) if "is_opus" in info else (_get_stream_acodec(info, self.stream_url) == "opus")
        self.title = info.get("title") or self.title
        self.url = info.get("webpage_url") or self.url
        if info.get("duration") is not None:
            self.duration = info["duration"]
        self.uploader = info.get("uploader") or info.get("channel") or self.uploader
        self.thumbnail = info.get("thumbnail") or _get_best_thumbnail(info) or self.thumbnail
        if info.get("is_live") is not None:
            self.is_live = bool(info["is_live"])
        elif info.get("live_status") is not None:
            self.is_live = info["live_status"] == "is_live"
        elif info.get("duration") is not None:
            self.is_live = info["duration"] <= 0

    @property
    def is_stream_expired(self) -> bool:
        return self.stream_url is None or time.time() > self.stream_expire

    @property
    def duration_str(self) -> str:
        return _fmt_duration(self.duration)

    @property
    def requester_mention(self) -> str:
        return self.requester.mention if self.requester else "Không rõ"

class MusicPlayer:
    def __init__(self, guild: discord.Guild, text_channel, vc: discord.VoiceClient, cog=None):
        self.guild         = guild
        self.text_channel  = text_channel
        self.vc            = vc
        self.cog           = cog
        self._manual_stopped = False
        self._loop = (
            getattr(getattr(cog, "bot", None), "loop", None)
            or getattr(getattr(guild, "_state", None), "loop", None)
            or asyncio.get_running_loop()
        )
        self.loop          = self._loop
        self.queue         : list[Track] = []
        self.current       : Track | None = None
        self.loop_mode     = 0   # 0=off  1=loop-one  2=loop-all
        self.autoplay      = False # Autoplay: tự động tìm và phát bài tương tự khi hết hàng chờ
        self.shuffle_mode  = False # Trộn bài: chèn ngẫu nhiên các bài mới vào hàng chờ
        self._played_history : list[str] = [] # Lưu các bài đã phát để không bị lặp lại trong Autoplay
        self._played_history_set : set[str] = set()
        self.history       : list[Track] = [] # Lịch sử bài đã rời đi (cho nút ⏮), tối đa HISTORY_LIMIT
        self._suppress_history_push : bool = False
        self._volume_reapply_pending : bool = False
        self._volume_reapply_task : asyncio.Task | None = None
        self._embed_update_pending : bool = False
        self._embed_update_task : asyncio.Task | None = None
        self._progress_task : asyncio.Task | None = None
        self.volume        = 1.0 # 100%
        self._consecutive_errors = 0
        self.now_playing_msg : discord.Message | None = None
        self.start_time    : float = 0.0
        self.pause_start   : float = 0.0
        self.total_paused_time : float = 0.0
        self._skipped      : bool = False
        self._skip_drain   = None   # Future của _drain_pending_skip (giu strong reference)
        self._end_drain    = None   # Future của _drain_pending_end
        self._pending_end  = None   # (error, elapsed, track, source, play_seq) blocked by recovery
        self._next_occurrence = None  # new admission/queue entry/loop, consumed before _play awaits
        self._counted_occurrence = None  # (track, occurrence_token) accepted by vc.play
        self._play_seq     : int = 0  # tăng mỗi lần có bài mới; recovery cũ phải bỏ
        self._recovering   : bool = False
        self._last_recovery_time : float = 0.0
        self._preload_task : asyncio.Task | None = None
        self._preload_target : Track | None = None
        self._preload_workers : set[asyncio.Task] = set()
        self._stop_task : asyncio.Task | None = None
        self._is_stopping = False
        self._skip_guard = None  # Task/Future chờ after-callback sau khi skip
        self._playlist_load_seq : int = 0  # tăng khi clear để hủy loader playlist cũ
        self._using_opus_copy = False
        self._audio_clock_bound = False
        self._inactivity_task : asyncio.Task | None = None
        self._watchdog_task : asyncio.Task | None = None
        self._play_lock    = asyncio.Lock()
        self._stop_lock    = asyncio.Lock()
        self._cleanup_done : bool = False
        self._is_reconnecting : bool = False
        self._resume_owner : asyncio.Task | None = None
        # ── Đồng hồ audio THỰC (đếm frame discord.py đọc được) + chống zombie callback ──
        # `get_elapsed()` suy ra từ time.time() nên nó vẫn tăng đều khi FFmpeg kẹt — vô
        # dụng để phát hiện treo stream. `self._audio_frames` chỉ tăng khi source.read()
        # thực sự trả về data, nên nó đứng yên đúng lúc stream chết.
        self._active_source = None
        self._audio_frames : int = 0
        self._audio_base   : float = 0.0
        self._last_data_mono : float = 0.0
        self._fast_fails : int = 0

    def set_reconnecting(self, status: bool):
        """Cập nhật trạng thái reconnecting an toàn và xóa cờ recovery nếu tắt."""
        self._is_reconnecting = bool(status)
        if not status:
            self._recovering = False

    def _get_loop(self):
        """Lấy event loop an toàn tại thời điểm gọi từ thread con để tránh RuntimeError."""
        bot = getattr(self.cog, "bot", None)
        if bot and getattr(bot, "loop", None) and not bot.loop.is_closed():
            return bot.loop
        guild_loop = getattr(getattr(self.guild, "_state", None), "loop", None)
        if guild_loop and not guild_loop.is_closed():
            return guild_loop
        if hasattr(self, "_loop") and self._loop and not self._loop.is_closed():
            return self._loop
        if hasattr(self, "loop") and self.loop and not self.loop.is_closed():
            return self.loop
        return None

    def _record_played(self, title: str):
        """Ghi nhận bài đã phát vào history và set hỗ trợ O(1) tra cứu."""
        if not title:
            return
        self._played_history.append(title)
        self._played_history_set.add(title.lower().strip())
        if len(self._played_history) > 30:
            removed = self._played_history.pop(0)
            self._played_history_set.discard(removed.lower().strip())

    async def gs(self) -> dict | None:
        """Guild settings cua player — nguon ngon ngu duyet cho moi thong diep tu day."""
        try:
            return await async_get_guild_settings(str(self.guild.id))
        except Exception:
            return None

    def get_elapsed(self) -> int:
        if not self.current or self.start_time <= 0:
            return 0
        if self.vc and self.vc.is_paused() and self.pause_start > 0:
            return max(0, int(self.pause_start - self.start_time - self.total_paused_time))
        return max(0, int(time.time() - self.start_time - self.total_paused_time))

    def get_audio_position(self) -> int:
        """Vị trí tai-nghe-thấy, tính từ số frame audio đã đọc thật (không phải đồng hồ tường)."""
        if not self._audio_clock_bound:
            return self.get_elapsed()
        return int(self._audio_base + self._audio_frames * AUDIO_FRAME_SECONDS)

    def _bind_audio_clock(self, source, start_offset: int = 0):
        """Bọc `source.read()` để đếm frame + ghi timestamp lần cuối có dữ liệu.

        Gán `read` lên INSTANCE (discord.py gọi `self.source.read()` không tham số) nên
        KHÔNG proxy hoá source: `isinstance(vc.source, PCMVolumeTransformer)`, `.volume`,
        `.data_type`, `.cleanup()` giữ nguyên như cũ.
        """
        self._audio_frames = 0
        self._audio_base = float(max(0, start_offset))
        self._last_data_mono = time.monotonic()
        self._active_source = source
        self._audio_clock_bound = True
        inner_read = source.read
        started_mono = time.monotonic()

        def read_with_clock(*args):
            data = inner_read(*args)
            if data and self._active_source is source:
                first_frame = self._audio_frames == 0
                # Cộng dồn từ audio thread, đọc từ event loop: mất 1 đếm cũng vô hại,
                # miễn là đồng hồ còn chạy khi stream còn sống.
                self._audio_frames += 1
                self._last_data_mono = time.monotonic()
                if first_frame:
                    log.info("[Music][timing] first_frame_seconds=%.3f", time.monotonic() - started_mono)
            return data

        try:
            source.read = read_with_clock
        except (AttributeError, TypeError):
            log.debug("[Music] Source không cho phép gắn audio clock (có __slots__) — watchdog tắt cho track này")
            self._active_source = None
            # No readable clock: never seek forward using wall time after a failed startup.
            self._audio_clock_bound = True

    def _start_stall_watchdog(self):
        cur = asyncio.current_task()
        old = self._watchdog_task
        if old is not None and old is not cur and not old.done():
            old.cancel()
        self._watchdog_task = asyncio.create_task(self._stall_watchdog())

    def _cancel_stall_watchdog(self):
        task = self._watchdog_task
        if task is None or task is asyncio.current_task():
            # Không tự hủy task đang chạy (bài học từ `_reset_inactivity_timer`):
            # CancelledError sẽ bắn vào await kế tiếp ngay giữa chu trình recovery.
            return
        if not task.done():
            task.cancel()
        self._watchdog_task = None

    async def _stall_watchdog(self):
        """Kill + phát lại khi FFmpeg ngừng xuất audio dù voice vẫn 'connected'.

        Mọi cơ chế khôi phục hiện có đều chờ `after()` — mà `after()` chỉ chạy khi
        audio thread thoát khỏi `source.read()`. Read kẹt vĩnh viễn thì không có callback,
        không có recovery: hàng đợi đứng, người dùng nghe im lặng, bot vẫn giữ slot
        MAX_PLAYERS tới khi restart.
        """
        try:
            while True:
                await asyncio.sleep(STALL_CHECK_SECONDS)
                vc = self.vc
                if self._manual_stopped or vc is None or not vc.is_connected():
                    return
                if not vc.is_playing():
                    if vc.is_paused():
                        # Pause: discord.py gửi silence và KHÔNG đọc source → không được tính là treo
                        self._last_data_mono = time.monotonic()
                        continue
                    return
                if self._recovering or self._is_reconnecting or self._active_source is None:
                    continue
                if (time.monotonic() - self._last_data_mono) < STALL_TIMEOUT_SECONDS:
                    continue
                await self._handle_stream_stall()
                return
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"[Music] Lỗi trong _stall_watchdog: {e}", exc_info=e)

    async def _handle_stream_stall(self):
        track = self.current
        stalled_for = int(time.monotonic() - self._last_data_mono)
        position = 0 if getattr(track, "is_live", False) else self.get_audio_position()
        seq = self._play_seq
        stale_source = self._active_source
        self._active_source = None
        log.warning(
            f"[Music] Stream '{getattr(track, 'title', '?')}' treo: không có frame audio nào "
            f"trong {stalled_for}s (vị trí thực {position}s) — cắt FFmpeg và phát lại từ URL mới."
        )
        if track is None:
            return
        self._recovering = True
        try:
            if self.vc and (self.vc.is_playing() or self.vc.is_paused()):
                self.vc.stop()
            # Audio thread có thể đang kẹt trong read() nên `after()`/`cleanup()` sẽ KHÔNG
            # tự chạy: phải dọn process ffmpeg mồ côi thủ công (kèm source cũ).
            # Có timeout: `cleanup()` chờ process con, và một ffmpeg kẹt trong D-state trên
            # kernel Android sẽ không bao giờ tỉnh — ở lại chờ vĩnh viễn sẽ giữ
            # `_recovering=True` và vô hiệu hóa mọi recovery của player này.
            if stale_source is not None and hasattr(stale_source, "cleanup"):
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(stale_source.cleanup), timeout=STALL_CLEANUP_TIMEOUT_SECONDS
                    )
                except asyncio.TimeoutError:
                    log.warning("[Music] cleanup source treo quá 5s — bỏ qua, tiếp tục khôi phục")
                except Exception as cleanup_err:
                    log.debug(f"[Music] cleanup source treo thất bại: {cleanup_err}")
            # Trong lúc chờ dọn, `/play` hoặc `/skip` của người dùng có thể đã giao source mới
            # (`_play` set `_active_source` trước `vc.play`). Ta đã tự đặt `_active_source=None`
            # nên chỉ cần còn giá trị khác None là có người khác vừa phát — nhường, không cắt đè.
            if self._manual_stopped or self._play_seq != seq or self._active_source is not None:
                log.info("[Music] Có stream mới được khởi động trong lúc dọn stream treo — hủy khôi phục.")
                return
            if getattr(track, "recovery_attempts", 0) >= 2:
                log.warning(f"[Music] Stream '{track.title}' treo vượt 2 lần khôi phục, bỏ bài.")
                await self._report_play_failure(track, "music.cannot_decode")
                return
            track.recovery_attempts = getattr(track, "recovery_attempts", 0) + 1
            self._last_recovery_time = time.time()
            if not getattr(track, "is_direct_stream", False):
                track.stream_url = None  # buộc extract lại để lấy URL/token mới
            await self._play(track, seek_offset=position)
        except Exception as e:
            log.error(f"[Music] Lỗi khôi phục stream treo '{getattr(track, 'title', '?')}': {e}")
            await self._report_play_failure(track, "music.cannot_decode")
        finally:
            self._recovering = False
            self._drain_pending_end_soon()

    # ── Inactivity Auto-Disconnect ─────────────────────────────────────────
    def _reset_inactivity_timer(self):
        # QUAN TRỌNG: không được huỷ chính task đang chạy.
        # `_inactivity_countdown()` gọi `await self.stop()`, mà `stop()` lại gọi hàm này —
        # tự huỷ sẽ khiến CancelledError bắn vào await kế tiếp giữa `stop()`, bot không
        # rời voice channel, không xoá embed NP và không `_drop()` player (rò slot MAX_PLAYERS).
        task = self._inactivity_task
        self._inactivity_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _start_inactivity_timer(self):
        self._reset_inactivity_timer()
        self._inactivity_task = asyncio.create_task(self._inactivity_countdown())

    @staticmethod
    def _mode_247_enabled(settings) -> bool:
        return bool((settings or {}).get("music_mode_247"))

    @staticmethod
    def _inactivity_timeout_from(settings) -> int:
        raw = (settings or {}).get("music_inactivity_timeout")
        try:
            value = int(raw or INACTIVITY_TIMEOUT)
        except (TypeError, ValueError):
            value = INACTIVITY_TIMEOUT
        return max(30, min(3600, value))

    async def _inactivity_countdown(self):
        """Tự động rời phòng voice sau timeout cấu hình được nếu không có bài hát nào được phát.

        24/7 mode (music_mode_247) được đọc lại mỗi heartbeat để bật lên là dừng đếm ngay.
        Dùng time.monotonic() chống drift thời gian trên Helio G85 và kiểm tra heartbeat mỗi 15s.
        """
        try:
            start_t = time.monotonic()
            settings = await self.gs()
            if self._mode_247_enabled(settings):
                return
            timeout = self._inactivity_timeout_from(settings)
            while (time.monotonic() - start_t) < timeout:
                await asyncio.sleep(min(15.0, timeout - (time.monotonic() - start_t)))
                if self.current or self.queue:
                    return
                settings = await self.gs()
                if self._mode_247_enabled(settings):
                    return
                timeout = self._inactivity_timeout_from(settings)
                # Heartbeat check: nếu voice client bị ngắt hoặc không còn kết nối -> dọn dẹp ngay
                if not self.vc or not self.vc.is_connected():
                    try:
                        await self.stop()
                    except Exception as stop_err:
                        log.error(f"[Music] Lỗi dọn dẹp player khi voice disconnected: {stop_err}")
                    return

            if not self.current and not self.queue and self.vc and self.vc.is_connected():
                settings = await self.gs()
                if self._mode_247_enabled(settings):
                    return
                if self.text_channel:
                    try:
                        await self.text_channel.send(tr(settings, "music.auto_leave_inactivity"), delete_after=60)
                    except Exception as send_err:
                        log.debug(f"[Music] Lỗi gửi thông báo auto_leave_inactivity: {send_err}")
                try:
                    await self.stop()
                except Exception as stop_err:
                    log.error(f"[Music] Lỗi stop player trong inactivity timeout: {stop_err}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"[Music] Lỗi trong _inactivity_countdown: {e}", exc_info=e)

    # ── Internal ───────────────────────────────────────────────────────────
    async def _preload_next(self, nxt: Track | None = None):
        if nxt is None:
            if not self.queue:
                return
            nxt = self.queue[0]
        if nxt.stream_url and not nxt.is_stream_expired:
            return
        try:
            info = await extract_info(nxt.url or nxt.title)
            if info:
                nxt._apply_resolved_info(info)
        except Exception as e:
            log.debug(f"[Music] Preload error: {e}")

    def _schedule_preload(self):
        """Preload bài tiếp theo (queue[0]) ngay khi có hàng chờ, tránh chờ tới lúc hết bài."""
        nxt = self.queue[0] if self.queue and not self._manual_stopped else None
        if self._preload_task and not self._preload_task.done():
            if self._preload_target is nxt:
                return
            self._preload_task.cancel()
        self._preload_target = nxt
        if nxt is None or (nxt.stream_url and not nxt.is_stream_expired):
            return
        task = asyncio.create_task(self._preload_next(nxt))
        self._preload_task = task
        self._preload_workers.add(task)
        task.add_done_callback(self._preload_workers.discard)

    def _after_play(self, bound_source=None, error=None):
        """Callback từ audio thread của discord.py khi stream dừng (chuyển sang event loop an toàn)."""
        seq = self._play_seq
        # Validate BEFORE buffering END/skip during recovery; None also means invalidated.
        if bound_source is not None and bound_source is not self._active_source:
            log.debug("[Music] Bỏ qua after-closure zombie (source đã bị thay thế)")
            return
        if self._manual_stopped or self._recovering or self._is_reconnecting:
            log.debug(f"[Music] _after_play ignored (stopped={self._manual_stopped}, recovering={self._recovering}, reconnecting={self._is_reconnecting})")
            if self._manual_stopped:
                return
            if self._skipped:
                # `vc.play()` đã chạy nhưng `_recovering` còn bật tới hết finally: skip
                # trong khe hẹp ấy bị bỏ ở đây và KHÔNG còn ai tiêu cờ nữa -> hàng đợi
                # chết. Giao lại cho một coroutine chờ cờ recovery hạ xuống.
                self._schedule_pending_skip_drain()
            elif self.current is not None:
                # END event bị chặn trong lúc recovery/reconnect. Không được nuốt:
                # ghi lại để drain sau khi cờ hạ; nếu recovery đã phát lại bài này thì
                # `_play()` sẽ xoá pending.
                self._pending_end = (
                    error, self.get_audio_position(), self.current,
                    bound_source if bound_source is not None else self._active_source, seq
                )
            return

        try:
            loop = self._get_loop()
            if not loop or loop.is_closed():
                log.error("[Music] _after_play failed: event loop is None or closed!")
                return
            elapsed = self.get_audio_position()
            curr = self.current
            fut = asyncio.run_coroutine_threadsafe(
                self._handle_bound_end_async(bound_source, seq, error, elapsed, curr), loop
            )
            fut.add_done_callback(lambda f: self._log_future_exception(f, "handle_after_play_async"))
        except Exception as e:
            log.error(f"[Music] _after_play dispatch error: {e}", exc_info=True)

    async def _handle_bound_end_async(self, source, seq, error, elapsed, track):
        # The callback may have been valid on the audio thread but superseded before
        # this coroutine runs (including a seek/force replay of the same Track).
        if self._manual_stopped or seq != self._play_seq:
            return
        if source is not None and source is not self._active_source:
            return
        if track is None:
            await self._dispatch_next_async()
        else:
            await self._handle_after_play_async(error, elapsed, track)

    def _log_future_exception(self, future, action_name: str):
        try:
            exc = future.exception()
            if exc:
                log.error(f"[Music] Exception in async {action_name}: {exc}", exc_info=exc)
        except Exception:
            pass

    async def _handle_after_play_async(self, error, elapsed: int, track: Track):
        """Xử lý kết thúc phát nhạc trên Main Event Loop (100% thread-safe)."""
        if self._manual_stopped or self._is_reconnecting or self._recovering:
            return
        if self.current is not None and self.current is not track:
            # Callback của bài cũ tới trễ sau khi user đã chuyển bài.
            return

        # `vc.stop()` do skip() gọi cũng kích hoạt after-callback này. Trước đây cờ
        # `_skipped` nằm chung điều kiện chặn ở đầu hàm nên lời gọi quay về đây luôn
        # thoát sớm và KHÔNG bao giờ chuyển sang bài kế tiếp -> hàng đợi chết đứng.
        if self._skipped:
            self._skipped = False
            await self._dispatch_next_async()
            return

        is_live_track = getattr(track, "is_live", False)
        now = time.time()

        # "Chết tức thì": stream EOF sau vài ms mà không có error. Đường này lọt qua mọi lớp
        # phòng thủ vì `is_premature` cần `track.duration > 30` (YouTube trả duration=None khi
        # stream hỏng) còn `_play()` lại reset `_consecutive_errors` mỗi vòng. Bài ngắn thật
        # (duration <= FAST_FAIL_SECONDS) được loại trừ để không báo nhầm.
        died_instantly = (
            not is_live_track
            and elapsed < FAST_FAIL_SECONDS
            and not (track.duration and track.duration <= FAST_FAIL_SECONDS)
        )
        self._fast_fails = self._fast_fails + 1 if died_instantly else 0

        # 1. LIVE STREAM AUTO-RECOVERY (Lofi Girl 24/7, Radio, YouTube Live)
        if is_live_track and not self._skipped:
            # Reset recovery counter chỉ khi đã phát ổn định >= 180s (3 phút)
            if elapsed >= 180 or (self._last_recovery_time > 0 and (now - self._last_recovery_time) >= 180):
                track.recovery_attempts = 0

            if getattr(track, "recovery_attempts", 0) < 3:
                track.recovery_attempts = getattr(track, "recovery_attempts", 0) + 1
                self._last_recovery_time = now
                log.warning(
                    f"[Music] Live stream 24/7 '{track.title}' ngắt kết nối tại {elapsed}s (lần {track.recovery_attempts}/3). "
                    f"Đang tự động làm mới stream URL và tiếp tục phát sau 2s..."
                )
                self._recovering = True
                seq = self._play_seq
                try:
                    await asyncio.sleep(2)
                    if self._manual_stopped or self._is_reconnecting:
                        return
                    if self._play_seq != seq:
                        log.info(f"[Music] Bỏ recovery live '{track.title}': user đã chuyển bài.")
                        return
                    if await self._honour_pending_skip():
                        return
                    if not getattr(track, "is_direct_stream", False):
                        track.stream_url = None
                    await self._play(track, seek_offset=0)
                except Exception as rec_err:
                    log.error(f"[Music] Lỗi khôi phục live stream '{track.title}': {rec_err}")
                    await self._on_queue_empty()
                finally:
                    self._recovering = False
                    self._drain_pending_end_soon()
                return
            else:
                log.error(f"[Music] Live stream '{track.title}' lỗi liên tục 3 lần, dừng stream.")
                try:
                    if self.text_channel:
                        await self.text_channel.send(
                            embed=discord.Embed(
                                description=tr(await self.gs(), "music.live_stream_bi_gian_duan", title=track.title),
                                color=0xED4245
                            )
                        )
                except Exception:
                    pass
                await self.stop()
                return

        # 2. Regular song premature disconnect auto-recovery (403 Forbidden / rớt mạng)
        is_premature = (
            not self._skipped
            and not is_live_track
            and track.duration
            and track.duration > 30
            and elapsed < (track.duration - 15)
        )
        # Reset recovery counter nếu sự cố trước đó đã diễn ra cách đây hơn 2 phút (120s)
        if self._last_recovery_time > 0 and (now - self._last_recovery_time) >= 120:
            track.recovery_attempts = 0

        if (error or is_premature) and getattr(track, "recovery_attempts", 0) < 2 and not self._skipped:
            track.recovery_attempts = getattr(track, "recovery_attempts", 0) + 1
            self._last_recovery_time = now
            backoff_delay = 2
            log.warning(
                f"[Music] Bài hát '{track.title}' đứt kết nối tại {elapsed}s (lần {track.recovery_attempts}/2, error={error}, premature={is_premature}). "
                f"Tự động làm mới URL và phát tiếp sau {backoff_delay}s..."
            )
            self._recovering = True
            seq = self._play_seq
            try:
                await asyncio.sleep(backoff_delay)
                if self._manual_stopped or self._is_reconnecting:
                    return
                if self._play_seq != seq:
                    log.info(f"[Music] Bỏ recovery '{track.title}': user đã chuyển bài.")
                    return
                if await self._honour_pending_skip():
                    return
                if not getattr(track, "is_direct_stream", False):
                    track.stream_url = None
                await self._play(track, seek_offset=elapsed)
            except Exception as rec_err:
                log.error(f"[Music] Lỗi khôi phục bài hát '{track.title}': {rec_err}")
                await self._report_play_failure(track, "music.cannot_decode")
            finally:
                self._recovering = False
                self._drain_pending_end_soon()
            return
        elif (error or is_premature) and getattr(track, "recovery_attempts", 0) >= 2 and not self._skipped:
            log.warning(f"[Music] Bài hát '{track.title}' vượt quá 2 lần khôi phục, bỏ qua và phát bài tiếp theo.")
            await self._report_play_failure(track, "music.cannot_decode")
            return

        if error:
            log.warning(f"[Music] Player error: {error}")
            # Một đường xử lý lỗi duy nhất: tăng bộ đếm, tắt autoplay tại ngưỡng,
            # vẫn dispatch bài hữu hạn kế tiếp nếu còn trong hàng chờ.
            await self._report_play_failure(track, "music.cannot_decode")
            return
        else:
            self._consecutive_errors = 0

        # Counter `_fast_fails` đã được cập nhật ở đầu handler (trước cả nhánh recovery), nên
        # ở đây chỉ cần xử lý ngưỡng. Đây là lỗ hổng cũ: loop-one + duration=None thì
        # `is_premature` luôn False và `_play()` luôn reset `_consecutive_errors`, nên bài hỏng
        # được phát lại vô hạn, mỗi vòng gọi yt-dlp một lần.
        if self._fast_fails >= FAST_FAIL_LIMIT:
            self._fast_fails = 0
            log.warning(
                f"[Music] '{track.title}' chết ngay sau {elapsed}s liên tiếp {FAST_FAIL_LIMIT} lần "
                "— tắt loop và bỏ bài để không quay vòng vô hạn."
            )
            self.loop_mode = 0
            await self._report_play_failure(track, "music.cannot_decode")
            return

        self._record_played(track.title)
        # Natural completion ends this occurrence; loop-one starts a new listen.
        self._active_source = None

        if self.loop_mode == 1:
            track.recovery_attempts = 0
            self._next_occurrence = object()
            await self._play(track)
        elif self.loop_mode == 2:
            track.recovery_attempts = 0
            self.queue.append(track)
            await self._dispatch_next_async()
        else:
            await self._dispatch_next_async()

    def _dispatch_next(self):
        """Dispatch bài tiếp theo an toàn (hỗ trợ gọi đồng bộ từ bên ngoài)."""
        loop = self._get_loop()
        if not loop or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            # Cùng event loop: task mới chỉ chạy sau khi caller nhả _play_lock.
            loop.create_task(self._dispatch_next_async())
        else:
            asyncio.run_coroutine_threadsafe(self._dispatch_next_async(), loop)

    async def _dispatch_next_async(self):
        """Dispatch bài tiếp theo bất đồng bộ trực tiếp trên event loop."""
        if self.queue:
            self._reset_inactivity_timer()
            # Chưa kết nối voice thì GIỮ NGUYÊN hàng đợi. `_play()` return ngay khi
            # `vc` rời, nên pop trước sẽ khiến bài bị mất vĩnh viễn (reconnect xong cũng
            # không phát lại được).
            if not self.vc or not self.vc.is_connected():
                log.debug(f"[Music] Chưa kết nối voice tại guild {self.guild.id}, giữ nguyên {len(self.queue)} bài trong hàng đợi.")
                return
            track = self.queue.pop(0)
            self._next_occurrence = object()
            accepted = await self._play(track)
            if accepted is False and not self._manual_stopped and not self._skipped:
                # Voice vừa rớt đúng lúc pop: trả bài lại đầu hàng đợi.
                self.queue.insert(0, track)
                log.warning("[Music] _play không nhận bài '%s' — đã trả lại hàng đợi", track.title)
        elif self.autoplay and self.current:
            self._reset_inactivity_timer()
            await self._handle_autoplay()
        else:
            self.current = None
            await self._on_queue_empty()

    async def _honour_pending_skip(self) -> bool:
        """User bấm skip lúc player đang bận backoff/reconnect: TIÊU cờ rồi chuyển bài.

        `skip()` set `_skipped=True` rồi `vc.stop()`. Mọi nhánh `return` sớm khi thấy cờ
        mà không tiêu nó sẽ bỏ cờ treo: `_play()` chặn ở đầu hàm vĩnh viễn, hàng đợi chết
        tới khi user bấm skip LẦN HAI (lúc chẳng còn gì đang phát) hoặc restart bot.
        Trả về True khi caller phải dừng — đã có `_dispatch_next_async()` lo hàng đợi.
        """
        if not self._skipped:
            return False
        if not (self.vc and self.vc.is_connected()):
            # Chưa có voice để phát thì GIỮ cờ: luồng reconnect/recovery sẽ tiêu nó sau
            # khi kết nối lại. Tiêu ở đây là `_dispatch_next_async()` giữ nguyên hàng đợi
            # rồi không ai gọi lại nữa — đúng cái bẫy mà fix này sinh ra nếu hấp tấp.
            return False
        self._skipped = False
        await self._dispatch_next_async()
        return True

    def _schedule_pending_skip_drain(self):
        """Chỉ dọn khi chưa có drain nào đang chạy (Future giữ strong reference luôn)."""
        if self._skip_drain and not self._skip_drain.done():
            return
        loop = self._get_loop()
        if not loop or loop.is_closed():
            return
        self._skip_drain = asyncio.run_coroutine_threadsafe(self._drain_pending_skip(), loop)

    async def _drain_pending_skip(self):
        """Chờ `_recovering`/`_is_reconnecting` hạ rồi mới tiêu cờ skip còn sót."""
        for _ in range(150):                      # ~30s: đủ cho extract dưới _play_lock trên Termux
            await asyncio.sleep(0.2)
            if self._manual_stopped or not self._skipped:
                return                            # đã có nhánh khác (hoặc stop()) lo
            if not (self._recovering or self._is_reconnecting):
                await self._honour_pending_skip()
                return
        if self._skipped and not self._manual_stopped:
            # Bỏ cuộc nhưng không được để cờ treo làm _play() chặn vĩnh viễn.
            self._skipped = False
            log.warning("[Music] pending-skip drain quá 30s; đã hạ cờ để không treo hàng đợi.")

    def _drain_pending_end_soon(self):
        """Xử lý END event bị chặn trong recovery/reconnect, sau khi cờ đã hạ."""
        if not self._pending_end:
            return
        if self._end_drain and not self._end_drain.done():
            return
        try:
            self._end_drain = taskbag.spawn(self._drain_pending_end())
        except Exception as exc:
            log.debug(f"[Music] Không schedule được pending-end drain: {exc}")

    async def _drain_pending_end(self):
        # Recovery below may buffer another replacement EOF while this task is still
        # running. Consume it here instead of losing the nested schedule request.
        while self._pending_end and not self._manual_stopped:
            if self._recovering or self._is_reconnecting:
                return  # Keep the event; the owning recovery's finally schedules us.
            pending = self._pending_end
            self._pending_end = None
            error, elapsed, track, source, seq = pending
            if self.current is not track or source is not self._active_source or seq != self._play_seq:
                continue
            if self.vc and (self.vc.is_playing() or self.vc.is_paused()):
                continue
            await self._handle_after_play_async(error, elapsed, track)

    async def _handle_autoplay(self):
        """Tự động tìm kiếm và phát bài hát cùng thể loại khi bật Autoplay."""
        if not self.current:
            await self._on_queue_empty()
            return
        last_track = self.current
        seq = self._play_seq
        autoplay_at_start = bool(self.autoplay)
        curr_id = ""
        if last_track.url:
            m = re.search(r"(?:v=|\/|vi=)([0-9A-Za-z_-]{11})(?:[&?]|$|\/)", last_track.url)
            if m:
                curr_id = m.group(1)

        related_info = None
        try:
            # Shared extractor capacity stays occupied until the real worker exits,
            # even when this caller times out or is cancelled. No nested semaphore.
            from .extractor import run_extraction_job
            related_info = await asyncio.wait_for(
                run_extraction_job(
                    _find_related_track_sync,
                    last_track.title,
                    last_track.uploader,
                    set(self._played_history_set),
                    curr_id,
                ),
                timeout=20.0,
            )
        except Exception as e:
            log.warning(f"[Music] Autoplay error: {e}")

        def _stale() -> bool:
            return bool(
                self._manual_stopped or self._play_seq != seq
                or self.current is not last_track
            )

        # Kết quả tìm kiếm tới muộn (kể cả rỗng/lỗi) phải bị bỏ nếu bài đã đổi.
        if _stale():
            log.debug("[Music] Bỏ kết quả autoplay cũ (bài hiện tại hoặc thế hệ phát đã đổi)")
            return
        if autoplay_at_start and not self.autoplay:
            # Người dùng chỉ tắt autoplay trong lúc đang tìm: xử lý hết hàng đúng một lần.
            await self._finish_autoplay_empty(seq, last_track)
            return

        if self.queue:
            # Người dùng đã thêm bài vào hàng chờ trong lúc autoplay đang tìm bài liên quan:
            # ưu tiên hàng chờ thay vì phát bài autoplay chèn lên trước.
            await self._finish_autoplay_empty(seq, last_track)
            return

        if related_info:
            # Đảm bảo stream_url luôn None để _play() giải mã stream audio đầy đủ
            related_info.pop("stream_url", None)
            bot_user = getattr(self.vc, "client", None)
            requester = bot_user.user if (bot_user and hasattr(bot_user, "user")) else None
            new_track = Track(related_info, requester=requester)
            new_track.stream_url = None
            if _stale():
                log.debug("[Music] Bỏ kết quả autoplay cũ trước khi thay nguồn")
                return
            played = await self._play(
                new_track,
                _autoplay_guard=(seq, last_track, autoplay_at_start),
            )
            if played is False:
                if self._manual_stopped:
                    return
                if self._play_seq == seq and self.current is last_track and (not self.autoplay or self.queue):
                    await self._finish_autoplay_empty(seq, last_track)
                return
            if self.text_channel:
                try:
                    await self.text_channel.send(
                        tr(await self.gs(), "music.autoplay_tu_dong_phat", title=new_track.title, url=new_track.url),
                        delete_after=10
                    )
                except Exception:
                    pass
            return

        # Fallback nếu không tìm thấy bài liên quan
        if _stale():
            return
        await self._finish_autoplay_empty(seq, last_track)

    async def _finish_autoplay_empty(self, seq: int, last_track: Track):
        """Kết thúc autoplay đúng một lần, chỉ khi vẫn sở hữu đúng lượt phát hiện tại."""
        if self._manual_stopped or self._play_seq != seq or self.current is not last_track:
            return
        if self.queue:
            await self._dispatch_next_async()
            return
        self.current = None
        await self._on_queue_empty()

    async def _on_queue_empty(self):
        """Xử lý khi hàng chờ hết — xóa embed/disable nút NP cũ và bật timer tự rời voice."""
        # PHẢI xóa `current` trước khi bật timer: `_inactivity_countdown()` mở đầu bằng
        # `if self.current or self.queue: return`, nên bản cũ abort ngay tick đầu tiên và
        # bot ngồi lại kênh voice (kèm 1 slot MAX_PLAYERS) vĩnh viễn sau 3 lần lỗi phát.
        self.current = None
        self._recovering = False
        self._cancel_stall_watchdog()
        self._cancel_progress_refresh()
        self._active_source = None

        if self.now_playing_msg:
            try:
                view = discord.ui.View()  # View rỗng = xóa toàn bộ nút bấm cũ
                await self.now_playing_msg.edit(view=view)
            except Exception:
                pass
            self.now_playing_msg = None

        if self.text_channel and not self._manual_stopped:
            try:
                s = await async_get_guild_settings(str(self.guild.id))
                await self.text_channel.send(tr(s, "music.queue_empty"), delete_after=60)
            except Exception:
                pass

        if not self._manual_stopped:
            self._start_inactivity_timer()

    async def _report_play_failure(self, track: Track, reason_key: str = "music.cannot_decode"):
        """Báo cáo lỗi phát bài hát lên text channel và chuyển sang bài kế tiếp một cách an toàn."""
        self._consecutive_errors += 1
        if self._consecutive_errors >= 3:
            log.error("[Music] Gặp 3 lỗi phát nhạc liên tiếp, tắt autoplay để chống lặp.")
            self._consecutive_errors = 0
            self.autoplay = False
            # Không gọi _on_queue_empty khi hàng chờ còn bài hữu hạn: phải dispatch
            # bài kế tiếp (ngoài _play_lock) để bộ đếm tự rời không bị vô hiệu.
            self._dispatch_next()
            return

        if self.text_channel:
            try:
                s = await async_get_guild_settings(str(self.guild.id))
                await self.text_channel.send(
                    tr(s, reason_key, title=track.title),
                    delete_after=8,
                )
            except Exception as e:
                log.debug(f"[Music] report_play_failure send error: {e}")
        self._dispatch_next()

    def _play_still_valid(self, seq: int) -> bool:
        return bool(
            seq == self._play_seq and not self._manual_stopped and not self._skipped
            and self.vc and self.vc.is_connected()
        )

    async def _cleanup_source(self, source) -> bool:
        if source is None or not hasattr(source, "cleanup"):
            return True
        try:
            await asyncio.wait_for(asyncio.to_thread(source.cleanup), STALL_CLEANUP_TIMEOUT_SECONDS)
            return True
        except asyncio.TimeoutError:
            log.warning("[Music] source_cleanup_timeout guild=%s", self.guild.id)
        except Exception as exc:
            log.debug("[Music] source_cleanup_failed guild=%s type=%s", self.guild.id, type(exc).__name__)
        return False

    async def _play(self, track: Track, seek_offset: int = 0, _autoplay_guard=None) -> bool:
        # Capture new-listen intent before waiting for the lock: concurrent force
        # requests must not merge. Seek/recovery reuse only this track's occurrence.
        token = self._next_occurrence
        self._next_occurrence = None
        if token is None and self._counted_occurrence is not None and self._counted_occurrence[0] is track:
            token = self._counted_occurrence[1]
        occurrence = (track, token if token is not None else object())
        async with self._play_lock:
            if not self.vc or not self.vc.is_connected():
                return False
            if self._manual_stopped or self._skipped:
                return False
            if _autoplay_guard is not None:
                expect_seq, expect_track, require_autoplay = _autoplay_guard
                if (
                    self._play_seq != expect_seq
                    or self.current is not expect_track
                    or (require_autoplay and not self.autoplay)
                    or bool(self.queue)
                ):
                    log.debug("[Music] Bỏ nguồn autoplay cũ ngay trong khóa _play")
                    return False
            self._cancel_skip_guard()

            # Bất kỳ lượt phát mới nào cũng vô hiệu hoá recovery cũ đang ngủ.
            self._play_seq += 1
            seq = self._play_seq
            continuation = self._counted_occurrence == occurrence
            metadata_only = not track.stream_url and not continuation and not track.recovery_attempts
            self._pending_end = None
            self._active_source = None
            self._using_opus_copy = False

            if self.vc.is_playing() or self.vc.is_paused():
                self.vc.stop()

            self._reset_inactivity_timer()
            self._skipped = False

            # Lấy stream URL tươi mới nếu chưa có hoặc URL đã hết hạn (sau 5.5h)
            if not track.stream_url or track.is_stream_expired:
                must_force = bool(track.stream_url or track.recovery_attempts or continuation or (track.is_live and not metadata_only))
                info = await extract_info(track.url or track.title, force_refresh=must_force)
                if not self._play_still_valid(seq):
                    # Superseded/skip is handled, not a voice rejection to requeue.
                    return self._manual_stopped or self._skipped or seq != self._play_seq
                # Saved playlists carry metadata only: retain their historical title fallback.
                if metadata_only and (not info or not (info.get("stream_url") or _get_stream_url(info))) and track.url and track.url != track.title:
                    info = await extract_info(track.title, force_refresh=False)
                    if not self._play_still_valid(seq):
                        return self._manual_stopped or self._skipped or seq != self._play_seq
                if not info:
                    log.warning(f"[Music] Cannot get stream URL for '{track.title}'")
                    await self._report_play_failure(track)
                    return True
                track._apply_resolved_info(info)

            if not track.stream_url:
                log.warning(f"[Music] Cannot resolve stream URL for '{track.title}'")
                await self._report_play_failure(track)
                return True

            # Tự động chọn Opus copy mode nếu stream gốc là Opus WebM (giảm 90% CPU)
            # Dùng track.is_opus (đã xác định theo acodec), fallback heuristic URL.
            is_opus = track.is_opus or (
                track.stream_url
                and ("mime=audio%2Fwebm" in track.stream_url or "audio/webm" in track.stream_url)
            )

            if self.vc.is_playing() or self.vc.is_paused():
                self.vc.stop()
                for _ in range(10):
                    if not self.vc.is_playing() and not self.vc.is_paused():
                        break
                    await asyncio.sleep(0.05)

            if not self._play_still_valid(seq):
                return self._manual_stopped or self._skipped or seq != self._play_seq
            source = None
            using_copy = False
            startup_state = None
            play_accepted = False
            _t_ffmpeg = time.time()
            _before = get_ffmpeg_before()
            before_opts = _before
            if seek_offset > 0:
                before_opts = f"-ss {seek_offset} " + _before

            try:
                if is_opus and self.volume == 1.0:
                    try:
                        source = discord.FFmpegOpusAudio(
                            track.stream_url,
                            before_options=before_opts,
                            options=FFMPEG_OPTS_COPY,
                        )
                        using_copy = True
                    except Exception as opus_err:
                        log.debug(f"[Music] FFmpegOpusAudio failed ({opus_err}), fallback to PCMAudio...")
                        source = None

                if source is None:
                    source = discord.FFmpegPCMAudio(
                        track.stream_url,
                        before_options=before_opts,
                        options=FFMPEG_OPTS_ENCODE,
                    )
                    if self.volume != 1.0:
                        source = discord.PCMVolumeTransformer(source, volume=self.volume)

                proc = getattr(source, "_process", None) or getattr(getattr(source, "original", None), "_process", None)
                _lower_process_priority(proc)

                if not discord.opus.is_loaded():
                    load_opus_library()

                # vc.play starts an audio thread which can EOF before returning.
                # Publish its exact track and clocks before exposing the new source.
                previous_track = self.current
                startup_state = (
                    self.current, self.start_time, self.pause_start, self.total_paused_time,
                    self._audio_frames, self._audio_base, self._last_data_mono, self._audio_clock_bound,
                )
                self.current = track
                self.start_time = time.time() - seek_offset
                self.pause_start = 0.0
                self.total_paused_time = 0.0
                self._using_opus_copy = using_copy
                self._bind_audio_clock(source, seek_offset)
                self.vc.play(source, after=functools.partial(self._after_play, source))
                play_accepted = True
                self._counted_occurrence = occurrence
                self._consecutive_errors = 0
                # Lịch sử chỉ ghi khi THỰC SỰ chuyển sang bài khác thành công.
                if self._suppress_history_push:
                    self._suppress_history_push = False
                elif previous_track is not None and previous_track is not track:
                    self._push_history(previous_track)
                self._start_stall_watchdog()
                log.info(f"[Music][timing] ffmpeg source ready in {time.time() - _t_ffmpeg:.2f}s (opus_copy={using_copy}, is_opus={is_opus}, seek={seek_offset}s)")
            except Exception as e:
                log.error(f"[Music] FFmpeg playback error for '{track.title}': {type(e).__name__} - {e}", exc_info=True)
                if not play_accepted and startup_state is not None and seq == self._play_seq:
                    # Invalidate queued/buffered startup EOF before the cleanup await.
                    # The previous source was already stopped: restore metadata/clocks,
                    # never resurrect that source or count this rejected occurrence.
                    self._active_source = None
                    self._pending_end = None
                    self._using_opus_copy = False
                    (
                        self.current, self.start_time, self.pause_start, self.total_paused_time,
                        self._audio_frames, self._audio_base, self._last_data_mono, self._audio_clock_bound,
                    ) = startup_state
                    if getattr(self.vc, "source", None) is source and (self.vc.is_playing() or self.vc.is_paused()):
                        self.vc.stop()
                # FFmpeg constructors spawn immediately; unaccepted sources have no
                # guaranteed audio-thread cleanup, even if vc.play partially started.
                playing = bool(self.vc and (self.vc.is_playing() or self.vc.is_paused()))
                if source is not None and (not play_accepted or not playing):
                    if self._active_source is source:
                        self._active_source = None
                    await self._cleanup_source(source)
                if self._play_still_valid(seq):
                    await self._report_play_failure(track)
                return True

            # Count listening occurrences only after voice accepted playback, not restarts.
            if not continuation:
                try:
                    from database import async_increment_stat
                    taskbag.spawn(async_increment_stat(str(self.guild.id), "music_play", track.title[:80]))
                except Exception as stat_err:
                    log.debug(f"[Music] Increment stat error: {stat_err}")

            # Gửi embed Now Playing
            await self._send_now_playing()
            self._start_progress_refresh()

            # Pre-load bài tiếp theo ở background
            if self.queue:
                self._schedule_preload()
            return True

    def _push_history(self, track: Track | None):
        if track is None:
            return
        self.history.append(track)
        if len(self.history) > HISTORY_LIMIT:
            del self.history[: len(self.history) - HISTORY_LIMIT]

    def pop_history(self) -> Track | None:
        """Lấy bài gần nhất trong lịch sử (bỏ qua nếu trùng bài đang phát)."""
        while self.history:
            track = self.history.pop()
            current = self.current
            if current is not None and (
                track is current
                or (getattr(track, "url", None) and track.url == getattr(current, "url", None))
            ):
                continue
            self._suppress_history_push = True
            return track
        return None

    def _schedule_now_playing_update(self):
        self._embed_update_pending = True
        task = self._embed_update_task
        if task is not None and not task.done():
            return

        async def _runner():
            try:
                while self._embed_update_pending:
                    await asyncio.sleep(EMBED_UPDATE_DEBOUNCE_SECONDS)
                    if not self._embed_update_pending:
                        return
                    self._embed_update_pending = False
                    await self.update_now_playing()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.debug(f"[Music] embed update debounce error: {exc}")
            finally:
                if self._embed_update_task is asyncio.current_task():
                    self._embed_update_task = None

        spawned = taskbag.spawn(_runner())
        if spawned is None:
            self._embed_update_pending = False
        else:
            self._embed_update_task = spawned

    def _schedule_volume_reapply(self):
        self._volume_reapply_pending = True
        task = self._volume_reapply_task
        if task is not None and not task.done():
            return

        async def _runner():
            try:
                while self._volume_reapply_pending:
                    await asyncio.sleep(VOLUME_REAPPLY_DEBOUNCE_SECONDS)
                    if not self._volume_reapply_pending:
                        return
                    self._volume_reapply_pending = False
                    await self._reapply_volume_now()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.debug(f"[Music] volume reapply debounce error: {exc}")
            finally:
                if self._volume_reapply_task is asyncio.current_task():
                    self._volume_reapply_task = None

        spawned = taskbag.spawn(_runner())
        if spawned is None:
            self._volume_reapply_pending = False
        else:
            self._volume_reapply_task = spawned

    def _needs_volume_reapply(self) -> bool:
        track = self.current
        vc = self.vc
        if track is None or vc is None:
            return False
        try:
            if not (vc.is_playing() or vc.is_paused()):
                return False
        except Exception:
            return False
        source = getattr(vc, "source", None)
        if source is None or isinstance(source, discord.PCMVolumeTransformer):
            return False
        if self.volume == 1.0:
            return False
        if getattr(track, "is_live", False):
            return False
        duration = getattr(track, "duration", None)
        if not isinstance(duration, (int, float)) or duration <= 0:
            return False
        return self.get_elapsed() < duration - 2

    async def _reapply_volume_now(self) -> bool:
        """Áp âm lượng mới cho luồng opus-copy không có PCMVolumeTransformer.

        Restart FFmpeg từ vị trí hiện tại để nguồn mới được bọc đúng mức âm lượng;
        giữ trạng thái pause nếu trước đó đang pause. Bỏ qua live/không duration.
        """
        if self._manual_stopped or self._recovering or self._is_reconnecting:
            return False
        if not self._needs_volume_reapply():
            return False
        track = self.current
        duration = int(track.duration)
        elapsed = max(0, min(int(self.get_elapsed()), max(0, duration - 1)))
        was_paused = bool(self.vc and self.vc.is_paused())
        played = await self._play(track, seek_offset=elapsed)
        if played is False:
            return False
        if was_paused and self.current is track and self.vc and self.vc.is_playing():
            try:
                self.vc.pause()
                self.pause_start = time.time()
            except Exception as exc:
                log.debug(f"[Music] reapply volume pause error: {exc}")
        return True

    def _start_progress_refresh(self):
        task = self._progress_task
        if task is not None and not task.done():
            return

        async def _runner():
            try:
                while True:
                    await asyncio.sleep(PROGRESS_REFRESH_SECONDS)
                    if self._manual_stopped or self.current is None:
                        return
                    vc = self.vc
                    if not vc or not vc.is_connected():
                        return
                    if vc.is_paused() or not vc.is_playing():
                        continue
                    await self.update_now_playing()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.debug(f"[Music] progress refresh error: {exc}")
            finally:
                if self._progress_task is asyncio.current_task():
                    self._progress_task = None

        spawned = taskbag.spawn(_runner())
        if spawned is not None:
            self._progress_task = spawned

    def _cancel_progress_refresh(self):
        task = self._progress_task
        self._progress_task = None
        if task is None or task.done():
            return
        try:
            if task is asyncio.current_task():
                return
        except RuntimeError:
            pass
        try:
            task.cancel()
        except Exception:
            pass

    async def _send_now_playing(self):
        if not self.text_channel or not self.current:
            return

        s = await async_get_guild_settings(str(self.guild.id))
        view  = MusicControlView(self, s)
        elapsed = self.get_elapsed()
        is_opus_copy = bool(self._using_opus_copy and self._active_source is not None and self.vc and self.vc.source is self._active_source)
        embed = _make_np_embed(self.current, self.queue, self.loop_mode, self.volume, elapsed, s, is_opus_copy=is_opus_copy, shuffle_mode=self.shuffle_mode)

        # Nếu đã có now_playing_msg đang tồn tại (ví dụ khi auto-reconnect live stream), ưu tiên edit
        if self.now_playing_msg:
            try:
                await self.now_playing_msg.edit(embed=embed, view=view)
                return
            except discord.NotFound:
                self.now_playing_msg = None
            except Exception as e:
                log.debug(f"[Music] edit NP message error: {e}")
                self.now_playing_msg = None

        try:
            self.now_playing_msg = await self.text_channel.send(embed=embed, view=view)
        except Exception as e:
            log.error(f"[Music] NP embed error: {e}")


    # ── Public API ─────────────────────────────────────────────────────────
    async def add_and_play(self, track: Track, force_play: bool = False):
        if self._manual_stopped:
            return False
        self._reset_inactivity_timer()
        # No await between admission and _play acquiring its lock: this is atomic on
        # the event loop. A locked _play includes extraction/NP work not yet audible.
        busy = self._play_lock.locked() or self._recovering or self._is_reconnecting or (
            self.vc and (self.vc.is_playing() or self.vc.is_paused())
        )
        if force_play or not busy:
            self._next_occurrence = object()
            if force_play:
                # Intentional replacement is a new occurrence, even for the same Track.
                self._active_source = None
            return await self._play(track)
        self._enqueue(track)
        self._schedule_preload()
        return True

    def _cancel_skip_guard(self):
        handle = self._skip_guard
        self._skip_guard = None
        if handle is None or handle.done():
            return
        try:
            if handle is asyncio.current_task():
                return
        except RuntimeError:
            pass
        try:
            handle.cancel()
        except Exception:
            pass

    def _schedule_skip_guard(self, source, seq: int):
        """Chờ after-callback sau skip; quá hạn thì vô hiệu hóa nguồn cũ và chuyển bài."""
        self._cancel_skip_guard()
        loop = self._get_loop()
        if not loop or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        coro = self._skip_callback_watchdog(source, seq)
        try:
            if running is loop:
                self._skip_guard = loop.create_task(coro)
            else:
                self._skip_guard = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception:
            coro.close()
            log.debug("[Music] Không schedule được skip callback guard")

    async def _skip_callback_watchdog(self, source, seq: int):
        try:
            await asyncio.sleep(SKIP_CALLBACK_TIMEOUT_SECONDS)
            if self._manual_stopped or seq != self._play_seq or not self._skipped:
                return
            if source is not None and self._active_source not in (None, source):
                return
            log.warning(
                "[Music] after-callback sau /skip không về trong %.1fs (nguồn kẹt đọc) — "
                "vô hiệu hóa nguồn cũ và chuyển bài.",
                SKIP_CALLBACK_TIMEOUT_SECONDS,
            )
            # Vô hiệu hóa nguồn cũ trước khi dọn để callback tới muộn bị bỏ qua,
            # và tiêu cờ _skipped để không ai dispatch lần thứ hai.
            self._active_source = None
            self._skipped = False
            self._cancel_stall_watchdog()
            if source is not None:
                await self._cleanup_source(source)
            if self._manual_stopped or seq != self._play_seq:
                return
            if not self.vc or not self.vc.is_connected():
                return
            await self._dispatch_next_async()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"[Music] Lỗi trong skip callback guard: {e}")

    def skip(self):
        self._is_reconnecting = False
        self._play_seq += 1
        seq = self._play_seq
        self._pending_end = None
        self._cancel_skip_guard()
        cog = getattr(self, "cog", None)
        if cog and hasattr(cog, "_cancel_reconnect_task"):
            try:
                cog._cancel_reconnect_task(self.guild.id)
            except Exception:
                pass
        if self.vc and (self.vc.is_playing() or self.vc.is_paused()):
            source = self._active_source
            self._skipped = True
            try:
                self.vc.stop()
            except Exception as e:
                log.debug(f"[Music] skip vc.stop error: {e}")
            # Nếu audio thread đang kẹt trong source.read(), after-callback sẽ không
            # bao giờ về. Đặt hạn chờ gắn với nguồn + thế hệ phát này.
            self._schedule_skip_guard(source, seq)
            return
        # Không có bài nào đang phát → after-callback sẽ KHÔNG bao giờ tới để tiêu cờ
        # `_skipped`. Nếu cứ set cờ ở đây thì mọi `_play()` sau đó bị chặn ngay ở đầu
        # hàm và nhạc chết vĩnh viễn tới khi restart → phải tiến hàng đợi trực tiếp.
        self._skipped = False
        loop = self._get_loop()
        if loop and not loop.is_closed():
            self._dispatch_next()

    def shuffle(self):
        if len(self.queue) > 1:
            random.shuffle(self.queue)

    def toggle_shuffle(self) -> bool:
        """Bật/tắt chế độ trộn bài; khi bật thì xáo hàng chờ hiện tại ngay."""
        self.shuffle_mode = not self.shuffle_mode
        if self.shuffle_mode and len(self.queue) > 1:
            random.shuffle(self.queue)
        return self.shuffle_mode

    def _enqueue(self, track: Track):
        """Thêm bài vào hàng chờ; nếu đang bật trộn bài thì chèn ngẫu nhiên vị trí."""
        if self.shuffle_mode and self.queue:
            self.queue.insert(random.randint(0, len(self.queue)), track)
        else:
            self.queue.append(track)

    # ── Hàng đợi: MỌI thao tác xóa/cắt phải giữ nguyên list object ──────────────
    # Trước đây `/jump` làm `player.queue = player.queue[k:]` — thay list mới trong khi
    # `_play()` đang `await` giữa chừng. Bất kỳ chỗ nào giữ tham chiếu list cũ (embed đang
    # build, task preload, code mới thêm sau này) sẽ ghi vào list mồ côi: bài biến mất
    # không dấu vết. `del q[...]`/`q[...] = ...` là một lời gọi C duy nhất (list_ass_slice)
    # nên atomic dưới GIL — vì Track không định nghĩa __eq__/__del__ — nên không cần
    # `_play_lock`: lock ở đây sẽ chặn lệnh slash quá 3s giới hạn của Discord mỗi khi
    # `_play()` đang chờ yt-dlp (2-5s).
    def remove_track_at(self, position: int) -> Track | None:
        """Xóa bài ở vị trí 1-based; trả None nếu ngoài phạm vi (kể cả khi hàng đợi vừa co lại)."""
        if position < 1 or position > len(self.queue):
            return None
        try:
            return self.queue.pop(position - 1)
        except IndexError:  # hàng đợi bị ai pop mất giữa check và pop
            return None

    def clear_queue(self) -> int:
        """Dọn hàng đợi tại chỗ, trả về số bài đã xóa."""
        # Phiên nạp playlist đang chạy phải bị hủy: loader kiểm tra số này trước
        # mỗi lần thêm, kể cả khi task nền chưa kịp bắt đầu.
        self._playlist_load_seq += 1
        cnt = len(self.queue)
        del self.queue[:]
        return cnt

    def begin_playlist_load(self) -> int:
        """Bắt đầu một phiên nạp playlist mới cho player này."""
        self._playlist_load_seq += 1
        return self._playlist_load_seq

    def playlist_load_valid(self, token) -> bool:
        return token is None or token == self._playlist_load_seq

    def truncate_queue_to(self, position: int) -> Track | None:
        """/jump: bỏ các bài đứng trước vị trí `position` (1-based), giữ nguyên list object."""
        if position < 1 or position > len(self.queue):
            return None
        target = self.queue[position - 1]
        del self.queue[: position - 1]
        return target

    def set_volume(self, volume: float, refresh: bool = True):
        self.volume = max(0.01, min(1.5, volume))
        source = getattr(self.vc, "source", None) if self.vc else None
        if source is not None and isinstance(source, discord.PCMVolumeTransformer):
            source.volume = self.volume
        elif self.vc is not None:
            try:
                if self.vc.is_playing() or self.vc.is_paused():
                    self._schedule_volume_reapply()
            except Exception as exc:
                log.debug(f"[Music] schedule volume reapply error: {exc}")
        if refresh and self.now_playing_msg:
            try:
                self._schedule_now_playing_update()
            except Exception as exc:
                log.debug(f"[Music] schedule now playing update error: {exc}")

    async def update_now_playing(self, message=None):
        """Cập nhật embed Now Playing khi trạng thái thay đổi (volume/pause/autoplay)."""
        target = message if message is not None else self.now_playing_msg
        if not target or not self.current:
            return
        try:
            s = await async_get_guild_settings(str(self.guild.id))
            elapsed = self.get_elapsed()
            is_opus_copy = bool(self._using_opus_copy and self._active_source is not None and self.vc and self.vc.source is self._active_source)
            embed = _make_np_embed(self.current, self.queue, self.loop_mode, self.volume, elapsed, s, is_opus_copy=is_opus_copy, shuffle_mode=self.shuffle_mode)
            view = MusicControlView(self, s)
            await target.edit(embed=embed, view=view)
        except Exception as e:
            log.debug(f"[Music] update_now_playing error: {e}")

    async def resume_after_reconnect(self):
        """Phục hồi phát nhạc an toàn sau khi bot reconnect lại voice channel."""
        # `_skipped` KHÔNG được nằm trong guard chặn ở đây: trả về sớm khi còn cờ sẽ bỏ
        # `_is_reconnecting=True` lại (finally nằm phía sau) và mọi `_play()` bị chặn
        # vĩnh viễn tới khi restart.
        task = asyncio.current_task()
        owner = getattr(task, "_music_voice_owner", task)
        registry = getattr(self.cog, "_reconnect_tasks", None)
        if registry is not None and registry.get(self.guild.id) is not owner:
            return
        previous = self._resume_owner
        # A replacement can enter before the cancelled generation runs its finally.
        # Release only that generation's recovery lease, not an unrelated recovery.
        if previous is not None and previous is not owner and (
            previous.done() or getattr(previous, "cancelling", lambda: 0)()
        ):
            self._recovering = False
        if self._recovering or self._manual_stopped or not self._is_reconnecting:
            return

        self._resume_owner = owner
        self._recovering = True
        seq = self._play_seq
        try:
            # Đệm 1.5s để Discord Voice UDP socket ổn định
            await asyncio.sleep(1.5)
            if registry is not None and registry.get(self.guild.id) is not owner:
                return
            if self._manual_stopped or not self._is_reconnecting:
                return
            if self._play_seq != seq:
                log.info("[Music] Bỏ resume reconnect: user đã chuyển bài.")
                return
            if await self._honour_pending_skip():
                return

            # Nhận voice client hiện hành TRƯỚC khi kiểm current: sau reconnect,
            # self.vc có thể là instance cũ đã ngắt trong khi guild đã có client mới.
            g_vc = self.guild.voice_client
            if g_vc and g_vc.is_connected():
                self.vc = g_vc

            if not self.vc or not self.vc.is_connected():
                log.warning(f"[Music] Không thể resume: vc chưa kết nối tại guild {self.guild.id}")
                return

            target_track = self.current
            if not target_track:
                # Bài đầu tiên được thêm trong lúc reconnect chỉ nằm trong queue,
                # chưa có current. Dispatch một lần khi kết nối đã sẵn sàng và task
                # vẫn là chủ sở hữu phiên reconnect hiện tại.
                if self.queue:
                    if registry is not None and registry.get(self.guild.id) is not owner:
                        return
                    if self._manual_stopped or self._play_seq != seq:
                        return
                    await self._dispatch_next_async()
                return

            if self.vc.is_playing():
                log.info(f"[Music] Stream vẫn đang chạy tại guild {self.guild.id}, không cần resume.")
                return

            target_elapsed = self.get_audio_position()
            track_title = getattr(target_track, "title", "Không rõ")
            is_live = getattr(target_track, "is_live", False)
            log.info(f"[Music] Phục hồi bài hát '{track_title}' (live={is_live}) tại {target_elapsed}s sau khi voice reconnect...")

            # Kiểm tra URL còn hạn không trước khi stream (với live stream luôn lấy URL mới)
            if target_track.is_stream_expired or (is_live and not getattr(target_track, "is_direct_stream", False)):
                log.info(f"[Music] Stream URL cho '{track_title}' đã hết hạn hoặc là live stream, trích xuất URL mới...")
                target_track.stream_url = None

            if self._manual_stopped:
                return
            if await self._honour_pending_skip():
                return

            seek_pos = 0 if is_live else target_elapsed
            await self._play(target_track, seek_offset=seek_pos)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            track = getattr(self, "current", None)
            track_title = getattr(track, "title", "Không rõ") if track else "Không rõ"
            log.error(f"[Music] Lỗi khi resume_after_reconnect cho '{track_title}': {e}")
            if track:
                await self._report_play_failure(track, "music.cannot_decode")
        finally:
            if self._resume_owner is owner:
                self._resume_owner = None
                self._recovering = False
                if registry is None or registry.get(self.guild.id) is owner:
                    self._is_reconnecting = False
                    self._drain_pending_end_soon()

    async def stop(self):
        if self._cleanup_done:
            return
        # Invalidate extraction immediately, without waiting for _play_lock.
        self._manual_stopped = True
        self._play_seq += 1
        if self._stop_task is None or self._stop_task.done():
            self._is_stopping = True
            caller = asyncio.current_task()
            self._stop_task = asyncio.create_task(self._stop_impl(caller))
            self._stop_task._music_voice_owner = getattr(caller, "_music_voice_owner", caller)
            self._stop_task.add_done_callback(lambda _: setattr(self, "_is_stopping", False))
        task = self._stop_task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Caller cancellation cannot strand a half-stopped player. Keep a strong
            # reference and finish bounded teardown before propagating cancellation.
            await asyncio.shield(task)
            raise

    def _voice_belongs_to_replacement(self, vc) -> bool:
        if not self.cog or not hasattr(self.cog, "_get"):
            return False
        replacement = self.cog._get(self.guild.id)
        return bool(
            replacement is not None and replacement is not self
            and (vc is self.guild.voice_client or vc is getattr(replacement, "vc", None))
        )

    async def _stop_impl(self, caller):
        async with self._stop_lock:
            self._is_reconnecting = False
            self._recovering = False
            self._pending_end = None
            self._active_source = None
            self._using_opus_copy = False
            self._cancel_skip_guard()
            # stop runs in its own shielded task; do not cancel the originating task.
            if self._inactivity_task is caller:
                self._inactivity_task = None
            self._reset_inactivity_timer()
            if self._watchdog_task is caller:
                self._watchdog_task = None
            self._cancel_stall_watchdog()
            cog = self.cog
            owns_slot = not cog or not hasattr(cog, "_get") or cog._get(self.guild.id) is self
            registry = getattr(cog, "_reconnect_tasks", {})
            owner = getattr(caller, "_music_voice_owner", caller)
            if owns_slot and registry.get(self.guild.id) in (caller, owner):
                registry.pop(self.guild.id, None)
            if owns_slot and cog and hasattr(cog, "_cancel_reconnect_task"):
                try:
                    cog._cancel_reconnect_task(self.guild.id)
                except Exception:
                    pass
            self.queue.clear()
            self.current = None
            self.loop_mode = 0
            self.autoplay = False
            self.history.clear()
            self._played_history.clear()
            self._played_history_set.clear()
            self._cancel_progress_refresh()
            for attr in ("_volume_reapply_task", "_embed_update_task"):
                bg = getattr(self, attr, None)
                if bg and bg is not caller and not bg.done():
                    bg.cancel()
                setattr(self, attr, None)
            self._volume_reapply_pending = False
            self._embed_update_pending = False
            workers = set(self._preload_workers)
            if self._preload_task and not self._preload_task.done():
                workers.add(self._preload_task)
            for worker in workers:
                if worker is not caller:
                    worker.cancel()
            for drain in (self._skip_drain, self._end_drain):
                if drain and drain is not caller and not drain.done():
                    drain.cancel()
            source = getattr(self.vc, "source", None)
            complete = True
            try:
                if workers:
                    _, pending = await asyncio.wait(workers, timeout=STALL_CLEANUP_TIMEOUT_SECONDS)
                    complete = not pending
                if not self._voice_belongs_to_replacement(self.vc):
                    if self.vc and (self.vc.is_playing() or self.vc.is_paused()):
                        self.vc.stop()
                    cleaned = await self._cleanup_source(source)
                    complete = complete and cleaned
            finally:
                # Even a failing/cancelled cleanup must not prevent disconnect/drop.
                g_vc = self.guild.voice_client
                vcs = [self.vc]
                # Never disconnect a new player's replacement voice client.
                owns_slot = not cog or not hasattr(cog, "_get") or cog._get(self.guild.id) is self
                if owns_slot and g_vc is not self.vc:
                    vcs.append(g_vc)
                for vc in vcs:
                    if vc is None or self._voice_belongs_to_replacement(vc):
                        continue
                    try:
                        if vc.is_playing() or vc.is_paused():
                            vc.stop()
                        # disconnect() also calls VoiceProtocol.cleanup(), which removes
                        # the client from discord.py's internal voice registry. A kick
                        # makes is_connected() false before cleanup, so disconnect while
                        # this exact VC still owns the guild registry. Never retry a stale
                        # disconnected VC after a replacement has claimed that registry:
                        # cleanup removes by guild key and would unregister the new VC.
                        if vc.is_connected() or self.guild.voice_client is vc:
                            await asyncio.wait_for(vc.disconnect(force=True), STALL_CLEANUP_TIMEOUT_SECONDS)
                        complete = complete and not vc.is_connected()
                    except Exception as exc:
                        complete = False
                        log.debug("[Music] stop_disconnect_failed guild=%s type=%s", self.guild.id, type(exc).__name__)
                try:
                    owns_slot = not cog or not hasattr(cog, "_get") or cog._get(self.guild.id) is self
                    if owns_slot and self.guild.me and self.guild.me.voice and self.guild.me.voice.channel:
                        await asyncio.wait_for(self.guild.change_voice_state(channel=None), STALL_CLEANUP_TIMEOUT_SECONDS)
                except Exception as exc:
                    complete = False
                    log.debug("[Music] stop_voice_state_failed guild=%s type=%s", self.guild.id, type(exc).__name__)
                if self.now_playing_msg:
                    try:
                        await asyncio.wait_for(self.now_playing_msg.delete(), STALL_CLEANUP_TIMEOUT_SECONDS)
                        self.now_playing_msg = None
                    except discord.NotFound:
                        self.now_playing_msg = None
                    except Exception as exc:
                        complete = False
                        log.debug("[Music] stop_message_failed guild=%s type=%s", self.guild.id, type(exc).__name__)
                if cog and (not hasattr(cog, "_get") or cog._get(self.guild.id) is self):
                    cog._drop(self.guild.id)
                # Partial failures remain retryable; never set this before teardown.
                self._cleanup_done = complete
