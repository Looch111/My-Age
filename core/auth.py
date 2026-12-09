import asyncio
import hashlib
import os
import random
import re
import socket
import sys
import time
import urllib.parse
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from core.logger import log
from core.utils import (
    _clean_secret,
    extract_init_data_from_url,
    extract_tg_user_id,
    load_env_file,
    normalize_proxy_url,
    parse_myage_invite_link,
    parse_telegram_join_target,
)

try:
    from telethon import TelegramClient, functions, types
    from telethon.errors import (
        AuthKeyDuplicatedError,
        AuthKeyInvalidError,
        AuthKeyUnregisteredError,
        FloodWaitError,
        InviteRequestSentError,
        PasswordHashInvalidError,
        PeerIdInvalidError,
        PhoneCodeExpiredError,
        PhoneCodeInvalidError,
        PhoneNumberInvalidError,
        SessionPasswordNeededError,
        SessionRevokedError,
        UserAlreadyParticipantError,
        UserDeactivatedBanError,
        UserDeactivatedError,
        UserIdInvalidError,
    )
    from telethon.sessions import SQLiteSession, StringSession

    HAS_TELETHON = True
    _REVOKED_ERRORS: Tuple[type, ...] = (
        AuthKeyUnregisteredError,
        AuthKeyInvalidError,
        SessionRevokedError,
        UserDeactivatedBanError,
        UserDeactivatedError,
    )
except ImportError:  # pragma: no cover
    TelegramClient = None  # type: ignore[misc, assignment]
    functions = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]
    SQLiteSession = None  # type: ignore[misc, assignment]
    StringSession = None  # type: ignore[misc, assignment]
    HAS_TELETHON = False
    _REVOKED_ERRORS = ()

    class _TelethonStubError(Exception):
        pass

    AuthKeyDuplicatedError = _TelethonStubError  # type: ignore[misc, assignment]
    AuthKeyInvalidError = _TelethonStubError  # type: ignore[misc, assignment]
    AuthKeyUnregisteredError = _TelethonStubError  # type: ignore[misc, assignment]
    FloodWaitError = _TelethonStubError  # type: ignore[misc, assignment]
    InviteRequestSentError = _TelethonStubError  # type: ignore[misc, assignment]
    PasswordHashInvalidError = _TelethonStubError  # type: ignore[misc, assignment]
    PeerIdInvalidError = _TelethonStubError  # type: ignore[misc, assignment]
    PhoneCodeExpiredError = _TelethonStubError  # type: ignore[misc, assignment]
    PhoneCodeInvalidError = _TelethonStubError  # type: ignore[misc, assignment]
    PhoneNumberInvalidError = _TelethonStubError  # type: ignore[misc, assignment]
    SessionPasswordNeededError = _TelethonStubError  # type: ignore[misc, assignment]
    SessionRevokedError = _TelethonStubError  # type: ignore[misc, assignment]
    UserAlreadyParticipantError = _TelethonStubError  # type: ignore[misc, assignment]
    UserDeactivatedBanError = _TelethonStubError  # type: ignore[misc, assignment]
    UserDeactivatedError = _TelethonStubError  # type: ignore[misc, assignment]
    UserIdInvalidError = _TelethonStubError  # type: ignore[misc, assignment]

try:
    import python_socks  # type: ignore[import-untyped]

    HAS_PYTHON_SOCKS = True
except ImportError:  # pragma: no cover
    python_socks = None
    HAS_PYTHON_SOCKS = False

try:
    import socks  # type: ignore[import-untyped]

    HAS_PYSOCKS = True
except ImportError:  # pragma: no cover
    socks = None
    HAS_PYSOCKS = False


def has_telethon_proxy_backend() -> bool:
    """Telethon ignores proxy= unless python-socks is installed."""
    return HAS_PYTHON_SOCKS


def has_main_webview_support() -> bool:
    """Returns True if the installed Telethon layer includes RequestMainWebViewRequest."""
    return bool(
        HAS_TELETHON
        and functions is not None
        and hasattr(functions.messages, "RequestMainWebViewRequest")
    )


try:
    import qrcode

    HAS_QRCODE = True
except ImportError:  # pragma: no cover
    HAS_QRCODE = False


# Legacy pools preserved strictly to reconstruct and pin already-live legacy sessions
# without mutating their InitConnection device signature on upgrade.
_LEGACY_DESKTOP_PROFILES = [
    {"device_model": "Desktop", "system_version": "Windows 10", "app_version": "5.5.2 x64"},
    {"device_model": "PC 64bit", "system_version": "Windows 11", "app_version": "5.4.1 x64"},
    {"device_model": "MacBook Pro", "system_version": "macOS 14.5", "app_version": "10.14.1"},
    {"device_model": "Linux Desktop", "system_version": "Ubuntu 24.04", "app_version": "5.5.0 x64"},
]
_LEGACY_ANDROID_PROFILES = [
    {"device_model": "Google Pixel 8", "system_version": "Android 14", "app_version": "11.1.0"},
    {"device_model": "Samsung Galaxy S23", "system_version": "Android 13", "app_version": "11.0.2"},
    {"device_model": "OnePlus 12", "system_version": "Android 14", "app_version": "11.1.0"},
]
_LEGACY_IOS_PROFILES = [
    {"device_model": "iPhone 15 Pro", "system_version": "iOS 17.5.1", "app_version": "11.1.0"},
    {"device_model": "iPhone 14", "system_version": "iOS 17.4", "app_version": "11.0.0"},
]

# Realistic per-session hardware identifiers coherent with platform & client build versions.
_DESKTOP_PROFILES = [
    {"device_model": "Precision 5570", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"device_model": "ThinkPad T14 Gen 3", "system_version": "Windows 11", "app_version": "5.7.2 x64"},
    {"device_model": "ROG Strix B550-F", "system_version": "Windows 10", "app_version": "5.8.3 x64"},
    {"device_model": "Latitude 7430", "system_version": "Windows 11", "app_version": "5.6.3 x64"},
    {"device_model": "Aspire A515-57", "system_version": "Windows 10", "app_version": "5.7.2 x64"},
    {"device_model": "MS-7C91", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"device_model": "Victus 16-r0000", "system_version": "Windows 11", "app_version": "5.6.3 x64"},
    {"device_model": "Inspiron 15 3520", "system_version": "Windows 10", "app_version": "5.8.3 x64"},
    {"device_model": "IdeaPad Slim 5", "system_version": "Windows 11", "app_version": "5.7.2 x64"},
    {"device_model": "XPS 15 9530", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"device_model": "EliteBook 840 G9", "system_version": "Windows 10", "app_version": "5.6.3 x64"},
    {"device_model": "ProBook 450 G10", "system_version": "Windows 11", "app_version": "5.7.2 x64"},
    {"device_model": "ZenBook 14 OLED", "system_version": "Windows 11", "app_version": "5.8.3 x64"},
    {"device_model": "MacBookPro18,1", "system_version": "macOS 14.6.1", "app_version": "5.8.3"},
    {"device_model": "MacBookAir10,1", "system_version": "macOS 15.1", "app_version": "5.7.2"},
    {"device_model": "Workstation X570", "system_version": "Ubuntu 24.04", "app_version": "5.7.2 x64"},
]
_ANDROID_PROFILES = [
    {"device_model": "Pixel 8 Pro", "system_version": "Android 14", "app_version": "11.4.2"},
    {"device_model": "Pixel 7a", "system_version": "Android 14", "app_version": "11.3.0"},
    {"device_model": "Pixel 9", "system_version": "Android 15", "app_version": "11.4.2"},
    {"device_model": "SM-S911B", "system_version": "Android 14", "app_version": "11.4.2"},
    {"device_model": "SM-S928B", "system_version": "Android 14", "app_version": "11.3.0"},
    {"device_model": "SM-A546E", "system_version": "Android 13", "app_version": "11.2.1"},
    {"device_model": "SM-A556E", "system_version": "Android 14", "app_version": "11.4.2"},
    {"device_model": "CPH2581", "system_version": "Android 14", "app_version": "11.4.2"},
    {"device_model": "2311DRK48G", "system_version": "Android 14", "app_version": "11.3.0"},
    {"device_model": "SM-A346M", "system_version": "Android 13", "app_version": "11.2.1"},
]
_IOS_PROFILES = [
    {"device_model": "iPhone16,1", "system_version": "iOS 18.1", "app_version": "11.4"},
    {"device_model": "iPhone15,3", "system_version": "iOS 17.6.1", "app_version": "11.3.1"},
    {"device_model": "iPhone15,2", "system_version": "iOS 18.0.1", "app_version": "11.4"},
    {"device_model": "iPhone14,7", "system_version": "iOS 17.6.1", "app_version": "11.3.1"},
    {"device_model": "iPhone14,2", "system_version": "iOS 17.5.1", "app_version": "11.2.1"},
    {"device_model": "iPhone13,2", "system_version": "iOS 17.6.1", "app_version": "11.3.1"},
]
_SYS_LANG_POOL = ("en-US", "en-GB")


def _pool_for_platform(platform: str, legacy: bool = False) -> List[Dict[str, str]]:
    p = (platform or "tdesktop").lower().strip()
    if p == "android":
        return _LEGACY_ANDROID_PROFILES if legacy else _ANDROID_PROFILES
    if p == "ios":
        return _LEGACY_IOS_PROFILES if legacy else _IOS_PROFILES
    return _LEGACY_DESKTOP_PROFILES if legacy else _DESKTOP_PROFILES


def legacy_telethon_device_kwargs(platform: str = "tdesktop", seed: str = "") -> Dict[str, str]:
    """Exact pre-upgrade device fingerprint resolver for backwards-compatible migration."""
    p = (platform or "tdesktop").lower().strip()
    pool = _pool_for_platform(p, legacy=True)
    key = seed or p
    idx = int(hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest(), 16) % len(pool)
    chosen = dict(pool[idx])
    chosen["lang_code"] = "en"
    chosen["system_lang_code"] = "en"
    return chosen


def normalize_device_profile(raw_device: Any, platform: str = "tdesktop") -> Optional[Dict[str, str]]:
    """Validates and normalizes a persisted InitConnection device profile dict."""
    if not isinstance(raw_device, dict):
        return None
    dm = str(raw_device.get("device_model") or "").strip()
    sv = str(raw_device.get("system_version") or "").strip()
    av = str(raw_device.get("app_version") or "").strip()
    if not (dm and sv and av):
        return None
    lang = str(raw_device.get("lang_code") or "en").strip() or "en"
    sys_lang = str(raw_device.get("system_lang_code") or "en-US").strip() or "en-US"
    return {
        "device_model": dm,
        "system_version": sv,
        "app_version": av,
        "lang_code": lang,
        "system_lang_code": sys_lang,
    }


def _telethon_device_kwargs(
    platform: str = "tdesktop",
    seed: str = "",
    exclude_models: Optional[set[str]] = None,
) -> Dict[str, str]:
    """Deterministic Telegram client device metadata aligned with account platform."""
    p = (platform or "tdesktop").lower().strip()
    pool = _pool_for_platform(p, legacy=False)
    key = seed or p
    h = int(hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest(), 16)
    start_idx = h % len(pool)
    excluded = exclude_models or set()

    chosen_base: Optional[Dict[str, str]] = None
    for offset in range(len(pool)):
        cand = pool[(start_idx + offset) % len(pool)]
        if cand["device_model"] not in excluded:
            chosen_base = dict(cand)
            break
    if chosen_base is None:
        chosen_base = dict(pool[start_idx])

    chosen_base["lang_code"] = "en"
    chosen_base["system_lang_code"] = _SYS_LANG_POOL[(h >> 8) % len(_SYS_LANG_POOL)]
    return chosen_base


def pick_unique_telethon_device(
    config: Optional[Dict[str, Any]],
    seed: str,
    platform: str = "tdesktop",
    exclude_account_idx: Optional[int] = None,
) -> Dict[str, str]:
    """Selects a realistic per-account InitConnection profile not shared by other accounts."""
    used_models: set[str] = set()
    for idx, acc in enumerate((config or {}).get("accounts") or []):
        if exclude_account_idx is not None and idx == exclude_account_idx:
            continue
        if not isinstance(acc, dict):
            continue
        dev = normalize_device_profile((acc.get("telethon") or {}).get("device"))
        if dev:
            used_models.add(dev["device_model"])
    return _telethon_device_kwargs(platform=platform, seed=seed, exclude_models=used_models)


def resolve_default_telethon_platform(account_cfg: Optional[Dict[str, Any]] = None) -> str:
    """
    Resolves client platform for login/re-linking ('android', 'tdesktop', 'ios', 'macos'),
    preferring TELEGRAM_API_PLATFORM from .env so device metadata matches your my.telegram.org API app.
    """
    load_env_file()
    env_plat = (_clean_secret(os.getenv("TELEGRAM_API_PLATFORM")) or "").lower().strip()
    if env_plat in ("android", "tdesktop", "ios", "macos", "desktop"):
        return "tdesktop" if env_plat == "desktop" else env_plat
    if isinstance(account_cfg, dict) and account_cfg.get("platform"):
        return str(account_cfg["platform"]).lower().strip()
    return "tdesktop"


_WORD_DIGITS = {
    "zero": "0",
    "oh": "0",
    "o": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}


def parse_safe_otp_code(raw_code: str) -> str:
    """
    Decodes OTP verification codes entered safely to avoid Telegram's anti-code-sharing blocker:
      - Reversed digits prefixed with 'r' or 'rev:' (e.g. 'r47498' -> '89474')
      - Word digits mixed with numbers (e.g. 'eight nine four seven four' -> '89474')
      - Letter-padded digits (e.g. '8a9b4c7d4' -> '89474') or direct terminal digits ('89474')
    """
    stripped = str(raw_code or "").strip()
    if not stripped:
        raise ValueError("Empty verification code.")
    low = stripped.lower()
    if "login code:" in low or "do not give this code" in low or len(stripped) > 80:
        raise ValueError(
            "Do NOT paste the whole Telegram code message. Enter only your encoded OTP (e.g. r47498)."
        )

    m_rev = re.fullmatch(r"(?:rev|r)\s*[:\-]?\s*([0-9\s\-.,/]+)", stripped, re.I)
    if m_rev:
        rev_digits = re.sub(r"\D", "", m_rev.group(1))[::-1]
        if 4 <= len(rev_digits) <= 8:
            return rev_digits

    tokens = [t for t in re.split(r"[\s,\-_.;:/]+", low) if t]
    if tokens and all((t.isdigit() or t in _WORD_DIGITS) for t in tokens):
        word_digits = "".join((t if t.isdigit() else _WORD_DIGITS[t]) for t in tokens)
        if 4 <= len(word_digits) <= 8:
            return word_digits

    digits = re.sub(r"\D", "", stripped)
    if 4 <= len(digits) <= 8:
        return digits
    raise ValueError("Could not parse a valid 4-8 digit OTP code.")


def _parse_api_apps_env(raw_val: Optional[str]) -> Dict[int, str]:
    """Parses optional TELEGRAM_API_APPS='id1:hash1,id2:hash2' into {id: hash}."""
    apps: Dict[int, str] = {}
    cleaned = _clean_secret(raw_val)
    if not cleaned:
        return apps
    for token in re.split(r"[,;\s]+", cleaned):
        if ":" not in token:
            continue
        raw_id, raw_hash = token.split(":", 1)
        raw_id = raw_id.strip()
        raw_hash = raw_hash.strip()
        if raw_id.isdigit() and raw_hash:
            apps[int(raw_id)] = raw_hash
    return apps


def resolve_telethon_app_creds(
    config: Optional[Dict[str, Any]] = None,
    account_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """
    Resolves (api_id, api_hash) stably for an account:
    1) Explicit per-account telethon.api_id + api_hash
    2) Pinned telethon.app_id matched in TELEGRAM_API_APPS / TELEGRAM_API_ID
    3) Balanced selection across TELEGRAM_API_APPS (when multiple apps configured)
    4) Standard .env TELEGRAM_API_ID + TELEGRAM_API_HASH
    5) Global/other config telethon entries
    """
    load_env_file()
    acc_tg = (account_cfg or {}).get("telethon") or {}
    acc_api_id = _clean_secret(acc_tg.get("api_id"))
    acc_api_hash = _clean_secret(acc_tg.get("api_hash"))
    if acc_api_id and acc_api_hash:
        try:
            return int(acc_api_id), acc_api_hash
        except ValueError:
            pass

    app_pool = _parse_api_apps_env(os.getenv("TELEGRAM_API_APPS"))
    env_id = _clean_secret(os.getenv("TELEGRAM_API_ID"))
    env_hash = _clean_secret(os.getenv("TELEGRAM_API_HASH"))
    if env_id and env_hash:
        try:
            eid = int(env_id)
            if eid not in app_pool:
                app_pool = {eid: env_hash, **app_pool}
        except ValueError:
            pass

    pinned_app_id = acc_tg.get("app_id")
    if pinned_app_id is not None:
        try:
            pid = int(pinned_app_id)
            if pid in app_pool:
                return pid, app_pool[pid]
        except (TypeError, ValueError):
            pass

    if len(app_pool) > 1:
        usage: Dict[int, int] = {aid: 0 for aid in app_pool}
        for acc in (config or {}).get("accounts") or []:
            if not isinstance(acc, dict) or acc is account_cfg:
                continue
            aid_val = (acc.get("telethon") or {}).get("app_id") or (acc.get("telethon") or {}).get("api_id")
            try:
                if aid_val is not None and int(aid_val) in usage:
                    usage[int(aid_val)] += 1
            except (TypeError, ValueError):
                continue
        best_id = min(app_pool.keys(), key=lambda k: (usage[k], k))
        return best_id, app_pool[best_id]

    if env_id and env_hash:
        try:
            return int(env_id), env_hash
        except ValueError:
            pass
    if app_pool:
        first_id = next(iter(app_pool))
        return first_id, app_pool[first_id]

    cfg = config or {}
    candidates = [acc_tg, cfg.get("telethon") or {}]
    for acc in cfg.get("accounts", []):
        if isinstance(acc, dict):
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


def resolve_account_telethon_proxy(account_cfg: Optional[Dict[str, Any]]) -> Tuple[Optional[str], bool]:
    """
    Resolves an account's pinned Telegram MTProto proxy strictly separately from HTTP failover.
    Returns (normalized_proxy_url_or_None, use_proxy_bool).
    """
    if not isinstance(account_cfg, dict):
        return None, False
    tg = account_cfg.get("telethon") or {}
    if tg.get("use_proxy") is False:
        return None, False
    if "mtproto_proxy" in tg:
        pinned = normalize_proxy_url(tg.get("mtproto_proxy"))
        return pinned, bool(pinned)
    # Legacy fallback when account hasn't been migrated/linked yet
    legacy_proxy = normalize_proxy_url(account_cfg.get("proxy"))
    return legacy_proxy, bool(legacy_proxy)


def parse_telethon_proxy(proxy_url: Optional[str]) -> Optional[tuple]:
    """
    Converts a proxy URL or Webshare IP:PORT:USER:PASS string into a Telethon proxy tuple.
    Strictly requires python-socks because Telethon ignores proxy= without python-socks.
    """
    normalized = normalize_proxy_url(proxy_url)
    if not normalized or not HAS_PYTHON_SOCKS:
        return None

    parsed = urllib.parse.urlparse(normalized)
    if not parsed.hostname or not parsed.port:
        return None

    scheme = (parsed.scheme or "").lower()
    scheme_map = {
        "socks5": "socks5",
        "socks5h": "socks5",
        "socks4": "socks4",
        "http": "http",
        "https": "http",
    }
    proxy_type = scheme_map.get(scheme)
    if proxy_type is None:
        return None

    username = urllib.parse.unquote(parsed.username) if parsed.username else None
    password = urllib.parse.unquote(parsed.password) if parsed.password else None
    return (proxy_type, parsed.hostname, parsed.port, True, username, password)


def _parse_proxy_for_probe(proxy_url: Optional[str]) -> Optional[tuple]:
    normalized = normalize_proxy_url(proxy_url)
    if not normalized or not (HAS_PYTHON_SOCKS or HAS_PYSOCKS):
        return None
    parsed = urllib.parse.urlparse(normalized)
    if not parsed.hostname or not parsed.port:
        return None
    scheme = (parsed.scheme or "").lower()
    proxy_type = {"socks5": "socks5", "socks5h": "socks5", "socks4": "socks4", "http": "http", "https": "http"}.get(scheme)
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
    """Tests whether a proxy can reach target_host:target_port within timeout seconds."""
    if not proxy_url:
        return True, "Direct connection"

    parsed_tuple = _parse_proxy_for_probe(proxy_url)
    if not parsed_tuple:
        return False, "Invalid proxy format or proxy backend unavailable"

    ptype, phost, pport, rdns, puser, ppass = parsed_tuple

    if HAS_PYTHON_SOCKS:
        from python_socks import ProxyType
        from python_socks.async_.asyncio import Proxy as AsyncProxy

        type_map = {
            "socks5": ProxyType.SOCKS5,
            "socks4": ProxyType.SOCKS4,
            "http": ProxyType.HTTP,
        }
        proxy_obj = AsyncProxy.create(
            proxy_type=type_map[ptype],
            host=phost,
            port=pport,
            username=puser,
            password=ppass,
            rdns=rdns,
        )
        try:
            sock = await proxy_obj.connect(dest_host=target_host, dest_port=target_port, timeout=timeout)
            try:
                sock.close()
            except OSError:
                pass
            return True, f"Proxy {phost}:{pport} reachable"
        except Exception as e:
            msg = str(e).strip() or type(e).__name__
            return False, f"Proxy {phost}:{pport} failed ({type(e).__name__}: {msg})"

    def _probe() -> Tuple[bool, str]:
        if not HAS_PYSOCKS or socks is None:
            return False, "Proxy backend (python-socks) unavailable"
        type_map = {
            "socks5": socks.SOCKS5,
            "socks4": socks.SOCKS4,
            "http": socks.HTTP,
        }
        sock = socks.socksocket()
        sock.settimeout(timeout)
        sock.set_proxy(type_map[ptype], phost, pport, rdns=rdns, username=puser, password=ppass)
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


def inspect_proxy_ip_profile(proxy_url: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Best-effort synchronous metadata check of a proxy host IP (no credentials sent).
    Returns {'countryCode', 'country', 'org', 'hosting'} or None if offline/unavailable.
    """
    norm = normalize_proxy_url(proxy_url) if proxy_url else None
    if not norm:
        return None
    host = urllib.parse.urlparse(norm).hostname
    if not host:
        return None
    try:
        import urllib.request
        import json as _json

        url = f"http://ip-api.com/json/{urllib.parse.quote(host)}?fields=status,countryCode,country,org,hosting"
        with urllib.request.urlopen(url, timeout=3.5) as resp:
            data = _json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(data, dict) and data.get("status") == "success":
                return data
    except Exception:
        pass
    return None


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


# ─────────── Per-Session Mutex & Per-api_id MTProto Pacer ───────────

_SESSION_LOCKS: Dict[Tuple[int, str], asyncio.Lock] = {}
_APP_PACER_LOCKS: Dict[Tuple[int, int], asyncio.Lock] = {}
_APP_NEXT_ALLOWED: Dict[Tuple[int, int], float] = {}


def _get_session_lock(session_key: str) -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    k = (loop_id, session_key)
    if k not in _SESSION_LOCKS:
        if len(_SESSION_LOCKS) > 256:
            _SESSION_LOCKS.clear()
        _SESSION_LOCKS[k] = asyncio.Lock()
    return _SESSION_LOCKS[k]


@asynccontextmanager
async def _acquire_mtproto_app_slot(
    api_id: Optional[int],
    min_gap_seconds: float = 15.0,
    max_gap_seconds: float = 32.0,
):
    """Spaces MTProto connections across different accounts sharing one api_id."""
    if not api_id or max_gap_seconds <= 0:
        yield
        return
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, int(api_id))
    lock = _APP_PACER_LOCKS.get(key)
    if lock is None:
        if len(_APP_PACER_LOCKS) > 128:
            _APP_PACER_LOCKS.clear()
            _APP_NEXT_ALLOWED.clear()
        lock = asyncio.Lock()
        _APP_PACER_LOCKS[key] = lock

    async with lock:
        wait = _APP_NEXT_ALLOWED.get(key, 0.0) - time.monotonic()
        if wait > 0:
            log.debug(f"Pacing MTProto api_id={api_id} connection by {wait:.1f}s to prevent burst flag...")
            await asyncio.sleep(wait)
        try:
            yield
        finally:
            lo = max(0.0, float(min_gap_seconds))
            hi = max(lo, float(max_gap_seconds))
            _APP_NEXT_ALLOWED[key] = time.monotonic() + random.uniform(lo, hi)


def wipe_account_sqlite_session(
    tg_id: Optional[int] = None,
    phone: Optional[str] = None,
    session_dir: str = "sessions",
    session_file: Optional[str] = None,
    session_str: Optional[str] = None,
) -> int:
    """
    Removes any local SQLite .session files (and journal/wal/shm sidecars) belonging to
    an account. Returns the number of files deleted. Never touches wallets.json.
    """
    candidates: List[str] = []
    if session_file:
        candidates.append(session_file)
    if tg_id is not None and session_dir:
        candidates.append(os.path.join(session_dir, f"tg_{tg_id}"))
    if phone and session_dir:
        digits = re.sub(r"\D", "", str(phone))
        if digits:
            candidates.append(os.path.join(session_dir, f"tg_phone_{digits}"))
    if session_str and session_dir:
        fp = hashlib.sha256(str(session_str).encode("utf-8", errors="replace")).hexdigest()[:12]
        candidates.append(os.path.join(session_dir, f"tg_{fp}"))

    removed = 0
    seen_paths: set[str] = set()
    for base in candidates:
        base_no_ext = base[:-8] if base.endswith(".session") else base
        for ext in ("", ".session", ".session-journal", ".session-wal", ".session-shm"):
            p = f"{base_no_ext}{ext}" if ext else base
            if not p or p in seen_paths:
                continue
            seen_paths.add(p)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass
    return removed


def find_orphan_sqlite_sessions(
    config: Dict[str, Any],
    session_dir: str = "sessions",
) -> List[str]:
    """
    Returns absolute/relative paths to orphaned tg_*.session* files in session_dir
    that do not belong to any account currently listed in config['accounts'].
    Never matches wallets.json, hub_state.json, cooldowns.json, or non-tg_ files.
    """
    if not session_dir or not os.path.isdir(session_dir):
        return []

    active_stems: set[str] = set()
    for acc in (config or {}).get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        tg = acc.get("telethon") if isinstance(acc.get("telethon"), dict) else {}
        uid = tg.get("tg_id")
        if uid is None:
            uid = extract_tg_user_id(acc.get("init_data", ""))
        if uid is not None:
            try:
                active_stems.add(f"tg_{int(uid)}")
            except (TypeError, ValueError):
                pass
        phone = tg.get("phone")
        if phone:
            digits = re.sub(r"\D", "", str(phone))
            if digits:
                active_stems.add(f"tg_phone_{digits}")
        sess_str = tg.get("session_str")
        if sess_str:
            fp = hashlib.sha256(str(sess_str).encode("utf-8", errors="replace")).hexdigest()[:12]
            active_stems.add(f"tg_{fp}")
        sess_file = tg.get("session_file")
        if sess_file:
            base = os.path.basename(str(sess_file))
            stem = base[:-8] if base.endswith(".session") else base
            if stem:
                active_stems.add(stem)

    orphans: List[str] = []
    valid_suffixes = (".session", ".session-journal", ".session-wal", ".session-shm")
    try:
        entries = sorted(os.listdir(session_dir))
    except OSError:
        return []
    for fname in entries:
        if not fname.startswith("tg_"):
            continue
        matched_suffix = next((suf for suf in valid_suffixes if fname.endswith(suf)), None)
        if not matched_suffix:
            continue
        stem = fname[: -len(matched_suffix)]
        if stem and stem not in active_stems:
            full_path = os.path.join(session_dir, fname)
            if os.path.isfile(full_path):
                orphans.append(full_path)
    return orphans


def cleanup_orphan_sqlite_sessions(
    config: Dict[str, Any],
    session_dir: str = "sessions",
) -> List[str]:
    """Deletes orphaned tg_*.session* files not linked to any account in config."""
    removed: List[str] = []
    for path in find_orphan_sqlite_sessions(config, session_dir=session_dir):
        try:
            os.remove(path)
            removed.append(os.path.basename(path))
        except OSError:
            pass
    return removed


def _resolve_sqlite_path(
    tg_id: Optional[int] = None,
    phone: Optional[str] = None,
    session_str: Optional[str] = None,
    session_file: Optional[str] = None,
    session_dir: Optional[str] = "sessions",
) -> Optional[str]:
    if session_file:
        return session_file[:-8] if session_file.endswith(".session") else session_file
    if not session_dir:
        return None
    if tg_id is not None:
        return os.path.join(session_dir, f"tg_{int(tg_id)}")
    if phone:
        digits = re.sub(r"\D", "", str(phone))
        if digits:
            return os.path.join(session_dir, f"tg_phone_{digits}")
    if session_str:
        fp = hashlib.sha256(session_str.encode("utf-8", errors="replace")).hexdigest()[:12]
        return os.path.join(session_dir, f"tg_{fp}")
    return None


def _build_session_object(
    session_str: Optional[str] = None,
    session_path: Optional[str] = None,
) -> Any:
    """
    Returns a stateful SQLiteSession hydrated from session_str (keeping salts, update state,
    and entity access hashes across restarts), falling back cleanly to StringSession.
    """
    if not HAS_TELETHON or StringSession is None:
        return session_path or "sessions/myage"

    parsed_str_sess: Optional[Any] = None
    if session_str:
        try:
            parsed_str_sess = StringSession(session_str)
        except Exception:
            # Non-standard or mock test session string: preserve as StringSession directly
            return StringSession()

    if session_path and SQLiteSession is not None:
        try:
            parent = os.path.dirname(os.path.abspath(session_path))
            os.makedirs(parent, exist_ok=True)
            sql_sess = SQLiteSession(session_path)
            if parsed_str_sess is not None and parsed_str_sess.auth_key is not None:
                cur_key = sql_sess.auth_key.key if sql_sess.auth_key is not None else None
                if cur_key != parsed_str_sess.auth_key.key:
                    try:
                        sql_sess.close()
                    except Exception:
                        pass
                    wipe_account_sqlite_session(session_file=session_path)
                    sql_sess = SQLiteSession(session_path)
                    sql_sess.set_dc(
                        parsed_str_sess.dc_id,
                        parsed_str_sess.server_address,
                        parsed_str_sess.port,
                    )
                    sql_sess.auth_key = parsed_str_sess.auth_key
                    sql_sess.save()
            elif (
                sql_sess.auth_key is None
                and parsed_str_sess is not None
                and parsed_str_sess.dc_id
            ):
                sql_sess.set_dc(
                    parsed_str_sess.dc_id,
                    parsed_str_sess.server_address,
                    parsed_str_sess.port,
                )
                sql_sess.save()
            return sql_sess
        except Exception as e:
            log.debug(f"SQLite session fallback to StringSession ({session_path}): {e}")

    return parsed_str_sess if parsed_str_sess is not None else (session_path or "sessions/myage")


def _export_string_session(session_obj: Any) -> Optional[str]:
    if not HAS_TELETHON or StringSession is None or session_obj is None:
        return None
    try:
        exported = StringSession.save(session_obj)
        return exported if exported else None
    except Exception:
        return None


def _extract_peer_meta(peer: Any) -> Optional[Dict[str, int]]:
    if peer is None:
        return None
    uid = getattr(peer, "user_id", None)
    if uid is None:
        uid = getattr(peer, "id", None)
    ah = getattr(peer, "access_hash", None)
    if uid is not None and ah is not None:
        try:
            return {"id": int(uid), "access_hash": int(ah)}
        except (TypeError, ValueError):
            return None
    return None


def _describe_sent_code_delivery(sent_code: Any) -> str:
    """Returns a concise user-facing description of where Telegram delivered the OTP."""
    t_name = type(getattr(sent_code, "type", None)).__name__
    mapping = {
        "SentCodeTypeApp": "inside your Telegram app (service chat from Telegram)",
        "SentCodeTypeSms": "via SMS to your phone",
        "SentCodeTypeCall": "via an automated phone call",
        "SentCodeTypeFlashCall": "via missed/flash phone call",
        "SentCodeTypeMissedCall": "via missed call prefix",
        "SentCodeTypeFirebaseSms": "via Firebase SMS push to mobile Telegram",
        "SentCodeTypeFragmentSms": "via Fragment anonymous SMS",
        "SentCodeTypeEmailCode": "to your Telegram recovery email",
    }
    return mapping.get(t_name, "via Telegram")


def _extract_user_identity(me: Any, fallback_name: str = "Account") -> Dict[str, Any]:
    first_name = getattr(me, "first_name", "") or ""
    last_name = getattr(me, "last_name", "") or ""
    full_name = " ".join(p for p in [first_name, last_name] if p).strip()
    raw_phone = getattr(me, "phone", None)
    tg_phone = f"+{raw_phone.lstrip('+')}" if raw_phone else None
    return {
        "tg_id": getattr(me, "id", None),
        "tg_name": full_name or getattr(me, "username", None) or tg_phone or fallback_name,
        "username": getattr(me, "username", None),
        "phone": tg_phone,
    }


class TelethonAuth:
    """
    Automates headless WebApp initData extraction via pinned stateful Telegram sessions
    with immutable InitConnection device profiles, sticky MTProto proxy isolation,
    cached bot entities, and per-api_id pacing to prevent Telegram session revocations.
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
        tg_id: Optional[int] = None,
        proxy: Optional[str] = None,
        platform: str = "tdesktop",
        use_proxy: bool = True,
        device_profile: Optional[Dict[str, str]] = None,
        bot_peer: Optional[Dict[str, Any]] = None,
        session_dir: Optional[str] = "sessions",
        mtproto_min_gap_seconds: float = 15.0,
        mtproto_max_gap_seconds: float = 32.0,
        warmup_delay: bool = True,
    ):
        self.api_id = int(api_id) if api_id else None
        self.api_hash = str(api_hash).strip() if api_hash else None
        self.session_str = session_str.strip() if isinstance(session_str, str) and session_str.strip() else None
        self.session_file = session_file
        self.phone = phone
        self.tg_id = int(tg_id) if tg_id is not None else None
        self.platform = platform or "tdesktop"
        self.use_proxy = bool(use_proxy)
        self._raw_proxy_url = normalize_proxy_url(proxy) if (proxy and self.use_proxy) else None
        self.proxy = parse_telethon_proxy(self._raw_proxy_url) if self._raw_proxy_url else None
        self.device_profile = normalize_device_profile(device_profile, self.platform)
        self.bot_peer = dict(bot_peer) if isinstance(bot_peer, dict) else None
        self.session_dir = session_dir
        self.mtproto_min_gap_seconds = max(0.0, float(mtproto_min_gap_seconds))
        self.mtproto_max_gap_seconds = max(self.mtproto_min_gap_seconds, float(mtproto_max_gap_seconds))
        self.warmup_delay = warmup_delay

        self.latest_bot_peer: Optional[Dict[str, int]] = None
        self.latest_session_str: Optional[str] = None
        self.latest_identity: Optional[Dict[str, Any]] = None

    def update_proxy(self, proxy_url: Optional[str]) -> None:
        self._raw_proxy_url = normalize_proxy_url(proxy_url) if (proxy_url and self.use_proxy) else None
        self.proxy = parse_telethon_proxy(self._raw_proxy_url) if self._raw_proxy_url else None

    @property
    def is_configured(self) -> bool:
        sql_path = _resolve_sqlite_path(
            tg_id=self.tg_id,
            phone=self.phone,
            session_str=self.session_str,
            session_file=self.session_file,
            session_dir=self.session_dir,
        )
        has_sql = bool(sql_path and (os.path.exists(sql_path) or os.path.exists(f"{sql_path}.session")))
        has_explicit_file = bool(
            self.session_file
            and (os.path.exists(self.session_file) or os.path.exists(f"{self.session_file}.session"))
        )
        return bool(HAS_TELETHON and self.api_id and self.api_hash and (self.session_str or has_sql or has_explicit_file))

    def _resolved_device_kwargs(self) -> Dict[str, str]:
        if self.device_profile:
            return dict(self.device_profile)
        seed = self.phone or (self.session_str[:24] if self.session_str else self.platform)
        # Preserve legacy deterministic mapping if caller did not persist a profile yet.
        return legacy_telethon_device_kwargs(self.platform, seed)

    def _session_lock_key(self) -> str:
        if self.tg_id is not None:
            return f"tg:{self.tg_id}"
        if self.phone:
            return f"phone:{self.phone}"
        if self.session_str:
            fp = hashlib.sha256(self.session_str.encode("utf-8", errors="replace")).hexdigest()[:16]
            return f"sess:{fp}"
        return f"file:{self.session_file or 'default'}"

    def _build_client(self) -> "TelegramClient":
        sql_path = _resolve_sqlite_path(
            tg_id=self.tg_id,
            phone=self.phone,
            session_str=self.session_str,
            session_file=self.session_file,
            session_dir=self.session_dir,
        )
        session = _build_session_object(session_str=self.session_str, session_path=sql_path)
        device_kwargs = self._resolved_device_kwargs()
        return TelegramClient(
            session,
            self.api_id,
            self.api_hash,
            proxy=self.proxy,
            timeout=20,
            connection_retries=2,
            retry_delay=1,
            flood_sleep_threshold=60,
            receive_updates=False,
            **device_kwargs,
        )

    @staticmethod
    def _to_input_user(peer: Any) -> Any:
        """Converts InputPeerUser -> InputUser when needed for TL WebView/StartBot calls."""
        if (
            types is not None
            and hasattr(types, "InputUser")
            and hasattr(peer, "user_id")
            and hasattr(peer, "access_hash")
        ):
            try:
                if not isinstance(peer, types.InputUser):
                    return types.InputUser(int(peer.user_id), int(peer.access_hash))
            except (TypeError, ValueError):
                pass
        return peer

    @classmethod
    async def request_myage_webview(
        cls,
        client: "TelegramClient",
        platform: str = "tdesktop",
        bot_peer: Optional[Dict[str, Any]] = None,
        invite_url: Optional[str] = None,
        start_param: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[Dict[str, int]]]:
        """
        Opens @MyAgeApp WebView on a connected Telethon client. Uses cached InputPeerUser
        when available so ResolveUsername isn't repeatedly called every refresh cycle.
        When invite_url or start_param is supplied (strictly for brand-new referred accounts),
        launches via RequestMainWebViewRequest / RequestAppWebViewRequest / StartBotRequest
        so Telegram cryptographically embeds start_param into signed tgWebAppData.
        Returns (raw_init_data_or_None, resolved_bot_peer_dict_or_None).
        """
        ref_spec = parse_myage_invite_link(invite_url) if invite_url else None
        if not ref_spec and start_param and str(start_param).strip():
            ref_spec = {
                "mode": "main_app",
                "bot": cls.BOT_USERNAME,
                "start_param": str(start_param).strip(),
            }

        target_bot = (ref_spec or {}).get("bot") or cls.BOT_USERNAME
        same_default_bot = target_bot.lower() == cls.BOT_USERNAME.lower()

        cached_entity = None
        if (
            same_default_bot
            and isinstance(bot_peer, dict)
            and bot_peer.get("id") is not None
            and bot_peer.get("access_hash") is not None
            and types is not None
            and hasattr(types, "InputPeerUser")
        ):
            try:
                cached_entity = types.InputPeerUser(int(bot_peer["id"]), int(bot_peer["access_hash"]))
            except (TypeError, ValueError):
                cached_entity = None

        peer = cached_entity
        resolved_meta = _extract_peer_meta(cached_entity)
        if peer is None:
            peer = await client.get_input_entity(target_bot)
            resolved_meta = _extract_peer_meta(peer) or resolved_meta

        norm_plat = _normalize_webview_platform(platform)

        async def _call_webview(active_peer: Any, allow_peer_retry: bool) -> Any:
            bot_user = cls._to_input_user(active_peer)
            if not ref_spec:
                return await client(
                    functions.messages.RequestWebViewRequest(
                        peer=active_peer,
                        bot=bot_user,
                        platform=norm_plat,
                        url=cls.APP_URL,
                        from_bot_menu=False,
                    )
                )

            mode = ref_spec["mode"]
            sp = ref_spec["start_param"]

            def _is_peer_err(exc: Exception) -> bool:
                return (
                    isinstance(exc, (PeerIdInvalidError, UserIdInvalidError, ValueError))
                    or "PEER_ID_INVALID" in str(exc).upper()
                )

            def _res_has_sp(wv_res: Any) -> bool:
                raw_u = extract_init_data_from_url(getattr(wv_res, "url", "") or "")
                return bool(
                    "hash=" in raw_u
                    and "auth_date=" in raw_u
                    and _init_data_has_start_param(raw_u, sp)
                )

            started_bot = False
            if mode == "bot_start" and hasattr(functions.messages, "StartBotRequest"):
                try:
                    await client(
                        functions.messages.StartBotRequest(
                            bot=bot_user,
                            peer=active_peer,
                            start_param=sp,
                        )
                    )
                    started_bot = True
                except Exception as start_err:
                    if allow_peer_retry and _is_peer_err(start_err):
                        raise
                    log.warning(f"StartBotRequest before referral WebView failed: {start_err}")

            last_wv = None

            if (
                mode == "named_app"
                and ref_spec.get("short_name")
                and hasattr(functions.messages, "RequestAppWebViewRequest")
                and types is not None
                and hasattr(types, "InputBotAppShortName")
            ):
                try:
                    app_res = await client(
                        functions.messages.RequestAppWebViewRequest(
                            peer=active_peer,
                            app=types.InputBotAppShortName(
                                bot_id=bot_user,
                                short_name=ref_spec["short_name"],
                            ),
                            platform=norm_plat,
                            write_allowed=True,
                            start_param=sp,
                        )
                    )
                    last_wv = app_res
                    if _res_has_sp(app_res):
                        return app_res
                except Exception as app_err:
                    if allow_peer_retry and _is_peer_err(app_err):
                        raise
                    log.warning(f"RequestAppWebViewRequest failed (trying MainWebView): {app_err}")

            if hasattr(functions.messages, "RequestMainWebViewRequest"):
                # Attempt 1: MainWebView with bot peer (standard ?startapp= link launch)
                try:
                    main_res = await client(
                        functions.messages.RequestMainWebViewRequest(
                            peer=active_peer,
                            bot=bot_user,
                            platform=norm_plat,
                            start_param=sp,
                        )
                    )
                    last_wv = main_res
                    if _res_has_sp(main_res):
                        return main_res
                    log.warning("RequestMainWebViewRequest(peer=bot) returned initData without start_param; retrying with InputPeerSelf.")
                except Exception as main_err:
                    if allow_peer_retry and _is_peer_err(main_err):
                        raise
                    log.warning(f"RequestMainWebViewRequest(peer=bot) failed: {main_err}")

                # Attempt 2: MainWebView with InputPeerSelf (link opened outside bot chat)
                if types is not None and hasattr(types, "InputPeerSelf"):
                    try:
                        self_res = await client(
                            functions.messages.RequestMainWebViewRequest(
                                peer=types.InputPeerSelf(),
                                bot=bot_user,
                                platform=norm_plat,
                                start_param=sp,
                            )
                        )
                        last_wv = self_res
                        if _res_has_sp(self_res):
                            return self_res
                    except Exception as self_err:
                        log.warning(f"RequestMainWebViewRequest(peer=self) failed: {self_err}")

                # Attempt 3: Start bot chat first (for brand-new accounts that never opened @MyAgeApp), then MainWebView
                if not started_bot and hasattr(functions.messages, "StartBotRequest"):
                    try:
                        await client(
                            functions.messages.StartBotRequest(
                                bot=bot_user,
                                peer=active_peer,
                                start_param=sp,
                            )
                        )
                        started_bot = True
                        retry_res = await client(
                            functions.messages.RequestMainWebViewRequest(
                                peer=active_peer,
                                bot=bot_user,
                                platform=norm_plat,
                                start_param=sp,
                            )
                        )
                        last_wv = retry_res
                        if _res_has_sp(retry_res):
                            return retry_res
                    except Exception as retry_err:
                        log.warning(f"StartBot + RequestMainWebViewRequest retry failed: {retry_err}")
            else:
                log.warning(
                    "Installed Telethon version does not support RequestMainWebViewRequest — "
                    "run 'pip install -U telethon' so ?startapp= referrals can embed start_param."
                )

            if last_wv is not None:
                return last_wv

            return await client(
                functions.messages.RequestWebViewRequest(
                    peer=active_peer,
                    bot=bot_user,
                    platform=norm_plat,
                    url=cls.APP_URL,
                    from_bot_menu=False,
                    start_param=sp,
                )
            )

        try:
            res = await _call_webview(peer, allow_peer_retry=(cached_entity is not None))
        except Exception as e:
            if cached_entity is not None and (
                isinstance(e, (PeerIdInvalidError, UserIdInvalidError, ValueError))
                or "PEER_ID_INVALID" in str(e).upper()
            ):
                peer = await client.get_input_entity(target_bot)
                resolved_meta = _extract_peer_meta(peer) or resolved_meta
                res = await _call_webview(peer, allow_peer_retry=False)
            else:
                raise

        raw_init = extract_init_data_from_url(res.url)
        valid = raw_init if ("hash=" in raw_init and "auth_date=" in raw_init) else None
        return valid, resolved_meta

    async def get_fresh_init_data_detailed(self) -> Tuple[Optional[str], str]:
        """
        Connects inside a per-session lock + per-api_id pacer, verifies live authorization,
        performs lightweight natural sync, extracts @MyAgeApp WebView initData, and
        captures any updated bot_peer / DC session state.
        status is one of: 'ok', 'revoked', 'missing_proxy_dep', 'floodwait',
        'not_configured', 'missing_telethon', 'network', 'error'.
        """
        if not HAS_TELETHON:
            log.warning("Telethon is not installed. Run: .venv/bin/pip install -r requirements.txt")
            return None, "missing_telethon"
        if not self.is_configured:
            return None, "not_configured"
        if self.use_proxy and self._raw_proxy_url and not HAS_PYTHON_SOCKS:
            log.error(
                "Telethon proxy is configured, but 'python-socks' is not installed — refusing "
                "bare-IP Telegram connection. Run: pip install -r requirements.txt"
            )
            return None, "missing_proxy_dep"

        log.debug("Refreshing My Age initData via Telegram session...")
        session_lock = _get_session_lock(self._session_lock_key())
        async with session_lock:
            async with _acquire_mtproto_app_slot(
                self.api_id,
                min_gap_seconds=self.mtproto_min_gap_seconds,
                max_gap_seconds=self.mtproto_max_gap_seconds,
            ):
                client = self._build_client()
                try:
                    await client.connect()
                    if not await client.is_user_authorized():
                        log.error(f"Telethon session for {self.phone or 'account'} is not authorized or was revoked.")
                        return None, "revoked"

                    try:
                        me = await client.get_me()
                        if me is not None:
                            self.latest_identity = _extract_user_identity(me)
                    except _REVOKED_ERRORS:
                        raise
                    except Exception:
                        pass

                    if self.warmup_delay:
                        await asyncio.sleep(random.uniform(0.6, 1.4))

                    wv_res = await self.request_myage_webview(
                        client,
                        platform=self.platform,
                        bot_peer=self.bot_peer,
                    )
                    if isinstance(wv_res, tuple):
                        init_data, resolved_meta = wv_res
                    else:
                        init_data, resolved_meta = wv_res, None

                    if resolved_meta:
                        self.latest_bot_peer = resolved_meta
                        self.bot_peer = resolved_meta

                    exported = _export_string_session(getattr(client, "session", None))
                    if exported and exported != self.session_str:
                        self.latest_session_str = exported
                        self.session_str = exported

                    if init_data:
                        log.debug("Successfully obtained fresh initData via Telethon!")
                        return init_data, "ok"

                    log.warning("WebView response did not include valid tgWebAppData.")
                    return None, "error"
                except _REVOKED_ERRORS as e:
                    log.error(
                        f"Telethon session for {self.phone or 'account'} was revoked/unregistered "
                        f"({e.__class__.__name__})."
                    )
                    return None, "revoked"
                except AuthKeyDuplicatedError as e:
                    log.error(
                        f"Telethon AuthKeyDuplicatedError for {self.phone or 'account'}: session was "
                        f"used concurrently in two places and invalidated ({e})."
                    )
                    return None, "revoked"
                except FloodWaitError as e:
                    log.warning(f"Telegram FloodWait during initData refresh: wait {e.seconds}s.")
                    return None, "floodwait"
                except (OSError, asyncio.TimeoutError, ConnectionError) as e:
                    log.warning(f"Network error refreshing initData via Telethon: {e}")
                    return None, "network"
                except Exception as e:
                    log.error(f"Error refreshing initData via Telethon: {e}")
                    return None, "error"
                finally:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

    async def get_fresh_init_data(self) -> Optional[str]:
        """Connects via pinned session, requests @MyAgeApp WebView, and returns fresh initData."""
        data, _ = await self.get_fresh_init_data_detailed()
        return data

    async def join_channel(self, channel_link_or_username: str) -> bool:
        """
        Joins a Telegram channel, supergroup, private invite (+HASH / joinchat/HASH),
        or starts a Telegram bot (?start=...) via MTProto safely inside session lock
        & proxy guard. Handles UserAlreadyParticipantError and InviteRequestSentError
        as success.
        """
        if not HAS_TELETHON or not self.is_configured:
            return False
        if self.use_proxy and self._raw_proxy_url and not HAS_PYTHON_SOCKS:
            log.error(
                "Telethon proxy is configured, but 'python-socks' is not installed — refusing "
                "bare-IP Telegram channel join."
            )
            return False

        target = parse_telegram_join_target(channel_link_or_username)
        if not target:
            log.debug(f"Skipping non-joinable Telegram link: {channel_link_or_username}")
            return False

        kind = target["kind"]
        label = target.get("username") or f"+{target.get('hash', '')[:8]}"

        session_lock = _get_session_lock(self._session_lock_key())
        async with session_lock:
            async with _acquire_mtproto_app_slot(
                self.api_id,
                min_gap_seconds=self.mtproto_min_gap_seconds,
                max_gap_seconds=self.mtproto_max_gap_seconds,
            ):
                client = self._build_client()
                try:
                    await client.connect()
                    if not await client.is_user_authorized():
                        log.warning(f"Cannot join Telegram target '{label}': session unauthorized/revoked.")
                        return False

                    from telethon.tl.functions.channels import JoinChannelRequest
                    from telethon.tl.functions.messages import ImportChatInviteRequest

                    log.info(f"Joining Telegram {kind}: {label}...")
                    try:
                        if kind == "invite":
                            await client(ImportChatInviteRequest(target["hash"]))
                        elif kind == "bot":
                            peer = await client.get_input_entity(target["username"])
                            bot_user = self._to_input_user(peer)
                            await client(
                                functions.messages.StartBotRequest(
                                    bot=bot_user,
                                    peer=peer,
                                    start_param=target["start_param"],
                                )
                            )
                        elif kind == "bot_app":
                            peer = await client.get_input_entity(target["username"])
                            bot_user = self._to_input_user(peer)
                            if hasattr(functions.messages, "RequestMainWebViewRequest"):
                                await client(
                                    functions.messages.RequestMainWebViewRequest(
                                        peer=peer,
                                        bot=bot_user,
                                        platform=_normalize_webview_platform(self.platform),
                                        start_param=target["start_param"],
                                    )
                                )
                            else:
                                await client(
                                    functions.messages.StartBotRequest(
                                        bot=bot_user,
                                        peer=peer,
                                        start_param=target["start_param"],
                                    )
                                )
                        else:
                            entity = await client.get_entity(target["username"])
                            if getattr(entity, "bot", False):
                                peer = await client.get_input_entity(entity)
                                bot_user = self._to_input_user(peer)
                                await client(
                                    functions.messages.StartBotRequest(
                                        bot=bot_user,
                                        peer=peer,
                                        start_param="",
                                    )
                                )
                            else:
                                await client(JoinChannelRequest(entity))
                    except UserAlreadyParticipantError:
                        log.info(f"Already a member of Telegram target: {label}")
                        return True
                    except InviteRequestSentError:
                        log.info(f"✅ Sent join request to Telegram channel: {label}")
                        return True

                    exported = _export_string_session(getattr(client, "session", None))
                    if exported and exported != self.session_str:
                        self.latest_session_str = exported
                        self.session_str = exported

                    log.info(f"✅ Joined Telegram {kind}: {label}")
                    return True
                except _REVOKED_ERRORS as e:
                    log.error(f"Channel join failed: session revoked ({e.__class__.__name__}).")
                    return False
                except FloodWaitError as e:
                    log.warning(f"Telegram FloodWait joining {label}: wait {e.seconds}s.")
                    return False
                except Exception as e:
                    log.warning(f"Could not join Telegram target {label}: {e}")
                    return False
                finally:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

    async def logout_session(self) -> Tuple[bool, str]:
        """
        Cleanly terminates this bot session on Telegram's server (Settings -> Devices)
        inside the per-session lock & proxy guard before deleting local session files.
        Returns (ok, status_label).
        """
        if not HAS_TELETHON or not self.is_configured:
            return False, "not_configured"
        if self.use_proxy and self._raw_proxy_url and not HAS_PYTHON_SOCKS:
            return False, "missing_proxy_dep"

        session_lock = _get_session_lock(self._session_lock_key())
        async with session_lock:
            client = self._build_client()
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    return True, "already_logged_out"
                ok = await client.log_out()
                return (True, "logged_out") if ok else (False, "logout_rejected")
            except _REVOKED_ERRORS:
                return True, "already_logged_out"
            except Exception as e:
                log.warning(f"Telegram session logout note for {self.phone or 'account'}: {e}")
                return False, str(e)
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass


def _init_data_has_start_param(
    raw_init_data: Optional[str],
    expected_param: Optional[str] = None,
) -> bool:
    """Checks whether Telegram-signed initData carries start_param (optionally matching expected)."""
    if not raw_init_data:
        return False
    try:
        qs = urllib.parse.parse_qs(raw_init_data, keep_blank_values=False)
        vals = qs.get("start_param") or []
        if not vals or not vals[0].strip():
            return False
        if expected_param is not None:
            return vals[0].strip() == str(expected_param).strip()
        return True
    except Exception:
        return False


async def _bootstrap_and_extract_post_login(
    client: "TelegramClient",
    platform: str,
    api_id: int,
    device_profile: Dict[str, str],
    mtproto_proxy: Optional[str],
    use_proxy: bool,
    login_method: str,
    user: Any = None,
    session_dir: Optional[str] = "sessions",
    warmup_delay: bool = True,
    invite_url: Optional[str] = None,
    existing_tg_ids: Optional[set[int]] = None,
    referrer_tg_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Shared post-authentication warm-up, SQLite session commit, bot_peer resolution,
    and @MyAgeApp WebView extraction for QR, OTP, and imported sessions.
    Automatically enforces self-referral and existing-account kill switches before
    opening the Mini App WebView when invite_url is supplied.
    """
    me = user or await client.get_me()
    identity = _extract_user_identity(me)
    tg_id = identity.get("tg_id")

    effective_invite: Optional[str] = invite_url
    referral_blocked_reason: Optional[str] = None
    parsed_ref = parse_myage_invite_link(effective_invite) if effective_invite else None
    if effective_invite:
        if not parsed_ref:
            effective_invite = None
            referral_blocked_reason = "invalid_invite"
        elif referrer_tg_id is not None and tg_id is not None and int(tg_id) == int(referrer_tg_id):
            effective_invite = None
            parsed_ref = None
            referral_blocked_reason = "self_referral"
            log.warning("Self-referral detected on login — stripped referral param and opened direct WebView.")
        elif existing_tg_ids and tg_id is not None and int(tg_id) in existing_tg_ids:
            effective_invite = None
            parsed_ref = None
            referral_blocked_reason = "existing_account"
            log.info("Logged-in account already exists in config — stripped referral param and opened direct WebView.")

    # Warm up client state cleanly before touching RequestWebViewRequest so Telegram does
    # not treat a freshly minted session as an instant single-RPC automation bot.
    if warmup_delay:
        try:
            if functions is not None and hasattr(functions.updates, "GetStateRequest"):
                await client(functions.updates.GetStateRequest())
        except Exception:
            pass
        await asyncio.sleep(random.uniform(2.0, 3.6))

    init_data: Optional[str] = None
    bot_peer_meta: Optional[Dict[str, int]] = None
    webview_err: Optional[str] = None
    try:
        wv_res = await TelethonAuth.request_myage_webview(
            client,
            platform=platform,
            invite_url=effective_invite,
        )
        if isinstance(wv_res, tuple):
            init_data, bot_peer_meta = wv_res
        else:
            init_data = wv_res
    except Exception as e:
        webview_err = str(e)
        log.warning(f"Telegram login succeeded, but RequestWebView failed: {e}")

    expected_sp = parsed_ref.get("start_param") if parsed_ref else None
    referral_param_embedded = bool(
        effective_invite and init_data and _init_data_has_start_param(init_data, expected_sp)
    )
    referral_error: Optional[str] = None
    if effective_invite and not referral_param_embedded:
        if parsed_ref and parsed_ref.get("mode") == "main_app" and not has_main_webview_support():
            referral_error = "Telethon on server is too old (missing RequestMainWebViewRequest) — run: pip install -U telethon"
        elif webview_err:
            referral_error = webview_err
        else:
            referral_error = "Telegram did not embed start_param into WebView initData"

    session_str = _export_string_session(getattr(client, "session", None)) or ""
    if tg_id is not None and session_str and session_dir:
        wipe_account_sqlite_session(tg_id=tg_id, phone=identity.get("phone"), session_dir=session_dir)
        sql_path = _resolve_sqlite_path(tg_id=tg_id, session_dir=session_dir)
        sql_sess = _build_session_object(session_str=session_str, session_path=sql_path)
        try:
            if hasattr(sql_sess, "save"):
                sql_sess.save()
        finally:
            if hasattr(sql_sess, "close") and sql_sess is not getattr(client, "session", None):
                try:
                    sql_sess.close()
                except Exception:
                    pass

    return {
        **identity,
        "session_str": session_str,
        "init_data": init_data,
        "device": dict(device_profile),
        "bot_peer": bot_peer_meta,
        "mtproto_proxy": mtproto_proxy if use_proxy else None,
        "use_proxy": bool(use_proxy and mtproto_proxy),
        "app_id": int(api_id),
        "login_method": login_method,
        "linked_at": int(time.time()),
        "referral_invite_used": effective_invite if referral_param_embedded else None,
        "referral_param_embedded": referral_param_embedded,
        "referral_blocked_reason": referral_blocked_reason,
        "referral_error": referral_error,
    }


class TelethonQRLogin:
    """
    Handles terminal QR-code authentication against Telegram (`qr_login()`),
    with pinned InitConnection device profile, 2FA password support, natural
    post-scan warmup, and immediate `@MyAgeApp` initData extraction.
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        proxy_url: Optional[str] = None,
        platform: str = "tdesktop",
        seed: str = "",
        device_profile: Optional[Dict[str, str]] = None,
        session_dir: Optional[str] = "sessions",
        warmup_delay: bool = True,
        invite_url: Optional[str] = None,
        existing_tg_ids: Optional[set[int]] = None,
        referrer_tg_id: Optional[int] = None,
    ):
        self.api_id = int(api_id)
        self.api_hash = str(api_hash).strip()
        self._raw_proxy_url = normalize_proxy_url(proxy_url) if proxy_url else None
        self.proxy = parse_telethon_proxy(self._raw_proxy_url) if self._raw_proxy_url else None
        self.platform = platform or "tdesktop"
        self.seed = seed
        self.session_dir = session_dir
        self.warmup_delay = warmup_delay
        self.invite_url = invite_url
        self.existing_tg_ids = set(existing_tg_ids) if existing_tg_ids else None
        self.referrer_tg_id = referrer_tg_id
        self.device_profile = (
            normalize_device_profile(device_profile, self.platform)
            or _telethon_device_kwargs(self.platform, self.seed or str(self.api_id))
        )

    async def login_interactive(
        self,
        on_qr_url: Callable[[str, int], None],
        on_need_2fa: Callable[[], Awaitable[str]],
        token_timeout: float = 25.0,
        max_refreshes: int = 10,
    ) -> Dict[str, Any]:
        """Runs the QR login handshake and returns pinned identity, session_str, device & initData."""
        if not HAS_TELETHON:
            raise RuntimeError("Telethon is not installed. Run: .venv/bin/pip install -r requirements.txt")
        if self._raw_proxy_url and not HAS_PYTHON_SOCKS:
            raise RuntimeError(
                "Proxy configured for QR login, but 'python-socks' is not installed. "
                "Run: pip install -r requirements.txt"
            )

        client = TelegramClient(
            StringSession(),
            self.api_id,
            self.api_hash,
            proxy=self.proxy,
            timeout=20,
            connection_retries=2,
            retry_delay=1,
            flood_sleep_threshold=60,
            **self.device_profile,
        )
        try:
            await client.connect()
            qr_login = await client.qr_login()

            user = None
            for attempt in range(1, max_refreshes + 1):
                on_qr_url(qr_login.url, attempt)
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

            return await _bootstrap_and_extract_post_login(
                client,
                platform=self.platform,
                api_id=self.api_id,
                device_profile=self.device_profile,
                mtproto_proxy=self._raw_proxy_url,
                use_proxy=bool(self._raw_proxy_url),
                login_method="qr",
                user=user,
                session_dir=self.session_dir,
                warmup_delay=self.warmup_delay,
                invite_url=self.invite_url,
                existing_tg_ids=self.existing_tg_ids,
                referrer_tg_id=self.referrer_tg_id,
            )
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass


class TelethonOTPLogin:
    """
    Two-step Phone + OTP login helper supporting both persistent single-connection
    MTProto handshakes (recommended over proxies) and stateless temp_session_str fallback.
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        phone: str,
        proxy_url: Optional[str] = None,
        platform: str = "tdesktop",
        device_profile: Optional[Dict[str, str]] = None,
        session_dir: Optional[str] = "sessions",
        temp_session_str: Optional[str] = None,
        phone_code_hash: Optional[str] = None,
        warmup_delay: bool = True,
        keep_connected: bool = False,
        invite_url: Optional[str] = None,
        existing_tg_ids: Optional[set[int]] = None,
        referrer_tg_id: Optional[int] = None,
    ):
        self.api_id = int(api_id)
        self.api_hash = str(api_hash).strip()
        self.phone = str(phone).strip()
        self._raw_proxy_url = normalize_proxy_url(proxy_url) if proxy_url else None
        self.proxy = parse_telethon_proxy(self._raw_proxy_url) if self._raw_proxy_url else None
        self.platform = platform or "tdesktop"
        self.session_dir = session_dir
        self.warmup_delay = warmup_delay
        self.keep_connected = bool(keep_connected)
        self.temp_session_str = temp_session_str
        self.phone_code_hash = phone_code_hash
        self.invite_url = invite_url
        self.existing_tg_ids = set(existing_tg_ids) if existing_tg_ids else None
        self.referrer_tg_id = referrer_tg_id
        self._client: Optional["TelegramClient"] = None
        self.device_profile = (
            normalize_device_profile(device_profile, self.platform)
            or _telethon_device_kwargs(self.platform, self.phone or str(self.api_id))
        )

    def _check_deps(self) -> None:
        if not HAS_TELETHON:
            raise RuntimeError("Telethon is not installed. Run: .venv/bin/pip install -r requirements.txt")
        if self._raw_proxy_url and not HAS_PYTHON_SOCKS:
            raise RuntimeError(
                "Proxy configured for OTP login, but 'python-socks' is not installed. "
                "Run: pip install -r requirements.txt"
            )

    def _new_client(self, session_str: Optional[str] = None) -> "TelegramClient":
        sess = StringSession(session_str) if session_str else StringSession()
        return TelegramClient(
            sess,
            self.api_id,
            self.api_hash,
            proxy=self.proxy,
            timeout=20,
            connection_retries=2,
            retry_delay=1,
            flood_sleep_threshold=60,
            receive_updates=False,
            **self.device_profile,
        )

    async def close(self) -> None:
        """Cleanly disconnects and releases any persistent OTP TelegramClient."""
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def _acquire_client(self) -> Tuple["TelegramClient", bool]:
        """Returns (connected_client, should_disconnect_after_call)."""
        if self.keep_connected:
            if self._client is None:
                self._client = self._new_client(self.temp_session_str)
            try:
                if not self._client.is_connected():
                    await self._client.connect()
                return self._client, False
            except Exception:
                await self.close()
                self._client = self._new_client(self.temp_session_str)
                await self._client.connect()
                return self._client, False

        client = self._new_client(self.temp_session_str)
        await client.connect()
        return client, True

    async def send_code(self) -> Dict[str, Any]:
        """Connects with the pinned device & proxy, sends OTP, and preserves live session."""
        self._check_deps()
        client, should_close = await self._acquire_client()
        try:
            sent = await client.send_code_request(self.phone)
            self.phone_code_hash = sent.phone_code_hash
            self.temp_session_str = _export_string_session(client.session) or ""
            return {
                "phone": self.phone,
                "phone_code_hash": self.phone_code_hash,
                "temp_session_str": self.temp_session_str,
                "delivery": _describe_sent_code_delivery(sent),
                "device": dict(self.device_profile),
            }
        except Exception:
            if should_close:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            else:
                await self.close()
            raise
        finally:
            if should_close:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    async def submit_code(self, code: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """
        Submits the verification code over the live OTP connection (or temp auth_key).
        Returns ('ok', result_dict) or ('2fa_needed', {'temp_session_str': ...}).
        """
        self._check_deps()
        has_live_client = bool(self.keep_connected and self._client is not None)
        if not self.phone_code_hash or (not self.temp_session_str and not has_live_client):
            raise RuntimeError("Pending verification state lost. Please restart phone OTP login.")
        clean_code = parse_safe_otp_code(code)

        client, should_close = await self._acquire_client()
        keep_open = False
        try:
            try:
                user = await client.sign_in(
                    phone=self.phone,
                    code=clean_code,
                    phone_code_hash=self.phone_code_hash,
                )
            except (ConnectionError, OSError, EOFError):
                if should_close or not self.temp_session_str:
                    raise
                await self.close()
                self._client = self._new_client(self.temp_session_str)
                await self._client.connect()
                client = self._client
                user = await client.sign_in(
                    phone=self.phone,
                    code=clean_code,
                    phone_code_hash=self.phone_code_hash,
                )
            except SessionPasswordNeededError:
                self.temp_session_str = _export_string_session(client.session) or self.temp_session_str
                keep_open = self.keep_connected
                return "2fa_needed", {"temp_session_str": self.temp_session_str}
            except PhoneCodeInvalidError:
                keep_open = self.keep_connected
                raise

            result = await _bootstrap_and_extract_post_login(
                client,
                platform=self.platform,
                api_id=self.api_id,
                device_profile=self.device_profile,
                mtproto_proxy=self._raw_proxy_url,
                use_proxy=bool(self._raw_proxy_url),
                login_method="otp",
                user=user,
                session_dir=self.session_dir,
                warmup_delay=self.warmup_delay,
                invite_url=self.invite_url,
                existing_tg_ids=self.existing_tg_ids,
                referrer_tg_id=self.referrer_tg_id,
            )
            return "ok", result
        finally:
            if should_close:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            elif not keep_open:
                await self.close()

    async def submit_2fa(self, password: str) -> Dict[str, Any]:
        """Submits Telegram Cloud Two-Step Verification password on the active OTP session."""
        self._check_deps()
        has_live_client = bool(self.keep_connected and self._client is not None)
        if not self.temp_session_str and not has_live_client:
            raise RuntimeError("Pending 2FA session expired. Please restart phone OTP login.")
        client, should_close = await self._acquire_client()
        keep_open = False
        try:
            try:
                user = await client.sign_in(password=password)
            except (ConnectionError, OSError, EOFError):
                if should_close or not self.temp_session_str:
                    raise
                await self.close()
                self._client = self._new_client(self.temp_session_str)
                await self._client.connect()
                client = self._client
                user = await client.sign_in(password=password)
            except PasswordHashInvalidError:
                keep_open = self.keep_connected
                raise
            return await _bootstrap_and_extract_post_login(
                client,
                platform=self.platform,
                api_id=self.api_id,
                device_profile=self.device_profile,
                mtproto_proxy=self._raw_proxy_url,
                use_proxy=bool(self._raw_proxy_url),
                login_method="otp",
                user=user,
                session_dir=self.session_dir,
                warmup_delay=self.warmup_delay,
                invite_url=self.invite_url,
                existing_tg_ids=self.existing_tg_ids,
                referrer_tg_id=self.referrer_tg_id,
            )
        finally:
            if should_close:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            elif not keep_open:
                await self.close()


class TelethonSessionImporter:
    """Validates an externally generated Telethon StringSession and binds it safely."""

    @staticmethod
    async def verify_and_extract(
        api_id: int,
        api_hash: str,
        session_str: str,
        proxy_url: Optional[str] = None,
        platform: str = "tdesktop",
        device_profile: Optional[Dict[str, str]] = None,
        session_dir: Optional[str] = "sessions",
        warmup_delay: bool = True,
        invite_url: Optional[str] = None,
        existing_tg_ids: Optional[set[int]] = None,
        referrer_tg_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not HAS_TELETHON:
            raise RuntimeError("Telethon is not installed. Run: .venv/bin/pip install -r requirements.txt")
        raw_proxy = normalize_proxy_url(proxy_url) if proxy_url else None
        if raw_proxy and not HAS_PYTHON_SOCKS:
            raise RuntimeError(
                "Proxy configured for session import, but 'python-socks' is not installed. "
                "Run: pip install -r requirements.txt"
            )
        clean_sess = (session_str or "").strip()
        if not clean_sess:
            raise ValueError("Empty StringSession.")
        try:
            str_obj = StringSession(clean_sess)
            if str_obj.auth_key is None:
                raise ValueError("StringSession has no auth_key.")
        except Exception as e:
            raise ValueError(f"Invalid Telethon StringSession: {e}") from e

        chosen_device = (
            normalize_device_profile(device_profile, platform)
            or _telethon_device_kwargs(platform, clean_sess[:24])
        )
        client = TelegramClient(
            StringSession(clean_sess),
            int(api_id),
            str(api_hash).strip(),
            proxy=parse_telethon_proxy(raw_proxy) if raw_proxy else None,
            timeout=20,
            connection_retries=2,
            retry_delay=1,
            flood_sleep_threshold=60,
            receive_updates=False,
            **chosen_device,
        )
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("This Telethon StringSession is unauthorized or revoked.")
            return await _bootstrap_and_extract_post_login(
                client,
                platform=platform,
                api_id=int(api_id),
                device_profile=chosen_device,
                mtproto_proxy=raw_proxy,
                use_proxy=bool(raw_proxy),
                login_method="session_import",
                user=None,
                session_dir=session_dir,
                warmup_delay=warmup_delay,
                invite_url=invite_url,
                existing_tg_ids=existing_tg_ids,
                referrer_tg_id=referrer_tg_id,
            )
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
