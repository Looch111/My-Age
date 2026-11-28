import asyncio
import hashlib
import inspect
import os
import socket
import struct
import sys
import urllib.parse
import zlib
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from core.logger import log
from core.utils import (
    _clean_secret,
    extract_init_data_from_url,
    load_env_file,
    normalize_proxy_url,
)

try:
    from telethon import TelegramClient, functions
    from telethon.errors import (
        FloodWaitError,
        PasswordHashInvalidError,
        SessionPasswordNeededError,
        UserAlreadyParticipantError,
    )
    from telethon.sessions import StringSession

    HAS_TELETHON = True
except ImportError:  # pragma: no cover
    HAS_TELETHON = False

try:
    import qrcode

    HAS_QRCODE = True
except ImportError:  # pragma: no cover
    HAS_QRCODE = False


_DESKTOP_PROFILES = [
    {"device_model": "Desktop", "system_version": "Windows 10", "app_version": "5.5.2 x64"},
    {"device_model": "PC 64bit", "system_version": "Windows 11", "app_version": "5.4.1 x64"},
    {"device_model": "MacBook Pro", "system_version": "macOS 14.5", "app_version": "10.14.1"},
    {"device_model": "Linux Desktop", "system_version": "Ubuntu 24.04", "app_version": "5.5.0 x64"},
]
_ANDROID_PROFILES = [
    {"device_model": "Google Pixel 8", "system_version": "Android 14", "app_version": "11.1.0"},
    {"device_model": "Samsung Galaxy S23", "system_version": "Android 13", "app_version": "11.0.2"},
    {"device_model": "OnePlus 12", "system_version": "Android 14", "app_version": "11.1.0"},
]
_IOS_PROFILES = [
    {"device_model": "iPhone 15 Pro", "system_version": "iOS 17.5.1", "app_version": "11.1.0"},
    {"device_model": "iPhone 14", "system_version": "iOS 17.4", "app_version": "11.0.0"},
]


def resolve_telethon_app_creds(
    config: Optional[Dict[str, Any]] = None,
    account_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """
    Resolves (api_id, api_hash) preferring .env/environment variables, then
    per-account config, then global config['telethon'] and any existing account.
    """
    load_env_file()
    env_id = _clean_secret(os.getenv("TELEGRAM_API_ID"))
    env_hash = _clean_secret(os.getenv("TELEGRAM_API_HASH"))
    if env_id and env_hash:
        try:
            return int(env_id), env_hash
        except ValueError:
            pass

    cfg = config or {}
    candidates = []
    if account_cfg:
        candidates.append(account_cfg.get("telethon") or {})
    candidates.append(cfg.get("telethon") or {})
    for acc in cfg.get("accounts", []):
        candidates.append(acc.get("telethon") or {})

    for src in candidates:
        api_id = _clean_secret(src.get("api_id"))
        api_hash = _clean_secret(src.get("api_hash"))
        if api_id and api_hash:
            try:
                return int(api_id), api_hash
            except (ValueError, TypeError):
                continue
    return None, None


def parse_telethon_proxy(proxy_url: Optional[str]) -> Optional[tuple]:
    """Converts a proxy URL or Webshare IP:PORT:USER:PASS string into a PySocks tuple."""
    normalized = normalize_proxy_url(proxy_url)
    if not normalized:
        return None
    try:
        import socks
    except ImportError:
        log.warning("PySocks is not installed; Telethon will connect without proxy.")
        return None

    parsed = urllib.parse.urlparse(normalized)
    if not parsed.hostname or not parsed.port:
        return None

    scheme = (parsed.scheme or "").lower()
    scheme_map = {
        "socks5": socks.SOCKS5,
        "socks5h": socks.SOCKS5,
        "socks4": socks.SOCKS4,
        "http": socks.HTTP,
        "https": socks.HTTP,
    }
    proxy_type = scheme_map.get(scheme)
    if proxy_type is None:
        return None

    username = urllib.parse.unquote(parsed.username) if parsed.username else None
    password = urllib.parse.unquote(parsed.password) if parsed.password else None
    return (proxy_type, parsed.hostname, parsed.port, True, username, password)


async def test_proxy_connectivity(
    proxy_url: Optional[str],
    target_host: str = "149.154.167.50",
    target_port: int = 443,
    timeout: float = 6.0,
) -> Tuple[bool, str]:
    """Tests whether a proxy can reach Telegram's MTProto endpoint within timeout seconds."""
    if not proxy_url:
        return True, "Direct connection"

    parsed_tuple = parse_telethon_proxy(proxy_url)
    if not parsed_tuple:
        return False, "Invalid proxy format or PySocks unavailable"

    def _probe() -> Tuple[bool, str]:
        import socks

        sock = socks.socksocket()
        sock.settimeout(timeout)
        ptype, phost, pport, rdns, puser, ppass = parsed_tuple
        sock.set_proxy(ptype, phost, pport, rdns=rdns, username=puser, password=ppass)
        try:
            sock.connect((target_host, target_port))
            return True, f"Proxy {phost}:{pport} reachable"
        except Exception as e:
            msg = str(e).strip() or type(e).__name__
            return False, f"Proxy {phost}:{pport} failed ({type(e).__name__}: {msg})"
        finally:
            try:
                sock.close()
            except OSError:
                pass

    try:
        return await asyncio.to_thread(_probe)
    except (socket.error, OSError, Exception) as e:
        return False, f"Proxy check error: {e}"


def _telethon_device_kwargs(platform: str = "tdesktop", seed: str = "") -> Dict[str, str]:
    """Returns deterministic Telegram client metadata aligned with account platform."""
    p = (platform or "tdesktop").lower().strip()
    if p == "android":
        pool = _ANDROID_PROFILES
    elif p == "ios":
        pool = _IOS_PROFILES
    else:
        pool = _DESKTOP_PROFILES

    key = seed or p
    idx = int(hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest(), 16) % len(pool)
    chosen = dict(pool[idx])
    chosen["lang_code"] = "en"
    chosen["system_lang_code"] = "en"
    return chosen


def _normalize_webview_platform(platform: str) -> str:
    p = (platform or "tdesktop").lower().strip()
    if p in ("tdesktop", "macos", "android", "ios", "web", "weba"):
        return p
    return "tdesktop"


def render_qr_terminal(url: str, ansi: Optional[bool] = None) -> str:
    """Renders a compact half-block Unicode QR code suitable for scanning from terminal."""
    if not HAS_QRCODE:
        return f"QR library missing. Open URL:\n{url}"

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)

    use_ansi = sys.stdout.isatty() if ansi is None else ansi
    # Inverted polarity puts black data modules on a bright white quiet-zone border.
    # For half-block glyphs: (top_white, bottom_white) -> glyph.
    glyphs = {
        (False, False): " ",
        (True, False): "▀",
        (False, True): "▄",
        (True, True): "█",
    }

    lines = []
    for r in range(0, size, 2):
        row_chars = []
        for c in range(size):
            top_white = not bool(matrix[r][c])
            bottom_white = not bool(matrix[r + 1][c]) if (r + 1 < size) else True
            row_chars.append(glyphs[(top_white, bottom_white)])
        line = "".join(row_chars)
        if use_ansi:
            line = f"\x1b[48;5;232m\x1b[38;5;255m{line}\x1b[0m"
        lines.append(line)
    return "\n".join(lines)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def render_qr_png_bytes(url: str, box_size: int = 10, border: int = 4) -> bytes:
    """Renders a grayscale PNG QR image in pure Python stdlib (no Pillow required)."""
    if not HAS_QRCODE:
        raise RuntimeError("qrcode package is not installed. Run: pip install -r requirements.txt")

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=border,
    )
    qr.add_data(url)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    width = len(matrix) * box_size
    height = width

    raw_scanlines = bytearray()
    for row in matrix:
        row_pixels = bytearray()
        for mod in row:
            color = 0 if mod else 255
            row_pixels.extend([color] * box_size)
        scanline = b"\x00" + bytes(row_pixels)
        for _ in range(box_size):
            raw_scanlines.extend(scanline)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    idat = zlib.compress(bytes(raw_scanlines), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


class TelethonAuth:
    """
    Automates headless WebApp initData extraction via Telethon StringSession
    so My Age sessions auto-refresh seamlessly past the ~24h auth_date TTL.
    """

    BOT_USERNAME = "MyAgeApp"
    APP_URL = "https://myageapp.xyz/"

    def __init__(
        self,
        api_id: Optional[int] = None,
        api_hash: Optional[str] = None,
        session_str: Optional[str] = None,
        session_file: Optional[str] = None,
        phone: Optional[str] = None,
        proxy: Optional[str] = None,
        platform: str = "tdesktop",
        use_proxy: bool = True,
    ):
        self.api_id = int(api_id) if api_id else None
        self.api_hash = str(api_hash).strip() if api_hash else None
        self.session_str = session_str.strip() if isinstance(session_str, str) and session_str.strip() else None
        self.session_file = session_file
        self.phone = phone
        self.platform = platform or "tdesktop"
        self.use_proxy = use_proxy
        self.proxy = parse_telethon_proxy(proxy) if (proxy and use_proxy) else None

    @property
    def is_configured(self) -> bool:
        has_session = bool(
            self.session_str
            or (self.session_file and (os.path.exists(self.session_file) or os.path.exists(f"{self.session_file}.session")))
        )
        return bool(HAS_TELETHON and self.api_id and self.api_hash and has_session)

    def _build_client(self) -> "TelegramClient":
        session = StringSession(self.session_str) if self.session_str else (self.session_file or "sessions/myage")
        seed = self.phone or (self.session_str[:24] if self.session_str else self.platform)
        device_kwargs = _telethon_device_kwargs(self.platform, seed)
        return TelegramClient(
            session,
            self.api_id,
            self.api_hash,
            proxy=self.proxy,
            timeout=20,
            connection_retries=2,
            retry_delay=1,
            **device_kwargs,
        )

    @classmethod
    async def request_myage_webview(cls, client: "TelegramClient", platform: str = "tdesktop") -> Optional[str]:
        """Opens @MyAgeApp WebView on an already-connected Telethon client and extracts initData."""
        bot_peer = await client.get_input_entity(cls.BOT_USERNAME)
        res = await client(
            functions.messages.RequestWebViewRequest(
                peer=bot_peer,
                bot=bot_peer,
                platform=_normalize_webview_platform(platform),
                url=cls.APP_URL,
                from_bot_menu=False,
            )
        )
        raw_init = extract_init_data_from_url(res.url)
        return raw_init if ("hash=" in raw_init and "auth_date=" in raw_init) else None

    async def get_fresh_init_data(self) -> Optional[str]:
        """Connects via StringSession, requests @MyAgeApp WebView, and returns fresh initData."""
        if not HAS_TELETHON:
            log.warning("Telethon is not installed. Run: .venv/bin/pip install -r requirements.txt")
            return None
        if not self.is_configured:
            return None

        log.info("Refreshing My Age initData via Telegram StringSession...")
        client = self._build_client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                log.error(f"Telethon session for {self.phone or 'account'} is not authorized or was revoked.")
                return None

            init_data = await self.request_myage_webview(client, platform=self.platform)
            if init_data:
                log.info("Successfully obtained fresh initData via Telethon!")
                return init_data

            log.warning("WebView response did not include valid tgWebAppData.")
            return None
        except FloodWaitError as e:
            log.warning(f"Telegram FloodWait during initData refresh: wait {e.seconds}s.")
            return None
        except Exception as e:
            log.error(f"Error refreshing initData via Telethon: {e}")
            return None
        finally:
            await client.disconnect()

    async def join_channel(self, channel_link_or_username: str) -> bool:
        """Joins a Telegram channel/chat via MTProto when needed for partner tasks."""
        if not HAS_TELETHON or not self.is_configured:
            return False

        link = channel_link_or_username.strip()
        if "t.me/" in link:
            slug = link.split("t.me/")[1].split("/")[0].split("?")[0].strip()
        else:
            slug = link.lstrip("@").strip()
        if not slug:
            return False

        client = self._build_client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return False

            from telethon.tl.functions.channels import JoinChannelRequest
            from telethon.tl.functions.messages import ImportChatInviteRequest

            log.info(f"Joining Telegram channel: {slug}...")
            try:
                if slug.startswith("+") or slug.startswith("joinchat/"):
                    clean_hash = slug.replace("+", "").replace("joinchat/", "")
                    await client(ImportChatInviteRequest(clean_hash))
                else:
                    entity = await client.get_entity(slug)
                    await client(JoinChannelRequest(entity))
            except UserAlreadyParticipantError:
                log.info(f"Already a member of channel: {slug}")
                return True

            log.info(f"✅ Joined Telegram channel: {slug}")
            return True
        except Exception as e:
            log.warning(f"Could not join channel {slug}: {e}")
            return False
        finally:
            await client.disconnect()


class TelethonQRLogin:
    """
    Handles terminal QR-code authentication against Telegram (`qr_login()`),
    including automatic token refresh, optional 2FA password submission, and
    immediate `@MyAgeApp` initData extraction.
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        proxy_url: Optional[str] = None,
        platform: str = "tdesktop",
        seed: str = "",
    ):
        self.api_id = int(api_id)
        self.api_hash = str(api_hash).strip()
        self.proxy = parse_telethon_proxy(proxy_url) if proxy_url else None
        self.platform = platform or "tdesktop"
        self.seed = seed

    async def login_interactive(
        self,
        on_qr_url: Callable[[str, int], Any],
        on_need_2fa: Callable[[], Awaitable[str]],
        token_timeout: float = 25.0,
        max_refreshes: int = 10,
    ) -> Dict[str, Any]:
        """
        Runs the QR login handshake and returns account identity, StringSession, and initial initData.
        `on_qr_url` may be either synchronous or async.
        """
        if not HAS_TELETHON:
            raise RuntimeError("Telethon is not installed. Run: .venv/bin/pip install -r requirements.txt")

        device_kwargs = _telethon_device_kwargs(self.platform, self.seed or str(self.api_id))
        client = TelegramClient(
            StringSession(),
            self.api_id,
            self.api_hash,
            proxy=self.proxy,
            timeout=20,
            connection_retries=2,
            retry_delay=1,
            **device_kwargs,
        )
        try:
            await client.connect()
            qr_login = await client.qr_login()

            user = None
            for attempt in range(1, max_refreshes + 1):
                cb_res = on_qr_url(qr_login.url, attempt)
                if inspect.isawaitable(cb_res):
                    await cb_res
                try:
                    user = await qr_login.wait(timeout=token_timeout)
                    break
                except asyncio.TimeoutError:
                    if attempt >= max_refreshes:
                        raise TimeoutError("QR login timed out without being scanned.")
                    await qr_login.recreate()
                except SessionPasswordNeededError:
                    for pw_attempt in range(1, 4):
                        password = await on_need_2fa()
                        try:
                            user = await client.sign_in(password=password)
                            break
                        except PasswordHashInvalidError:
                            if pw_attempt >= 3:
                                raise RuntimeError("Incorrect 2FA password entered 3 times.")
                            log.warning("Incorrect 2FA password. Please try again.")
                    break

            me = user or await client.get_me()
            session_str = client.session.save()

            init_data: Optional[str] = None
            try:
                init_data = await TelethonAuth.request_myage_webview(client, platform=self.platform)
            except Exception as e:
                log.warning(f"QR login succeeded, but RequestWebView failed: {e}")

            first_name = getattr(me, "first_name", "") or ""
            last_name = getattr(me, "last_name", "") or ""
            full_name = " ".join(p for p in [first_name, last_name] if p).strip()
            raw_phone = getattr(me, "phone", None)
            tg_phone = f"+{raw_phone.lstrip('+')}" if raw_phone else None

            return {
                "tg_id": getattr(me, "id", None),
                "tg_name": full_name or getattr(me, "username", None) or tg_phone or "Account",
                "username": getattr(me, "username", None),
                "phone": tg_phone,
                "session_str": session_str,
                "init_data": init_data,
            }
        finally:
            await client.disconnect()

