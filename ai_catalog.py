# -*- coding: utf-8 -*-
"""
Danh mục model trực tiếp từ từng provider, cho endpoint quản trị owner-only.

Nguyên tắc:
  * Chỉ GET, chỉ owner, không nhận URL/model từ client — endpoint hết sức cố định
    đến các API chính thức, nên không có đường SSRF/cheatsheet URL.
  * Key chỉ được đặt trong header Authorization/x-goog-api-key, KHÔNG nằm trong
    query string, KHÔNG bị log, KHÔNG nằm trong response/cache key dạng rõ.
  * Mỗi provider độc lập: timeout, lỗi HTTP và lỗi parse không làm sập provider
    khác. Nếu một provider lỗi nhưng có cache còn hiệu lực, trả cache rõ ràng;
    nếu cache đã hết TTL nhưng còn trong stale window, trả `stale` để dropdown
    không trắng khi provider đang down.
  * Cache theo fingerprint (SHA-256 one-way) của key pool để rotate key tự
    invalidate, nhưng fingerprint không bao giờ được trả ra client.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from ai_manager import ai_manager as _ai_manager

logger = logging.getLogger("ZerynAICatalog")

PROVIDERS: tuple = ("gemini", "groq", "openrouter", "meoai")

CATALOG_ENDPOINTS: Dict[str, str] = {
    "groq": "https://api.groq.com/openai/v1/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models",
    "meoai": "https://api.meoai.top/v1/models",
}

# Chống treo: mỗi provider có ngân sách riêng, không cộng dồn thành hàng phút.
CATALOG_TIMEOUT_CONNECT = 5.0
CATALOG_TIMEOUT_READ = 10.0
CATALOG_PROVIDER_BUDGET = 12.0
CATALOG_MAX_KEY_ATTEMPTS = 2

# Cache: 5 phút dữ liệu tươi; 1 giờ tuổi tối đa vẫn dùng được khi lỗi.
CATALOG_CACHE_TTL = 300.0
CATALOG_STALE_MAX = 3600.0
CATALOG_CACHE_ENTRIES = 32

CATALOG_MAX_MODELS = 1000
CATALOG_MAX_BYTES = 8 * 1024 * 1024


def _http_get(
    url: str,
    headers: Dict[str, str],
    timeout: tuple,
    params: Optional[Dict[str, Any]] = None,
) -> requests.Response:
    """Một điểm truy cập HTTP có thể monkeypatch trong test.

    allow_redirects=False: endpoint catalog là API JSON, redirect không nên được
    follow (tránh key bị gửi đến host khác).
    """
    return requests.get(
        url,
        headers=headers,
        timeout=timeout,
        params=params,
        allow_redirects=False,
        stream=True,
    )


def _read_payload(response):
    """Bound upstream JSON before parsing; never retain unbounded response bodies."""
    if not hasattr(response, "iter_content"):
        return response.json()
    data = bytearray()
    try:
        for part in response.iter_content(chunk_size=65536):
            data.extend(part)
            if len(data) > CATALOG_MAX_BYTES:
                raise ValueError("catalog response too large")
        return json.loads(data)
    finally:
        response.close()


def _fingerprint(keys: List[str]) -> str:
    """Hash one-way của pool key, chỉ dùng làm khóa cache."""
    digest = hashlib.sha256("\n".join(keys or []).encode("utf-8")).hexdigest()
    return digest[:32]


def _auth_headers(provider: str, key: str) -> Dict[str, str]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "ZerynBot/2 (+https://zerynbot.id.vn)",
    }
    if provider == "gemini":
        headers["x-goog-api-key"] = key
    else:
        headers["Authorization"] = f"Bearer {key}"
    if provider == "openrouter":
        # Tuỳ chọn nhưng giúp OpenRouter định danh app; không chứa key.
        headers["HTTP-Referer"] = "https://zerynbot.id.vn"
        headers["X-Title"] = "ZerynBot"
    return headers


class _CatalogCache:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: Dict[tuple, Dict[str, Any]] = {}

    def get(self, provider: str, fingerprint: str, include_expired: bool = False) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            entry = self._entries.get((provider, fingerprint))
            if not entry:
                return None
            if not include_expired and now >= entry["expires_at"]:
                return None
            return entry

    def put(self, entry: Dict[str, Any]) -> None:
        with self._lock:
            if len(self._entries) >= CATALOG_CACHE_ENTRIES:
                oldest_key = min(self._entries, key=lambda k: self._entries[k]["fetched_at"])
                self._entries.pop(oldest_key, None)
            self._entries[(entry["provider"], entry["fingerprint"])] = entry

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_CACHE = _CatalogCache()


def reset_catalog_cache() -> None:
    """Chỉ dùng cho test; không export ra client."""
    _CACHE.clear()


def _normalize_groq(item: Dict[str, Any]) -> Dict[str, Any]:
    mid = str(item.get("id") or "").strip()
    return {
        "id": mid,
        "name": mid,
        "provider": "groq",
        "context_window": item.get("context_window"),
        "owned_by": item.get("owned_by"),
    }


def _normalize_openrouter(item: Dict[str, Any]) -> Dict[str, Any]:
    mid = str(item.get("id") or "").strip()
    pricing = item.get("pricing") or {}
    prompt_price = str(pricing.get("prompt", ""))
    completion_price = str(pricing.get("completion", ""))
    return {
        "id": mid,
        "name": item.get("name") or mid,
        "provider": "openrouter",
        "context_window": item.get("context_length"),
        "pricing": {"prompt": prompt_price, "completion": completion_price},
        "free": prompt_price in ("0", "0.0") and completion_price in ("0", "0.0"),
        "supported_parameters": item.get("supported_parameters"),
    }


def _normalize_meoai(item: Dict[str, Any]) -> Dict[str, Any]:
    """Mèo AI (meoai.top) — /v1/models trả {id, name, capabilities, ...} kiểu OpenAI."""
    mid = str(item.get("id") or "").strip()
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    out = {
        "id": mid,
        "name": item.get("name") or mid,
        "provider": "meoai",
        "context_window": item.get("context_length") or item.get("context_window"),
        "owned_by": item.get("owned_by"),
    }
    if pricing:
        out["pricing"] = {
            "prompt": str(pricing.get("prompt", "")),
            "completion": str(pricing.get("completion", "")),
        }
    return out


def _normalize_gemini(item: Dict[str, Any]) -> Dict[str, Any]:
    full = str(item.get("name") or "").strip()
    mid = full.split("/", 1)[-1] if full.startswith("models/") else full
    return {
        "id": mid,
        "name": item.get("displayName") or mid,
        "provider": "gemini",
        "context_window": item.get("inputTokenLimit"),
        "output_token_limit": item.get("outputTokenLimit"),
        "supported_methods": item.get("supportedGenerationMethods"),
    }


def _parse_payload(provider: str, payload: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(payload, dict):
        return None
    if provider == "gemini":
        items = payload.get("models")
    else:
        items = payload.get("data")
    if not isinstance(items, list):
        return None
    models: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if provider == "groq":
            model = _normalize_groq(item)
        elif provider == "openrouter":
            model = _normalize_openrouter(item)
        elif provider == "meoai":
            model = _normalize_meoai(item)
        else:
            if "generateContent" not in (item.get("supportedGenerationMethods") or []):
                continue
            model = _normalize_gemini(item)
        if model.get("id"):
            models.append(model)
        if len(models) >= CATALOG_MAX_MODELS:
            break
    return models


def _gemini_error_status(status: Optional[int]) -> str:
    if status in (401, 403):
        return "unauthorized"
    if status == 429:
        return "rate_limited"
    return "provider_error"


def _gemini_fetch(
    provider: str,
    key: str,
    http_get: Callable[..., requests.Response],
    deadline: float,
    capabilities: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[List[Dict[str, Any]]], str, Optional[int]]:
    """Gemini hỗ trợ trang; giới hạn 5 trang để endpoint không treo.

    Trả (models, error_code, http_status). models=None nghĩa là không lấy được
    danh mục hợp lệ; error_code được map để provider khác không bị nhiễu.
    """
    caps = capabilities or {}
    if caps.get("listModels") is False:
        return None, "capability_not_configured", None
    token: Optional[str] = None
    models: List[Dict[str, Any]] = []
    url = CATALOG_ENDPOINTS[provider]
    for _ in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout", None
        params: Dict[str, Any] = {"pageSize": 1000}
        if token:
            params["pageToken"] = token
        # Gemini dùng query pageToken, không phải key; key vẫn nằm trong header.
        try:
            resp = http_get(
                url,
                _auth_headers(provider, key),
                (min(CATALOG_TIMEOUT_CONNECT, remaining), min(CATALOG_TIMEOUT_READ, remaining)),
                params,
            )
        except requests.Timeout:
            return None, "timeout", None
        except requests.RequestException:
            return None, "network_error", None
        if resp.status_code != 200:
            status = resp.status_code
            if hasattr(resp, "close"):
                resp.close()
            return None, _gemini_error_status(status), status
        try:
            payload = _read_payload(resp)
        except ValueError:
            return None, "invalid_response", resp.status_code
        if not isinstance(payload, dict):
            return None, "invalid_response", resp.status_code
        chunk = payload.get("models")
        if not isinstance(chunk, list):
            return None, "invalid_response", resp.status_code
        for item in chunk:
            if not isinstance(item, dict) or "generateContent" not in (item.get("supportedGenerationMethods") or []):
                continue
            model = _normalize_gemini(item)
            if model.get("id"):
                models.append(model)
        token = payload.get("nextPageToken")
        if not token or len(models) >= CATALOG_MAX_MODELS:
            break
    return models[:CATALOG_MAX_MODELS], "", None


def _error(provider: str, error: str, http_status: Optional[int] = None, fetched_at: Optional[float] = None) -> Dict[str, Any]:
    return {
        "provider": provider,
        "status": "error",
        "source": "live",
        "cached": False,
        "count": 0,
        "models": [],
        "fetched_at": fetched_at if fetched_at is not None else time.time(),
        "fetched_at_iso": datetime.fromtimestamp(fetched_at if fetched_at is not None else time.time(), tz=timezone.utc).isoformat(),
        "error": error,
        "http_status": http_status,
    }


def _fetch_provider(
    provider: str,
    keys: List[str],
    cache_ttl: float,
    stale_max: float,
    http_get: Callable[..., requests.Response],
    force: bool = False,
) -> Dict[str, Any]:
    if not keys:
        return _error(provider, "not_configured")

    fingerprint = _fingerprint(keys)
    cached = _CACHE.get(provider, fingerprint)
    if not force and cached and time.time() < cached["expires_at"]:
        out = {k: v for k, v in cached.items() if k not in ("fingerprint", "expires_at")}
        out["cached"] = True
        out["source"] = "cache"
        return out

    deadline = time.monotonic() + CATALOG_PROVIDER_BUDGET
    last_error = "unknown_error"
    last_status: Optional[int] = None

    for key in keys[:CATALOG_MAX_KEY_ATTEMPTS]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last_error = "timeout"
            break
        timeout = (min(CATALOG_TIMEOUT_CONNECT, remaining), min(CATALOG_TIMEOUT_READ, remaining))
        try:
            if provider == "gemini":
                models, gemini_error, gemini_status = _gemini_fetch(provider, key, http_get, deadline)
                if models is None:
                    last_error = gemini_error or "invalid_response"
                    last_status = gemini_status
                    continue
            else:
                resp = http_get(
                    CATALOG_ENDPOINTS[provider],
                    _auth_headers(provider, key),
                    timeout,
                )
                if resp.status_code == 200:
                    try:
                        payload = _read_payload(resp)
                    except ValueError:
                        # Key này trả JSON hỏng: thử key kế tiếp rồi mới fallback cache stale,
                        # thay vì bỏ luôn cả provider như trước.
                        last_status = resp.status_code
                        last_error = "invalid_response"
                        continue
                    models = _parse_payload(provider, payload)
                    if models is None:
                        last_status = resp.status_code
                        last_error = "invalid_response"
                        continue
                else:
                    last_status = resp.status_code
                    if hasattr(resp, "close"):
                        resp.close()
                    if resp.status_code in (401, 403):
                        last_error = "unauthorized"
                    elif resp.status_code == 429:
                        last_error = "rate_limited"
                    else:
                        last_error = "provider_error"
                    continue
        except requests.Timeout:
            last_error = "timeout"
            continue
        except requests.RequestException:
            last_error = "network_error"
            continue

        # Gemini path đã có models; non-Gemini path đã parse models ở trên.
        # Dùng chung một nhánh tạo cache entry để không bỏ sót kết quả 200.

        now = time.time()
        entry = {
            "provider": provider,
            "status": "ok",
            "source": "live",
            "cached": False,
            "count": len(models),
            "models": models,
            "fetched_at": now,
            "fetched_at_iso": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
            "error": None,
            "http_status": 200,
            "fingerprint": fingerprint,
            "expires_at": now + cache_ttl,
        }
        _CACHE.put(entry)
        out = {k: v for k, v in entry.items() if k not in ("fingerprint", "expires_at")}
        return out

    # Cache cũ nhưng còn trong cửa sổ stale: trả để dropdown không trắng.
    stale = _CACHE.get(provider, fingerprint, include_expired=True)
    if stale and (time.time() - stale["fetched_at"]) <= stale_max:
        out = {k: v for k, v in stale.items() if k not in ("fingerprint", "expires_at")}
        out.update({
            "status": "stale",
            "source": "cache_stale",
            "cached": True,
            "error": last_error,
            "http_status": last_status,
        })
        return out

    return _error(provider, last_error, last_status)


def get_ai_catalog(
    cache_ttl: float = CATALOG_CACHE_TTL,
    stale_max: float = CATALOG_STALE_MAX,
    http_get: Optional[Callable[..., requests.Response]] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Fetch 4 provider song song, mỗi provider độc lập, không bao giờ gồm key."""
    http_get = http_get or _http_get
    try:
        pools = _ai_manager.load_pools()
        keys_map = {
            "gemini": list(pools.get("gemini_keys") or []),
            "groq": list(pools.get("groq_keys") or []),
            "openrouter": list(pools.get("openrouter_keys") or []),
            "meoai": list(pools.get("meoai_keys") or []),
        }
    except Exception:
        logger.warning("[AICatalog] không đọc được pool key")
        keys_map = {p: [] for p in PROVIDERS}
    results: Dict[str, Dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as executor:
        futures = {
            p: executor.submit(_fetch_provider, p, keys_map.get(p, []), cache_ttl, stale_max, http_get, force)
            for p in PROVIDERS
        }
        for p in PROVIDERS:
            try:
                results[p] = futures[p].result(timeout=CATALOG_PROVIDER_BUDGET + 2)
            except FutureTimeoutError:
                results[p] = _error(p, "timeout")
            except Exception:
                logger.warning("[AICatalog] lỗi ngoài dự kiến cho %s", p)
                results[p] = _error(p, "internal_error")

    ok = any(r.get("status") in ("ok", "stale") for r in results.values())
    errors = [
        {"provider": p, "error": r.get("error"), "http_status": r.get("http_status")}
        for p, r in results.items()
        if r.get("status") == "error"
    ]
    return {
        "ok": ok,
        "providers": results,
        "errors": errors,
        "cache_ttl_s": cache_ttl,
        "fetched_at": time.time(),
        "fetched_at_iso": datetime.fromtimestamp(time.time(), tz=timezone.utc).isoformat(),
    }