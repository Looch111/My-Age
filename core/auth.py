import os
import re
import urllib.parse
from typing import Any, Dict, Optional, Tuple
from core.logger import log

try:
    from telethon import TelegramClient, functions
    from telethon.sessions import StringSession
    from telethon.errors import (
        FloodWaitError,
        PasswordHashInvalidError,
        PhoneCodeExpiredError,
        PhoneCodeInvalidError,
        SessionPasswordNeededError,
        UserAlreadyParticipantError,
    )
    HAS_TELETHON = True
except ImportError:
    HAS_TELETHON = False


def resolve_telethon_app_creds(
    config: Dict[str, Any],
    account_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """
    Resolves (api_id, api_hash) by checking:
    1. Per-account telethon config (if supplied)
    2. Global top-level config["telethon"]
    3. Any existing account entry that already defines api_id & api_hash
    """
    candidates = []
    if account_cfg:
        candidates.append(account_cfg.get("telethon") or {})
    candidates.append(config.get("telethon") or {})
    for acc in config.get("accounts", []):
        candidates.append(acc.get("telethon") or {})

    for src in candidates:
        api_id = src.get("api_id")
        api_hash = src.get("api_hash")
        if api_id and api_hash:
            try:
                return int(api_id), str(api_hash).strip()
            except (ValueError, TypeError):
                continue
    return None, None


def has_telethon_api_creds(config: Dict[str, Any]) -> bool:
    """Returns True once global/usable Telethon api_id & api_hash are configured."""
    api_id, api_hash = resolve_telethon_app_creds(config)
    return bool(api_id and api_hash)


def account_has_telethon_session(account_cfg: Dict[str, Any]) -> bool:
    """Returns True if the account already has a saved Telethon session."""
    t = account_cfg.get("telethon") or {}
    if t.get("session_str"):
        return True
    s_file = t.get("session_file")
    if s_file and (os.path.exists(s_file) or os.path.exists(f"{s_file}.session")):
        return True
    return False


def parse_telethon_proxy(proxy_url: Optional[str]) -> Optional[tuple]:
    """Converts a proxy URL string into a PySocks tuple for Telethon."""
    if not proxy_url:
        return None
    try:
        import socks
    except ImportError:
        log.warning("PySocks is not installed; Telethon will connect without proxy.")
        return None

    parsed = urllib.parse.urlparse(proxy_url.strip())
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


def _extract_init_data_from_webview_url(web_url: str) -> Optional[str]:
    """Extracts decoded tgWebAppData from a RequestWebViewRequest URL."""
    if "#tgWebAppData=" in web_url:
        fragment = web_url.split("#tgWebAppData=")[1]
        raw = fragment.split("&tgWebAppVersion=")[0]
        return urllib.parse.unquote(raw)
    if "tgWebAppData=" in web_url:
        match = re.search(r"tgWebAppData=([^&]+)", web_url)
        if match:
            return urllib.parse.unquote(match.group(1))
    return None


class TelethonAuth:
    """
    Automates extracting and refreshing Telegram WebApp `initData`
    and joining Telegram channels via the official Telegram API (Telethon).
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
    ):
        self.api_id = int(api_id) if api_id else None
        self.api_hash = str(api_hash).strip() if api_hash else None
        self.session_str = session_str
        self.session_file = session_file
        self.phone = phone
        self.proxy = parse_telethon_proxy(proxy) if isinstance(proxy, str) else proxy

    @property
    def is_configured(self) -> bool:
        has_session = bool(
            self.session_str
            or (self.session_file and (os.path.exists(self.session_file) or os.path.exists(f"{self.session_file}.session")))
        )
        return bool(HAS_TELETHON and self.api_id and self.api_hash and has_session)

    def _build_client(self) -> "TelegramClient":
        session = StringSession(self.session_str) if self.session_str else (self.session_file or "sessions/myage")
        return TelegramClient(session, self.api_id, self.api_hash, proxy=self.proxy)

    async def get_fresh_init_data(self) -> Optional[str]:
        """Connects via Telethon, opens the @MyAgeApp WebApp, and extracts raw initData."""
        if not HAS_TELETHON:
            log.warning("Telethon is not installed. Run: pip install -r requirements.txt")
            return None
        if not self.is_configured:
            return None

        log.info("Requesting fresh initData via Telegram client...")
        client = self._build_client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                log.error(f"Telethon session for {self.phone or 'account'} is not authorized.")
                return None

            bot_peer = await client.get_input_entity(self.BOT_USERNAME)
            res = await client(
                functions.messages.RequestWebViewRequest(
                    peer=bot_peer,
                    bot=bot_peer,
                    platform="android",
                    url=self.APP_URL,
                    from_bot_menu=False,
                )
            )
            init_data = _extract_init_data_from_webview_url(res.url)
            if init_data:
                log.info("Successfully fetched fresh initData via Telethon!")
                return init_data

            log.warning(f"Could not find tgWebAppData in webview response: {res.url}")
            return None
        except Exception as e:
            log.error(f"Error during Telethon RequestWebView: {e}")
            return None
        finally:
            await client.disconnect()

    async def join_channel(self, channel_link_or_username: str) -> bool:
        """Automatically joins a Telegram channel/chat using MTProto via Telethon."""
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

            log.info(f"Auto-joining Telegram channel: {slug}...")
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

            log.info(f"✅ Successfully joined Telegram channel: {slug}")
            return True
        except Exception as e:
            log.warning(f"Could not auto-join channel {slug}: {e}")
            return False
        finally:
            await client.disconnect()


class TelethonInteractiveLogin:
    """
    Stateful multi-step Telethon login session driven from the Telegram Hub chat.
    Handles phone -> OTP -> optional 2FA -> session_str + MyAge initData extraction.
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        proxy_url: Optional[str] = None,
        link_account_idx: Optional[int] = None,
    ):
        self.api_id = int(api_id)
        self.api_hash = str(api_hash).strip()
        self.proxy = parse_telethon_proxy(proxy_url) if proxy_url else None
        self.link_account_idx = link_account_idx
        self.phone: Optional[str] = None
        self.phone_code_hash: Optional[str] = None
        self.client: Optional["TelegramClient"] = None

    async def start(self, phone: str) -> Tuple[bool, str]:
        """Connects client and sends Telegram OTP login code to phone."""
        if not HAS_TELETHON:
            return False, "Telethon package is not installed on the host. Run: pip install -r requirements.txt"

        clean_phone = re.sub(r"[\s\-()]", "", phone.strip())
        if not clean_phone.startswith("+"):
            clean_phone = "+" + clean_phone

        self.phone = clean_phone
        await self.cleanup()
        self.client = TelegramClient(StringSession(), self.api_id, self.api_hash, proxy=self.proxy)
        try:
            await self.client.connect()
            sent = await self.client.send_code_request(self.phone)
            self.phone_code_hash = sent.phone_code_hash

            # Detect delivery method so we can show the right message to the user
            sent_type = type(sent.type).__name__ if sent.type else ""
            if "App" in sent_type:
                delivery = "app"
            elif "Sms" in sent_type or "SMS" in sent_type:
                delivery = "sms"
            elif "Call" in sent_type:
                delivery = "call"
            else:
                delivery = "app"

            log.info(f"send_code_request OK for {clean_phone}. delivery={delivery} (type={sent_type})")
            return True, delivery
        except FloodWaitError as e:
            await self.cleanup()
            return False, f"Telegram rate limit: wait {e.seconds}s before requesting another code."
        except Exception as e:
            await self.cleanup()
            err_msg = str(e).strip() or f"{type(e).__name__} — check API ID/Hash and network."
            return False, err_msg

    async def submit_code(self, raw_code: str) -> Tuple[str, Dict[str, Any]]:
        """
        Submits OTP digits (stripping spaces/dashes used to avoid Telegram auto-revoke).
        Returns (status, payload) where status in {'ok', 'need_2fa', 'retry', 'error'}.
        """
        if not self.client or not self.phone or not self.phone_code_hash:
            return "error", {"error": "Login session expired. Start again."}

        clean_code = re.sub(r"\D", "", raw_code)
        if not clean_code:
            return "retry", {"error": "No digits found. Send the code with spaces, e.g. <code>1 2 3 4 5</code>."}

        try:
            await self.client.sign_in(
                phone=self.phone,
                code=clean_code,
                phone_code_hash=self.phone_code_hash,
            )
            return "ok", await self._finalize_authenticated_client()
        except SessionPasswordNeededError:
            return "need_2fa", {}
        except PhoneCodeInvalidError:
            return "retry", {"error": "Invalid code. Double-check and send again (with spaces, e.g. <code>1 2 3 4 5</code>)."}
        except PhoneCodeExpiredError:
            await self.cleanup()
            return "error", {
                "error": "Telegram expired that code (never paste raw digits without spaces!). Start phone login again."
            }
        except FloodWaitError as e:
            await self.cleanup()
            return "error", {"error": f"Telegram rate limit: wait {e.seconds}s."}
        except Exception as e:
            await self.cleanup()
            return "error", {"error": str(e)}

    async def submit_2fa(self, password: str) -> Tuple[str, Dict[str, Any]]:
        """Submits 2FA cloud password and returns ('ok'|'retry'|'error', payload)."""
        if not self.client:
            return "error", {"error": "Login session expired. Start again."}

        try:
            await self.client.sign_in(password=password)
            return "ok", await self._finalize_authenticated_client()
        except PasswordHashInvalidError:
            return "retry", {"error": "Incorrect 2FA password. Try again or send /cancel."}
        except Exception as e:
            await self.cleanup()
            return "error", {"error": str(e)}

    async def _finalize_authenticated_client(self) -> Dict[str, Any]:
        """Extracts StringSession, user details, and fresh MyAge initData then disconnects."""
        try:
            me = await self.client.get_me()
            session_str = self.client.session.save()

            init_data: Optional[str] = None
            try:
                bot_peer = await self.client.get_input_entity(TelethonAuth.BOT_USERNAME)
                res = await self.client(
                    functions.messages.RequestWebViewRequest(
                        peer=bot_peer,
                        bot=bot_peer,
                        platform="android",
                        url=TelethonAuth.APP_URL,
                        from_bot_menu=False,
                    )
                )
                init_data = _extract_init_data_from_webview_url(res.url)
            except Exception as e:
                log.warning(f"Logged into Telegram, but RequestWebView failed: {e}")

            full_name = " ".join(p for p in [getattr(me, "first_name", ""), getattr(me, "last_name", "")] if p).strip()
            return {
                "phone": self.phone,
                "session_str": session_str,
                "init_data": init_data,
                "tg_id": getattr(me, "id", None),
                "tg_name": full_name or getattr(me, "username", None) or self.phone,
            }
        finally:
            await self.cleanup()

    async def cleanup(self):
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
