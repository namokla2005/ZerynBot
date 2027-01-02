# -*- coding: utf-8 -*-
"""
Core AI Provider Manager for ZerynBot V2
Manages Multi-Provider (Google Gemini, Groq Cloud, OpenRouter, Mèo AI meoai.top) and Multi-Key Pools.
Provides thread-safe in-memory Circuit Breaker, Round-Robin rotation, and cross-provider failover.
Engineered for ARM64/Termux (Helio G85, 6GB RAM) with zero SQLite WAL write contention on rate limits.
"""

import os
import re
import time
import json
import random
import asyncio
import logging
import threading
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Tuple, Optional, Any

import requests
import aiohttp

logger = logging.getLogger("ZerynAI")

try:
    from ai_logger import ai_logger
except ImportError:
    ai_logger = None

import contextvars

# Model mặc định dùng chung cho toàn hệ thống (bot cog, manager, dashboard admin).
DEFAULT_AI_MODEL = "gemini-3.6-flash"

# Model thực tế của lần gọi thành công gần nhất trong task/thread hiện tại.
_LAST_ACTUAL_MODEL: contextvars.ContextVar = contextvars.ContextVar(
    "ai_last_actual_model", default=None
)


class ProviderResult(tuple):
    """Kết quả (ok, payload) kèm tên model thực đã trả lời.

    Giữ đúng 2 phần tử để tương thích với mọi caller cũ (``ok, res = ...``),
    đồng thời mang thêm ``.model`` / chỉ số [2] cho log và activity feed.
    """

    def __new__(cls, ok, payload, model=None, unpack_model=False):
        obj = super().__new__(cls, (ok, payload))
        obj.model = model
        obj.unpack_model = bool(unpack_model)
        return obj

    @property
    def actual_model(self):
        return getattr(self, "model", None)

    def __iter__(self):
        # Kết quả thành công của provider có thể được unpack 3 phần tử
        # (ok, payload, model). Các caller cũ unpack 2 vẫn dùng được với
        # ProviderResult mặc định (unpack_model=False).
        if getattr(self, "unpack_model", False) and getattr(self, "model", None) is not None:
            return iter((self[0], self[1], self.model))
        return super().__iter__()

    def __getitem__(self, index):
        if index == 2:
            return getattr(self, "model", None)
        return super().__getitem__(index)


def _result_actual_model(result, fallback=None):
    """Lấy model thực từ ProviderResult / tuple 3 phần tử / fallback."""
    try:
        if len(result) >= 3 and result[2]:
            return result[2]
    except Exception:
        pass
    model = getattr(result, "model", None)
    return model or fallback


def get_last_model_used():
    return _LAST_ACTUAL_MODEL.get()


async def _read_limited_stream(stream, limit: int) -> bytes | None:
    """Đọc toàn bộ stream tới EOF và trả None nếu tổng byte vượt ``limit``.

    aiohttp StreamReader.read(n) có thể trả về ít hơn n byte khi dữ liệu mới
    đến theo chunk, nên một lần read(n) không đủ để tải trọn ảnh.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def clear_last_model_used():
    _LAST_ACTUAL_MODEL.set(None)

# ─── Security: Hardcoded Whitelist (Zero SSRF) ──────────────────────────────────
ALLOWED_HOSTS = frozenset({
    "generativelanguage.googleapis.com",
    "api.groq.com",
    "openrouter.ai",
    "api.meoai.top",
})

# ─── Ngân sách thời gian cho đường sync (Flask support chat) ──────────────────
# Support chat chạy trong ThreadPoolExecutor(max_workers=2); nếu không chặn,
# một request có thể giữ 1/2 worker hàng phút (3 provider × 4 key × timeout 15s).
SYNC_TOTAL_BUDGET = 20.0      # giây — tổng thời gian tối đa cho 1 lần gọi AI sync
SYNC_MAX_KEY_ATTEMPTS = 2     # số key tối đa thử trên mỗi provider ở đường sync

# Đường async cũng cần trần ngân sách: trước đây call_ai_async chỉ check deadline ở
# đầu vòng lặp provider, không chặn theo tổng thời gian → 1 lệnh /ask có thể xoay
# 3 provider × 4 key × timeout 15s (~180s) và giữ request đó trên event loop của bot.
ASYNC_TOTAL_BUDGET = 45.0     # giây — tổng thời gian tối đa cho 1 lần call_ai_async
ASYNC_MAX_KEY_ATTEMPTS = 4    # số key tối đa thử trên mỗi provider ở đường async

# Trần số HTTP request cho MỘT lần gọi: trước đây 1 lần fail có thể bắn
# 3 provider × 2-4 key × 4-5 model = 16-60 request, đốt quota vô ích.
SYNC_MAX_REQUESTS = 6
ASYNC_MAX_REQUESTS = 8
MAX_MODELS_PER_PROVIDER = 3   # không thử hết 4-5 model khi cả provider đang lỗi

# Ảnh do người dùng đính kèm trên Discord có thể tới hàng chục MB (server boosted);
# đọc hết rồi base64 (×1.33) + nhân bản trong JSON body sẽ ăn hàng trăm MB RAM trên
# thiết bị 6GB. Gemini chỉ nhận ảnh ≤ 20MB, cap 5MB là đủ và khớp với safe_download.
AI_IMAGE_MAX_BYTES = 5 * 1024 * 1024

# Model vision cho Groq / OpenRouter. Trước đây 2 ID sau bị hard-code trong
# _call_groq_async/_call_openrouter_async: `meta-llama/llama-3.2-11b-vision-preview`
# và `meta-llama/llama-3.2-11b-vision-instruct:free`. Chính tài liệu nội bộ
# .agents/skills/ai_provider_routing/references/groq_active_models.md:27 đánh dấu cả
# dòng llama-3.2-vision là ĐÃ BỊ VÔ HIỆU HÓA → mọi lời gọi kèm ảnh chỉ nhận 404, rồi
# vẫn quay tiếp provider khác (đốt thêm latency và quota). Để trống = provider đó chủ
# động bỏ ảnh và Gemini (còn hỗ trợ vision) xử lý. Điền model ID còn sống qua env
# nếu muốn bật lại, không cần sửa code.
GROQ_VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "").strip()
OPENROUTER_VISION_MODEL = os.getenv("OPENROUTER_VISION_MODEL", "").strip()

_SSRF_HELPER = None


def is_safe_image_url(url: str) -> bool:
    """
    Chặn SSRF cho URL ảnh do người dùng nhập.

    Dùng lại ``dashboard.auth.is_safe_http_url`` (một nguồn logic duy nhất) và
    fail-closed nếu không import được helper.
    """
    global _SSRF_HELPER
    if not url or not isinstance(url, str):
        return False
    if _SSRF_HELPER is None:
        try:
            from dashboard.auth import is_safe_http_url as _helper
            _SSRF_HELPER = _helper
        except Exception:
            _SSRF_HELPER = False  # không kiểm tra được → từ chối (an toàn)
    if _SSRF_HELPER is False:
        return False
    try:
        return bool(_SSRF_HELPER(url))
    except Exception:
        return False

# ─── Supported Default Models ───────────────────────────────────────────────────
GEMINI_MODELS = [
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-3.1-pro-preview"
]

GROQ_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "groq/compound"
]

OPENROUTER_MODELS = [
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-31b-it:free",
    "qwen/qwen3.8-27b:free",
    "nvidia/nemotron-3.5-lightning:free",
]

# Mèo AI (meoai.top) — cổng API OpenAI-compatible trả phí theo token (nạp VietQR).
# Base: https://api.meoai.top/v1 ; auth: Authorization: Bearer <key>.
MEOAI_BASE_URL = "https://api.meoai.top/v1"
MEOAI_MODELS = [
    "deepseek/deepseek-v4.1-flash-1214",
    "openai/gpt-6.2-sol",
    "z-ai/glm-5.3-flash",
    "qwen/qwen4-uncensored",
]
# Model vision mặc định cho MeoAI (để trống dùng model MeoAI đầu tiên; có thể đặt qua env).
MEOAI_VISION_MODEL = os.getenv("MEOAI_VISION_MODEL", "").strip()


def mask_key(key: str) -> str:
    """Mask key for safe display in logs and UI.

    Bản cũ lấy 7 ký tự đầu + 4 ký tự cuối = 11 ký tự THẬT của key 56 ký tự, và các
    regex scrub trong ai_logger chỉ bắt được chuỗi dài nên dạng mask này lọt thẳng vào
    data/bot.log. Giữ lại đúng tiền tố nhà cung cấp (để nhận diện key nào) + 4 ký tự
    cuối là đủ phân biệt mà không tái dựng được key.
    """
    k = (key or "").strip()
    if len(k) <= 12:
        return "****"
    if k.startswith("gsk_"):
        prefix = "gsk_"
    elif k.startswith("sk-or-"):
        prefix = "sk-or-"
    elif k.startswith("AIza"):
        prefix = "AIza"
    else:
        prefix = k[:3]
    return f"{prefix}****{k[-4:]}"


def parse_key_pool(raw: str, max_keys: int = 50) -> List[str]:
    """Parse newline or comma or semicolon separated keys, strip, sanitize and deduplicate."""
    if not raw or not isinstance(raw, str):
        return []
    # Limit raw input length to prevent DOS
    raw = raw[:10000]
    tokens = re.split(r"[\r\n,;]+", raw)
    keys = []
    seen = set()
    for tok in tokens:
        k = tok.strip().strip("'\"")
        # Sanitize: only alphanumeric, hyphen, underscore, dot
        k = re.sub(r"[^a-zA-Z0-9_\.-]", "", k)
        if len(k) >= 8 and len(k) <= 256 and k not in seen:
            seen.add(k)
            keys.append(k)
            if len(keys) >= max_keys:
                break
    return keys


def classify_key(key: str) -> str:
    """
    Classify key provider:
    - Starts with 'gsk_' -> groq
    - Starts with 'sk-or-' -> openrouter
    - Everything else (including 'AIzaSy...' and 'AQ....') -> gemini
    """
    k = (key or "").strip()
    if k.startswith("gsk_"):
        return "groq"
    if k.startswith("sk-or-"):
        return "openrouter"
    return "gemini"


# ─── Safety Metadata Sanitizer ────────────────────────────────────────────────
_SAFETY_PATTERNS_MGR = [
    re.compile(r'[\r\n]*[ \t]*User Safety:[ \t]*\w+[ \t]*', re.IGNORECASE),
    re.compile(r'[\r\n]*[ \t]*Assistant Safety:[ \t]*\w+[ \t]*', re.IGNORECASE),
    re.compile(r'[\r\n]*[ \t]*\[Safety[:\s][^\]]*\][ \t]*', re.IGNORECASE),
    re.compile(r'<safety_ratings>[\s\S]*?</safety_ratings>', re.IGNORECASE),
]


def _sanitize_mgr(text: str) -> str:
    """Strip safety metadata injected by some OpenRouter models (e.g. Nvidia Nemotron)."""
    if not text:
        return text
    for p in _SAFETY_PATTERNS_MGR:
        text = p.sub('', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


class AIProviderManager:
    """
    Singleton AI Manager maintaining:
    - In-memory circuit breaker cooldowns
    - Round-robin pointers
    - Thread-safety with threading.Lock
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._state_lock = threading.Lock()
        # Cooldown tracker: {key: (cooldown_until_timestamp, backoff_seconds)}
        self._cooldowns: Dict[str, Tuple[float, float]] = {}
        # Round-robin index: {provider: int} — chỉ đọc/ghi bên trong `with self._state_lock`
        # (xem get_next_available_key) nên thread-safe khi Flask ThreadPool + bot cùng gọi.
        self._rr_idx: Dict[str, int] = {"gemini": 0, "groq": 0, "openrouter": 0, "meoai": 0}

    # ─── Circuit Breaker & Health ───────────────────────────────────────────────

    def is_in_cooldown(self, key: str) -> bool:
        """Check if key is currently in rate limit cooldown."""
        with self._state_lock:
            info = self._cooldowns.get(key)
            if not info:
                return False
            until, _ = info
            if time.time() < until:
                return True
            # Cooldown expired, clean up
            self._cooldowns.pop(key, None)
            return False

    def mark_cooldown(self, key: str, base_cooldown: float = 60.0):
        """Mark a key as rate-limited with exponential backoff up to 300s."""
        now = time.time()
        with self._state_lock:
            # Purge expired cooldowns to prevent memory leak
            expired = [k for k, v in self._cooldowns.items() if now >= v[0]]
            for k in expired:
                self._cooldowns.pop(k, None)

            info = self._cooldowns.get(key)
            if info:
                _until, prev_backoff = info
                # 429 lặp trong cùng cửa sổ vẫn phải tăng backoff (bản cũ chỉ tăng
                # khi còn <=5s cuối, nên 429 liên tiếp giữ nguyên cooldown ngắn).
                new_backoff = min(max(prev_backoff, base_cooldown) * 1.5, 300.0)
                self._cooldowns[key] = (now + new_backoff, new_backoff)
                logger.warning(f"[AIManager] Key {mask_key(key)} hit rate limit again! Cooldown extended to {new_backoff:.0f}s")
            else:
                self._cooldowns[key] = (now + base_cooldown, base_cooldown)
                logger.warning(f"[AIManager] Key {mask_key(key)} hit rate limit! Cooldown for {base_cooldown:.0f}s")

    def reset_cooldown(self, key: str):
        """Reset cooldown when key succeeds."""
        with self._state_lock:
            self._cooldowns.pop(key, None)

    def get_next_available_key(self, provider: str, keys: List[str]) -> Optional[str]:
        """
        Get the next available key for a provider using round-robin.
        Skips keys currently in cooldown. If all are in cooldown, returns the one that expires soonest.
        """
        if not keys:
            return None
        with self._state_lock:
            start_idx = self._rr_idx.get(provider, 0) % len(keys)
            # Try finding one not in cooldown
            for offset in range(len(keys)):
                idx = (start_idx + offset) % len(keys)
                k = keys[idx]
                info = self._cooldowns.get(k)
                if not info or time.time() >= info[0]:
                    self._rr_idx[provider] = (idx + 1) % len(keys)
                    return k

            # Tất cả đang cooldown -> trả None. Bản cũ trả key sớm nhất, khiến
            # vòng lặp gọi lại đúng key vừa 429 thêm 4 lần.
            return None

    # ─── Configuration Loader ──────────────────────────────────────────────────

    def load_pools(self) -> Dict[str, Any]:
        """
        Load configured key pools and routing options from database & config.
        Safe to call from any thread or process.
        """
        try:
            import database as db
            import config

            gemini_raw = db.get_global_setting("gemini_api_keys", "")
            groq_raw = db.get_global_setting("groq_api_keys", "")
            openrouter_raw = db.get_global_setting("openrouter_api_keys", "")
            meoai_raw = db.get_global_setting("meoai_api_keys", "")
            routing_mode = db.get_global_setting("global_ai_provider", "auto").strip().lower()
            model = db.get_global_setting("global_ai_model", DEFAULT_AI_MODEL).strip()
            try:
                binding = json.loads(db.get_global_setting("global_ai_model_binding", ""))
                model_provider = binding.get("provider", "") if isinstance(binding, dict) and binding.get("model") == model else ""
            except (TypeError, ValueError):
                model_provider = ""
            legacy_key = db.get_global_setting("gemini_api_key", "") or config.GEMINI_API_KEY
        except Exception as e:
            logger.error(f"[AIManager] Error loading pools from DB: {e}")
            gemini_raw, groq_raw, openrouter_raw, meoai_raw = "", "", "", ""
            routing_mode = "auto"
            model = DEFAULT_AI_MODEL
            model_provider = ""
            legacy_key = ""

        gemini_keys = parse_key_pool(gemini_raw)
        groq_keys = parse_key_pool(groq_raw)
        openrouter_keys = parse_key_pool(openrouter_raw)
        meoai_keys = parse_key_pool(meoai_raw)

        # Legacy fallback if pools are empty
        if legacy_key:
            ck = classify_key(legacy_key)
            if ck == "groq" and legacy_key not in groq_keys:
                groq_keys.insert(0, legacy_key)
            elif ck == "openrouter" and legacy_key not in openrouter_keys:
                openrouter_keys.insert(0, legacy_key)
            elif ck == "gemini" and legacy_key not in gemini_keys:
                gemini_keys.insert(0, legacy_key)

        return {
            "gemini_keys": gemini_keys,
            "groq_keys": groq_keys,
            "openrouter_keys": openrouter_keys,
            "meoai_keys": meoai_keys,
            "routing_mode": routing_mode,  # 'auto', 'gemini', 'groq', 'openrouter', 'meoai'
            "model_provider": model_provider if model_provider in ("gemini", "groq", "openrouter", "meoai") else "",
            "model": model
        }

    def _get_provider_chain(self, routing: str, model: str) -> List[str]:
        """
        Determines the failover order of AI providers.

        KEY RULE: Google AI Studio (Gemini) is ALWAYS the LAST fallback in 'auto' mode,
        regardless of which model is selected as preferred. Gemini is slow on Termux ARM64
        (response time ~60s+). It is only placed first when routing is EXPLICITLY forced
        to 'gemini' by the admin.

        Mèo AI (meoai, trả phí theo token) đứng sau các provider free (Groq/OpenRouter)
        nhưng trước Gemini trong chuỗi auto; chỉ đứng đầu khi admin ép routing 'meoai'
        hoặc model đang chọn được gắn binding provider 'meoai'.
        """
        # 1. Forced routing mode (admin explicitly picks a provider)
        if routing == "gemini":
            return ["gemini", "groq", "openrouter", "meoai"]
        if routing == "groq":
            return ["groq", "openrouter", "meoai", "gemini"]
        if routing == "openrouter":
            return ["openrouter", "groq", "meoai", "gemini"]
        if routing == "meoai":
            return ["meoai", "groq", "openrouter", "gemini"]

        # 2. Auto routing mode: Google Gemini is ALWAYS last, regardless of preferred model.
        #    Detect preferred provider from model name only to determine Groq vs OpenRouter order.
        m = (model or "").strip().lower()

        if "gemma" in m or m.startswith("openrouter/") or m.startswith("nvidia/"):
            # OpenRouter model selected → OpenRouter first, Groq second, Gemini LAST
            return ["openrouter", "groq", "meoai", "gemini"]
        elif (
            m in ("openai/gpt-oss-20b", "openai/gpt-oss-120b", "groq/compound", "groq/compound-mini")
            or m.startswith("qwen")
            or m.startswith("groq/")
            or m.startswith("openai/")
        ):
            # Groq model selected → Groq first, OpenRouter second, Gemini LAST
            return ["groq", "openrouter", "meoai", "gemini"]
        else:
            # Default (including gemini-* model selected as preferred): Groq → OpenRouter → MeoAI → Gemini LAST
            # Even if user selects a Gemini model as "preferred", the system still tries
            # Groq/OpenRouter first for speed. Gemini is only used as a last-resort fallback.
            return ["groq", "openrouter", "meoai", "gemini"]

    # ─── Synchronous Execution (Flask / Web Support Chat) ──────────────────────

    def _call_gemini_sync(self, key: str, prompt: str, system_instruction: str = "", model: str = DEFAULT_AI_MODEL, timeout: int = 12, deadline: float | None = None, request_budget: list[int] | None = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Synchronous Google Gemini call with SSRF defense."""
        target_models = [model] if model and (exact_model or model.startswith("gemini-")) else []
        for m in GEMINI_MODELS:
            if m not in target_models:
                target_models.append(m)

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": key
        }
        body: Dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 1200}
        }
        if system_instruction:
            body["system_instruction"] = {"parts": [{"text": system_instruction}]}

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:

            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            # Whitelist check
            parsed = urlparse(url)
            if parsed.hostname not in ALLOWED_HOSTS:
                return False, "SSRF Blocked"

            try:
                resp = requests.post(url, headers=headers, json=body, timeout=call_timeout, allow_redirects=False)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts:
                            self.reset_cooldown(key)
                            actual_model = str(data.get("modelVersion") or m)
                            _LAST_ACTUAL_MODEL.set(actual_model)
                            return ProviderResult(True, parts[0].get("text", "").strip(), actual_model, unpack_model=True)
                elif resp.status_code == 429:
                    self.mark_cooldown(key, base_cooldown=60.0)
                    return False, "RATE_LIMIT_429"
                else:
                    last_error = f"HTTP {resp.status_code}"
            except requests.exceptions.Timeout:
                last_error = "Timeout"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "Gemini API Error"

    def _call_groq_sync(self, key: str, prompt: str, system_instruction: str = "", model: str = "qwen/qwen3.8-27b", timeout: int = 12, deadline: float | None = None, request_budget: list[int] | None = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Synchronous Groq Cloud call with SSRF defense."""
        target_models = [model] if model and (exact_model or (not model.startswith(("gemini-", "openrouter/", "nvidia/")) and ":free" not in model)) else []
        for m in GROQ_MODELS:
            if m not in target_models:
                target_models.append(m)

        url = "https://api.groq.com/openai/v1/chat/completions"
        parsed = urlparse(url)
        if parsed.hostname not in ALLOWED_HOSTS:
            return False, "SSRF Blocked"

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json"
        }
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:

            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            body = {
                "model": m,
                "messages": messages,
                "temperature": 0.5,
                "max_tokens": 1200
            }
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=call_timeout, allow_redirects=False)
                if resp.status_code == 200:
                    data = resp.json()
                    choices = data.get("choices", [])
                    if choices:
                        self.reset_cooldown(key)
                        actual_model = str(data.get("model") or m)
                        _LAST_ACTUAL_MODEL.set(actual_model)
                        return ProviderResult(True, choices[0].get("message", {}).get("content", "").strip(), actual_model, unpack_model=True)
                elif resp.status_code == 429:
                    self.mark_cooldown(key, base_cooldown=60.0)
                    return False, "RATE_LIMIT_429"
                else:
                    last_error = f"HTTP {resp.status_code}"
            except requests.exceptions.Timeout:
                last_error = "Timeout"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "Groq API Error"

    def _call_openrouter_sync(self, key: str, prompt: str, system_instruction: str = "", model: str = "openrouter/free", timeout: int = 15, deadline: float | None = None, request_budget: list[int] | None = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Synchronous OpenRouter call with SSRF defense."""
        url = "https://openrouter.ai/api/v1/chat/completions"
        parsed = urlparse(url)
        if parsed.hostname not in ALLOWED_HOSTS:
            return False, "SSRF Blocked"

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://zerynbot.id.vn",
            "X-Title": "ZerynBot"
        }
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        target_models = []
        if model and (exact_model or ":free" in model or model.startswith(("openrouter/", "nvidia/", "google/gemma"))):
            target_models.append(model)
        for m in OPENROUTER_MODELS:
            if m not in target_models:
                target_models.append(m)

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:

            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            body = {"model": m, "messages": messages, "max_tokens": 1200}
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=call_timeout, allow_redirects=False)
                if resp.status_code == 200:
                    data = resp.json()
                    choices = data.get("choices", [])
                    if choices:
                        self.reset_cooldown(key)
                        actual_model = str(data.get("model") or m)
                        _LAST_ACTUAL_MODEL.set(actual_model)
                        return ProviderResult(True, choices[0].get("message", {}).get("content", "").strip(), actual_model, unpack_model=True)
                elif resp.status_code == 429:
                    self.mark_cooldown(key, base_cooldown=60.0)
                    return False, "RATE_LIMIT_429"
                else:
                    last_error = f"HTTP {resp.status_code}"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "OpenRouter API Error"

    def _call_meoai_sync(self, key: str, prompt: str, system_instruction: str = "", model: str = "deepseek/deepseek-v4.1-flash-1214", timeout: int = 15, deadline: float | None = None, request_budget: list[int] | None = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Synchronous Mèo AI (meoai.top) call — OpenAI-compatible Chat Completions."""
        url = f"{MEOAI_BASE_URL}/chat/completions"
        parsed = urlparse(url)
        if parsed.hostname not in ALLOWED_HOSTS:
            return False, "SSRF Blocked"

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        target_models = []
        if model and exact_model:
            target_models.append(model)
        elif model and model in MEOAI_MODELS:
            target_models.append(model)
        for m in MEOAI_MODELS:
            if m not in target_models:
                target_models.append(m)

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:
            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            body = {"model": m, "messages": messages, "max_tokens": 1200}
            try:
                resp = requests.post(url, headers=headers, json=body, timeout=call_timeout, allow_redirects=False)
                if resp.status_code == 200:
                    data = resp.json()
                    choices = data.get("choices", [])
                    if choices:
                        self.reset_cooldown(key)
                        actual_model = str(data.get("model") or m)
                        _LAST_ACTUAL_MODEL.set(actual_model)
                        return ProviderResult(True, choices[0].get("message", {}).get("content", "").strip(), actual_model, unpack_model=True)
                elif resp.status_code == 429:
                    self.mark_cooldown(key, base_cooldown=60.0)
                    return False, "RATE_LIMIT_429"
                elif resp.status_code in (401, 403):
                    # Key sai/hết hạn → dừng thử model, để vòng ngoài xoay key khác.
                    last_error = f"HTTP {resp.status_code}"
                    break
                else:
                    last_error = f"HTTP {resp.status_code}"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "MeoAI API Error"

    def call_ai_sync(self, prompt: str, system_instruction: str = "") -> Tuple[bool, str]:
        """
        Main synchronous entry point with multi-key rotation and multi-provider failover.
        Returns: (success_bool, response_or_error_string)
        """
        _LAST_ACTUAL_MODEL.set(None)
        cfg = self.load_pools()
        routing = cfg["routing_mode"]
        model = cfg["model"]

        gemini_pool = list(cfg["gemini_keys"])
        groq_pool = list(cfg["groq_keys"])
        openrouter_pool = list(cfg["openrouter_keys"])

        # Determine order of provider attempts (Google Gemini is always last fallback)
        provider_chain = self._get_provider_chain(routing, model)
        selected_provider = cfg.get("model_provider", "")
        # Chỉ ưu tiên binding khi routing ở chế độ auto; chế độ ép provider
        # ('gemini'/'groq'/'openrouter'/'meoai') phải thắng binding của model.
        if routing == "auto" and selected_provider in provider_chain:
            provider_chain = [selected_provider] + [p for p in provider_chain if p != selected_provider]

        pools_map = {
            "gemini": gemini_pool,
            "groq": groq_pool,
            "openrouter": openrouter_pool,
            "meoai": list(cfg.get("meoai_keys") or []),
        }

        # Ngân sách thời gian: đường sync chạy trong ThreadPoolExecutor của Flask
        # support chat (chỉ 2 worker) nên tuyệt đối không được giữ thread hàng phút.
        deadline = time.monotonic() + SYNC_TOTAL_BUDGET
        request_budget = [SYNC_MAX_REQUESTS]
        t0 = time.monotonic()

        # Try providers in chain
        for provider in provider_chain:
            if request_budget[0] <= 0:
                break
            if time.monotonic() >= deadline:
                logger.info(
                    "[AIManager] Hết ngân sách %.0fs cho đường sync — dừng thử provider.",
                    SYNC_TOTAL_BUDGET,
                )
                break
            p_keys = pools_map.get(provider, [])
            if not p_keys:
                continue

            # Giới hạn số key thử trên mỗi provider (sync).
            attempts = min(len(p_keys), SYNC_MAX_KEY_ATTEMPTS)
            for _ in range(attempts):
                if request_budget[0] <= 0:
                    break
                if time.monotonic() >= deadline:
                    break
                active_key = self.get_next_available_key(provider, p_keys)
                if not active_key:
                    break

                # Slight jitter to prevent thundering herd
                time.sleep(random.uniform(0.005, 0.02))
                call_timeout = max(1, min(15, int(deadline - time.monotonic())))

                if provider == "gemini":
                    result = self._call_gemini_sync(active_key, prompt, system_instruction, model=model, timeout=call_timeout, deadline=deadline, request_budget=request_budget, **({"exact_model": True} if provider == selected_provider else {}))
                elif provider == "groq":
                    result = self._call_groq_sync(active_key, prompt, system_instruction, model=model, timeout=call_timeout, deadline=deadline, request_budget=request_budget, **({"exact_model": True} if provider == selected_provider else {}))
                elif provider == "openrouter":
                    result = self._call_openrouter_sync(active_key, prompt, system_instruction, model=model, timeout=call_timeout, deadline=deadline, request_budget=request_budget, **({"exact_model": True} if provider == selected_provider else {}))
                elif provider == "meoai":
                    result = self._call_meoai_sync(active_key, prompt, system_instruction, model=model, timeout=call_timeout, deadline=deadline, request_budget=request_budget, **({"exact_model": True} if provider == selected_provider else {}))
                else:
                    result = (False, "Unknown provider")
                ok, res = result[0], result[1]
                actual_model = _result_actual_model(result)

                if ok:
                    lat_ms = int((time.monotonic() - t0) * 1000)
                    used_model = actual_model or model
                    _LAST_ACTUAL_MODEL.set(used_model)
                    if ai_logger:
                        ai_logger.log_event(
                            source="model1",
                            model=used_model,
                            provider=provider,
                            latency_ms=lat_ms,
                            status="OK",
                            message=f"Xử lý thành công trong {lat_ms}ms"
                        )
                    return ProviderResult(True, res, used_model)

                # If rate limited (429), try next key in this provider's pool
                if res == "RATE_LIMIT_429":
                    if ai_logger:
                        ai_logger.log_event(
                            source="model1",
                            model=model,
                            provider=provider,
                            latency_ms=int((time.monotonic() - t0) * 1000),
                            status="WARN",
                            message=f"Key {mask_key(active_key)} bị 429 Rate-Limit, đang xoay tua..."
                        )
                    continue
                # If invalid key or other error, also continue to next key
                continue

            # If all keys in this provider failed, log and fall through to next provider
            logger.info(f"[AIManager] Provider '{provider}' pool exhausted/rate-limited. Failing over to next provider...")
            if ai_logger:
                ai_logger.log_event(
                    source="model1",
                    model=model,
                    provider=provider,
                    latency_ms=0,
                    status="WARN",
                    message=f"Hết key khả dụng trên {provider}. Chuyển tầng sang provider dự phòng..."
                )

        if ai_logger:
            ai_logger.log_event(
                source="model1",
                model=model,
                provider=routing,
                latency_ms=0,
                status="ERROR",
                message="Toàn bộ AI Providers và Key Pools đều không phản hồi"
            )
        return False, ""

    # ─── Asynchronous Execution (Discord Bot / cogs/ai.py) ──────────────────────

    async def _call_gemini_async(self, session: aiohttp.ClientSession, key: str, prompt: str, system_instruction: str = "", model: str = DEFAULT_AI_MODEL, image_url: str = None, timeout: int = 15, deadline: float | None = None, request_budget: list[int] | None = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Asynchronous Google Gemini call with SSRF defense and Vision support."""
        parts: List[Dict[str, Any]] = [{"text": prompt}]
        if image_url and not is_safe_image_url(image_url):
            return False, "IMAGE_SSRF_BLOCKED"
        if image_url:
            try:
                import base64
                async with session.get(
                    image_url,
                    timeout=aiohttp.ClientTimeout(total=8),
                    allow_redirects=False,
                ) as img_resp:
                    if img_resp.status != 200:
                        return False, f"IMAGE_DOWNLOAD_HTTP_{img_resp.status}"
                    declared = img_resp.headers.get("Content-Length", "")
                    if declared.isdigit() and int(declared) > AI_IMAGE_MAX_BYTES:
                        return False, "IMAGE_TOO_LARGE"
                    mime = (img_resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if not mime.startswith("image/"):
                        return False, "IMAGE_BAD_TYPE"
                    # Content-Length có thể nói dối và read(n) có thể trả ít hơn n:
                    # đọc tới EOF, dừng ngay khi vượt giới hạn.
                    img_bytes = await _read_limited_stream(img_resp.content, AI_IMAGE_MAX_BYTES)
                    if img_bytes is None:
                        return False, "IMAGE_TOO_LARGE"
                    parts.append({
                        "inline_data": {
                            "mime_type": mime,
                            "data": base64.b64encode(img_bytes).decode("utf-8")
                        }
                    })
            except Exception as exc:
                # Trước đây `except: pass` khiến prompt được gửi đi KHÔNG kèm ảnh
                # rồi báo thành công → người dùng nhận câu trả lời lệch nội dung.
                logger.warning(f"[AIManager] Tải ảnh cho vision thất bại: {exc}")
                return False, "IMAGE_DOWNLOAD_FAILED"

        target_models = [model] if model and (exact_model or model.startswith("gemini-")) else []
        for m in GEMINI_MODELS:
            if m not in target_models:
                target_models.append(m)

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": key
        }
        body: Dict[str, Any] = {
            "contents": [{"parts": parts}],
            # Gemini là provider duy nhất không đặt trần output → 1 câu trả lời dài
            # vô hạn vừa chậm vừa tốn quota (Groq 1200, OpenRouter 1500).
            "generationConfig": {"maxOutputTokens": 1200}
        }
        if system_instruction:
            body["system_instruction"] = {"parts": [{"text": system_instruction}]}

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:

            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
            parsed = urlparse(url)
            if parsed.hostname not in ALLOWED_HOSTS:
                return False, "SSRF Blocked"

            try:
                async with session.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=call_timeout), allow_redirects=False) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        candidates = data.get("candidates", [])
                        if candidates:
                            cparts = candidates[0].get("content", {}).get("parts", [])
                            if cparts:
                                self.reset_cooldown(key)
                                actual_model = str(data.get("modelVersion") or m)
                                _LAST_ACTUAL_MODEL.set(actual_model)
                                return ProviderResult(True, cparts[0].get("text", "").strip(), actual_model, unpack_model=True)
                    elif resp.status == 429:
                        self.mark_cooldown(key, base_cooldown=60.0)
                        return False, "RATE_LIMIT_429"
                    else:
                        last_error = f"HTTP {resp.status}"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "Gemini API Error"

    async def _call_groq_async(self, session: aiohttp.ClientSession, key: str, prompt: str, system_instruction: str = "", model: str = "qwen/qwen3.8-27b", image_url: str = None, timeout: int = 15, deadline: float | None = None, request_budget: list[int] | None = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Asynchronous Groq Cloud call."""
        url = "https://api.groq.com/openai/v1/chat/completions"
        parsed = urlparse(url)
        if parsed.hostname not in ALLOWED_HOSTS:
            return False, "SSRF Blocked"

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json"
        }
        messages: List[Dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})

        if image_url and not is_safe_image_url(image_url):
            return False, "IMAGE_SSRF_BLOCKED"

        if image_url:
            if not GROQ_VISION_MODEL:
                return False, "GROQ_VISION_UNAVAILABLE"
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt or "Hãy mô tả và phân tích bức ảnh này."},
                    {"type": "image_url", "image_url": {"url": image_url}}
                ]
            })
            target_models = [GROQ_VISION_MODEL]
        else:
            messages.append({"role": "user", "content": prompt})
            target_models = [model] if model and (exact_model or (not model.startswith(("gemini-", "openrouter/", "nvidia/")) and ":free" not in model)) else []
            for m in GROQ_MODELS:
                if m not in target_models:
                    target_models.append(m)

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:

            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            body = {
                "model": m,
                "messages": messages,
                "temperature": 0.6,
                "max_tokens": 1500
            }
            try:
                async with session.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=call_timeout), allow_redirects=False) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        choices = data.get("choices", [])
                        if choices:
                            self.reset_cooldown(key)
                            actual_model = str(data.get("model") or m)
                            _LAST_ACTUAL_MODEL.set(actual_model)
                            return ProviderResult(True, choices[0].get("message", {}).get("content", "").strip(), actual_model, unpack_model=True)
                    elif resp.status == 429:
                        self.mark_cooldown(key, base_cooldown=60.0)
                        return False, "RATE_LIMIT_429"
                    else:
                        last_error = f"HTTP {resp.status}"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "Groq API Error"

    async def _call_openrouter_async(self, session: aiohttp.ClientSession, key: str, prompt: str, system_instruction: str = "", image_url: str = None, timeout: int = 15, deadline: float | None = None, request_budget: list[int] | None = None, model: str = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Asynchronous OpenRouter call."""
        url = "https://openrouter.ai/api/v1/chat/completions"
        parsed = urlparse(url)
        if parsed.hostname not in ALLOWED_HOSTS:
            return False, "SSRF Blocked"

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://zerynbot.id.vn",
            "X-Title": "ZerynBot"
        }
        messages: List[Dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})

        if image_url and not is_safe_image_url(image_url):
            return False, "IMAGE_SSRF_BLOCKED"

        if image_url:
            if not OPENROUTER_VISION_MODEL:
                return False, "OPENROUTER_VISION_UNAVAILABLE"
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt or "Hãy mô tả và phân tích bức ảnh này."},
                    {"type": "image_url", "image_url": {"url": image_url}}
                ]
            })
            target_models = [OPENROUTER_VISION_MODEL]
        else:
            messages.append({"role": "user", "content": prompt})
            target_models = []
            if model and (exact_model or ":free" in model or model.startswith(("openrouter/", "nvidia/", "google/gemma"))):
                target_models.append(model)
            for m in OPENROUTER_MODELS:
                if m not in target_models:
                    target_models.append(m)

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:

            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            body = {"model": m, "messages": messages, "max_tokens": 1500}
            try:
                async with session.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=call_timeout), allow_redirects=False) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        choices = data.get("choices", [])
                        if choices:
                            raw = choices[0].get("message", {}).get("content", "") or ""
                            clean = _sanitize_mgr(raw)
                            if clean:
                                self.reset_cooldown(key)
                                actual_model = str(data.get("model") or m)
                                _LAST_ACTUAL_MODEL.set(actual_model)
                                return ProviderResult(True, clean, actual_model, unpack_model=True)
                    elif resp.status == 429:
                        self.mark_cooldown(key, base_cooldown=60.0)
                        return False, "RATE_LIMIT_429"
                    elif resp.status == 529:  # OpenRouter overloaded
                        import asyncio
                        await asyncio.sleep(2)
                        last_error = "OVERLOADED_529"
                    else:
                        last_error = f"HTTP {resp.status}"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "OpenRouter API Error"

    async def _call_meoai_async(self, session: aiohttp.ClientSession, key: str, prompt: str, system_instruction: str = "", image_url: str = None, timeout: int = 15, deadline: float | None = None, request_budget: list[int] | None = None, model: str = None, exact_model: bool = False) -> Tuple[bool, str]:
        """Asynchronous Mèo AI (meoai.top) call — OpenAI-compatible Chat Completions."""
        url = f"{MEOAI_BASE_URL}/chat/completions"
        parsed = urlparse(url)
        if parsed.hostname not in ALLOWED_HOSTS:
            return False, "SSRF Blocked"

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        messages: List[Dict[str, Any]] = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})

        # `is_safe_image_url` là helper module-level ở trên (dùng chung cho Gemini/OpenRouter;
        # fail-closed nếu không import được dashboard.auth) — chặn URL ảnh nội bộ/không hợp lệ.
        if image_url and not is_safe_image_url(image_url):
            return False, "IMAGE_SSRF_BLOCKED"

        target_models = []
        if image_url:
            vision_model = MEOAI_VISION_MODEL or (model if exact_model and model else "") or MEOAI_MODELS[0]
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt or "Hãy mô tả và phân tích bức ảnh này."},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            })
            target_models = [vision_model]
        else:
            messages.append({"role": "user", "content": prompt})
            if model and exact_model:
                target_models.append(model)
            elif model and model in MEOAI_MODELS:
                target_models.append(model)
            for m in MEOAI_MODELS:
                if m not in target_models:
                    target_models.append(m)

        last_error = ""
        for m in target_models[:MAX_MODELS_PER_PROVIDER]:
            if deadline is not None and time.monotonic() >= deadline:
                last_error = "BUDGET_EXHAUSTED"
                break
            if request_budget is not None:
                if request_budget[0] <= 0:
                    last_error = "REQUEST_BUDGET_EXHAUSTED"
                    break
                request_budget[0] -= 1
            call_timeout = timeout
            if deadline is not None:
                call_timeout = max(1, min(timeout, int(deadline - time.monotonic())))
            body = {"model": m, "messages": messages, "max_tokens": 1500}
            try:
                async with session.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=call_timeout), allow_redirects=False) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        choices = data.get("choices", [])
                        if choices:
                            raw = choices[0].get("message", {}).get("content", "") or ""
                            clean = _sanitize_mgr(raw)
                            if clean:
                                self.reset_cooldown(key)
                                actual_model = str(data.get("model") or m)
                                _LAST_ACTUAL_MODEL.set(actual_model)
                                return ProviderResult(True, clean, actual_model, unpack_model=True)
                    elif resp.status == 429:
                        self.mark_cooldown(key, base_cooldown=60.0)
                        return False, "RATE_LIMIT_429"
                    elif resp.status in (401, 403):
                        last_error = f"HTTP {resp.status}"
                        break
                    else:
                        last_error = f"HTTP {resp.status}"
            except Exception as e:
                last_error = str(e)

        return False, last_error or "MeoAI API Error"

    async def call_ai_async(self, prompt: str, system_instruction: str = "", image_url: str = None, preferred_model: str = None) -> Tuple[bool, str]:
        """
        Main asynchronous entry point with multi-key rotation and multi-provider failover.
        Returns: (success_bool, response_or_error_string)
        """
        _LAST_ACTUAL_MODEL.set(None)
        cfg = await asyncio.to_thread(self.load_pools)
        routing = cfg["routing_mode"]
        model = preferred_model or cfg["model"]
        deadline = time.monotonic() + ASYNC_TOTAL_BUDGET
        request_budget = [ASYNC_MAX_REQUESTS]

        gemini_pool = list(cfg["gemini_keys"])
        groq_pool = list(cfg["groq_keys"])
        openrouter_pool = list(cfg["openrouter_keys"])

        # Determine order of provider attempts (Google Gemini is always last fallback)
        provider_chain = self._get_provider_chain(routing, model)
        selected_provider = cfg.get("model_provider", "") if not preferred_model or preferred_model == cfg["model"] else ""
        if routing == "auto" and selected_provider in provider_chain:
            provider_chain = [selected_provider] + [p for p in provider_chain if p != selected_provider]

        pools_map = {
            "gemini": gemini_pool,
            "groq": groq_pool,
            "openrouter": openrouter_pool,
            "meoai": list(cfg.get("meoai_keys") or []),
        }

        async with aiohttp.ClientSession() as session:
            for provider in provider_chain:
                if request_budget[0] <= 0:
                    break
                if time.monotonic() >= deadline:
                    logger.warning(
                        f"[AIManager] call_ai_async hết ngân sách {ASYNC_TOTAL_BUDGET}s — "
                        f"dừng failover sớm để không treo event loop."
                    )
                    break
                p_keys = pools_map.get(provider, [])
                if not p_keys:
                    continue

                attempts = min(len(p_keys), ASYNC_MAX_KEY_ATTEMPTS)
                for _ in range(attempts):
                    if request_budget[0] <= 0:
                        break
                    if time.monotonic() >= deadline:
                        break
                    active_key = self.get_next_available_key(provider, p_keys)
                    if not active_key:
                        break

                    t0_attempt = time.time()
                    call_timeout = max(1, min(15, int(deadline - time.monotonic())))
                    if provider == "gemini":
                        result = await self._call_gemini_async(session, active_key, prompt, system_instruction, model=model, image_url=image_url, timeout=call_timeout, deadline=deadline, request_budget=request_budget, **({"exact_model": True} if provider == selected_provider else {}))
                    elif provider == "groq":
                        result = await self._call_groq_async(session, active_key, prompt, system_instruction, model=model, image_url=image_url, timeout=call_timeout, deadline=deadline, request_budget=request_budget, **({"exact_model": True} if provider == selected_provider else {}))
                    elif provider == "openrouter":
                        result = await self._call_openrouter_async(session, active_key, prompt, system_instruction, image_url=image_url, timeout=call_timeout, deadline=deadline, request_budget=request_budget, model=model, **({"exact_model": True} if provider == selected_provider else {}))
                    elif provider == "meoai":
                        result = await self._call_meoai_async(session, active_key, prompt, system_instruction, image_url=image_url, timeout=call_timeout, deadline=deadline, request_budget=request_budget, model=model, **({"exact_model": True} if provider == selected_provider else {}))
                    else:
                        result = (False, "Unknown provider")
                    ok, res = result[0], result[1]
                    actual_model = _result_actual_model(result)

                    if ok:
                        lat_ms = int((time.time() - t0_attempt) * 1000)
                        used_model = actual_model or model
                        _LAST_ACTUAL_MODEL.set(used_model)
                        if ai_logger:
                            ai_logger.log_event(
                                source="model1",
                                model=used_model,
                                provider=provider,
                                latency_ms=lat_ms,
                                status="OK",
                                message=f"Xử lý thành công trong {lat_ms}ms"
                            )
                        return ProviderResult(True, res, used_model, unpack_model=True)

                    if res == "RATE_LIMIT_429":
                        if ai_logger:
                            ai_logger.log_event(
                                source="model1",
                                model=model,
                                provider=provider,
                                latency_ms=int((time.time() - t0_attempt) * 1000),
                                status="WARN",
                                message=f"Key {mask_key(active_key)} bị 429 Rate-Limit, đang xoay tua..."
                            )
                        continue
                    continue

                logger.info(f"[AIManager] Async Provider '{provider}' pool exhausted/rate-limited. Failing over...")
                if ai_logger:
                    ai_logger.log_event(
                        source="model1",
                        model=model,
                        provider=provider,
                        latency_ms=0,
                        status="WARN",
                        message=f"Hết key khả dụng trên {provider}. Chuyển tầng sang provider dự phòng..."
                    )

        if ai_logger:
            ai_logger.log_event(
                source="model1",
                model=model,
                provider=routing,
                latency_ms=0,
                status="ERROR",
                message="Toàn bộ AI Providers và Key Pools đều không phản hồi"
            )
        return False, ""

    # ─── Gọi 1 provider với 1 key CỤ THỂ (key riêng của guild) ──────────────────

    async def call_provider_async(
        self,
        provider: str,
        key: str,
        prompt: str,
        system_instruction: str = "",
        image_url: str = None,
        preferred_model: str = None,
    ) -> Tuple[bool, str]:
        """
        Gọi đúng 1 provider bằng 1 key CỤ THỂ (key riêng từng guild).

        Trước đây bot/cogs/ai.py tự implement lại HTTP cho cả 3 provider → tồn tại
        hai bản logic AI song song (một bản có cooldown/circuit breaker/sanitize,
        một bản không). Nay mọi đường đi đều dùng chung implementation tại đây.

        Trả về (ok, text). Bị 429 → (False, "RATE_LIMIT_429") và key vào cooldown
        như pool toàn cục; URL ảnh không an toàn → (False, "IMAGE_SSRF_BLOCKED").

        Lưu ý: mỗi lần gọi tạo 1 ClientSession riêng (giống call_ai_async) — cố ý
        không giữ session dài hạn trong singleton vì manager được dùng từ cả bot
        (event loop) lẫn dashboard (thread), tránh dùng session qua nhiều loop.
        """
        k = (key or "").strip()
        if not k:
            return False, "EMPTY_KEY"
        if self.is_in_cooldown(k):
            return False, "RATE_LIMIT_429"

        # Đọc binding ngoài event loop; chỉ áp dụng cho đúng model/provider toàn cục.
        cfg = await asyncio.to_thread(self.load_pools)
        model = (preferred_model or cfg.get("model") or "").strip()
        exact = bool(model and provider == cfg.get("model_provider"))

        _LAST_ACTUAL_MODEL.set(None)
        async with aiohttp.ClientSession() as session:
            if provider == "gemini":
                gemini_model = model if exact or model.startswith("gemini-") else DEFAULT_AI_MODEL
                result = await self._call_gemini_async(
                    session, k, prompt, system_instruction,
                    model=gemini_model, image_url=image_url,
                    **({"exact_model": True} if exact else {}),
                )
            elif provider == "groq":
                result = await self._call_groq_async(
                    session, k, prompt, system_instruction,
                    model=model, image_url=image_url,
                    **({"exact_model": True} if exact else {}),
                )
            elif provider == "openrouter":
                result = await self._call_openrouter_async(
                    session, k, prompt, system_instruction, image_url=image_url,
                    **({"model": model, "exact_model": True} if exact else {}),
                )
            elif provider == "meoai":
                result = await self._call_meoai_async(
                    session, k, prompt, system_instruction, image_url=image_url,
                    **({"model": model, "exact_model": True} if exact else {}),
                )
            else:
                return False, "Unknown provider"
        if result and result[0]:
            actual_model = _result_actual_model(result, model or DEFAULT_AI_MODEL)
            _LAST_ACTUAL_MODEL.set(actual_model)
            return ProviderResult(True, result[1], actual_model, unpack_model=True)
        return result

    # ─── Multi-Key Diagnostics & Testing ───────────────────────────────────────

    def test_single_key(self, key: str, target_model: str = "", provider: str = "") -> Dict[str, Any]:
        """Test a single key against its respective provider and measure latency.

        provider="" → tự phân loại theo tiền tố key (hành vi cũ).
        provider="meoai" → test MeoAI pool (key MeoAI không có tiền tố nhận dạng).
        """
        k = (key or "").strip()
        if not k:
            return {"ok": False, "provider": "unknown", "key": "", "message": "Key rỗng"}

        prov = (provider or "").strip().lower() or classify_key(k)
        masked = mask_key(k)
        t0 = time.time()

        if prov == "groq":
            m = target_model if (target_model and not target_model.startswith("gemini-")) else "qwen/qwen3.8-27b"
            result = self._call_groq_sync(k, "Hi", model=m, timeout=6)
            ok, res = result[0], result[1]
            latency = int((time.time() - t0) * 1000)
            if ok:
                return {
                    "ok": True,
                    "provider": "Groq Cloud",
                    "model": m,
                    "key_masked": masked,
                    "latency_ms": latency,
                    "message": f"🟢 Kết nối Groq siêu tốc ({latency}ms) với {m}"
                }
            return {
                "ok": False,
                "provider": "Groq Cloud",
                "model": m,
                "key_masked": masked,
                "latency_ms": latency,
                "message": f"🔴 Lỗi kết nối Groq: {res}"
            }

        elif prov == "openrouter":
            m = "openrouter/free"
            result = self._call_openrouter_sync(k, "Hi", model=m, timeout=12)
            ok, res = result[0], result[1]
            latency = int((time.time() - t0) * 1000)
            if ok:
                return {
                    "ok": True,
                    "provider": "OpenRouter",
                    "model": m,
                    "key_masked": masked,
                    "latency_ms": latency,
                    "message": f"🟢 Kết nối OpenRouter Free ({latency}ms) với {m}"
                }
            return {
                "ok": False,
                "provider": "OpenRouter",
                "model": m,
                "key_masked": masked,
                "latency_ms": latency,
                "message": f"🔴 Lỗi OpenRouter: {res}"
            }

        elif prov == "meoai":
            m = target_model if (target_model and (target_model in MEOAI_MODELS or target_model.startswith("meoai/"))) else MEOAI_MODELS[0]
            if m.startswith("meoai/"):
                m = m[len("meoai/"):]
            result = self._call_meoai_sync(k, "Hi", model=m, timeout=12, exact_model=True)
            ok, res = result[0], result[1]
            latency = int((time.time() - t0) * 1000)
            if ok:
                return {
                    "ok": True,
                    "provider": "Mèo AI (meoai.top)",
                    "model": m,
                    "key_masked": masked,
                    "latency_ms": latency,
                    "message": f"🟢 Kết nối Mèo AI ({latency}ms) với {m}"
                }
            return {
                "ok": False,
                "provider": "Mèo AI (meoai.top)",
                "model": m,
                "key_masked": masked,
                "latency_ms": latency,
                "message": f"🔴 Lỗi kết nối Mèo AI: {res}"
            }

        else:
            # Google Gemini
            m = target_model if (target_model and target_model.startswith("gemini-")) else DEFAULT_AI_MODEL
            result = self._call_gemini_sync(k, "Hi", model=m, timeout=8)
            ok, res = result[0], result[1]
            latency = int((time.time() - t0) * 1000)
            if ok:
                return {
                    "ok": True,
                    "provider": "Google Gemini",
                    "model": m,
                    "key_masked": masked,
                    "latency_ms": latency,
                    "message": f"🟢 Kết nối Google Gemini ({latency}ms) với {m}"
                }
            return {
                "ok": False,
                "provider": "Google Gemini",
                "model": m,
                "key_masked": masked,
                "latency_ms": latency,
                "message": f"🔴 Lỗi Google Gemini: {res}"
            }

    # Gọi bằng keyword từ dashboard: test_all_pools(g, gr, op, target_model=..., meoai_keys=[...]).
    def test_all_pools(self, gemini_keys: List[str], groq_keys: List[str], openrouter_keys: List[str], target_model: str = "", meoai_keys: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """
        Test all keys in all pools concurrently with ONE shared ThreadPoolExecutor(max_workers=3)
        to protect Helio G85 ARM CPU from load spikes. Tổng số luồng thử key đồng thời tối đa
        là 3 cho cả 4 pool (Gemini/Groq/OpenRouter/MeoAI) — không nhân theo số provider.
        """
        jobs: List[Tuple[str, str]] = []
        for k in gemini_keys:
            jobs.append((k, ""))
        for k in groq_keys:
            jobs.append((k, ""))
        for k in openrouter_keys:
            jobs.append((k, ""))
        for k in (meoai_keys or []):
            jobs.append((k, "meoai"))

        if not jobs:
            return []

        results = []
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = []
            for k, prov in jobs:
                if prov:
                    futures.append(executor.submit(self.test_single_key, k, target_model, provider=prov))
                else:
                    # Giữ nguyên cách gọi cũ (2 tham số) cho các pool cũ để tương thích test/mocks.
                    futures.append(executor.submit(self.test_single_key, k, target_model))
            for f in futures:
                try:
                    results.append(f.result(timeout=12))
                except Exception as e:
                    results.append({"ok": False, "provider": "Error", "message": str(e)})

        return results


# Global Singleton Instance
ai_manager = AIProviderManager()
