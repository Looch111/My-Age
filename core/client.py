import asyncio
import hashlib
import uuid
import random
from typing import Any, Dict, Optional
import httpx
from core.logger import log
from core.utils import extract_tg_user_id


class MyAgeAPIError(Exception):
    """Custom exception for MyAge API errors."""
    def __init__(self, message: str, status_code: Optional[int] = None, data: Optional[Dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.data = data or {}


class MyAgeClient:
    """
    HTTP Client handling authentication, idempotency, retries, and headers for myageapp.xyz.
    Each account gets a **stable, deterministic** User-Agent derived from its init_data so the
    same fingerprint is used consistently across restarts — matching how a real browser behaves.
    """
    BASE_URL = "https://myageapp.xyz/api"

    # Platform-specific User-Agent pools so x-tg-platform always matches HTTP User-Agent.
    DESKTOP_AGENTS = [
        # Windows Chrome
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 11.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.6478.182 Safari/537.36",
        # macOS Chrome
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_5_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.6613.84 Safari/537.36",
        # Linux Chrome & Firefox
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/116.0",
        # Windows Firefox & Edge
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0",
    ]
    ANDROID_AGENTS = [
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.6613.84 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 13; Samsung Galaxy S23) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.6533.103 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 12; Redmi Note 11) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
        "Mozilla/5.0 (Linux; Android 14; OnePlus 12) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.6613.88 Mobile Safari/537.36",
    ]
    IOS_AGENTS = [
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
    ]
    AGENT_POOL = DESKTOP_AGENTS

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
    def _deterministic_agent(cls, seed: str, platform: str = "tdesktop") -> str:
        """
        Picks a user-agent that matches x-tg-platform and stays **stable for the lifetime
        of an account**. Prefers the invariant numeric Telegram user ID when present in
        init_data so the fingerprint never changes on 24h refreshes.
        """
        pool = cls._pool_for_platform(platform)
        uid = extract_tg_user_id(seed)
        stable_key = f"tg_uid:{uid}" if uid is not None else seed
        h = int(hashlib.sha256(stable_key.encode("utf-8", errors="replace")).hexdigest(), 16)
        return pool[h % len(pool)]

    @staticmethod
    def _normalize_proxy_url(proxy: Optional[str]) -> Optional[str]:
        if not proxy:
            return None
        cleaned = proxy.strip()
        if cleaned.lower().startswith("socks5h://"):
            return "socks5://" + cleaned[len("socks5h://"):]
        return cleaned

    def __init__(
        self,
        init_data: str,
        platform: str = "tdesktop",
        proxy: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 3,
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
        self.timeout = timeout
        self.max_retries = max_retries

        self._client: Optional[httpx.AsyncClient] = None

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            transport_kwargs = {}
            if self.proxy:
                transport_kwargs["proxy"] = self.proxy

            self._client = httpx.AsyncClient(
                base_url=self.BASE_URL,
                timeout=httpx.Timeout(self.timeout, connect=15.0),
                http2=True,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Origin": "https://myageapp.xyz",
                    "Referer": "https://myageapp.xyz/",
                    "Sec-Fetch-Dest": "empty",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Site": "same-origin",
                    "x-tg-platform": self.platform,
                },
                **transport_kwargs
            )
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()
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
        retries: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Executes an HTTP request to /api/<path> with required headers, idempotency, and retries.
        """
        if not path.startswith("/"):
            path = "/" + path

        max_attempts = retries if retries is not None else self.max_retries

        headers = {
            "authorization": f"tma {self.init_data}",
            "x-tg-platform": self.platform,
        }

        if method.upper() == "POST":
            headers["content-type"] = "application/json"
            headers["idempotency-key"] = str(uuid.uuid4())

        for attempt in range(1, max_attempts + 1):
            try:
                client = await self.get_client()
                resp = await client.request(
                    method=method.upper(),
                    url=path,
                    headers=headers,
                    json=body if method.upper() == "POST" else None,
                )

                # Check if Cloudflare or backend returned 5xx / 429
                if resp.status_code in (429, 502, 503, 504):
                    if attempt < max_attempts:
                        wait = (attempt * 2) + random.uniform(0.5, 1.5)
                        log.warning(f"Request {method} {path} returned {resp.status_code}. Retrying in {wait:.1f}s...")
                        await asyncio.sleep(wait)
                        continue

                try:
                    data = resp.json()
                except Exception:
                    data = {"raw": resp.text}

                if resp.status_code == 401:
                    err_msg = data.get("error", "Unauthorized / Session Expired")
                    log.error(f"Auth Failure on {path}: {err_msg}")
                    raise MyAgeAPIError(f"Session Expired: {err_msg}", status_code=401, data=data)

                if not resp.is_success:
                    err_msg = data.get("error", f"HTTP {resp.status_code} Error")
                    raise MyAgeAPIError(err_msg, status_code=resp.status_code, data=data)

                return data

            except (httpx.TimeoutException, httpx.TransportError) as e:
                # Reset connection pool on transport/HTTP2 protocol errors before retry
                if isinstance(e, httpx.TransportError):
                    await self.close()
                if attempt < max_attempts:
                    wait = (attempt * 2) + random.uniform(1.0, 2.0)
                    log.warning(f"Network error on {path} ({e.__class__.__name__}). Retrying in {wait:.1f}s...")
                    await asyncio.sleep(wait)
                else:
                    raise MyAgeAPIError(f"Network error on {path} after {max_attempts} attempts: {e}")
            except MyAgeAPIError:
                raise
            except (ImportError, ValueError) as e:
                raise MyAgeAPIError(f"Client configuration error on {path}: {e}")
            except Exception as e:
                raise MyAgeAPIError(f"Unexpected error making request to {path}: {e}")

        raise MyAgeAPIError(f"Failed {method} {path} after {max_attempts} attempts.")

