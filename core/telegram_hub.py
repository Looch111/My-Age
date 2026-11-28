import asyncio
import html
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from core.auth import (
    TelethonQRLogin,
    render_qr_png_bytes,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
)
from core.logger import log
from core.utils import (
    append_proxies_to_pool,
    atomic_write_json,
    extract_init_data_from_url,
    extract_tg_user_id,
    init_data_age_seconds,
    load_proxy_pool,
    normalize_proxy_url,
    pick_unused_proxy,
    set_cooldown,
    upsert_account_record,
)


class TelegramHub:
    """
    Manages the single "living dashboard bubble" in Telegram chat (no pinning, edits in-place).
    Handles initData onboarding/refresh, proxies & pool management, per-account toggles,
    manual runs, and live logs inside one bubble.
    """

    STATE_FILE = "sessions/hub_state.json"
    CONFIG_FILE = "config.json"

    def __init__(self, bot_token: str, allowed_chat_id: str, bot_orchestrator=None):
        self.bot_token = bot_token.strip()
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.bot_orchestrator = bot_orchestrator
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"
        self._client: Optional[httpx.AsyncClient] = None
        self._dashboard_lock = asyncio.Lock()

        self.dashboard_message_id: Optional[int] = None
        self.active_view: str = "main"  # main | settings | logs | proxy | confirm_delete
        self.selected_account_idx: int = 0
        self.user_state: Optional[str] = None
        self.temp_prompt_id: Optional[int] = None

        self.is_running_cycle: bool = False
        self.daemon_paused: bool = False
        self.is_in_quiet_hours: bool = False
        self.next_run_timestamp: Optional[float] = None
        self.account_summaries: Dict[str, Dict[str, Any]] = {}
        self._qr_task: Optional[asyncio.Task] = None
        self._qr_msg_id: Optional[int] = None
        self._qr_2fa_future: Optional[asyncio.Future] = None

        self._load_state()

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=35.0)
        return self._client

    async def close(self):
        await self._cancel_active_qr()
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
                    if self.active_view not in ("main", "settings", "logs", "proxy"):
                        self.active_view = "main"
                    self.selected_account_idx = data.get("selected_account_idx", 0)
                    self.daemon_paused = data.get("daemon_paused", False)
            except Exception as e:
                log.warning(f"Could not load hub state: {e}")

    def _save_state(self):
        try:
            atomic_write_json(
                self.STATE_FILE,
                {
                    "dashboard_message_id": self.dashboard_message_id,
                    "active_view": self.active_view,
                    "selected_account_idx": self.selected_account_idx,
                    "daemon_paused": self.daemon_paused,
                },
            )
        except Exception as e:
            log.warning(f"Could not save hub state: {e}")

    def load_config(self) -> Dict[str, Any]:
        if not os.path.exists(self.CONFIG_FILE):
            return {
                "accounts": [],
                "intervals": {
                    "routine_check_interval_seconds": 14400,
                    "vault_boss_check_interval_seconds": 1800,
                },
            }
        with open(self.CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_config(self, cfg: Dict[str, Any]):
        atomic_write_json(self.CONFIG_FILE, cfg)

    def record_account_result(self, account_name: str, res: Dict[str, Any]):
        if res.get("success"):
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
                "last_error": None,
            }
        else:
            prev = dict(self.account_summaries.get(account_name) or {})
            err = str(res.get("error") or "Cycle failed").strip()
            prev["last_error"] = err[:140] + ("..." if len(err) > 140 else "")
            self.account_summaries[account_name] = prev

    def _record_session_snapshot(self, account_name: str, session_resp: Dict[str, Any]):
        u = session_resp.get("user", {})
        points = u.get("points")
        if not isinstance(points, int):
            return
        self.record_account_result(
            account_name,
            {
                "success": True,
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

    async def _api_request(
        self, method: str, payload: Optional[Dict[str, Any]] = None
    ) -> tuple[bool, Any, str]:
        """Executes a Bot API POST and returns (ok, result, error_description)."""
        client = await self.get_client()
        url = f"{self.base_url}/{method}"
        try:
            resp = await client.post(url, json=payload or {})
            data = resp.json()
            if not data.get("ok"):
                desc = str(data.get("description") or f"HTTP {resp.status_code}")
                desc_l = desc.lower()
                if "message is not modified" in desc_l:
                    pass
                elif method in ("editMessageText", "deleteMessage") and any(
                    tok in desc_l for tok in ("not found", "message_id_invalid", "can't be edited")
                ):
                    log.debug(f"Telegram API {method} stale message cleanup: {desc}")
                else:
                    log.warning(f"Telegram API {method} error: {desc}")
                return False, None, desc
            return True, data.get("result"), ""
        except Exception as e:
            err = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            log.warning(f"Telegram API request failed on {method}: {err}")
            return False, None, err

    async def api_call(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        ok, result, _ = await self._api_request(method, payload)
        return result if ok else None

    async def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None):
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        await self.api_call("answerCallbackQuery", payload)

    async def delete_message(self, chat_id: str, message_id: int):
        await self.api_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def send_photo(
        self,
        photo_bytes: bytes,
        caption: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        client = await self.get_client()
        data: Dict[str, Any] = {
            "chat_id": self.allowed_chat_id,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        try:
            resp = await client.post(
                f"{self.base_url}/sendPhoto",
                data=data,
                files={"photo": ("qr.png", photo_bytes, "image/png")},
            )
            parsed = resp.json()
            if parsed.get("ok"):
                return parsed.get("result")
            log.warning(f"Telegram API sendPhoto error: {parsed.get('description')}")
        except Exception as e:
            log.warning(f"Telegram API sendPhoto failed: {e}")
        return None

    async def edit_photo_media(
        self,
        message_id: int,
        photo_bytes: bytes,
        caption: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> bool:
        client = await self.get_client()
        media_obj = {
            "type": "photo",
            "media": "attach://qr",
            "caption": caption,
            "parse_mode": "HTML",
        }
        data: Dict[str, Any] = {
            "chat_id": self.allowed_chat_id,
            "message_id": str(message_id),
            "media": json.dumps(media_obj),
        }
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        try:
            resp = await client.post(
                f"{self.base_url}/editMessageMedia",
                data=data,
                files={"qr": ("qr.png", photo_bytes, "image/png")},
            )
            parsed = resp.json()
            if parsed.get("ok"):
                return True
            desc = str(parsed.get("description") or "")
            if "message is not modified" not in desc.lower():
                log.debug(f"Telegram API editMessageMedia note: {desc}")
        except Exception as e:
            log.debug(f"Telegram API editMessageMedia failed: {e}")
        return False

    async def _cancel_active_qr(self):
        if self._qr_2fa_future and not self._qr_2fa_future.done():
            self._qr_2fa_future.cancel()
        self._qr_2fa_future = None
        if self._qr_task and not self._qr_task.done():
            self._qr_task.cancel()
            try:
                await self._qr_task
            except (asyncio.CancelledError, Exception):
                pass
        self._qr_task = None
        if self._qr_msg_id:
            await self.delete_message(self.allowed_chat_id, self._qr_msg_id)
            self._qr_msg_id = None

    async def _send_prompt(self, text: str, reply_markup: Optional[Dict[str, Any]] = None):
        """Replaces any prior temporary prompt message so the chat stays tidy."""
        if self.temp_prompt_id:
            await self.delete_message(self.allowed_chat_id, self.temp_prompt_id)
            self.temp_prompt_id = None
        payload: Dict[str, Any] = {
            "chat_id": self.allowed_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        prompt = await self.api_call("sendMessage", payload)
        if prompt:
            self.temp_prompt_id = prompt.get("message_id")

    async def _cleanup_prompt(self, chat_id: str, user_msg_id: Optional[int] = None):
        if user_msg_id:
            await self.delete_message(chat_id, user_msg_id)
        if self.temp_prompt_id:
            await self.delete_message(self.allowed_chat_id, self.temp_prompt_id)
            self.temp_prompt_id = None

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

        status_icon = (
            "⏸️ Paused"
            if self.daemon_paused
            else (
                "🔄 Running Cycle..."
                if self.is_running_cycle
                else ("😴 Quiet Hours" if self.is_in_quiet_hours else "🟢 24/7 Active")
            )
        )

        lines = [
            "⚡ <b>MY AGE AUTOMATION HUB</b>",
            f"{status_icon} · {total_accs} Account{'s' if total_accs != 1 else ''}\n",
        ]

        if not accounts:
            lines.append("⚠️ <i>No accounts configured yet.</i>\n")
            lines.append("Tap <b>➕ Add / Update Account</b> below and paste your <code>initData</code> string (or WebApp URL).\n")
        else:
            idx, acc = self._get_selected_account(config)
            acc_name = acc.get("name", f"Account #{idx + 1}")
            safe_name = html.escape(acc_name)
            summary = self.account_summaries.get(acc_name, {})

            points = summary.get("final_points")
            points_str = f"{points:,} AGE" if isinstance(points, int) else "Waiting for run..."

            if summary and "final_points" in summary:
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

            proxy_val = acc.get("proxy")
            proxy_str = f"🌐 {html.escape(proxy_val.split('@')[-1])}" if proxy_val else "Direct (No Proxy)"

            has_telethon = bool((acc.get("telethon") or {}).get("session_str"))
            age_secs = init_data_age_seconds(acc.get("init_data", ""))
            if age_secs is None:
                auth_str = "🔴 No initData" + (" (Auto-Refresh Ready)" if has_telethon else "")
            else:
                rem_hours = max(0.0, 24.0 - (age_secs / 3600.0))
                if rem_hours <= 0.0:
                    auth_str = (
                        "🟡 Expired — Auto-Refresh on next run"
                        if has_telethon
                        else "🔴 Expired — paste initData or run --login"
                    )
                elif has_telethon:
                    auth_str = f"🟢 Auto-Refresh ({rem_hours:.1f}h TTL left)"
                else:
                    auth_str = f"🟡 Manual initData ({rem_hours:.1f}h left)"

            disabled_tag = " <i>(Disabled)</i>" if not acc.get("enabled", True) else ""
            lines.append(f"👤 <b>{safe_name}</b>" + (f" <i>({idx + 1}/{total_accs})</i>" if total_accs > 1 else "") + disabled_tag)
            lines.append(f"├ 💰 <b>Balance:</b> <code>{points_str}</code>")
            lines.append(f"├ 🔐 <b>Session:</b> {auth_str}")
            lines.append(f"├ 📅 <b>Daily Streak:</b> {streak_str}")
            lines.append(f"├ 🏦 <b>Vault Drip:</b> {vault_str}")
            lines.append(f"├ ⏳ <b>Hourglass Codes:</b> {codes_str}")
            lines.append(f"├ 🎰 <b>Spins:</b> {spins_str}")
            lines.append(f"├ ⚔️ <b>Boss Status:</b> {boss_str}")
            if summary.get("last_error"):
                lines.append(f"├ ⚠️ <b>Last Error:</b> <code>{html.escape(summary['last_error'])}</code>")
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

        keyboard.append([
            {"text": "➕ Add / Update Account", "callback_data": "add_account"},
            {"text": "📜 Live Logs", "callback_data": "view_logs"},
        ])

        pause_text = "▶️ Resume Daemon" if self.daemon_paused else "⏸️ Pause Daemon"
        keyboard.append([
            {"text": pause_text, "callback_data": "toggle_pause"},
            {"text": "🔄 Refresh", "callback_data": "refresh_dashboard"},
        ])

        return "\n".join(lines), keyboard

    def render_settings_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        s = acc.get("settings", {})

        lines = [
            "⚙️ <b>AUTOMATION SETTINGS</b>",
            f"👤 {acc_name}\n",
            "Tap any option below to toggle it on/off:\n",
        ]

        def icon(val: bool) -> str:
            return "✅ ON" if val else "❌ OFF"

        proxy_val = acc.get("proxy")
        proxy_short = proxy_val.split("@")[-1] if proxy_val else "None"
        proxy_label = f"🌐 Proxy: {proxy_short[:26] + '...' if len(proxy_short) > 26 else proxy_short}"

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
                {"text": f"Name Tag: {icon(s.get('auto_tag', True))}", "callback_data": "tog:auto_tag"},
                {"text": f"Bio Link: {icon(s.get('auto_bio', True))}", "callback_data": "tog:auto_bio"},
            ],
            [
                {"text": f"Time Tower: {icon(s.get('auto_tower', False))}", "callback_data": "tog:auto_tower"},
                {"text": f"Boss Raids: {icon(s.get('auto_boss', True))}", "callback_data": "tog:auto_boss"},
            ],
            [
                {"text": f"Auto-Join TG: {icon(s.get('auto_join_channels', False))}", "callback_data": "tog:auto_join_channels"},
                {"text": proxy_label, "callback_data": "view_proxy"},
            ],
            [
                {"text": "🗑️ Remove Account", "callback_data": "view_confirm_delete"},
                {"text": "◀ Back to Hub", "callback_data": "view_main"},
            ],
        ]

        return "\n".join(lines), keyboard

    def render_proxy_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        proxy = acc.get("proxy")
        pool = load_proxy_pool()

        lines = [
            "🌐 <b>PROXY MANAGEMENT</b>",
            f"👤 {acc_name}",
            f"📦 <b>Proxy Pool:</b> {len(pool)} loaded (<code>proxies.txt</code>)\n",
        ]
        if proxy:
            lines.append(f"<b>Current Proxy:</b>\n<code>{html.escape(str(proxy))}</code>\n")
            lines.append("<i>Change manually, auto-pick from pool, or remove below.</i>")
        else:
            lines.append("<b>Proxy:</b> <i>None configured</i>\n")
            lines.append(
                "Route this account's traffic through a proxy.\n"
                "Supported formats:\n"
                "  • <code>IP:PORT:USER:PASS</code> (Webshare)\n"
                "  • <code>socks5://user:pass@host:port</code>\n"
                "  • <code>http://user:pass@host:port</code>\n"
            )

        keyboard: List[List[Dict[str, str]]] = []
        if pool:
            keyboard.append([{"text": f"🎲 Auto-Pick From Pool ({len(pool)})", "callback_data": "proxy_auto_assign"}])
        keyboard.append([
            {"text": "✏️ Set Custom Proxy", "callback_data": "proxy_set"},
            {"text": "➕ Add Pool Proxies", "callback_data": "proxy_pool_add"},
        ])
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
            "📜 <b>RECENT ACTIVITY LOGS</b>\n",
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
                            parts = text.split("]: ", 1)
                            entry = f"• {parts[1]}"
                        else:
                            entry = f"• {text}"
                        if len(entry) > 120:
                            entry = entry[:117] + "..."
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

    # ───────────── Single-Bubble Update Engine ─────────────

    async def update_dashboard(self, force_new: bool = False):
        """Updates the existing dashboard bubble in-place (serialized via lock, never pins)."""
        async with self._dashboard_lock:
            cfg = self.load_config()

            if self.active_view == "settings":
                text, keyboard = self.render_settings_view(cfg)
            elif self.active_view == "logs":
                text, keyboard = self.render_logs_view()
            elif self.active_view == "proxy":
                text, keyboard = self.render_proxy_view(cfg)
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
                ok, _, err_desc = await self._api_request("editMessageText", payload)
                if ok or "message is not modified" in err_desc.lower():
                    return
                unrecoverable = (
                    "not found",
                    "can't be edited",
                    "message_id_invalid",
                    "message to edit not found",
                )
                if not any(tok in err_desc.lower() for tok in unrecoverable):
                    return

            old_message_id = self.dashboard_message_id
            payload.pop("message_id", None)
            res = await self.api_call("sendMessage", payload)
            if res:
                new_message_id = res.get("message_id")
                self.dashboard_message_id = new_message_id
                self._save_state()
                if old_message_id and old_message_id != new_message_id:
                    await self.delete_message(self.allowed_chat_id, old_message_id)

    async def _upsert_account_and_save(
        self,
        name: str,
        init_data: str,
        link_idx: Optional[int] = None,
        proxy_url: Optional[str] = None,
        platform: Optional[str] = None,
        telethon_cfg: Optional[Dict[str, Any]] = None,
    ) -> int:
        cfg = self.load_config()
        from core.client import MyAgeClient
        resolved_platform = (platform or "tdesktop").strip() or "tdesktop"
        pinned_agent = MyAgeClient._deterministic_agent(init_data or name, platform=resolved_platform)
        saved_idx = upsert_account_record(
            cfg,
            name=name,
            init_data=init_data,
            link_idx=link_idx,
            proxy_url=proxy_url,
            user_agent=pinned_agent,
            platform=platform,
            telethon_cfg=telethon_cfg,
        )
        # Ensure existing matched accounts don't keep a mismatched mobile/desktop UA
        acc = cfg["accounts"][saved_idx]
        acc_platform = acc.get("platform", "tdesktop")
        if not MyAgeClient._is_ua_compatible(acc.get("user_agent", ""), acc_platform):
            acc["user_agent"] = MyAgeClient._deterministic_agent(init_data or name, platform=acc_platform)
        self.save_config(cfg)
        return saved_idx

    async def _run_hub_qr_login(self, api_id: int, api_hash: str) -> None:
        """Runs Telegram QR onboarding inside chat with PNG image updates & 2FA handling."""
        try:
            cfg = self.load_config()
            http_proxy = pick_unused_proxy(cfg)
            use_tg_proxy = False
            if http_proxy:
                ok, _ = await test_proxy_connectivity(http_proxy, timeout=3.0)
                use_tg_proxy = ok

            qr_helper = TelethonQRLogin(
                api_id=api_id,
                api_hash=api_hash,
                proxy_url=http_proxy if use_tg_proxy else None,
                platform="tdesktop",
                seed=str(api_id),
            )
            cancel_markup = {"inline_keyboard": [[{"text": "❌ Cancel QR Login", "callback_data": "cancel_qr_login"}]]}

            async def _on_qr_url(url: str, attempt: int) -> None:
                png_bytes = render_qr_png_bytes(url)
                caption = (
                    f"📱 <b>Scan QR Code to Connect Account</b> (refresh {attempt}/10)\n\n"
                    "1. Open Telegram on your phone → <b>Settings → Devices → Link Desktop Device</b>\n"
                    "2. Point camera here <i>(or take a screenshot &amp; tap the Gallery icon inside the scanner)</i>\n\n"
                    "<i>Auto-refreshes every ~25s until connected...</i>"
                )
                if self._qr_msg_id:
                    await self.edit_photo_media(self._qr_msg_id, png_bytes, caption, reply_markup=cancel_markup)
                else:
                    sent = await self.send_photo(png_bytes, caption, reply_markup=cancel_markup)
                    if sent:
                        self._qr_msg_id = sent.get("message_id")

            async def _on_need_2fa() -> str:
                loop = asyncio.get_running_loop()
                self._qr_2fa_future = loop.create_future()
                self.user_state = "waiting_for_qr_2fa"
                await self._send_prompt(
                    "🔐 <b>Two-Step Verification Enabled</b>\n\n"
                    "Reply with your Telegram 2FA cloud password now.\n"
                    "<i>(Your password message will be deleted immediately.)</i>",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_qr_login"}]]},
                )
                return await asyncio.wait_for(self._qr_2fa_future, timeout=180.0)

            res = await qr_helper.login_interactive(on_qr_url=_on_qr_url, on_need_2fa=_on_need_2fa)

            fresh_cfg = self.load_config()
            accs = fresh_cfg.get("accounts", [])
            matched_slot: Optional[int] = None
            existing_proxy = None
            existing_platform = "tdesktop"
            existing_ua = None
            tg_id = res.get("tg_id")

            if tg_id is not None:
                for i, acc in enumerate(accs):
                    uid = extract_tg_user_id(acc.get("init_data", "")) or (acc.get("telethon") or {}).get("tg_id")
                    if uid == tg_id:
                        matched_slot = i
                        existing_proxy = normalize_proxy_url(acc.get("proxy"))
                        existing_platform = acc.get("platform", "tdesktop")
                        existing_ua = acc.get("user_agent")
                        break

            final_proxy = existing_proxy or http_proxy
            saved_idx = await self._upsert_account_and_save(
                name=res.get("tg_name") or res.get("phone") or "Account",
                init_data=res.get("init_data") or "",
                link_idx=matched_slot,
                proxy_url=final_proxy,
                platform=existing_platform if matched_slot is None else None,
                telethon_cfg={
                    "phone": res.get("phone"),
                    "tg_id": tg_id,
                    "session_str": res.get("session_str"),
                    "use_proxy": use_tg_proxy if final_proxy == http_proxy else None,
                },
            )
            updated_cfg = self.load_config()
            updated_accs = updated_cfg.get("accounts", [])
            saved_acc = updated_accs[saved_idx] if 0 <= saved_idx < len(updated_accs) else {}
            display_name = saved_acc.get("name", res.get("tg_name") or "Account")
            acct_key = f"tg:{tg_id}" if tg_id is not None else f"name:{display_name}"
            cd_path = os.path.join(os.path.dirname(self.STATE_FILE) or "sessions", "cooldowns.json")
            set_cooldown(acct_key, "auth_paused", 0, cooldown_file=cd_path)

            if res.get("init_data"):
                try:
                    from core.api import MyAgeAPI
                    from core.client import MyAgeClient

                    probe_client = MyAgeClient(
                        init_data=res["init_data"],
                        platform=saved_acc.get("platform", existing_platform),
                        proxy=normalize_proxy_url(saved_acc.get("proxy")) or final_proxy,
                        user_agent=saved_acc.get("user_agent") or existing_ua,
                    )
                    try:
                        s_resp = await MyAgeAPI(probe_client).get_session()
                        self._record_session_snapshot(display_name, s_resp)
                    finally:
                        await probe_client.close()
                except Exception as e:
                    log.debug(f"Initial QR session snapshot skipped for {display_name}: {e}")

            self.selected_account_idx = saved_idx
            self.active_view = "main"
            self._save_state()
            await self.update_dashboard()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning(f"Hub QR login error: {e}")
            await self._send_prompt(
                f"❌ <b>QR Login Failed:</b> {html.escape(str(e))}\n\n"
                "You can retry via <b>➕ Add / Update Account</b>.",
                reply_markup={"inline_keyboard": [[{"text": "❌ Dismiss", "callback_data": "cancel_input"}]]},
            )
        finally:
            if self._qr_2fa_future and not self._qr_2fa_future.done():
                self._qr_2fa_future.cancel()
            self._qr_2fa_future = None
            if self.user_state == "waiting_for_qr_2fa":
                self.user_state = None
            if self._qr_msg_id:
                await self.delete_message(self.allowed_chat_id, self._qr_msg_id)
                self._qr_msg_id = None
            if self._qr_task is asyncio.current_task():
                self._qr_task = None

    # ───────────── Polling & Callback Router ─────────────

    async def handle_callback_query(self, cb: Dict[str, Any]):
        cb_id = cb.get("id")
        data = cb.get("data", "")
        chat_id = str(((cb.get("message") or {}).get("chat") or {}).get("id", ""))

        if not chat_id or chat_id != self.allowed_chat_id:
            await self.answer_callback_query(cb_id, "Unauthorized access.")
            return

        log.info(f"[Telegram Hub] Action received: {data}")

        if data == "noop":
            await self.answer_callback_query(cb_id)
            return

        if self.user_state is not None and not data.startswith("tog:") and data not in ("cancel_input", "cancel_qr_login"):
            self.user_state = None
            await self._cleanup_prompt(chat_id)
        if self._qr_task and not self._qr_task.done() and not data.startswith("tog:") and data not in ("noop", "cancel_qr_login"):
            await self._cancel_active_qr()

        if data == "run_now":
            if self.is_running_cycle:
                await self.answer_callback_query(cb_id, "A cycle is already in progress!")
                return
            await self.answer_callback_query(cb_id, "🚀 Starting automation cycle...")
            self.is_running_cycle = True
            await self.update_dashboard()
            if self.bot_orchestrator:
                asyncio.create_task(self._trigger_run())

        elif data in ("view_main", "view_settings", "view_logs", "view_proxy", "view_confirm_delete"):
            view_map = {
                "view_main": "main",
                "view_settings": "settings",
                "view_logs": "logs",
                "view_proxy": "proxy",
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
            _, acc = self._get_selected_account(cfg)
            if acc:
                settings = acc.setdefault("settings", {})
                default_val = False if key in ("auto_tower", "auto_join_channels") else True
                current_val = settings.get(key, default_val)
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

        elif data == "proxy_auto_assign":
            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                picked = pick_unused_proxy(cfg)
                if not picked:
                    await self.answer_callback_query(cb_id, "Proxy pool is empty! Add proxies first.")
                    return
                acc["proxy"] = picked
                self.save_config(cfg)
                await self.answer_callback_query(cb_id, "Assigned proxy from pool!")
            else:
                await self.answer_callback_query(cb_id)
            await self.update_dashboard()

        elif data == "proxy_set":
            self.user_state = "waiting_for_proxy"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "🌐 <b>Set Account Proxy</b>\n\n"
                "Send your proxy in any of these formats:\n"
                "<code>IP:PORT:USER:PASS</code>\n"
                "<code>socks5://user:pass@host:port</code>\n"
                "<code>http://user:pass@host:port</code>\n\n"
                "<i>(Send /cancel to abort)</i>"
            )

        elif data == "proxy_pool_add":
            self.user_state = "waiting_for_proxy_pool"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "📦 <b>Add Proxies to Pool (proxies.txt)</b>\n\n"
                "Paste one or multiple proxy lines (<code>IP:PORT:USER:PASS</code> or URLs). "
                "New accounts will auto-pick unused proxies from this pool.\n\n"
                "<i>(Send /cancel to abort)</i>"
            )

        elif data == "cancel_input":
            self.user_state = None
            await self._cleanup_prompt(chat_id)
            await self.answer_callback_query(cb_id, "Cancelled.")
            await self.update_dashboard()

        elif data == "cancel_qr_login":
            self.user_state = None
            await self._cancel_active_qr()
            await self._cleanup_prompt(chat_id)
            await self.answer_callback_query(cb_id, "QR login cancelled.")
            await self.update_dashboard()

        elif data == "add_account":
            self.user_state = None
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "➕ <b>Add / Refresh Account</b>\n\n"
                "Choose how to connect your Telegram account:\n"
                "• <b>📱 QR Code Login</b> — link once so <code>initData</code> refreshes automatically every 24h.\n"
                "• <b>📋 Paste initData</b> — paste raw <code>initData</code> or WebApp URL manually.\n",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "📱 QR Code Login (Recommended)", "callback_data": "add_acc_qr"}],
                        [{"text": "📋 Paste initData Manually", "callback_data": "add_acc_init"}],
                        [{"text": "❌ Cancel", "callback_data": "cancel_input"}],
                    ]
                },
            )

        elif data == "add_acc_qr":
            await self._cancel_active_qr()
            await self._cleanup_prompt(chat_id)
            cfg = self.load_config()
            api_id, api_hash = resolve_telethon_app_creds(cfg)
            if not api_id or not api_hash:
                await self.answer_callback_query(cb_id, "API ID/Hash missing in .env")
                await self._send_prompt(
                    "⚠️ <b>Missing Telegram API Credentials</b>\n\n"
                    "Set <code>TELEGRAM_API_ID</code> and <code>TELEGRAM_API_HASH</code> "
                    "(from my.telegram.org) in <code>.env</code>, or use <b>Paste initData Manually</b>.",
                    reply_markup={
                        "inline_keyboard": [
                            [{"text": "📋 Paste initData Manually", "callback_data": "add_acc_init"}],
                            [{"text": "❌ Cancel", "callback_data": "cancel_input"}],
                        ]
                    },
                )
                return
            await self.answer_callback_query(cb_id, "Generating QR code...")
            self._qr_task = asyncio.create_task(self._run_hub_qr_login(api_id, api_hash))

        elif data == "add_acc_init":
            self.user_state = "waiting_for_init_data"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "📋 <b>Add / Update Account (initData)</b>\n\n"
                "Paste your <code>initData</code> string (starting with <code>query_id=...</code> or <code>user=...</code>) "
                "or the WebApp URL below.\n"
                "<i>If that Telegram account already exists, its token updates in-place automatically.</i>\n\n"
                "<i>(Send /cancel to abort)</i>",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )

    async def handle_message(self, msg: Dict[str, Any]):
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        msg_id = msg.get("message_id")

        if not chat_id or chat_id != self.allowed_chat_id or not text:
            return

        if text.startswith("/start") or text.startswith("/hub") or text.startswith("/dashboard"):
            self.user_state = None
            await self._cancel_active_qr()
            await self._cleanup_prompt(chat_id, msg_id)
            self.active_view = "main"
            await self.update_dashboard(force_new=True)
            return

        if text == "/cancel":
            self.user_state = None
            await self._cancel_active_qr()
            await self._cleanup_prompt(chat_id, msg_id)
            await self.update_dashboard()
            return

        if self.user_state == "waiting_for_qr_2fa":
            await self.delete_message(chat_id, msg_id)
            self.user_state = None
            if self.temp_prompt_id:
                await self.delete_message(self.allowed_chat_id, self.temp_prompt_id)
                self.temp_prompt_id = None
            if self._qr_2fa_future and not self._qr_2fa_future.done():
                self._qr_2fa_future.set_result(text)
            return

        # Handle Proxy Input
        if self.user_state == "waiting_for_proxy":
            norm_proxy = normalize_proxy_url(text)
            if not norm_proxy:
                await self.delete_message(chat_id, msg_id)
                await self._send_prompt(
                    "❌ <b>Invalid proxy format.</b>\n"
                    "Use <code>IP:PORT:USER:PASS</code> or <code>socks5://user:pass@host:port</code>\n"
                    "<i>(Send /cancel to abort)</i>"
                )
                return

            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                acc["proxy"] = norm_proxy
                self.save_config(cfg)
            await self._cleanup_prompt(chat_id, msg_id)
            self.user_state = None
            self.active_view = "proxy"
            await self.update_dashboard()
            return

        # Handle Proxy Pool Batch Input
        if self.user_state == "waiting_for_proxy_pool":
            added, invalid = append_proxies_to_pool(text)
            await self.delete_message(chat_id, msg_id)
            if added == 0 and invalid:
                await self._send_prompt(
                    "❌ <b>No valid proxies found.</b>\n"
                    "Paste lines like <code>192.168.1.10:8080:user:pass</code> or <code>socks5://...</code>\n"
                    "<i>(Send /cancel to abort)</i>"
                )
                return
            await self._cleanup_prompt(chat_id)
            self.user_state = None
            self.active_view = "proxy"
            await self.update_dashboard()
            return

        # Handle initData Onboarding / Refresh
        if self.user_state == "waiting_for_init_data":
            clean_init = extract_init_data_from_url(text)
            cfg = self.load_config()
            target_uid = extract_tg_user_id(clean_init)
            existing_proxy = None
            existing_platform = "tdesktop"
            existing_ua = None
            for existing in cfg.get("accounts", []):
                if target_uid is not None and extract_tg_user_id(existing.get("init_data", "")) == target_uid:
                    existing_proxy = normalize_proxy_url(existing.get("proxy"))
                    existing_platform = existing.get("platform", "tdesktop")
                    existing_ua = existing.get("user_agent")
                    break
            probe_proxy = existing_proxy or pick_unused_proxy(cfg)

            from core.api import MyAgeAPI
            from core.client import MyAgeClient

            test_client = MyAgeClient(
                init_data=clean_init,
                platform=existing_platform,
                proxy=probe_proxy,
                user_agent=existing_ua,
            )
            try:
                s_resp = await MyAgeAPI(test_client).get_session()
                u = s_resp.get("user", {})
                new_name = u.get("name") or f"Account #{u.get('id', 'New')}"

                saved_idx = await self._upsert_account_and_save(
                    name=new_name,
                    init_data=clean_init,
                    proxy_url=probe_proxy,
                    platform=existing_platform,
                )
                updated_cfg = self.load_config()
                accs = updated_cfg.get("accounts", [])
                display_name = accs[saved_idx].get("name", new_name) if 0 <= saved_idx < len(accs) else new_name
                acct_key = f"tg:{target_uid}" if target_uid is not None else f"name:{display_name}"
                cd_path = os.path.join(os.path.dirname(self.STATE_FILE) or "sessions", "cooldowns.json")
                set_cooldown(acct_key, "auth_paused", 0, cooldown_file=cd_path)
                self._record_session_snapshot(display_name, s_resp)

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
