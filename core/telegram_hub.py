import asyncio
import html
import json
import os
import time
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from core.auth import (
    HAS_TELETHON,
    TelethonInteractiveLogin,
    account_has_telethon_session,
    has_telethon_api_creds,
    resolve_telethon_app_creds,
)
from core.logger import log


def _extract_tg_user_id_from_init_data(init_data: str) -> Optional[int]:
    """Extracts Telegram numeric user id from an initData query string if present."""
    try:
        params = urllib.parse.parse_qs(init_data)
        user_raw = params.get("user", [None])[0]
        if user_raw:
            user_obj = json.loads(user_raw)
            uid = user_obj.get("id")
            return int(uid) if uid is not None else None
    except Exception:
        pass
    return None


def _default_account_settings() -> Dict[str, Any]:
    return {
        "auto_daily": True,
        "auto_vault": True,
        "auto_spin": True,
        "auto_mystery": True,
        "auto_hunt_codes": True,
        "auto_boss": True,
        "auto_tasks": True,
        "auto_achievements": True,
        "auto_votes": True,
        "auto_story": True,
        "boss_min_charges": 10,
        "auto_tower": False,
        "tower_stake": 1000,
        "tower_target_floor": 1,
        "tower_mode": "normal",
    }


class TelegramHub:
    """
    Manages the single "living dashboard bubble" in Telegram chat.
    Handles full setup (Telethon API keys, phone/OTP/2FA login, initData onboarding,
    proxies, per-account toggles, manual runs, and live logs) inside one pinned bubble.
    """

    STATE_FILE = "sessions/hub_state.json"
    CONFIG_FILE = "config.json"

    def __init__(self, bot_token: str, allowed_chat_id: str, bot_orchestrator=None):
        self.bot_token = bot_token.strip()
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.bot_orchestrator = bot_orchestrator
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"
        self._client: Optional[httpx.AsyncClient] = None

        self.dashboard_message_id: Optional[int] = None
        self.active_view: str = "main"  # main | settings | logs | proxy | add_account | confirm_delete
        self.selected_account_idx: int = 0
        self.user_state: Optional[str] = None
        self.temp_prompt_id: Optional[int] = None

        # Pending multi-step onboarding state
        self._pending_api_id: Optional[int] = None
        self._post_telethon_action: Optional[str] = None  # None | "add_phone" | "link_account"
        self._pending_link_account_idx: Optional[int] = None
        self.pending_telethon_login: Optional[TelethonInteractiveLogin] = None

        self.is_running_cycle: bool = False
        self.daemon_paused: bool = False
        self.next_run_timestamp: Optional[float] = None
        self.account_summaries: Dict[str, Dict[str, Any]] = {}

        self._load_state()

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=35.0)
        return self._client

    async def close(self):
        if self.pending_telethon_login:
            await self.pending_telethon_login.cleanup()
            self.pending_telethon_login = None
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _load_state(self):
        if os.path.exists(self.STATE_FILE):
            try:
                with open(self.STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.dashboard_message_id = data.get("dashboard_message_id")
                    self.active_view = data.get("active_view", "main")
                    if self.active_view == "confirm_delete":
                        self.active_view = "main"
                    self.selected_account_idx = data.get("selected_account_idx", 0)
                    self.daemon_paused = data.get("daemon_paused", False)
            except Exception as e:
                log.warning(f"Could not load hub state: {e}")

    def _save_state(self):
        os.makedirs(os.path.dirname(self.STATE_FILE), exist_ok=True)
        try:
            with open(self.STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "dashboard_message_id": self.dashboard_message_id,
                        "active_view": self.active_view,
                        "selected_account_idx": self.selected_account_idx,
                        "daemon_paused": self.daemon_paused,
                    },
                    f,
                    indent=2,
                )
        except Exception as e:
            log.warning(f"Could not save hub state: {e}")

    def load_config(self) -> Dict[str, Any]:
        with open(self.CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_config(self, cfg: Dict[str, Any]):
        with open(self.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)

    def record_account_result(self, account_name: str, res: Dict[str, Any]):
        st = res.get("stats", {})
        self.account_summaries[account_name] = {
            "final_points": res.get("final_points"),
            "daily_claimed": bool(st.get("daily_claimed") or st.get("daily_reward", 0) > 0),
            "streak_day": st.get("streak_day", 1),
            "vault_claimed": st.get("vault_claimed", 0) > 0,
            "spins": st.get("spins_count", 0),
            "hunt_found": st.get("hunt_found", 0),
            "hunt_total": st.get("hunt_total", 10),
            "boss_status": st.get("boss_status", "Standby"),
        }

    def _record_session_snapshot(self, account_name: str, session_resp: Dict[str, Any]):
        u = session_resp.get("user", {})
        points = u.get("points")
        if not isinstance(points, int):
            return
        self.record_account_result(
            account_name,
            {
                "final_points": points,
                "stats": {
                    "daily_claimed": not session_resp.get("daily", {}).get("ready", True),
                    "streak_day": session_resp.get("daily", {}).get("day", 1),
                    "vault_claimed": False,
                    "spins_count": 0,
                    "hunt_found": session_resp.get("hunt", {}).get("found", 0),
                    "hunt_total": session_resp.get("hunt", {}).get("total", 10),
                    "boss_status": "Live" if (session_resp.get("boss") or {}).get("status") == "live" else "Event Ended",
                },
            },
        )

    # ───────────── Telegram API Calls ─────────────

    async def api_call(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        client = await self.get_client()
        url = f"{self.base_url}/{method}"
        try:
            resp = await client.post(url, json=payload or {})
            data = resp.json()
            if not data.get("ok"):
                log.debug(f"Telegram API {method} error: {data.get('description')}")
                return None
            return data.get("result")
        except Exception as e:
            log.warning(f"Telegram API request failed on {method}: {e}")
            return None

    async def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None):
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        await self.api_call("answerCallbackQuery", payload)

    async def delete_message(self, chat_id: str, message_id: int):
        await self.api_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def _send_prompt(self, text: str):
        """Replaces any prior temporary prompt message so the chat stays tidy."""
        if self.temp_prompt_id:
            await self.delete_message(self.allowed_chat_id, self.temp_prompt_id)
            self.temp_prompt_id = None
        prompt = await self.api_call(
            "sendMessage",
            {
                "chat_id": self.allowed_chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        if prompt:
            self.temp_prompt_id = prompt.get("message_id")

    async def _cleanup_prompt(self, chat_id: str, user_msg_id: Optional[int] = None):
        if user_msg_id:
            await self.delete_message(chat_id, user_msg_id)
        if self.temp_prompt_id:
            await self.delete_message(self.allowed_chat_id, self.temp_prompt_id)
            self.temp_prompt_id = None

    async def _reset_pending_inputs(self):
        self.user_state = None
        self._pending_api_id = None
        self._post_telethon_action = None
        self._pending_link_account_idx = None
        if self.pending_telethon_login:
            await self.pending_telethon_login.cleanup()
            self.pending_telethon_login = None

    def _get_selected_account(self, config: Dict[str, Any]) -> tuple[int, Optional[Dict[str, Any]]]:
        accounts = config.get("accounts", [])
        if not accounts:
            return 0, None
        idx = max(0, min(self.selected_account_idx, len(accounts) - 1))
        self.selected_account_idx = idx
        return idx, accounts[idx]

    # ───────────── Dashboard Renderers ─────────────

    def render_main_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        accounts = config.get("accounts", [])
        total_accs = len(accounts)
        has_api = has_telethon_api_creds(config)

        status_icon = (
            "⏸️ Paused"
            if self.daemon_paused
            else ("🔄 Running Cycle..." if self.is_running_cycle else "🟢 24/7 Active")
        )

        lines = [
            "╭────────────────────────────────────────╮",
            "│        ⚡ <b>MY AGE AUTOMATION HUB</b>         │",
            f"│  {status_icon} ({total_accs} Account{'s' if total_accs != 1 else ''})",
            "╰────────────────────────────────────────╯\n",
        ]

        if not accounts:
            lines.append("⚠️ <i>No accounts configured yet.</i>\n")
            if not has_api:
                lines.append("1️⃣ Tap <b>Setup Telethon API</b> once (from my.telegram.org).")
                lines.append("2️⃣ Tap <b>Add Account</b> to log in with phone or initData.\n")
            else:
                lines.append("Tap <b>➕ Add Account</b> below to log in via phone or paste initData.\n")
        else:
            idx, acc = self._get_selected_account(config)
            acc_name = acc.get("name", f"Account #{idx + 1}")
            safe_name = html.escape(acc_name)
            summary = self.account_summaries.get(acc_name, {})

            points = summary.get("final_points")
            points_str = f"{points:,} AGE" if isinstance(points, int) else "Waiting for run..."

            if summary:
                day = summary.get("streak_day", 1)
                streak_str = f"Day {day}/7 ({'Claimed ✅' if summary.get('daily_claimed') else 'Ready'})"
                vault_str = "Claimed ✅" if summary.get("vault_claimed") else "Accumulating..."
                codes_str = f"{summary.get('hunt_found', 0)}/{summary.get('hunt_total', 10)} Redeemed"
                spins_str = f"{summary.get('spins', 0)} completed"
                boss_str = html.escape(str(summary.get("boss_status", "Standby")))
            else:
                streak_str = "Not synced yet"
                vault_str = "Not synced yet"
                codes_str = "Not synced yet"
                spins_str = "Not synced yet"
                boss_str = "Standby"

            telethon_str = "✅ Linked (Auto-Refresh)" if account_has_telethon_session(acc) else "⚠️ Manual initData"
            proxy_str = "🌐 Proxy Active" if acc.get("proxy") else "Direct (No Proxy)"

            lines.append(f"👤 <b>{safe_name}</b>" + (f" <i>({idx + 1}/{total_accs})</i>" if total_accs > 1 else ""))
            lines.append(f"├ 💰 <b>Balance:</b> <code>{points_str}</code>")
            lines.append(f"├ 📅 <b>Daily Streak:</b> {streak_str}")
            lines.append(f"├ 🏦 <b>Vault Drip:</b> {vault_str}")
            lines.append(f"├ ⏳ <b>Hourglass Codes:</b> {codes_str}")
            lines.append(f"├ 🎰 <b>Spins:</b> {spins_str}")
            lines.append(f"├ ⚔️ <b>Boss Status:</b> {boss_str}")
            lines.append(f"├ 🔗 <b>Telethon:</b> {telethon_str}")
            lines.append(f"└ 🌐 <b>Network:</b> {proxy_str}\n")

        if not accounts:
            countdown_str = "Waiting for account"
        elif self.next_run_timestamp and not self.daemon_paused:
            diff = max(0, int(self.next_run_timestamp - time.time()))
            hours, remainder = divmod(diff, 3600)
            minutes, _ = divmod(remainder, 60)
            countdown_str = f"{hours:02d}h {minutes:02d}m"
        else:
            countdown_str = "Paused" if self.daemon_paused else "Standby"

        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        lines.append(f"⏱ <b>Next auto run:</b> <code>{countdown_str}</code>")
        lines.append(f"🔄 <b>Last synced:</b> <code>{now_str}</code>")

        keyboard: List[List[Dict[str, str]]] = []
        if accounts:
            if self.is_running_cycle:
                keyboard.append([{"text": "⏳ Cycle In Progress...", "callback_data": "noop"}])
            else:
                keyboard.append([{"text": "🔄 Run Now", "callback_data": "run_now"}])

            row2 = []
            if total_accs > 1:
                row2.append({"text": "◀ Prev", "callback_data": "acc_prev"})
                row2.append({"text": "Next ▶", "callback_data": "acc_next"})
            row2.append({"text": "⚙️ Settings", "callback_data": "view_settings"})
            keyboard.append(row2)

        # Hide "Setup Telethon API" automatically once configured
        if not has_api:
            keyboard.append([{"text": "🔑 Setup Telethon API", "callback_data": "setup_telethon_api"}])

        keyboard.append([
            {"text": "➕ Add Account", "callback_data": "view_add_account"},
            {"text": "📜 Live Logs", "callback_data": "view_logs"},
        ])

        pause_text = "▶️ Resume Daemon" if self.daemon_paused else "⏸️ Pause Daemon"
        keyboard.append([
            {"text": pause_text, "callback_data": "toggle_pause"},
            {"text": "🔄 Refresh", "callback_data": "refresh_dashboard"},
        ])

        return "\n".join(lines), keyboard

    def render_add_account_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        has_api = has_telethon_api_creds(config)
        lines = [
            "╭────────────────────────────────────────╮",
            "│          ➕ <b>ADD ACCOUNT</b>               │",
            "╰────────────────────────────────────────╯\n",
            "Choose how to connect an account:\n",
            "• <b>📱 Login via Phone (Telethon)</b>\n"
            "  <i>Logs in via OTP inside chat, auto-extracts initData, auto-refreshes tokens every 24h, and auto-joins channels.</i>\n",
            "• <b>📋 Paste initData Manually</b>\n"
            "  <i>Quick manual import if you copied tgWebAppData yourself.</i>\n",
        ]
        if not has_api:
            lines.append("<i>ℹ️ Phone login will ask for your Telethon API ID & Hash once (and save them globally).</i>")

        keyboard = [
            [{"text": "📱 Login via Phone (Recommended)", "callback_data": "add_acc_phone"}],
            [{"text": "📋 Paste initData Manually", "callback_data": "add_acc_init"}],
            [{"text": "◀ Back to Hub", "callback_data": "view_main"}],
        ]
        return "\n".join(lines), keyboard

    def render_settings_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        s = acc.get("settings", {})
        linked = account_has_telethon_session(acc)

        lines = [
            "╭────────────────────────────────────────╮",
            "│        ⚙️ <b>AUTOMATION SETTINGS</b>          │",
            f"│  👤 {acc_name}",
            "╰────────────────────────────────────────╯\n",
            f"<b>Telethon Auto-Refresh:</b> {'✅ Linked' if linked else '⚠️ Not linked yet'}\n",
            "Tap any option below to toggle it on/off:\n",
        ]

        def icon(val: bool) -> str:
            return "✅ ON" if val else "❌ OFF"

        proxy_val = acc.get("proxy")
        proxy_label = f"🌐 Proxy: {proxy_val[:28] + '...' if proxy_val and len(proxy_val) > 28 else proxy_val or 'None'}"

        keyboard = [
            [
                {"text": f"Daily Streak: {icon(s.get('auto_daily', True))}", "callback_data": "tog:auto_daily"},
                {"text": f"Vault Drip: {icon(s.get('auto_vault', True))}", "callback_data": "tog:auto_vault"},
            ],
            [
                {"text": f"Hourglass Hunt: {icon(s.get('auto_hunt_codes', True))}", "callback_data": "tog:auto_hunt_codes"},
                {"text": f"Spins Wheel: {icon(s.get('auto_spin', True))}", "callback_data": "tog:auto_spin"},
            ],
            [
                {"text": f"Quests & Tasks: {icon(s.get('auto_tasks', True))}", "callback_data": "tog:auto_tasks"},
                {"text": f"Achievements: {icon(s.get('auto_achievements', True))}", "callback_data": "tog:auto_achievements"},
            ],
            [
                {"text": f"Time Tower: {icon(s.get('auto_tower', False))}", "callback_data": "tog:auto_tower"},
                {"text": f"Boss Raids: {icon(s.get('auto_boss', True))}", "callback_data": "tog:auto_boss"},
            ],
            [{"text": proxy_label, "callback_data": "view_proxy"}],
        ]

        # Hide Link Telethon automatically once this account is already linked
        if not linked:
            keyboard.append([{"text": "🔗 Link Telethon (Phone Login)", "callback_data": "link_telethon"}])

        keyboard.append([
            {"text": "🗑️ Remove Account", "callback_data": "view_confirm_delete"},
            {"text": "◀ Back to Hub", "callback_data": "view_main"},
        ])

        return "\n".join(lines), keyboard

    def render_proxy_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        proxy = acc.get("proxy")

        lines = [
            "╭────────────────────────────────────────╮",
            "│         🌐 <b>PROXY MANAGEMENT</b>              │",
            f"│  👤 {acc_name}",
            "╰────────────────────────────────────────╯\n",
        ]
        if proxy:
            lines.append(f"<b>Current Proxy:</b>\n<code>{html.escape(str(proxy))}</code>\n")
            lines.append("<i>Tap 'Set New Proxy' to change or 'Remove Proxy' to disable.</i>")
        else:
            lines.append("<b>Proxy:</b> <i>None configured</i>\n")
            lines.append(
                "Route this account's API &amp; Telethon traffic through a proxy.\n"
                "Supported formats:\n"
                "  • <code>socks5://user:pass@host:port</code>\n"
                "  • <code>socks5://host:port</code>\n"
                "  • <code>http://user:pass@host:port</code>\n"
            )

        keyboard = [[{"text": "✏️ Set / Change Proxy", "callback_data": "proxy_set"}]]
        if proxy:
            keyboard.append([{"text": "🗑️ Remove Proxy", "callback_data": "proxy_remove"}])
        keyboard.append([{"text": "◀ Back to Settings", "callback_data": "view_settings"}])
        return "\n".join(lines), keyboard

    def render_confirm_delete_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        lines = [
            "⚠️ <b>Remove Account?</b>\n",
            f"Are you sure you want to remove <b>{acc_name}</b> from <code>config.json</code>?",
        ]
        keyboard = [
            [
                {"text": "✅ Yes, Remove", "callback_data": "confirm_delete_yes"},
                {"text": "◀ Cancel", "callback_data": "view_settings"},
            ]
        ]
        return "\n".join(lines), keyboard

    def render_logs_view(self) -> tuple[str, List[List[Dict[str, str]]]]:
        log_file = "logs/myage.log"
        lines = [
            "╭────────────────────────────────────────╮",
            "│          📜 <b>RECENT ACTIVITY LOGS</b>         │",
            "╰────────────────────────────────────────╯\n",
        ]

        if os.path.exists(log_file):
            with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                all_lines = f.readlines()
                recent = all_lines[-8:] if len(all_lines) >= 8 else all_lines
                if recent:
                    clean_recent = []
                    for l in recent:
                        text = l.strip()
                        if "]: " in text:
                            parts = text.split("]: ")
                            entry = f"• {parts[-1]}" if len(parts) > 1 else f"• {text}"
                        else:
                            entry = f"• {text[:80]}"
                        clean_recent.append(html.escape(entry))
                    lines.append("<code>" + "\n".join(clean_recent) + "</code>\n")
                else:
                    lines.append("<i>No logs recorded yet.</i>\n")
        else:
            lines.append("<i>No logs recorded yet.</i>\n")

        keyboard = [
            [
                {"text": "🔄 Refresh Logs", "callback_data": "view_logs"},
                {"text": "◀ Back to Hub", "callback_data": "view_main"},
            ]
        ]
        return "\n".join(lines), keyboard

    # ───────────── Bubble Update & Pin Engine ─────────────

    async def update_dashboard(self, force_new: bool = False):
        """Updates the existing dashboard message in-place, or creates and pins a new one."""
        cfg = self.load_config()

        if self.active_view == "settings":
            text, keyboard = self.render_settings_view(cfg)
        elif self.active_view == "logs":
            text, keyboard = self.render_logs_view()
        elif self.active_view == "proxy":
            text, keyboard = self.render_proxy_view(cfg)
        elif self.active_view == "add_account":
            text, keyboard = self.render_add_account_view(cfg)
        elif self.active_view == "confirm_delete":
            text, keyboard = self.render_confirm_delete_view(cfg)
        else:
            text, keyboard = self.render_main_view(cfg)

        payload: Dict[str, Any] = {
            "chat_id": self.allowed_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": keyboard},
        }

        if self.dashboard_message_id and not force_new:
            payload["message_id"] = self.dashboard_message_id
            result = await self.api_call("editMessageText", payload)
            if result:
                return

        payload.pop("message_id", None)
        res = await self.api_call("sendMessage", payload)
        if res:
            self.dashboard_message_id = res.get("message_id")
            self._save_state()
            await self.api_call(
                "pinChatMessage",
                {
                    "chat_id": self.allowed_chat_id,
                    "message_id": self.dashboard_message_id,
                    "disable_notification": True,
                },
            )

    # ───────────── Onboarding Helpers ─────────────

    async def _begin_telethon_api_setup(self, post_action: Optional[str] = None, link_idx: Optional[int] = None):
        self._post_telethon_action = post_action
        self._pending_link_account_idx = link_idx
        self.user_state = "waiting_telethon_api_id"
        await self._send_prompt(
            "🔑 <b>Setup Telethon API (One-Time)</b>\n\n"
            "Get your app keys from <a href='https://my.telegram.org'>my.telegram.org</a> → <i>API development tools</i>.\n\n"
            "Step 1/2: Send your numeric <b>API ID</b> (e.g. <code>12345678</code>):\n\n"
            "<i>(Send /cancel to abort)</i>"
        )

    async def _begin_phone_login(self, link_idx: Optional[int] = None):
        if not HAS_TELETHON:
            await self._send_prompt(
                "❌ <b>Telethon is not installed on this host.</b>\n"
                "Run <code>pip install -r requirements.txt</code> and restart the daemon."
            )
            return

        cfg = self.load_config()
        if not has_telethon_api_creds(cfg):
            post_action = "link_account" if link_idx is not None else "add_phone"
            await self._begin_telethon_api_setup(post_action=post_action, link_idx=link_idx)
            return

        self._pending_link_account_idx = link_idx
        self.user_state = "waiting_telethon_phone"
        title = "🔗 <b>Link Telethon to Account</b>" if link_idx is not None else "📱 <b>Add Account via Phone</b>"
        await self._send_prompt(
            f"{title}\n\n"
            "Send your Telegram phone number in international format\n"
            "(e.g. <code>+2348012345678</code>):\n\n"
            "<i>(Send /cancel to abort)</i>"
        )

    async def _upsert_account_and_save(
        self,
        name: str,
        init_data: str,
        telethon_data: Optional[Dict[str, Any]] = None,
        link_idx: Optional[int] = None,
    ) -> int:
        cfg = self.load_config()
        accounts = cfg.setdefault("accounts", [])
        target_uid = _extract_tg_user_id_from_init_data(init_data) if init_data else None
        if not target_uid and telethon_data:
            target_uid = telethon_data.get("tg_id")

        matched_idx = link_idx
        if matched_idx is None and target_uid is not None:
            for i, existing in enumerate(accounts):
                existing_uid = _extract_tg_user_id_from_init_data(existing.get("init_data", ""))
                if existing_uid == target_uid:
                    matched_idx = i
                    break

        if matched_idx is not None and 0 <= matched_idx < len(accounts):
            acc = accounts[matched_idx]
            if init_data:
                acc["init_data"] = init_data
            if telethon_data:
                t_block = acc.setdefault("telethon", {})
                t_block["phone"] = telethon_data["phone"]
                t_block["session_str"] = telethon_data["session_str"]
            self.save_config(cfg)
            return matched_idx

        # Pick a stable user-agent derived from this account's init_data and persist it
        # so the fingerprint never changes across daemon restarts.
        from core.client import MyAgeClient
        pinned_agent = MyAgeClient._deterministic_agent(init_data or name)

        new_acc: Dict[str, Any] = {
            "name": name,
            "enabled": True,
            "init_data": init_data,
            "platform": "tdesktop",
            "user_agent": pinned_agent,
            "proxy": None,
            "telethon": (
                {
                    "phone": telethon_data["phone"],
                    "session_str": telethon_data["session_str"],
                }
                if telethon_data
                else {"phone": None, "session_str": None}
            ),
            "settings": _default_account_settings(),
        }
        accounts.append(new_acc)
        self.save_config(cfg)
        return len(accounts) - 1

    async def _finish_telethon_login(self, payload: Dict[str, Any], chat_id: str, msg_id: int):
        session_str = payload.get("session_str")
        phone = payload.get("phone")
        init_data = payload.get("init_data") or ""
        tg_name = payload.get("tg_name") or phone or "Account"
        link_idx = self._pending_link_account_idx

        final_name = tg_name
        if init_data:
            from core.api import MyAgeAPI
            from core.client import MyAgeClient

            proxy_url = None
            if link_idx is not None:
                accs = self.load_config().get("accounts", [])
                if 0 <= link_idx < len(accs):
                    proxy_url = accs[link_idx].get("proxy")

            test_client = MyAgeClient(init_data=init_data, proxy=proxy_url)
            try:
                s_resp = await MyAgeAPI(test_client).get_session()
                u = s_resp.get("user", {})
                final_name = u.get("name") or tg_name
                self._record_session_snapshot(final_name, s_resp)
            except Exception as e:
                log.warning(f"MyAge session check after phone login failed: {e}")
            finally:
                await test_client.close()

        saved_idx = await self._upsert_account_and_save(
            name=final_name,
            init_data=init_data,
            telethon_data={
                "phone": phone,
                "session_str": session_str,
                "tg_id": payload.get("tg_id"),
            },
            link_idx=link_idx,
        )

        await self._cleanup_prompt(chat_id, msg_id)
        await self._reset_pending_inputs()
        self.selected_account_idx = saved_idx
        self.active_view = "settings" if link_idx is not None else "main"
        self._save_state()
        await self.update_dashboard()

    # ───────────── Polling & Callback Router ─────────────

    async def handle_callback_query(self, cb: Dict[str, Any]):
        cb_id = cb.get("id")
        data = cb.get("data", "")
        chat_id = str(cb.get("message", {}).get("chat", {}).get("id"))

        if chat_id != self.allowed_chat_id:
            await self.answer_callback_query(cb_id, "Unauthorized access.")
            return

        log.info(f"[Telegram Hub] Action received: {data}")

        if data == "noop":
            await self.answer_callback_query(cb_id)
            return

        elif data == "run_now":
            if self.is_running_cycle:
                await self.answer_callback_query(cb_id, "A cycle is already in progress!")
                return
            await self.answer_callback_query(cb_id, "🚀 Starting automation cycle...")
            self.is_running_cycle = True
            await self.update_dashboard()
            if self.bot_orchestrator:
                asyncio.create_task(self._trigger_run())

        elif data in ("view_main", "view_settings", "view_logs", "view_proxy", "view_add_account", "view_confirm_delete"):
            view_map = {
                "view_main": "main",
                "view_settings": "settings",
                "view_logs": "logs",
                "view_proxy": "proxy",
                "view_add_account": "add_account",
                "view_confirm_delete": "confirm_delete",
            }
            self.active_view = view_map[data]
            self._save_state()
            await self.answer_callback_query(cb_id)
            await self.update_dashboard()

        elif data == "refresh_dashboard":
            await self.answer_callback_query(cb_id, "Refreshed!")
            await self.update_dashboard()

        elif data == "toggle_pause":
            self.daemon_paused = not self.daemon_paused
            self._save_state()
            msg = "Daemon Paused" if self.daemon_paused else "Daemon Resumed"
            await self.answer_callback_query(cb_id, msg)
            await self.update_dashboard()

        elif data.startswith("tog:"):
            key = data.split("tog:")[1]
            cfg = self.load_config()
            idx, acc = self._get_selected_account(cfg)
            if acc:
                settings = acc.setdefault("settings", {})
                current_val = settings.get(key, True if key != "auto_tower" else False)
                settings[key] = not current_val
                self.save_config(cfg)
                await self.answer_callback_query(cb_id, f"Toggled {key}!")
                await self.update_dashboard()

        elif data in ("acc_next", "acc_prev"):
            cfg = self.load_config()
            accs = cfg.get("accounts", [])
            if accs:
                step = 1 if data == "acc_next" else -1
                self.selected_account_idx = (self.selected_account_idx + step) % len(accs)
                self._save_state()
                await self.answer_callback_query(cb_id)
                await self.update_dashboard()

        elif data == "confirm_delete_yes":
            cfg = self.load_config()
            accs = cfg.get("accounts", [])
            idx, acc = self._get_selected_account(cfg)
            if acc:
                removed = accs.pop(idx)
                self.account_summaries.pop(removed.get("name", ""), None)
                self.save_config(cfg)
                self.selected_account_idx = max(0, min(idx, len(accs) - 1)) if accs else 0
            self.active_view = "main"
            self._save_state()
            await self.answer_callback_query(cb_id, "Account removed.")
            await self.update_dashboard()

        elif data == "proxy_remove":
            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                acc["proxy"] = None
                self.save_config(cfg)
            await self.answer_callback_query(cb_id, "Proxy removed.")
            await self.update_dashboard()

        elif data == "proxy_set":
            self.user_state = "waiting_for_proxy"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "🌐 <b>Set Proxy</b>\n\n"
                "Send your proxy in one of these formats:\n"
                "<code>socks5://user:pass@host:port</code>\n"
                "<code>socks5://host:port</code>\n"
                "<code>http://user:pass@host:port</code>\n\n"
                "<i>(Send /cancel to abort)</i>"
            )

        elif data == "setup_telethon_api":
            await self.answer_callback_query(cb_id)
            await self._begin_telethon_api_setup()

        elif data == "link_telethon":
            cfg = self.load_config()
            idx, _ = self._get_selected_account(cfg)
            await self.answer_callback_query(cb_id)
            await self._begin_phone_login(link_idx=idx)

        elif data == "add_acc_phone":
            await self.answer_callback_query(cb_id)
            await self._begin_phone_login(link_idx=None)

        elif data in ("add_acc_init", "add_account"):
            self.user_state = "waiting_for_init_data"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "📋 <b>Add Account via initData</b>\n\n"
                "Paste your <code>initData</code> string (starting with <code>query_id=...</code> or <code>user=...</code>) "
                "or the WebApp URL below:\n\n"
                "<i>(Send /cancel to abort)</i>"
            )

    async def handle_message(self, msg: Dict[str, Any]):
        chat_id = str(msg.get("chat", {}).get("id"))
        text = msg.get("text", "").strip()
        msg_id = msg.get("message_id")

        if chat_id != self.allowed_chat_id or not text:
            return

        # Commands
        if text.startswith("/start") or text.startswith("/hub") or text.startswith("/dashboard"):
            await self._reset_pending_inputs()
            await self._cleanup_prompt(chat_id, msg_id)
            self.active_view = "main"
            await self.update_dashboard(force_new=True)
            return

        if text == "/cancel":
            await self._reset_pending_inputs()
            await self._cleanup_prompt(chat_id, msg_id)
            await self.update_dashboard()
            return

        # Step 1: Telethon API ID
        if self.user_state == "waiting_telethon_api_id":
            await self.delete_message(chat_id, msg_id)
            if not text.isdigit():
                await self._send_prompt(
                    "❌ <b>API ID must be numbers only</b> (from my.telegram.org).\n"
                    "Try again, or send /cancel:"
                )
                return
            self._pending_api_id = int(text)
            self.user_state = "waiting_telethon_api_hash"
            await self._send_prompt(
                "🔑 <b>Setup Telethon API (Step 2/2)</b>\n\n"
                "Now send your <b>API Hash</b> (32-character string from my.telegram.org):\n\n"
                "<i>(Send /cancel to abort)</i>"
            )
            return

        # Step 2: Telethon API Hash
        if self.user_state == "waiting_telethon_api_hash":
            await self.delete_message(chat_id, msg_id)
            clean_hash = text.strip()
            if len(clean_hash) < 16 or " " in clean_hash:
                await self._send_prompt(
                    "❌ <b>Invalid API Hash.</b> Copy the exact hex string from my.telegram.org, or send /cancel:"
                )
                return

            cfg = self.load_config()
            cfg["telethon"] = {"api_id": self._pending_api_id, "api_hash": clean_hash}
            self.save_config(cfg)

            post_action = self._post_telethon_action
            link_idx = self._pending_link_account_idx
            self._pending_api_id = None
            self._post_telethon_action = None

            if post_action in ("add_phone", "link_account"):
                await self._begin_phone_login(link_idx=link_idx)
            else:
                await self._cleanup_prompt(chat_id)
                await self._reset_pending_inputs()
                self.active_view = "main"
                await self.update_dashboard()
            return

        # Phone Login Step 1: Phone Number -> Send OTP
        if self.user_state == "waiting_telethon_phone":
            await self.delete_message(chat_id, msg_id)
            cfg = self.load_config()
            api_id, api_hash = resolve_telethon_app_creds(cfg)
            if not api_id or not api_hash:
                await self._begin_telethon_api_setup(
                    post_action="link_account" if self._pending_link_account_idx is not None else "add_phone",
                    link_idx=self._pending_link_account_idx,
                )
                return

            proxy_url = None
            if self._pending_link_account_idx is not None:
                accs = cfg.get("accounts", [])
                if 0 <= self._pending_link_account_idx < len(accs):
                    proxy_url = accs[self._pending_link_account_idx].get("proxy")

            await self._send_prompt("⏳ <i>Sending login code via Telegram...</i>")
            login = TelethonInteractiveLogin(
                api_id=api_id,
                api_hash=api_hash,
                proxy_url=proxy_url,
                link_account_idx=self._pending_link_account_idx,
            )
            ok, info = await login.start(text)
            if not ok:
                # Reset state so user isn't stuck in a dead input loop
                self.user_state = "waiting_telethon_phone"
                err_text = html.escape(info) if info else "Unknown error — check your API ID/Hash and try again."
                await self._send_prompt(
                    f"❌ <b>Could not send login code:</b>\n<code>{err_text}</code>\n\n"
                    "Common causes:\n"
                    "• Wrong API ID or API Hash (re-check at my.telegram.org)\n"
                    "• Telethon not installed — run <code>pip install -r requirements.txt</code>\n"
                    "• Phone number format wrong — use <code>+COUNTRYCODE...</code>\n\n"
                    "Send your phone number again or /cancel:"
                )
                return

            self.pending_telethon_login = login
            self.user_state = "waiting_telethon_code"
            await self._send_prompt(
                "🔐 <b>Enter Telegram Login Code</b>\n\n"
                "Check your Telegram app / SMS for the 5-digit code.\n\n"
                "⚠️ <b>IMPORTANT:</b> Type it <b>WITH SPACES</b> (e.g. <code>1 2 3 4 5</code>) — "
                "Telegram immediately kills codes pasted verbatim as plain digits!\n\n"
                "<i>(Your message will be auto-deleted immediately. Send /cancel to abort)</i>"
            )
            return

        # Phone Login Step 2: OTP Code
        if self.user_state == "waiting_telethon_code":
            await self.delete_message(chat_id, msg_id)
            if not self.pending_telethon_login:
                await self._reset_pending_inputs()
                await self._send_prompt("❌ Login session expired. Start again from the Hub.")
                return

            status, payload = await self.pending_telethon_login.submit_code(text)
            if status == "need_2fa":
                self.user_state = "waiting_telethon_2fa"
                await self._send_prompt(
                    "🛡️ <b>Two-Step Verification Enabled</b>\n\n"
                    "Send your Telegram <b>2FA Cloud Password</b> below:\n"
                    "<i>(Auto-deleted right after login. Send /cancel to abort)</i>"
                )
            elif status == "retry":
                await self._send_prompt(f"⚠️ {payload.get('error', 'Try again:')}")
            elif status == "error":
                err = html.escape(str(payload.get("error", "Unknown error")))
                await self._reset_pending_inputs()
                await self._send_prompt(f"❌ <b>Login Failed:</b> {err}\n\nTap <b>Add Account</b> on the Hub to retry.")
            elif status == "ok":
                await self._finish_telethon_login(payload, chat_id, 0)
            return

        # Phone Login Step 3: 2FA Password
        if self.user_state == "waiting_telethon_2fa":
            await self.delete_message(chat_id, msg_id)
            if not self.pending_telethon_login:
                await self._reset_pending_inputs()
                await self._send_prompt("❌ Login session expired. Start again from the Hub.")
                return

            status, payload = await self.pending_telethon_login.submit_2fa(text)
            if status == "retry":
                await self._send_prompt(f"⚠️ {html.escape(payload.get('error', 'Incorrect password. Try again:'))}")
            elif status == "error":
                err = html.escape(str(payload.get("error", "Unknown error")))
                await self._reset_pending_inputs()
                await self._send_prompt(f"❌ <b>2FA Login Failed:</b> {err}")
            elif status == "ok":
                await self._finish_telethon_login(payload, chat_id, 0)
            return

        # Handle Proxy Input
        if self.user_state == "waiting_for_proxy":
            proxy_input = text.strip()
            parsed = urllib.parse.urlparse(proxy_input)
            if parsed.scheme.lower() not in ("socks5", "socks5h", "socks4", "http", "https") or not parsed.hostname or not parsed.port:
                await self.delete_message(chat_id, msg_id)
                await self._send_prompt(
                    "❌ <b>Invalid proxy format.</b>\n"
                    "Use <code>socks5://user:pass@host:port</code> or <code>http://host:port</code>\n"
                    "<i>(Send /cancel to abort)</i>"
                )
                return

            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                acc["proxy"] = proxy_input
                self.save_config(cfg)
            await self._cleanup_prompt(chat_id, msg_id)
            self.user_state = None
            self.active_view = "proxy"
            await self.update_dashboard()
            return

        # Handle Manual initData Onboarding
        if self.user_state == "waiting_for_init_data":
            clean_init = text
            if "#tgWebAppData=" in text:
                clean_init = text.split("#tgWebAppData=")[1].split("&tgWebAppVersion=")[0]
                clean_init = urllib.parse.unquote(clean_init)
            elif "tgWebAppData=" in text:
                clean_init = text.split("tgWebAppData=")[1].split("&")[0]
                clean_init = urllib.parse.unquote(clean_init)

            from core.api import MyAgeAPI
            from core.client import MyAgeClient

            test_client = MyAgeClient(init_data=clean_init)
            try:
                s_resp = await MyAgeAPI(test_client).get_session()
                u = s_resp.get("user", {})
                new_name = u.get("name") or f"Account #{u.get('id', 'New')}"
                self._record_session_snapshot(new_name, s_resp)

                saved_idx = await self._upsert_account_and_save(name=new_name, init_data=clean_init)
                await self._cleanup_prompt(chat_id, msg_id)
                self.user_state = None
                self.selected_account_idx = saved_idx
                self.active_view = "main"
                self._save_state()
                await self.update_dashboard()
            except Exception as e:
                await self.delete_message(chat_id, msg_id)
                await self._send_prompt(
                    f"❌ <b>Invalid Credentials:</b> {html.escape(str(e))}\n"
                    "Please check your initData and send again, or /cancel."
                )
            finally:
                await test_client.close()

    async def _trigger_run(self):
        try:
            if self.bot_orchestrator:
                cfg = self.load_config()
                _, acc = self._get_selected_account(cfg)
                if acc:
                    from bot import AccountWorker

                    worker = AccountWorker(acc, full_config=cfg, config_file=self.CONFIG_FILE)
                    res = await worker.run_cycle()
                    await worker.close()
                    if res.get("success"):
                        self.record_account_result(acc.get("name", "Account"), res)
        except Exception as e:
            log.error(f"Error during manual run trigger: {e}")
        finally:
            self.is_running_cycle = False
            await self.update_dashboard()

    # ───────────── Background Poller ─────────────

    async def run_polling(self):
        """Long-polling loop for Telegram updates."""
        log.info("📡 Telegram Hub polling engine started...")
        offset = 0
        await self.update_dashboard()

        while True:
            try:
                client = await self.get_client()
                resp = await client.get(
                    f"{self.base_url}/getUpdates",
                    params={"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                    timeout=35.0,
                )
                data = resp.json()
                if data.get("ok"):
                    for update in data.get("result", []):
                        offset = update.get("update_id", 0) + 1
                        if "callback_query" in update:
                            await self.handle_callback_query(update["callback_query"])
                        elif "message" in update:
                            await self.handle_message(update["message"])
            except asyncio.CancelledError:
                log.info("Telegram Hub polling shutting down...")
                break
            except Exception as e:
                log.debug(f"Poller tick exception (reconnecting): {e}")
                await asyncio.sleep(2)
