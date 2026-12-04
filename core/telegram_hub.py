import asyncio
import hashlib
import html
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from core.auth import (
    HAS_TELETHON,
    TelethonOTPLogin,
    TelethonSessionImporter,
    has_telethon_proxy_backend,
    normalize_device_profile,
    pick_unique_telethon_device,
    resolve_account_telethon_proxy,
    resolve_default_telethon_platform,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
)
from core.logger import log
from core.utils import (
    account_key_for_config,
    append_proxies_to_pool,
    atomic_write_json,
    clear_account_auth_cooldowns,
    default_config,
    extract_init_data_from_url,
    extract_proxy_host_and_subnet,
    extract_tg_user_id,
    format_duration_short,
    get_cooldown_entry,
    init_data_age_seconds,
    inspect_vault_state,
    is_in_cooldown,
    load_proxy_pool,
    normalize_phone,
    normalize_proxy_url,
    pick_unused_proxy,
    rebalance_account_proxies,
    set_cooldown,
    upsert_account_record,
)
from core.wallet import short_wallet_address


_SUMMARY_PERSIST_KEYS = (
    "final_points",
    "points_diff",
    "daily_claimed",
    "streak_day",
    "vault_claimed",
    "vault_claimed_amt",
    "vault_status",
    "vault_fill_pct",
    "vault_full_ts",
    "vault_duration_secs",
    "spins",
    "hunt_found",
    "hunt_total",
    "chests_open_count",
    "chests_total",
    "boss_status",
    "wallet",
    "last_error",
    "last_run_ts",
)


class TelegramHub:
    """
    Manages the single "living dashboard bubble" in Telegram chat (no pinning, edits in-place).
    Handles initData onboarding/refresh, proxies & pool management, per-account toggles,
    manual runs, and live logs inside one bubble.
    """

    STATE_FILE = "sessions/hub_state.json"
    CONFIG_FILE = "config.json"
    COOLDOWN_FILE = "sessions/cooldowns.json"
    PROXY_POOL_FILE = "proxies.txt"
    TG_PROXY_POOL_FILE = "proxies_tg.txt"

    def __init__(self, bot_token: str, allowed_chat_id: str, bot_orchestrator=None):
        self.bot_token = bot_token.strip()
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.bot_orchestrator = bot_orchestrator
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"
        self._client: Optional[httpx.AsyncClient] = None
        self._dashboard_lock = asyncio.Lock()

        self.dashboard_message_id: Optional[int] = None
        self.active_view: str = "main"  # main | overview | settings | auth | add | logs | proxy | confirm_delete
        self.selected_account_idx: int = 0
        self.user_state: Optional[str] = None
        self.temp_prompt_id: Optional[int] = None
        self._pending_auth: Dict[str, Any] = {}
        self._proxy_pool_return_view: Optional[str] = None
        self._new_account_draft: Dict[str, Any] = {
            "platform": None,
            "route_mode": "auto",
            "custom_proxy": None,
        }

        self.is_running_cycle: bool = False
        self.cycle_progress: Optional[tuple[int, int]] = None
        self.daemon_paused: bool = False
        self.is_in_quiet_hours: bool = False
        self.next_run_timestamp: Optional[float] = None
        self.account_summaries: Dict[str, Dict[str, Any]] = {}

        self._load_state()

    def set_cycle_progress(self, completed: int, total: int) -> None:
        self.cycle_progress = (max(0, int(completed)), max(0, int(total)))

    def clear_cycle_progress(self) -> None:
        self.cycle_progress = None

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=35.0)
        return self._client

    async def close(self):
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
                    if self.active_view not in ("main", "overview", "settings", "auth", "add", "logs", "proxy"):
                        self.active_view = "main"
                    self.selected_account_idx = data.get("selected_account_idx", 0)
                    self.daemon_paused = data.get("daemon_paused", False)
                    raw_summaries = data.get("account_summaries")
                    if isinstance(raw_summaries, dict):
                        self.account_summaries = {
                            str(k): {sk: sv for sk, sv in v.items() if sk in _SUMMARY_PERSIST_KEYS}
                            for k, v in raw_summaries.items()
                            if isinstance(v, dict)
                        }
            except Exception as e:
                log.warning(f"Could not load hub state: {e}")

    def _save_state(self):
        try:
            safe_summaries = {
                str(k): {sk: sv for sk, sv in v.items() if sk in _SUMMARY_PERSIST_KEYS}
                for k, v in self.account_summaries.items()
                if isinstance(v, dict)
            }
            atomic_write_json(
                self.STATE_FILE,
                {
                    "dashboard_message_id": self.dashboard_message_id,
                    "active_view": self.active_view,
                    "selected_account_idx": self.selected_account_idx,
                    "daemon_paused": self.daemon_paused,
                    "account_summaries": safe_summaries,
                },
            )
        except Exception as e:
            log.warning(f"Could not save hub state: {e}")

    def load_config(self) -> Dict[str, Any]:
        if not os.path.exists(self.CONFIG_FILE):
            return default_config()
        with open(self.CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_config(self, cfg: Dict[str, Any]):
        atomic_write_json(self.CONFIG_FILE, cfg)

    def record_account_result(self, account_name: str, res: Dict[str, Any], save: bool = True):
        if res.get("success"):
            st = res.get("stats", {})
            v_claimed_amt = int(st.get("vault_claimed") or 0)
            v_status = st.get("vault_status")
            if not v_status:
                v_status = "claimed" if v_claimed_amt > 0 else "unknown"
            chests = st.get("chests")
            chests_open_cnt = st.get("chests_open_count")
            chests_tot = st.get("chests_total")
            if isinstance(chests, dict):
                present_c = [k for k in ("age", "secret", "gold") if isinstance(chests.get(k), dict)]
                chests_open_cnt = sum(1 for k in present_c if chests[k].get("open"))
                chests_tot = len(present_c)
            self.account_summaries[account_name] = {
                "final_points": res.get("final_points"),
                "points_diff": int(st.get("points_diff") or 0),
                "daily_claimed": bool(st.get("daily_claimed") or st.get("daily_reward", 0) > 0),
                "streak_day": st.get("streak_day", 1),
                "vault_claimed": v_claimed_amt > 0,
                "vault_claimed_amt": v_claimed_amt,
                "vault_status": v_status,
                "vault_fill_pct": st.get("vault_fill_pct"),
                "vault_full_ts": st.get("vault_full_ts"),
                "vault_duration_secs": st.get("vault_duration_seconds"),
                "spins": st.get("spins_count", 0),
                "hunt_found": st.get("hunt_found", 0),
                "hunt_total": st.get("hunt_total", 10),
                "chests_open_count": int(chests_open_cnt or 0),
                "chests_total": int(chests_tot or 0),
                "boss_status": st.get("boss_status", "Standby"),
                "wallet": st.get("wallet"),
                "last_error": None,
                "last_run_ts": st.get("last_run_ts") or time.time(),
            }
        else:
            prev = dict(self.account_summaries.get(account_name) or {})
            err = str(res.get("error") or "Cycle failed").strip()
            prev["last_error"] = err[:140] + ("..." if len(err) > 140 else "")
            prev["last_run_ts"] = time.time()
            self.account_summaries[account_name] = prev
        if save:
            self._save_state()

    def _record_session_snapshot(self, account_name: str, session_resp: Dict[str, Any]):
        u = session_resp.get("user", {})
        points = u.get("points")
        if not isinstance(points, int):
            return
        v_state = inspect_vault_state(session_resp)
        self.record_account_result(
            account_name,
            {
                "success": True,
                "final_points": points,
                "stats": {
                    "points_diff": 0,
                    "daily_claimed": not session_resp.get("daily", {}).get("ready", True),
                    "streak_day": session_resp.get("daily", {}).get("day", 1),
                    "vault_claimed": 0,
                    "vault_status": v_state["status"],
                    "vault_fill_pct": v_state["fill_pct"],
                    "vault_duration_seconds": v_state["duration_seconds"],
                    "vault_full_ts": v_state["full_local_ts"],
                    "spins_count": 0,
                    "hunt_found": session_resp.get("hunt", {}).get("found", 0),
                    "hunt_total": session_resp.get("hunt", {}).get("total", 10),
                    "chests": session_resp.get("chests"),
                    "boss_status": "Live" if (session_resp.get("boss") or {}).get("status") == "live" else "Event Ended",
                    "wallet": u.get("wallet"),
                    "last_run_ts": time.time(),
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

    def _is_account_telethon_revoked(self, acc: Dict[str, Any]) -> bool:
        telethon_cfg = acc.get("telethon") or {}
        session_str = telethon_cfg.get("session_str") or ""
        if not session_str:
            return False
        uid = extract_tg_user_id(acc.get("init_data", "")) or telethon_cfg.get("tg_id")
        acct_key = f"tg:{uid}" if uid is not None else f"name:{acc.get('name', 'Account')}"
        session_fp = hashlib.sha256(session_str.encode("utf-8", errors="replace")).hexdigest()[:16]
        entry = get_cooldown_entry(acct_key, "telethon_revoked", cooldown_file=self.COOLDOWN_FILE)
        return (
            isinstance(entry, dict)
            and entry.get("fp") == session_fp
            and is_in_cooldown(acct_key, "telethon_revoked", cooldown_file=self.COOLDOWN_FILE)
        )

    def _get_selected_account(self, config: Dict[str, Any]) -> tuple[int, Optional[Dict[str, Any]]]:
        accounts = config.get("accounts", [])
        if not accounts:
            return 0, None
        idx = max(0, min(self.selected_account_idx, len(accounts) - 1))
        self.selected_account_idx = idx
        return idx, accounts[idx]

    # ───────────── Dashboard Renderers ─────────────

    @staticmethod
    def _short_label(name: str, max_len: int = 18) -> str:
        text = str(name or "Account").strip()
        if len(text) <= max_len:
            return text
        return text[: max_len - 1].rstrip() + "…"

    @staticmethod
    def _format_vault_status(summary: Dict[str, Any], short: bool = False) -> str:
        if not summary or ("final_points" not in summary and not summary.get("last_error")):
            return "⏳" if short else "Not synced yet"

        claimed_amt = int(summary.get("vault_claimed_amt") or 0)
        if summary.get("vault_claimed") or summary.get("vault_status") == "claimed":
            if claimed_amt > 0:
                return f"🏦 +{claimed_amt:,} ✅" if short else f"Claimed (+{claimed_amt:,} AGE) ✅"
            return "🏦 ✅" if short else "Claimed ✅"

        v_status = summary.get("vault_status")
        if v_status == "filling":
            full_ts = summary.get("vault_full_ts")
            dur = summary.get("vault_duration_secs")
            if isinstance(full_ts, (int, float)):
                rem = max(0.0, float(full_ts) - time.time())
                if rem <= 0:
                    return "🏦 Ready" if short else "100% Ready (claims next run)"
                pct = summary.get("vault_fill_pct")
                if isinstance(dur, (int, float)) and dur > 0:
                    elapsed = max(0.0, dur - rem)
                    pct = min(99, max(0, int((elapsed * 100) // dur)))
                rem_txt = format_duration_short(rem)
                pct_txt = f"{int(pct)}%" if pct is not None else "Filling"
                return f"🏦 {pct_txt} ({rem_txt})" if short else f"Filling {pct_txt} (~{rem_txt} left)"
            return "🏦 Filling" if short else "Filling..."

        if v_status == "ready":
            return "🏦 Ready" if short else "Ready (claims next run)"
        if v_status == "empty":
            return "🏦 Empty" if short else "Empty (0 AGE yet)"
        return "🏦 …" if short else "Accumulating..."

    @staticmethod
    def _build_overview_section(
        overview_rows: List[str],
        selected_idx: int,
        fixed_chars: int,
        max_chars: int = 3850,
    ) -> List[str]:
        if not overview_rows:
            return []
        heading = "📋 <b>All Accounts</b>"
        full_section = [heading, *overview_rows, ""]
        full_len = sum(len(x) + 1 for x in full_section)
        if fixed_chars + full_len <= max_chars:
            return full_section

        budget = max(120, max_chars - fixed_chars - len(heading) - 96)
        start = end = max(0, min(selected_idx, len(overview_rows) - 1))
        used = len(overview_rows[start])
        while True:
            grew = False
            if start > 0 and used + len(overview_rows[start - 1]) + 1 <= budget:
                start -= 1
                used += len(overview_rows[start]) + 1
                grew = True
            if end + 1 < len(overview_rows) and used + len(overview_rows[end + 1]) + 1 <= budget:
                end += 1
                used += len(overview_rows[end]) + 1
                grew = True
            if not grew:
                break

        note = f"<i>(Showing {start + 1}–{end + 1} of {len(overview_rows)} · Prev/Next to scroll)</i>"
        return [heading, *overview_rows[start : end + 1], note, ""]

    def _render_hub_header(self, accounts: List[Dict[str, Any]]) -> List[str]:
        total_accs = len(accounts)
        if self.daemon_paused:
            status_icon = "⏸️ Paused"
        elif self.is_running_cycle and self.cycle_progress:
            done, total = self.cycle_progress
            status_icon = f"🔄 Running Cycle ({done}/{total})..."
        elif self.is_running_cycle:
            status_icon = "🔄 Running Cycle..."
        elif self.is_in_quiet_hours:
            status_icon = "😴 Quiet Hours"
        else:
            status_icon = "🟢 24/7 Active"

        synced_points: List[int] = []
        synced_diffs: List[int] = []
        for i, acc in enumerate(accounts):
            acc_name = acc.get("name", f"Account #{i + 1}")
            s = self.account_summaries.get(acc_name, {})
            if isinstance(s.get("final_points"), int):
                synced_points.append(s["final_points"])
                synced_diffs.append(int(s.get("points_diff") or 0))

        totals_txt = ""
        if synced_points:
            tot_age = sum(synced_points)
            tot_diff = sum(synced_diffs)
            diff_str = f" (+{tot_diff:,})" if tot_diff > 0 else (f" ({tot_diff:,})" if tot_diff < 0 else "")
            totals_txt = f" · 💰 {tot_age:,} AGE{diff_str}"

        return [
            "⚡ <b>MY AGE AUTOMATION HUB</b>",
            f"{status_icon} · {total_accs} Account{'s' if total_accs != 1 else ''}{totals_txt}\n",
        ]

    def _render_hub_footer(self, accounts: List[Dict[str, Any]]) -> List[str]:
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
        return [
            f"⏱ <b>Next auto run:</b> <code>{countdown_str}</code>",
            f"🔄 <b>Last synced:</b> <code>{now_str}</code>",
        ]

    def render_main_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        accounts = config.get("accounts", [])
        total_accs = len(accounts)

        lines = self._render_hub_header(accounts)

        if not accounts:
            lines.append("⚠️ <i>No accounts configured yet.</i>\n")
            lines.append(
                "Tap <b>➕ Add / Connect Account</b> below to link your first account via "
                "<b>Phone + OTP</b>, <b>StringSession</b>, or <b>initData</b>.\n"
            )
        else:
            idx, acc = self._get_selected_account(config)
            acc_name = acc.get("name", f"Account #{idx + 1}")
            safe_name = html.escape(acc_name)
            summary = self.account_summaries.get(acc_name, {})

            points = summary.get("final_points")
            if isinstance(points, int):
                p_diff = int(summary.get("points_diff") or 0)
                diff_tail = f" (+{p_diff:,})" if p_diff > 0 else (f" ({p_diff:,})" if p_diff < 0 else "")
                points_str = f"{points:,} AGE{diff_tail}"
            else:
                points_str = "Waiting for run..."

            if summary and "final_points" in summary:
                day = summary.get("streak_day", 1)
                streak_str = f"Day {day}/7 ({'Claimed ✅' if summary.get('daily_claimed') else 'Ready'})"
                vault_str = self._format_vault_status(summary, short=False)
                codes_str = f"{summary.get('hunt_found', 0)}/{summary.get('hunt_total', 10)} Redeemed"
                c_tot = int(summary.get("chests_total") or 0)
                if c_tot > 0:
                    c_open = int(summary.get("chests_open_count") or 0)
                    c_badge = "✅" if c_open >= c_tot else "Ready"
                    codes_str += f" · 🎁 {c_open}/{c_tot} Chests {c_badge}"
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
            telethon_revoked = has_telethon and self._is_account_telethon_revoked(acc)
            age_secs = init_data_age_seconds(acc.get("init_data", ""))
            if age_secs is None:
                if telethon_revoked:
                    auth_str = "🔴 Telethon Revoked — Settings -> Auth or --login"
                elif has_telethon:
                    auth_str = "🔴 No initData (Auto-Refresh Ready)"
                else:
                    auth_str = "🔴 No initData"
            else:
                rem_hours = max(0.0, 24.0 - (age_secs / 3600.0))
                if rem_hours <= 0.0:
                    if telethon_revoked:
                        auth_str = "🔴 Telethon Revoked — Settings -> Auth or --login"
                    elif has_telethon:
                        auth_str = "🟡 Expired — Auto-Refresh on next run"
                    else:
                        auth_str = "🔴 Expired — paste initData or run --login"
                elif telethon_revoked:
                    auth_str = f"🟡 Manual initData ({rem_hours:.1f}h left · Telethon Revoked)"
                elif has_telethon:
                    auth_str = f"🟢 Auto-Refresh ({rem_hours:.1f}h TTL left)"
                else:
                    auth_str = f"🟡 Manual initData ({rem_hours:.1f}h left)"

            wallet_raw = summary.get("wallet") or (acc.get("wallet") or {}).get("address")
            wallet_str = short_wallet_address(wallet_raw)

            disabled_tag = " <i>(Disabled)</i>" if not acc.get("enabled", True) else ""
            lines.append(f"👤 <b>{safe_name}</b>" + (f" <i>({idx + 1}/{total_accs})</i>" if total_accs > 1 else "") + disabled_tag)
            lines.append(f"├ 💰 <b>Balance:</b> <code>{points_str}</code>")
            lines.append(f"├ 🔐 <b>Session:</b> {auth_str}")
            lines.append(f"├ 💎 <b>TON Wallet:</b> <code>{html.escape(wallet_str)}</code>")
            lines.append(f"├ 📅 <b>Daily Streak:</b> {streak_str}")
            lines.append(f"├ 🏦 <b>Vault Drip:</b> {vault_str}")
            lines.append(f"├ ⏳ <b>Hourglass Codes:</b> {codes_str}")
            lines.append(f"├ 🎰 <b>Spins:</b> {spins_str}")
            lines.append(f"├ ⚔️ <b>Boss Status:</b> {boss_str}")
            if summary.get("last_error"):
                lines.append(f"├ ⚠️ <b>Last Error:</b> <code>{html.escape(summary['last_error'])}</code>")
            lines.append(f"└ 🌐 <b>Network:</b> {proxy_str}\n")

        lines.extend(self._render_hub_footer(accounts))

        keyboard: List[List[Dict[str, str]]] = []
        if accounts:
            top_btn = (
                {"text": "⏳ Cycle In Progress...", "callback_data": "noop"}
                if self.is_running_cycle
                else {"text": "🔄 Run Now", "callback_data": "run_now"}
            )
            row1 = [top_btn]
            if total_accs > 1:
                row1.append({"text": f"📋 All Accounts ({total_accs})", "callback_data": "view_overview"})
            keyboard.append(row1)

            row2 = []
            if total_accs > 1:
                row2.append({"text": "◀ Prev", "callback_data": "acc_prev"})
                row2.append({"text": "Next ▶", "callback_data": "acc_next"})
            row2.append({"text": "⚙️ Settings", "callback_data": "view_settings"})
            keyboard.append(row2)

        add_label = "➕ Add / Connect Account" if not accounts else "➕ Add / Update Account"
        if not accounts:
            pool_n = len(
                load_proxy_pool(self.PROXY_POOL_FILE)
                if self.PROXY_POOL_FILE != "proxies.txt"
                else load_proxy_pool()
            )
            keyboard.append([
                {"text": add_label, "callback_data": "add_account"},
                {"text": f"📦 Proxy Pool ({pool_n})", "callback_data": "proxy_pool_add"},
            ])
            keyboard.append([{"text": "📜 Live Logs", "callback_data": "view_logs"}])
        else:
            keyboard.append([
                {"text": add_label, "callback_data": "add_account"},
                {"text": "📜 Live Logs", "callback_data": "view_logs"},
            ])

        pause_text = "▶️ Resume Daemon" if self.daemon_paused else "⏸️ Pause Daemon"
        keyboard.append([
            {"text": pause_text, "callback_data": "toggle_pause"},
            {"text": "🔄 Refresh", "callback_data": "refresh_dashboard"},
        ])

        return "\n".join(lines), keyboard

    def render_overview_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        accounts = config.get("accounts", [])
        if not accounts:
            return self.render_main_view(config)

        idx, _ = self._get_selected_account(config)
        header_lines = self._render_hub_header(accounts)
        footer_lines = self._render_hub_footer(accounts)

        overview_rows: List[str] = []
        for i, acc_i in enumerate(accounts):
            name_i = acc_i.get("name", f"Account #{i + 1}")
            short_i = html.escape(self._short_label(name_i, 18))
            marker = "▶" if i == idx else "•"
            s_i = self.account_summaries.get(name_i, {})
            if not acc_i.get("enabled", True):
                overview_rows.append(f"{marker} <b>{i + 1}. {short_i}</b> — <i>Disabled</i>")
            elif isinstance(s_i.get("final_points"), int):
                pts_i = s_i["final_points"]
                d_i = int(s_i.get("points_diff") or 0)
                d_txt = f" (+{d_i:,})" if d_i > 0 else (f" ({d_i:,})" if d_i < 0 else "")
                v_short = self._format_vault_status(s_i, short=True)
                err_flag = " · ⚠️" if s_i.get("last_error") else ""
                overview_rows.append(
                    f"{marker} <b>{i + 1}. {short_i}</b> — <code>{pts_i:,}</code>{d_txt} · {v_short}{err_flag}"
                )
            elif s_i.get("last_error"):
                overview_rows.append(f"{marker} <b>{i + 1}. {short_i}</b> — ⚠️ <i>Auth/Cycle error</i>")
            else:
                overview_rows.append(f"{marker} <b>{i + 1}. {short_i}</b> — <i>Waiting for run…</i>")

        fixed_chars = sum(len(x) + 1 for x in (*header_lines, *footer_lines))
        overview_section = self._build_overview_section(overview_rows, idx, fixed_chars)
        lines = [*header_lines, *overview_section, *footer_lines]

        keyboard: List[List[Dict[str, str]]] = [
            [
                {"text": "◀ Prev", "callback_data": "acc_prev"},
                {"text": "Next ▶", "callback_data": "acc_next"},
            ],
            [
                {"text": "◀ Account Details", "callback_data": "view_main"},
                {"text": "🔄 Refresh", "callback_data": "refresh_dashboard"},
            ],
        ]
        if len(accounts) <= 1:
            keyboard.pop(0)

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
        proxy_label = f"🌐 Proxy: {proxy_short[:16] + '…' if len(proxy_short) > 16 else proxy_short}"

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
                {"text": f"Auto-Wallet: {icon(s.get('auto_wallet', True))}", "callback_data": "tog:auto_wallet"},
                {"text": f"Auto-Join TG: {icon(s.get('auto_join_channels', False))}", "callback_data": "tog:auto_join_channels"},
            ],
            [
                {"text": proxy_label, "callback_data": "view_proxy"},
                {"text": "🔐 Auth & Session", "callback_data": "view_auth"},
            ],
            [
                {"text": "🗑️ Remove Account", "callback_data": "view_confirm_delete"},
                {"text": "◀ Back to Hub", "callback_data": "view_main"},
            ],
        ]

        return "\n".join(lines), keyboard

    def render_auth_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        tg = acc.get("telethon") or {}
        phone = tg.get("phone") or "Not set"
        has_sess = bool(tg.get("session_str"))
        revoked = has_sess and self._is_account_telethon_revoked(acc)

        if not has_sess:
            tg_state = "⚪ Not linked yet"
        elif revoked:
            tg_state = "🔴 REVOKED (Re-link required)"
        else:
            method = tg.get("login_method")
            tg_state = f"🟢 Active ({html.escape(method)})" if method else "🟢 Active"

        age_secs = init_data_age_seconds(acc.get("init_data", ""))
        if age_secs is None:
            init_txt = "🔴 Missing"
        elif age_secs >= 86400:
            init_txt = f"🔴 Expired ({age_secs / 3600:.1f}h old)"
        else:
            init_txt = f"🟢 Valid ({max(0.0, 24.0 - age_secs / 3600):.1f}h left)"

        dev = normalize_device_profile(tg.get("device"), acc.get("platform", "tdesktop"))
        dev_txt = (
            f"{html.escape(dev['device_model'])} ({html.escape(dev['system_version'])} · {html.escape(dev['app_version'])})"
            if dev
            else "Unpinned (auto-pins on upgrade)"
        )

        mt_proxy, use_mt = resolve_account_telethon_proxy(acc)
        mt_host = extract_proxy_host_and_subnet(mt_proxy)[0] if (use_mt and mt_proxy) else "Direct (VPS IP)"
        http_proxy = normalize_proxy_url(acc.get("proxy"))
        http_host = extract_proxy_host_and_subnet(http_proxy)[0] if http_proxy else "Direct"
        eff_platform = resolve_default_telethon_platform(acc)
        plat_note = (
            f"{acc.get('platform', 'tdesktop')} -> {eff_platform} (.env)"
            if eff_platform != str(acc.get("platform", "tdesktop")).lower()
            else str(acc.get("platform", "tdesktop"))
        )

        lines = [
            "🔐 <b>AUTH &amp; TELEGRAM SESSION</b>",
            f"👤 {acc_name}",
            f"├ 📱 <b>Phone:</b> <code>{html.escape(str(phone))}</code>",
            f"├ ⚙️ <b>Client Platform:</b> <code>{html.escape(plat_note)}</code>",
            f"├ 🛰 <b>Telethon Session:</b> {tg_state}",
            f"├ 🔑 <b>WebApp initData:</b> {init_txt}",
            f"├ 💻 <b>Pinned Device:</b> <code>{dev_txt}</code>",
            f"├ 🛡️ <b>TG MTProto Route:</b> <code>{html.escape(str(mt_host))}</code>",
            f"└ 🌐 <b>HTTP App Proxy:</b> <code>{html.escape(str(http_host))}</code>\n",
        ]
        if has_sess and use_mt and mt_proxy and not has_telethon_proxy_backend():
            lines.append("⚠️ <i><code>python-socks</code> missing on host — proxied TG refresh paused until installed or switched to Direct.</i>\n")
        else:
            lines.append("<i>TG MTProto route is locked independently so HTTP failovers never teleport your Telegram session.</i>")

        toggle_target = "Android" if str(acc.get("platform", "tdesktop")).lower() != "android" else "Desktop"
        keyboard: List[List[Dict[str, str]]] = [
            [
                {"text": "📲 Re-Link via Phone + OTP", "callback_data": "auth_start_otp"},
                {"text": "🔑 Paste initData", "callback_data": "auth_paste_init"},
            ],
            [
                {"text": "🧩 Import StringSession", "callback_data": "auth_import_session"},
                {"text": f"📱 Use {toggle_target}", "callback_data": "auth_toggle_platform"},
            ],
        ]
        if use_mt and mt_proxy:
            keyboard.append([
                {"text": "🔌 Switch TG to Direct", "callback_data": "auth_tg_direct"},
                {"text": "🛡️ Change TG Proxy", "callback_data": "auth_tg_proxy_set"},
            ])
        else:
            route_row = [{"text": "🛡️ Set Custom TG Proxy", "callback_data": "auth_tg_proxy_set"}]
            if http_proxy:
                route_row.append({"text": "🌐 Use HTTP Proxy for TG", "callback_data": "auth_tg_use_http"})
            keyboard.append(route_row)

        keyboard.append([
            {"text": "◀ Back to Settings", "callback_data": "view_settings"},
            {"text": "🏠 Main Hub", "callback_data": "view_main"},
        ])
        return "\n".join(lines), keyboard

    def _resolve_new_account_tg_route(self, config: Dict[str, Any]) -> tuple[Optional[str], bool, bool]:
        """Returns (mtproto_proxy_url, use_proxy, used_dedicated_tg_pool) for adding a new account."""
        draft = self._new_account_draft
        mode = draft.get("route_mode", "auto")
        if mode == "direct":
            return None, False, False
        if mode == "custom":
            custom = normalize_proxy_url(draft.get("custom_proxy"))
            return custom, bool(custom), True

        accounts = config.get("accounts") or []
        view_accs: List[Dict[str, Any]] = []
        seen_http: set[str] = set()
        extra_mt: List[Dict[str, Any]] = []
        for a in accounts:
            if not isinstance(a, dict):
                continue
            hp = normalize_proxy_url(a.get("proxy"))
            view_accs.append({"enabled": a.get("enabled", True), "proxy": hp})
            if hp:
                seen_http.add(hp)
            mp, use_mp = resolve_account_telethon_proxy(a)
            if use_mp and mp and mp not in seen_http:
                extra_mt.append({"enabled": a.get("enabled", True), "proxy": mp})
        dedup_cfg = {"accounts": [*view_accs, *extra_mt]}

        tg_pool_path = self.TG_PROXY_POOL_FILE
        http_pool_path = self.PROXY_POOL_FILE
        if os.path.exists(tg_pool_path) and load_proxy_pool(tg_pool_path):
            picked = (
                pick_unused_proxy(dedup_cfg, pool_path=tg_pool_path)
                if tg_pool_path != "proxies.txt"
                else pick_unused_proxy(dedup_cfg)
            )
            return picked, bool(picked), True
        if os.path.exists(http_pool_path) and (
            load_proxy_pool(http_pool_path) if http_pool_path != "proxies.txt" else load_proxy_pool()
        ):
            picked = (
                pick_unused_proxy(dedup_cfg, pool_path=http_pool_path)
                if http_pool_path != "proxies.txt"
                else pick_unused_proxy(dedup_cfg)
            )
            return picked, bool(picked), False
        return None, False, False

    def render_add_account_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        accounts = config.get("accounts", [])
        draft = self._new_account_draft
        eff_plat = draft.get("platform") or resolve_default_telethon_platform(None)
        mt_proxy, use_mt, used_dedicated = self._resolve_new_account_tg_route(config)
        pool = load_proxy_pool(self.PROXY_POOL_FILE) if self.PROXY_POOL_FILE != "proxies.txt" else load_proxy_pool()
        mode = draft.get("route_mode", "auto")

        if mode == "direct":
            route_txt = "🔌 Direct (VPS IP)"
            route_btn = "TG Route: Direct"
        elif mode == "custom" and mt_proxy:
            route_txt = f"🛡️ Custom ({extract_proxy_host_and_subnet(mt_proxy)[0]})"
            route_btn = "TG Route: Custom"
        elif use_mt and mt_proxy:
            src = "proxies_tg.txt" if used_dedicated else "proxies.txt"
            route_txt = f"🛡️ Auto ({extract_proxy_host_and_subnet(mt_proxy)[0]} from {src})"
            route_btn = "TG Route: Auto Pool"
        else:
            route_txt = "🔌 Direct (no proxy pool)"
            route_btn = "TG Route: Auto (Direct)"

        lines = [
            "➕ <b>ADD / CONNECT NEW ACCOUNT</b>",
            f"📊 Configured Accounts: <code>{len(accounts)}</code>\n",
            f"├ 📦 <b>Proxy Pool:</b> <code>{len(pool)} loaded</code> (<code>proxies.txt</code>)",
            f"├ ⚙️ <b>Client Platform:</b> <code>{html.escape(eff_plat)}</code>",
            f"└ 🛡️ <b>TG MTProto Route:</b> <code>{html.escape(route_txt)}</code>\n",
        ]
        if use_mt and mt_proxy and not has_telethon_proxy_backend():
            lines.append(
                "⚠️ <i><code>python-socks</code> missing on server — toggle <b>TG Route</b> to Direct or install requirements.</i>\n"
            )
        lines.append(
            "Paste all your proxies first if needed, then connect via <b>Phone + OTP</b>, "
            "<b>StringSession</b>, or WebApp <code>initData</code>."
        )

        keyboard = [
            [
                {"text": "📲 Add via Phone + OTP", "callback_data": "auth_new_otp"},
                {"text": "🔑 Paste initData", "callback_data": "auth_paste_init"},
            ],
            [
                {"text": "🧩 Import StringSession", "callback_data": "auth_new_session"},
                {"text": f"📦 Proxy Pool ({len(pool)})", "callback_data": "proxy_pool_add"},
            ],
            [
                {"text": f"📱 Platform: {'Android' if eff_plat == 'android' else 'Desktop'}", "callback_data": "add_toggle_plat"},
                {"text": f"🛡️ {route_btn}", "callback_data": "add_toggle_route"},
            ],
            [
                {"text": "✏️ Set Custom TG Proxy", "callback_data": "add_set_tg_proxy"},
                {"text": "◀ Back to Hub", "callback_data": "view_main"},
            ],
        ]
        return "\n".join(lines), keyboard

    def render_proxy_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        pool = load_proxy_pool(self.PROXY_POOL_FILE) if self.PROXY_POOL_FILE != "proxies.txt" else load_proxy_pool()

        if not acc:
            lines = [
                "🌐 <b>PROXY POOL MANAGEMENT</b>",
                f"📦 <b>Proxy Pool:</b> {len(pool)} loaded (<code>proxies.txt</code>)\n",
                "Paste all your proxies at once using any format:\n"
                "  • <code>IP:PORT:USER:PASS</code>\n"
                "  • <code>socks5://user:pass@host:port</code>\n"
                "  • <code>http://user:pass@host:port</code>",
            ]
            keyboard = [
                [{"text": "➕ Paste / Add Pool Proxies", "callback_data": "proxy_pool_add"}],
                [
                    {"text": "➕ Add Account", "callback_data": "view_add"},
                    {"text": "◀ Back to Hub", "callback_data": "view_main"},
                ],
            ]
            return "\n".join(lines), keyboard

        acc_name = html.escape(acc.get("name", "Account"))
        proxy = acc.get("proxy")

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

            if self.active_view == "overview":
                text, keyboard = self.render_overview_view(cfg)
            elif self.active_view == "settings":
                text, keyboard = self.render_settings_view(cfg)
            elif self.active_view == "auth":
                text, keyboard = self.render_auth_view(cfg)
            elif self.active_view == "add":
                text, keyboard = self.render_add_account_view(cfg)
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
    ) -> int:
        cfg = self.load_config()
        from core.client import MyAgeClient
        resolved_platform = (platform or "tdesktop").strip() or "tdesktop"
        pinned_agent = MyAgeClient.pick_unique_agent(
            cfg,
            init_data or name,
            platform=resolved_platform,
            exclude_account_idx=link_idx,
        )
        saved_idx = upsert_account_record(
            cfg,
            name=name,
            init_data=init_data,
            link_idx=link_idx,
            proxy_url=proxy_url,
            user_agent=pinned_agent,
            platform=platform,
        )
        # Ensure matched accounts keep a compatible, unique User-Agent
        acc = cfg["accounts"][saved_idx]
        acc_platform = acc.get("platform", "tdesktop")
        other_uas = {
            a.get("user_agent")
            for idx_u, a in enumerate(cfg["accounts"])
            if idx_u != saved_idx and a.get("user_agent")
        }
        cur_ua = acc.get("user_agent", "")
        if not MyAgeClient._is_ua_compatible(cur_ua, acc_platform) or cur_ua in other_uas:
            acc["user_agent"] = MyAgeClient.pick_unique_agent(
                cfg,
                init_data or name,
                platform=acc_platform,
                exclude_account_idx=saved_idx,
            )
        self.save_config(cfg)
        return saved_idx

    def _reset_pending_auth(self) -> None:
        self.user_state = None
        self._pending_auth.clear()

    async def _send_hub_otp_code(
        self, chat_id: str, phone: str, user_msg_id: Optional[int] = None
    ) -> None:
        if user_msg_id:
            await self.delete_message(chat_id, user_msg_id)
        pending = dict(self._pending_auth)
        otp = TelethonOTPLogin(
            api_id=pending["api_id"],
            api_hash=pending["api_hash"],
            phone=phone,
            proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
            platform=pending.get("platform", "tdesktop"),
            device_profile=pending.get("device_profile"),
        )
        try:
            sent = await otp.send_code()
        except Exception as e:
            await self._send_prompt(
                f"❌ <b>Failed to send OTP:</b> {html.escape(str(e))}\n\n"
                "Check the phone number / Telegram proxy and send again, or cancel.",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )
            return

        self._pending_auth.update({
            "phone": phone,
            "phone_code_hash": sent["phone_code_hash"],
            "temp_session_str": sent["temp_session_str"],
        })
        self.user_state = "waiting_for_otp_code"
        await self._send_prompt(
            f"📩 <b>Verification code sent {html.escape(sent['delivery'])}</b>\n"
            f"Phone: <code>{html.escape(phone)}</code>\n\n"
            "🛑 <b>NEVER type plain digits (<code>12345</code>) or forward Telegram's message here!</b>\n"
            "Telegram scans chat messages and blocks login if it sees the code.\n\n"
            "✅ <b>Send it BACKWARDS starting with <code>r</code></b>\n"
            "Example: if code is <code>89474</code>, reply: <code>r47498</code>\n"
            "✅ Or write it in words: <code>eight nine four seven four</code>\n"
            "<i>(Or run <code>python main.py --login</code> in server terminal.)</i>",
            reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
        )

    async def _finalize_hub_telethon_login(
        self,
        chat_id: str,
        res: Dict[str, Any],
        pending: Dict[str, Any],
        user_msg_id: Optional[int] = None,
    ) -> int:
        cfg = self.load_config()
        accounts = cfg.get("accounts", [])
        target_uid = res.get("tg_id")

        matched_idx = pending.get("account_idx")
        if not isinstance(matched_idx, int) or not (0 <= matched_idx < len(accounts)):
            matched_idx = None

        if target_uid is not None:
            for i, acc_e in enumerate(accounts):
                uid_e = extract_tg_user_id(acc_e.get("init_data", "")) or (acc_e.get("telethon") or {}).get("tg_id")
                if uid_e == target_uid:
                    matched_idx = i
                    break

        target_platform = (
            pending.get("platform")
            or (accounts[matched_idx].get("platform") if matched_idx is not None else None)
            or "tdesktop"
        )
        from core.client import MyAgeClient

        pinned_ua = None
        if matched_idx is not None:
            existing_ua = accounts[matched_idx].get("user_agent")
            other_uas = {
                a.get("user_agent")
                for idx_u, a in enumerate(accounts)
                if idx_u != matched_idx and a.get("user_agent")
            }
            if existing_ua and MyAgeClient._is_ua_compatible(existing_ua, target_platform) and existing_ua not in other_uas:
                pinned_ua = existing_ua
        if not pinned_ua:
            pinned_ua = MyAgeClient.pick_unique_agent(
                cfg,
                res.get("init_data") or str(target_uid or res.get("phone") or pending.get("account_name") or "Account"),
                platform=target_platform,
                exclude_account_idx=matched_idx,
            )

        telethon_cfg = {
            "phone": res.get("phone") or pending.get("phone"),
            "tg_id": target_uid,
            "session_str": res.get("session_str"),
            "use_proxy": bool(pending.get("use_proxy") and pending.get("mtproto_proxy")),
            "mtproto_proxy": pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
            "device": res.get("device") or pending.get("device_profile"),
            "bot_peer": res.get("bot_peer"),
            "app_id": res.get("app_id") or pending.get("api_id"),
            "login_method": res.get("login_method") or "otp",
            "linked_at": res.get("linked_at") or int(time.time()),
        }

        http_proxy_arg = (
            pending.get("mtproto_proxy")
            if (
                matched_idx is None
                and pending.get("use_proxy")
                and not pending.get("used_dedicated_tg_pool", True)
                and pending.get("mtproto_proxy")
            )
            else None
        )

        saved_idx = upsert_account_record(
            cfg,
            name=res.get("tg_name") or pending.get("account_name") or "Account",
            init_data=res.get("init_data") or "",
            link_idx=matched_idx,
            proxy_url=http_proxy_arg,
            user_agent=pinned_ua,
            auto_assign_proxy=(matched_idx is None),
            platform=target_platform,
            telethon_cfg=telethon_cfg,
        )
        if pinned_ua and 0 <= saved_idx < len(cfg["accounts"]):
            cfg["accounts"][saved_idx]["user_agent"] = pinned_ua
        self.save_config(cfg)

        saved_acc = cfg["accounts"][saved_idx]
        saved_name = saved_acc.get("name", "Account")
        clear_account_auth_cooldowns(
            account_key_for_config(saved_acc),
            cooldown_file=self.COOLDOWN_FILE,
            fallback_name_key=f"name:{saved_name}",
        )
        if saved_name in self.account_summaries and isinstance(self.account_summaries[saved_name], dict):
            self.account_summaries[saved_name]["last_error"] = None

        await self._cleanup_prompt(chat_id, user_msg_id)
        self._reset_pending_auth()
        self.selected_account_idx = saved_idx
        self.active_view = "auth"
        self._save_state()
        await self.update_dashboard()
        return saved_idx

    async def _begin_hub_telethon_onboarding(
        self,
        chat_id: str,
        cb_id: str,
        mode: str,
        target_idx: Optional[int],
    ) -> None:
        """
        Shared starter for 'otp' and 'import' flows supporting both re-linking an existing
        account (target_idx != None) and adding a brand-new account from scratch (target_idx == None).
        """
        if not HAS_TELETHON:
            await self.answer_callback_query(cb_id, "Telethon is not installed on the server.")
            return

        cfg = self.load_config()
        accounts = cfg.get("accounts", [])
        acc: Optional[Dict[str, Any]] = None
        if target_idx is not None and 0 <= target_idx < len(accounts):
            acc = accounts[target_idx]
        else:
            target_idx = None

        api_id, api_hash = resolve_telethon_app_creds(cfg, account_cfg=acc)
        if not api_id or not api_hash:
            await self.answer_callback_query(cb_id, "TELEGRAM_API_ID/HASH not configured in .env.")
            await self._send_prompt(
                "⚠️ <b>Telegram API credentials missing.</b>\n\n"
                "Set <code>TELEGRAM_API_ID</code> &amp; <code>TELEGRAM_API_HASH</code> in <code>.env</code> "
                "(from <code>https://my.telegram.org</code>) to add via OTP / StringSession, "
                "or tap <b>🔑 Paste initData</b> instead.",
                reply_markup={"inline_keyboard": [[{"text": "🔑 Paste initData", "callback_data": "add_acc_init"}], [{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )
            return

        used_dedicated_tg_pool = True
        if acc is not None:
            mt_proxy, use_mt = resolve_account_telethon_proxy(acc)
            revoked = self._is_account_telethon_revoked(acc)
            eff_platform = resolve_default_telethon_platform(acc)
            saved_phone = normalize_phone((acc.get("telethon") or {}).get("phone"))
            base_seed = saved_phone or str(target_idx)
            dev_seed = f"{base_seed}:{int(time.time())}" if revoked else base_seed
            pinned_device = pick_unique_telethon_device(
                cfg,
                seed=dev_seed,
                platform=eff_platform,
                exclude_account_idx=None if revoked else target_idx,
            )
            acc_label = acc.get("name", "Account")
        else:
            mt_proxy, use_mt, used_dedicated_tg_pool = self._resolve_new_account_tg_route(cfg)
            draft_plat = self._new_account_draft.get("platform")
            eff_platform = draft_plat or resolve_default_telethon_platform(None)
            saved_phone = None
            dev_seed = f"new:{len(accounts)}:{int(time.time())}"
            pinned_device = pick_unique_telethon_device(cfg, seed=dev_seed, platform=eff_platform)
            acc_label = "New Account"

        if use_mt and mt_proxy and not has_telethon_proxy_backend():
            await self.answer_callback_query(cb_id, "python-socks missing! Switch TG Route to Direct.")
            return

        self._pending_auth = {
            "account_idx": target_idx,
            "account_name": acc_label,
            "platform": eff_platform,
            "api_id": api_id,
            "api_hash": api_hash,
            "mtproto_proxy": mt_proxy if use_mt else None,
            "use_proxy": bool(use_mt and mt_proxy),
            "used_dedicated_tg_pool": used_dedicated_tg_pool,
            "device_profile": pinned_device,
            "saved_phone": saved_phone,
        }

        mt_lbl = extract_proxy_host_and_subnet(mt_proxy)[0] if (use_mt and mt_proxy) else "Direct (VPS IP)"
        await self.answer_callback_query(cb_id)
        if mode == "import":
            self.user_state = "waiting_for_string_session"
            await self._send_prompt(
                "🧩 <b>Import Telethon StringSession</b>\n\n"
                f"Target: <b>{html.escape(acc_label)}</b>\n"
                f"Platform: <code>{html.escape(eff_platform)}</code> · TG Route: <code>{html.escape(str(mt_lbl))}</code>\n\n"
                "Paste a valid Telethon <code>StringSession</code> below.\n"
                "<i>Your message will be deleted immediately after verification.</i>",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )
            return

        self.user_state = "waiting_for_otp_phone"
        kb = []
        if saved_phone:
            kb.append([{"text": f"📲 Send Code to {saved_phone}", "callback_data": "otp_use_saved_phone"}])
        kb.append([{"text": "❌ Cancel", "callback_data": "cancel_input"}])
        title = "Re-Link Account via Phone + OTP" if acc is not None else "Add Account via Phone + OTP"
        await self._send_prompt(
            f"📲 <b>{title}</b>\n\n"
            f"Target: <b>{html.escape(acc_label)}</b>\n"
            f"Platform: <code>{html.escape(eff_platform)}</code>\n"
            f"Device Profile: <code>{html.escape(pinned_device['device_model'])}</code>\n"
            f"TG Route: <code>{html.escape(str(mt_lbl))}</code>\n\n"
            "Send your phone number with country code (e.g. <code>+234...</code>):",
            reply_markup={"inline_keyboard": kb},
        )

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

        preserve_auth_callbacks = {"otp_use_saved_phone"}
        if (
            self.user_state is not None
            and not data.startswith("tog:")
            and data != "cancel_input"
            and data not in preserve_auth_callbacks
        ):
            self._reset_pending_auth()
            await self._cleanup_prompt(chat_id)

        if data == "run_now":
            if self.is_running_cycle:
                await self.answer_callback_query(cb_id, "A cycle is already in progress!")
                return
            await self.answer_callback_query(cb_id, "🚀 Starting automation cycle...")
            self.is_running_cycle = True
            await self.update_dashboard()
            if self.bot_orchestrator:
                asyncio.create_task(self._trigger_run())

        elif data in (
            "view_main",
            "view_overview",
            "view_settings",
            "view_auth",
            "view_add",
            "add_account",
            "view_logs",
            "view_proxy",
            "view_confirm_delete",
        ):
            view_map = {
                "view_main": "main",
                "view_overview": "overview",
                "view_settings": "settings",
                "view_auth": "auth",
                "view_add": "add",
                "add_account": "add",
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
                acc["proxy_locked_direct"] = True
                self.save_config(cfg)
            await self.answer_callback_query(cb_id, "Proxy removed (direct mode).")
            await self.update_dashboard()

        elif data == "proxy_auto_assign":
            cfg = self.load_config()
            idx, acc = self._get_selected_account(cfg)
            if acc:
                cur_norm = normalize_proxy_url(acc.get("proxy"))
                picked = pick_unused_proxy(
                    cfg,
                    exclude_proxies={cur_norm} if cur_norm else None,
                    exclude_account_idx=idx,
                )
                if not picked:
                    await self.answer_callback_query(cb_id, "Proxy pool is empty! Add proxies first.")
                    return
                acc["proxy"] = picked
                acc.pop("proxy_locked_direct", None)
                self.save_config(cfg)
                await self.answer_callback_query(cb_id, "Assigned unique proxy from pool!")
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
            self._proxy_pool_return_view = self.active_view if self.active_view in ("add", "proxy", "main") else "proxy"
            self.user_state = "waiting_for_proxy_pool"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "📦 <b>Add Proxies to Pool (proxies.txt)</b>\n\n"
                "Copy and paste all your proxy lines in one message (one per line):\n"
                "<code>192.168.1.10:8080:user:pass</code>\n"
                "<code>socks5://user:pass@host:port</code>\n"
                "<code>http://user:pass@host:port</code>\n\n"
                "<i>Your message will be deleted immediately after saving.</i>",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )

        elif data == "cancel_input":
            self._reset_pending_auth()
            await self._cleanup_prompt(chat_id)
            await self.answer_callback_query(cb_id, "Cancelled.")
            await self.update_dashboard()

        elif data in ("add_acc_init", "auth_paste_init"):
            self._reset_pending_auth()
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

        elif data == "add_toggle_plat":
            cur_plat = self._new_account_draft.get("platform") or resolve_default_telethon_platform(None)
            self._new_account_draft["platform"] = "android" if cur_plat != "android" else "tdesktop"
            await self.answer_callback_query(cb_id, f"Platform set to {self._new_account_draft['platform']}.")
            await self.update_dashboard()

        elif data == "add_toggle_route":
            cur_mode = self._new_account_draft.get("route_mode", "auto")
            self._new_account_draft["route_mode"] = "direct" if cur_mode != "direct" else "auto"
            await self.answer_callback_query(cb_id, f"TG Route: {self._new_account_draft['route_mode']}")
            await self.update_dashboard()

        elif data == "add_set_tg_proxy":
            self._reset_pending_auth()
            self.user_state = "waiting_for_new_tg_proxy"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "🛡️ <b>Set TG Proxy for New Account</b>\n\n"
                "Paste a sticky SOCKS5/HTTP proxy (<code>IP:PORT:USER:PASS</code> or URL) for Telethon.",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )

        elif data == "auth_tg_direct":
            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                tg = dict(acc.get("telethon") or {})
                tg["use_proxy"] = False
                tg["mtproto_proxy"] = None
                acc["telethon"] = tg
                self.save_config(cfg)
            await self.answer_callback_query(cb_id, "TG MTProto switched to Direct (HTTP proxy untouched).")
            await self.update_dashboard()

        elif data == "auth_tg_use_http":
            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                http_p = normalize_proxy_url(acc.get("proxy"))
                if not http_p:
                    await self.answer_callback_query(cb_id, "No HTTP proxy set on this account.")
                    return
                tg = dict(acc.get("telethon") or {})
                tg["mtproto_proxy"] = http_p
                tg["use_proxy"] = True
                acc["telethon"] = tg
                self.save_config(cfg)
            await self.answer_callback_query(cb_id, "TG MTProto pinned to account HTTP proxy.")
            await self.update_dashboard()

        elif data == "auth_tg_proxy_set":
            self._reset_pending_auth()
            self.user_state = "waiting_for_tg_proxy"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "🛡️ <b>Set Telegram MTProto Proxy</b>\n\n"
                "Paste a sticky SOCKS5/HTTP proxy for Telethon only (<code>IP:PORT:USER:PASS</code> or URL).\n"
                "<i>HTTP WebApp proxy stays untouched. Tip: change MTProto proxies before linking or when recovering a revoked session.</i>",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )

        elif data in ("auth_start_otp", "auth_new_otp"):
            cfg = self.load_config()
            accs = cfg.get("accounts", [])
            if data == "auth_new_otp" or not accs:
                await self._begin_hub_telethon_onboarding(chat_id, cb_id, mode="otp", target_idx=None)
            else:
                idx, _ = self._get_selected_account(cfg)
                await self._begin_hub_telethon_onboarding(chat_id, cb_id, mode="otp", target_idx=idx)

        elif data == "auth_toggle_platform":
            cfg = self.load_config()
            idx, acc = self._get_selected_account(cfg)
            if not acc:
                await self.answer_callback_query(cb_id, "No account selected.")
                return
            new_plat = "android" if str(acc.get("platform", "tdesktop")).lower() != "android" else "tdesktop"
            from core.client import MyAgeClient

            acc["platform"] = new_plat
            acc["user_agent"] = MyAgeClient.pick_unique_agent(
                cfg,
                acc.get("init_data") or acc.get("name") or str(idx),
                platform=new_plat,
                exclude_account_idx=idx,
            )
            tg = acc.get("telethon")
            if isinstance(tg, dict) and (not tg.get("session_str") or self._is_account_telethon_revoked(acc)):
                tg.pop("device", None)
            self.save_config(cfg)
            await self.answer_callback_query(cb_id, f"Switched to {new_plat} (re-link to pin new device).")
            await self.update_dashboard()

        elif data == "otp_use_saved_phone":
            saved_phone = self._pending_auth.get("saved_phone")
            if self.user_state != "waiting_for_otp_phone" or not saved_phone:
                await self.answer_callback_query(cb_id, "No pending phone recovery step.")
                return
            await self.answer_callback_query(cb_id, "📩 Sending OTP code...")
            await self._send_hub_otp_code(chat_id, saved_phone)

        elif data in ("auth_import_session", "auth_new_session"):
            cfg = self.load_config()
            accs = cfg.get("accounts", [])
            if data == "auth_new_session" or not accs:
                await self._begin_hub_telethon_onboarding(chat_id, cb_id, mode="import", target_idx=None)
            else:
                idx, _ = self._get_selected_account(cfg)
                await self._begin_hub_telethon_onboarding(chat_id, cb_id, mode="import", target_idx=idx)

    async def handle_message(self, msg: Dict[str, Any]):
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        msg_id = msg.get("message_id")

        if not chat_id or chat_id != self.allowed_chat_id or not text:
            return

        if text.startswith("/start") or text.startswith("/hub") or text.startswith("/dashboard"):
            self._reset_pending_auth()
            await self._cleanup_prompt(chat_id, msg_id)
            self.active_view = "main"
            await self.update_dashboard(force_new=True)
            return

        if text == "/cancel":
            self._reset_pending_auth()
            await self._cleanup_prompt(chat_id, msg_id)
            await self.update_dashboard()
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
                acc.pop("proxy_locked_direct", None)
                self.save_config(cfg)
            await self._cleanup_prompt(chat_id, msg_id)
            self.user_state = None
            self.active_view = "proxy"
            await self.update_dashboard()
            return

        # Handle Proxy Pool Batch Input
        if self.user_state == "waiting_for_proxy_pool":
            added, invalid = (
                append_proxies_to_pool(text, pool_path=self.PROXY_POOL_FILE)
                if self.PROXY_POOL_FILE != "proxies.txt"
                else append_proxies_to_pool(text)
            )
            await self.delete_message(chat_id, msg_id)
            if added == 0 and invalid:
                await self._send_prompt(
                    "❌ <b>No valid proxies found.</b>\n"
                    "Paste lines like <code>192.168.1.10:8080:user:pass</code> or <code>socks5://...</code>",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return
            if added > 0:
                cfg = self.load_config()
                rebalanced = (
                    rebalance_account_proxies(cfg, pool_path=self.PROXY_POOL_FILE)
                    if self.PROXY_POOL_FILE != "proxies.txt"
                    else rebalance_account_proxies(cfg)
                )
                if rebalanced:
                    self.save_config(cfg)
            await self._cleanup_prompt(chat_id)
            self.user_state = None
            ret_view = self._proxy_pool_return_view or "proxy"
            self._proxy_pool_return_view = None
            self.active_view = ret_view if ret_view in ("add", "proxy", "main") else "proxy"
            self._save_state()
            await self.update_dashboard()
            return

        # Handle TG MTProto Proxy Input (for existing 'auth' view or new-account 'add' view)
        if self.user_state in ("waiting_for_tg_proxy", "waiting_for_new_tg_proxy"):
            is_new_draft = self.user_state == "waiting_for_new_tg_proxy"
            await self.delete_message(chat_id, msg_id)
            norm_proxy = normalize_proxy_url(text)
            if not norm_proxy:
                await self._send_prompt(
                    "❌ <b>Invalid proxy format.</b>\n"
                    "Use <code>IP:PORT:USER:PASS</code> or <code>socks5://user:pass@host:port</code>",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return

            if not has_telethon_proxy_backend():
                await self._send_prompt(
                    "❌ <b><code>python-socks</code> is not installed on the server.</b>\n"
                    "Switch TG to Direct or run <code>pip install -r requirements.txt</code>.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return

            ok, info = await test_proxy_connectivity(norm_proxy)
            if not ok:
                await self._send_prompt(
                    f"❌ <b>Proxy check failed:</b> {html.escape(info)}\n"
                    "Send another working proxy or cancel.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return

            if is_new_draft:
                self._new_account_draft["route_mode"] = "custom"
                self._new_account_draft["custom_proxy"] = norm_proxy
                self.active_view = "add"
            else:
                cfg = self.load_config()
                _, acc = self._get_selected_account(cfg)
                if acc:
                    tg = dict(acc.get("telethon") or {})
                    tg["mtproto_proxy"] = norm_proxy
                    tg["use_proxy"] = True
                    acc["telethon"] = tg
                    self.save_config(cfg)
                self.active_view = "auth"
            await self._cleanup_prompt(chat_id)
            self._reset_pending_auth()
            self._save_state()
            await self.update_dashboard()
            return

        # Handle Phone + OTP Step 1: Phone number
        if self.user_state == "waiting_for_otp_phone":
            phone = normalize_phone(text)
            if not phone:
                await self.delete_message(chat_id, msg_id)
                await self._send_prompt(
                    "❌ <b>Invalid phone number.</b>\n"
                    "Include your country code (e.g. <code>+2349012345678</code>).",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return
            await self._send_hub_otp_code(chat_id, phone, user_msg_id=msg_id)
            return

        # Handle Phone + OTP Step 2: Verification Code
        if self.user_state == "waiting_for_otp_code":
            await self.delete_message(chat_id, msg_id)
            pending = dict(self._pending_auth)
            otp = TelethonOTPLogin(
                api_id=pending["api_id"],
                api_hash=pending["api_hash"],
                phone=pending.get("phone", ""),
                proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
                platform=pending.get("platform", "tdesktop"),
                device_profile=pending.get("device_profile"),
                temp_session_str=pending.get("temp_session_str"),
                phone_code_hash=pending.get("phone_code_hash"),
            )
            try:
                status, payload = await otp.submit_code(text)
            except Exception as e:
                ename = type(e).__name__
                if "PhoneCodeInvalid" in ename:
                    await self._send_prompt(
                        "⚠️ <b>Incorrect OTP code.</b>\n"
                        "Check the latest code from Telegram and send again (or /cancel).",
                        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                    )
                    return
                await self._send_prompt(
                    f"❌ <b>OTP verification failed:</b> {html.escape(str(e))}\n"
                    "Please try starting Phone + OTP recovery again or /cancel.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                self._reset_pending_auth()
                return

            if status == "2fa_needed":
                if isinstance(payload, dict) and payload.get("temp_session_str"):
                    self._pending_auth["temp_session_str"] = payload["temp_session_str"]
                self.user_state = "waiting_for_otp_2fa"
                await self._send_prompt(
                    "🔐 <b>Two-Step Verification Active</b>\n\n"
                    "Reply with your Telegram Cloud 2FA password.\n"
                    "<i>Your message will be deleted immediately after submit.</i>",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return

            if status == "ok" and isinstance(payload, dict):
                await self._finalize_hub_telethon_login(chat_id, payload, self._pending_auth)
            return

        # Handle Phone + OTP Step 3: 2FA Cloud Password
        if self.user_state == "waiting_for_otp_2fa":
            await self.delete_message(chat_id, msg_id)
            pending = dict(self._pending_auth)
            otp = TelethonOTPLogin(
                api_id=pending["api_id"],
                api_hash=pending["api_hash"],
                phone=pending.get("phone", ""),
                proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
                platform=pending.get("platform", "tdesktop"),
                device_profile=pending.get("device_profile"),
                temp_session_str=pending.get("temp_session_str"),
            )
            try:
                res = await otp.submit_2fa(text)
            except Exception as e:
                if "PasswordHashInvalid" in type(e).__name__:
                    await self._send_prompt(
                        "⚠️ <b>Incorrect 2FA password.</b> Send again or /cancel.",
                        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                    )
                    return
                await self._send_prompt(
                    f"❌ <b>2FA sign-in failed:</b> {html.escape(str(e))}",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                self._reset_pending_auth()
                return

            await self._finalize_hub_telethon_login(chat_id, res, self._pending_auth)
            return

        # Handle StringSession Import
        if self.user_state == "waiting_for_string_session":
            await self.delete_message(chat_id, msg_id)
            pending = dict(self._pending_auth)
            try:
                res = await TelethonSessionImporter.verify_and_extract(
                    api_id=pending["api_id"],
                    api_hash=pending["api_hash"],
                    session_str=text,
                    proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
                    platform=pending.get("platform", "tdesktop"),
                    device_profile=pending.get("device_profile"),
                )
            except Exception as e:
                await self._send_prompt(
                    f"❌ <b>StringSession invalid or revoked:</b> {html.escape(str(e))}\n"
                    "Send another valid StringSession or /cancel.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return

            await self._finalize_hub_telethon_login(chat_id, res, self._pending_auth)
            return

        # Handle initData Onboarding / Refresh
        if self.user_state == "waiting_for_init_data":
            clean_init = extract_init_data_from_url(text)
            cfg = self.load_config()
            target_uid = extract_tg_user_id(clean_init)
            matched_idx: Optional[int] = None
            matched_locked_direct = False
            existing_proxy = None
            existing_platform = "tdesktop"
            existing_ua = None
            for idx_e, existing in enumerate(cfg.get("accounts", [])):
                existing_uid = extract_tg_user_id(existing.get("init_data", "")) or (
                    (existing.get("telethon") or {}).get("tg_id")
                )
                if target_uid is not None and existing_uid == target_uid:
                    matched_idx = idx_e
                    matched_locked_direct = bool(existing.get("proxy_locked_direct"))
                    existing_proxy = normalize_proxy_url(existing.get("proxy"))
                    existing_platform = existing.get("platform", "tdesktop")
                    existing_ua = existing.get("user_agent")
                    break
            probe_proxy = (
                existing_proxy
                if existing_proxy or matched_locked_direct
                else pick_unused_proxy(cfg, exclude_account_idx=matched_idx)
            )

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
                    link_idx=matched_idx,
                    proxy_url=probe_proxy,
                    platform=existing_platform,
                )
                updated_cfg = self.load_config()
                accs = updated_cfg.get("accounts", [])
                display_name = accs[saved_idx].get("name", new_name) if 0 <= saved_idx < len(accs) else new_name
                if 0 <= saved_idx < len(accs):
                    acct_key = account_key_for_config(accs[saved_idx])
                    set_cooldown(acct_key, "auth_paused", 0, cooldown_file=self.COOLDOWN_FILE)
                    set_cooldown(acct_key, "auth_alert", 0, cooldown_file=self.COOLDOWN_FILE)
                self._record_session_snapshot(display_name, s_resp)

                await self._cleanup_prompt(chat_id, msg_id)
                self._reset_pending_auth()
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

                    self.set_cycle_progress(0, 1)
                    worker = AccountWorker(
                        acc,
                        notifier=None,
                        full_config=cfg,
                        config_file=self.CONFIG_FILE,
                        cooldown_file=self.COOLDOWN_FILE,
                    )
                    try:
                        res = await worker.run_cycle()
                    finally:
                        await worker.close()
                    self.record_account_result(acc.get("name", "Account"), res)
        except Exception as e:
            log.error(f"Error during manual run trigger: {e}")
        finally:
            self.clear_cycle_progress()
            self.is_running_cycle = False
            await self.update_dashboard()

    # ───────────── Background Poller ─────────────

    async def run_polling(self):
        """Long-polling loop for Telegram updates."""
        log.debug("Telegram Hub polling engine started.")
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
