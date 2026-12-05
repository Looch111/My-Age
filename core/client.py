import asyncio
import hashlib
import ipaddress
import random
import re
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

import httpx

from core.logger import log
from core.utils import extract_tg_language_code, extract_tg_user_id

try:
    from curl_cffi import CurlOpt
    from curl_cffi.curl import CurlError
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    from curl_cffi.requests.exceptions import RequestException as CurlRequestException

    HAS_CURL_CFFI = True
except ImportError:  # pragma: no cover
    CurlOpt = None  # type: ignore[assignment]
    CurlError = Exception  # type: ignore[misc, assignment]
    CurlRequestException = Exception  # type: ignore[misc, assignment]
    CurlAsyncSession = None  # type: ignore[assignment]
    HAS_CURL_CFFI = False


class MyAgeAPIError(Exception):
    """Custom exception for MyAge API errors."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        data: Optional[Dict] = None,
        is_network_error: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.data = data or {}
        self.is_network_error = is_network_error


class ProxyPacer:
    """
    Coordinates outbound HTTP spacing per proxy host (or 'direct') so concurrent
    account workers on separate proxies run freely in parallel, while accounts that
    share an exit IP never emit simultaneous burst requests.
    """

    def __init__(self, min_gap_seconds: float = 1.5, max_gap_seconds: float = 3.5):
        self.min_gap_seconds = max(0.0, float(min_gap_seconds))
        self.max_gap_seconds = max(self.min_gap_seconds, float(max_gap_seconds))
        self._locks: Dict[str, asyncio.Lock] = {}
        self._next_allowed: Dict[str, float] = {}

    @staticmethod
    def key_for_proxy(proxy_url: Optional[str]) -> str:
        if not proxy_url:
            return "direct"
        parsed = urllib.parse.urlparse(proxy_url)
        return f"host:{(parsed.hostname or proxy_url).lower()}"

    @asynccontextmanager
    async def acquire(self, proxy_url: Optional[str]):
        key = self.key_for_proxy(proxy_url)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            wait = self._next_allowed.get(key, 0.0) - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                yield
            finally:
                gap = random.uniform(self.min_gap_seconds, self.max_gap_seconds)
                self._next_allowed[key] = time.monotonic() + gap


class MyAgeClient:
    """
    HTTP client handling authentication, browser TLS impersonation, Client Hints,
    idempotency, and retries for myageapp.xyz.

    Each account gets a stable, deterministic User-Agent, Accept-Language, and
    TLS impersonation profile locked to its Telegram ID and platform.
    """

    BASE_URL = "https://myageapp.xyz/api"

    # Platform-specific User-Agent pools so x-tg-platform always matches HTTP User-Agent.
    DESKTOP_AGENTS = [
        # Windows Chrome
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.6478.182 Safari/537.36",
        "Mozilla/5.0 (Windows NT 11.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 11.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.6723.91 Safari/537.36",
        "Mozilla/5.0 (Windows NT 11.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        # macOS Chrome
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_5_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.6613.84 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        # Linux Chrome & Firefox
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0",
        "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/116.0",
        # Windows Firefox & Edge
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0",
    ]
    ANDROID_AGENTS = [
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.135 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.6613.84 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; Pixel 7a) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.6723.107 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.200 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; Samsung Galaxy S23) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.6533.103 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; SM-S911B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.6668.100 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; SM-S928B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.6723.107 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; SM-A546E) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.6478.186 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; CPH2581) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.135 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; 2311DRK48G) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.6668.70 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 12; Redmi Note 11) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; OnePlus 12) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.6613.88 Mobile Safari/537.36",
    ]
    IOS_AGENTS = [
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
    ]
    AGENT_POOL = DESKTOP_AGENTS
    _ENGLISH_LOCALES = [
        "en-US,en;q=0.9",
        "en-GB,en;q=0.9",
        "en-US,en;q=0.9,en-GB;q=0.8",
        "en,en-US;q=0.9",
    ]

    @classmethod
    def _pool_for_platform(cls, platform: str) -> list[str]:
        p = (platform or "tdesktop").lower().strip()
        if p == "android":
            return cls.ANDROID_AGENTS
        if p == "ios":
            return cls.IOS_AGENTS
        return cls.DESKTOP_AGENTS

    @staticmethod
    def _is_ua_compatible(user_agent: str, platform: str) -> bool:
        ua = (user_agent or "").lower()
        p = (platform or "tdesktop").lower().strip()
        is_mobile_ua = ("android" in ua) or ("iphone" in ua) or ("mobile" in ua)
        if p == "android":
            return "android" in ua
        if p == "ios":
            return "iphone" in ua or "ipad" in ua
        return not is_mobile_ua

    @classmethod
    def _deterministic_agent(
        cls,
        seed: str,
        platform: str = "tdesktop",
        exclude_agents: Optional[set[str]] = None,
    ) -> str:
        """
        Picks a user-agent that matches x-tg-platform and stays stable for the lifetime
        of an account, probing past any already-claimed UAs in exclude_agents.
        """
        pool = cls._pool_for_platform(platform)
        uid = extract_tg_user_id(seed)
        stable_key = f"tg_uid:{uid}" if uid is not None else seed
        h = int(hashlib.sha256(stable_key.encode("utf-8", errors="replace")).hexdigest(), 16)
        start_idx = h % len(pool)
        excluded = exclude_agents or set()
        for offset in range(len(pool)):
            candidate = pool[(start_idx + offset) % len(pool)]
            if candidate not in excluded:
                return candidate
        return pool[start_idx]

    @classmethod
    def pick_unique_agent(
        cls,
        config: Dict[str, Any],
        seed: str,
        platform: str = "tdesktop",
        exclude_account_idx: Optional[int] = None,
    ) -> str:
        """Picks a deterministic compatible UA avoiding ones used by other accounts."""
        used = {
            acc.get("user_agent")
            for idx, acc in enumerate(config.get("accounts") or [])
            if (exclude_account_idx is None or idx != exclude_account_idx)
            and isinstance(acc, dict)
            and acc.get("user_agent")
        }
        return cls._deterministic_agent(seed, platform=platform, exclude_agents=used)

    @classmethod
    def rebalance_user_agents(cls, config: Dict[str, Any]) -> list[str]:
        """
        Non-destructively assigns unique, platform-compatible User-Agents to any account
        with a missing, incompatible, or duplicate User-Agent. Preserves the first account
        holding any existing valid UA. Returns list of updated account names.
        """
        accounts = config.get("accounts") or []
        if not accounts:
            return []

        ordered_indices = [
            i for i, a in enumerate(accounts) if isinstance(a, dict) and a.get("enabled", True)
        ] + [
            i for i, a in enumerate(accounts) if isinstance(a, dict) and not a.get("enabled", True)
        ]

        claimed_uas: set[str] = set()
        needs_repair: list[int] = []
        for idx in ordered_indices:
            acc = accounts[idx]
            platform = acc.get("platform", "tdesktop")
            ua = acc.get("user_agent")
            if ua and cls._is_ua_compatible(ua, platform) and ua not in claimed_uas:
                claimed_uas.add(ua)
            else:
                needs_repair.append(idx)

        updated_names: list[str] = []
        for idx in needs_repair:
            acc = accounts[idx]
            platform = acc.get("platform", "tdesktop")
            old_ua = acc.get("user_agent")
            tg_cfg = acc.get("telethon") or {}
            seed = (
                acc.get("init_data")
                or str(tg_cfg.get("tg_id") or "")
                or tg_cfg.get("phone")
                or acc.get("name")
                or f"acc:{idx}"
            )
            new_ua = cls._deterministic_agent(seed, platform=platform, exclude_agents=claimed_uas)
            claimed_uas.add(new_ua)
            if new_ua != old_ua:
                acc["user_agent"] = new_ua
                updated_names.append(acc.get("name", f"Account #{idx + 1}"))

        return updated_names

    @classmethod
    def _impersonate_for_ua(cls, user_agent: str, platform: str = "tdesktop") -> str:
        """Selects a curl_cffi TLS/HTTP2 impersonation profile matching the declared UA."""
        ua = (user_agent or "").lower()
        p = (platform or "tdesktop").lower().strip()
        if "android" in ua or p == "android":
            return "chrome131_android"
        if "iphone" in ua or "ipad" in ua or p == "ios":
            return "safari18_0_ios"
        if "firefox/" in ua:
            return "firefox135"
        if "edg/" in ua:
            return "edge101"
        if "macintosh" in ua and "chrome/" not in ua:
            return "safari17_0"
        return "chrome131"

    @classmethod
    def _client_hint_headers(cls, user_agent: str, platform: str = "tdesktop") -> Dict[str, str]:
        """
        Builds matching Chromium Client Hints (Sec-CH-UA*) only when the UA represents
        Chrome or Edge. Firefox and Safari/iOS WebKit intentionally omit Sec-CH-UA.
        """
        ua = user_agent or ""
        ua_l = ua.lower()
        if "firefox/" in ua_l or "iphone" in ua_l or "ipad" in ua_l or ("safari/" in ua_l and "chrome/" not in ua_l):
            return {}

        chrome_match = re.search(r"Chrome/(\d+)", ua)
        edge_match = re.search(r"Edg/(\d+)", ua)
        if not chrome_match and not edge_match:
            return {}

        chrome_ver = chrome_match.group(1) if chrome_match else edge_match.group(1)
        if edge_match:
            edge_ver = edge_match.group(1)
            sec_ch_ua = f'"Chromium";v="{chrome_ver}", "Not=A?Brand";v="24", "Microsoft Edge";v="{edge_ver}"'
        else:
            sec_ch_ua = f'"Chromium";v="{chrome_ver}", "Not)A;Brand";v="99", "Google Chrome";v="{chrome_ver}"'

        is_mobile = "?1" if ("mobile" in ua_l or (platform or "").lower() in ("android", "ios")) else "?0"
        if "android" in ua_l or (platform or "").lower() == "android":
            os_name = "Android"
        elif "macintosh" in ua_l or "mac os x" in ua_l:
            os_name = "macOS"
        elif "linux" in ua_l or "x11" in ua_l:
            os_name = "Linux"
        else:
            os_name = "Windows"

        return {
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": is_mobile,
            "sec-ch-ua-platform": f'"{os_name}"',
        }

    @classmethod
    def _accept_language_for_account(cls, seed: str, init_data: str) -> str:
        lang = (extract_tg_language_code(init_data) or "").lower()
        if lang and not lang.startswith("en"):
            short = lang.split("-")[0]
            return f"{lang},{short};q=0.9,en-US;q=0.8,en;q=0.7"
        uid = extract_tg_user_id(init_data)
        key = f"lang:{uid}" if uid is not None else f"lang:{seed}"
        idx = int(hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest(), 16) % len(cls._ENGLISH_LOCALES)
        return cls._ENGLISH_LOCALES[idx]

    @staticmethod
    def _normalize_proxy_url(proxy: Optional[str]) -> Optional[str]:
        if not proxy:
            return None
        cleaned = proxy.strip()
        if cleaned.lower().startswith("socks5h://"):
            return "socks5://" + cleaned[len("socks5h://"):]
        return cleaned

    @staticmethod
    def _proxy_for_curl(proxy: Optional[str]) -> Optional[str]:
        """Uses socks5h:// for libcurl so DNS resolves remotely through the proxy (zero DNS leak)."""
        if not proxy:
            return None
        cleaned = proxy.strip()
        if cleaned.lower().startswith("socks5://"):
            return "socks5h://" + cleaned[len("socks5://"):]
        return cleaned

    def __init__(
        self,
        init_data: str,
        platform: str = "tdesktop",
        proxy: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        proxy_pacer: Optional[ProxyPacer] = None,
    ):
        self.init_data = init_data.strip()
        if self.init_data.startswith("tma "):
            self.init_data = self.init_data[4:].strip()

        self.platform = platform
        self.proxy = self._normalize_proxy_url(proxy)
        # Honor persisted UA only when compatible with x-tg-platform; self-heal mismatches.
        if user_agent and self._is_ua_compatible(user_agent, self.platform):
            self.user_agent = user_agent
        else:
            self.user_agent = self._deterministic_agent(self.init_data or str(random.random()), self.platform)

        self.impersonate = self._impersonate_for_ua(self.user_agent, self.platform)
        self.accept_language = self._accept_language_for_account(self.user_agent, self.init_data)
        self.client_hints = self._client_hint_headers(self.user_agent, self.platform)
        self.timeout = timeout
        self.max_retries = max_retries
        self.proxy_pacer = proxy_pacer

        self._use_curl_cffi = HAS_CURL_CFFI
        self._client: Optional[Any] = None

    @asynccontextmanager
    async def _proxy_slot(self):
        if self.proxy_pacer is None:
            yield
            return
        async with self.proxy_pacer.acquire(self.proxy):
            yield

    def _base_headers(self) -> Dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": self.accept_language,
            "Origin": "https://myageapp.xyz",
            "Referer": "https://myageapp.xyz/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "x-tg-platform": self.platform,
        }
        headers.update(self.client_hints)
        return headers

    def _is_session_closed(self) -> bool:
        if self._client is None:
            return True
        if hasattr(self._client, "_closed"):
            return bool(self._client._closed)
        if hasattr(self._client, "is_closed"):
            return bool(self._client.is_closed)
        return False

    @staticmethod
    def _proxy_uses_ipv6_literal(proxy_url: Optional[str]) -> bool:
        if not proxy_url:
            return False
        try:
            host = urllib.parse.urlparse(proxy_url).hostname or ""
            return ipaddress.ip_address(host).version == 6
        except ValueError:
            return False

    async def get_client(self) -> Any:
        if self._is_session_closed():
            if self._use_curl_cffi and CurlAsyncSession is not None:
                curl_kwargs: Dict[str, Any] = {
                    "impersonate": self.impersonate,
                    "timeout": self.timeout,
                    "headers": self._base_headers(),
                }
                if CurlOpt is not None and hasattr(CurlOpt, "IPRESOLVE") and not self._proxy_uses_ipv6_literal(self.proxy):
                    curl_kwargs["curl_options"] = {CurlOpt.IPRESOLVE: 1}
                if self.proxy:
                    curl_kwargs["proxy"] = self._proxy_for_curl(self.proxy)
                self._client = CurlAsyncSession(**curl_kwargs)
            else:
                transport_kwargs: Dict[str, Any] = {}
                if self.proxy:
                    transport_kwargs["proxy"] = self.proxy
                self._client = httpx.AsyncClient(
                    base_url=self.BASE_URL,
                    timeout=httpx.Timeout(self.timeout, connect=15.0),
                    http2=True,
                    headers=self._base_headers(),
                    **transport_kwargs,
                )
        return self._client

    async def update_proxy(self, proxy_url: Optional[str]) -> None:
        await self.close()
        self.proxy = self._normalize_proxy_url(proxy_url)

    async def close(self):
        if self._client is not None and not self._is_session_closed():
            if hasattr(self._client, "aclose"):
                await self._client.aclose()
            elif hasattr(self._client, "close"):
                res = self._client.close()
                if asyncio.iscoroutine(res):
                    await res
        self._client = None

    def update_init_data(self, new_init_data: str):
        self.init_data = new_init_data.strip()
        if self.init_data.startswith("tma "):
            self.init_data = self.init_data[4:].strip()

    async def request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        retries: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Executes an HTTP request to /api/<path> with browser TLS impersonation,
        matching Client Hints, idempotency, and retries.
        """
        if not path.startswith("/"):
            path = "/" + path

        max_attempts = retries if retries is not None else self.max_retries
        upper_method = method.upper()
        full_url = f"{self.BASE_URL}{path}"

        headers: Dict[str, str] = {
            "authorization": f"tma {self.init_data}",
            "x-tg-platform": self.platform,
        }
        if upper_method == "POST":
            headers["content-type"] = "application/json"
            headers["idempotency-key"] = str(uuid.uuid4())

        for attempt in range(1, max_attempts + 1):
            try:
                async with self._proxy_slot():
                    client = await self.get_client()
                    resp = await client.request(
                        method=upper_method,
                        url=full_url,
                        headers=headers,
                        json=body if upper_method == "POST" else None,
                    )
                status_code = int(resp.status_code)

                # Check if Cloudflare or backend returned 5xx / 429
                if status_code in (429, 502, 503, 504):
                    if attempt < max_attempts:
                        wait = (attempt * 2) + random.uniform(0.5, 1.5)
                        log.warning(f"Request {upper_method} {path} returned {status_code}. Retrying in {wait:.1f}s...")
                        await asyncio.sleep(wait)
                        continue

                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        data = parsed
                    elif parsed is None:
                        data = {}
                    else:
                        data = {"value": parsed}
                except Exception:
                    data = {"raw": resp.text}

                if status_code == 401:
                    err_msg = data.get("error", "Unauthorized / Session Expired")
                    log.debug(f"Auth failure on {path}: {err_msg}")
                    raise MyAgeAPIError(f"Session Expired: {err_msg}", status_code=401, data=data)

                if not (200 <= status_code < 300):
                    err_msg = data.get("error", f"HTTP {status_code} Error")
                    raise MyAgeAPIError(err_msg, status_code=status_code, data=data)

                return data

            except (httpx.TimeoutException, httpx.TransportError, CurlRequestException, CurlError) as e:
                await self.close()
                if attempt < max_attempts:
                    wait = (attempt * 2) + random.uniform(1.0, 2.0)
                    log.warning(f"Network error on {path} ({e.__class__.__name__}). Retrying in {wait:.1f}s...")
                    await asyncio.sleep(wait)
                else:
                    raise MyAgeAPIError(
                        f"Network error on {path} after {max_attempts} attempts: {e}",
                        is_network_error=True,
                    )
            except MyAgeAPIError:
                raise
            except (ImportError, ValueError) as e:
                raise MyAgeAPIError(f"Client configuration error on {path}: {e}")
            except Exception as e:
                raise MyAgeAPIError(f"Unexpected error making request to {path}: {e}")

        raise MyAgeAPIError(f"Failed {upper_method} {path} after {max_attempts} attempts.")
