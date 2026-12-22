import asyncio
import hashlib
import html
import inspect
import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from core.auth import (
    HAS_TELETHON,
    TelethonAuth,
    TelethonOTPLogin,
    TelethonSessionImporter,
    cleanup_orphan_sqlite_sessions,
    find_orphan_sqlite_sessions,
    has_main_webview_support,
    has_telethon_proxy_backend,
    normalize_device_profile,
    pick_unique_telethon_device,
    resolve_account_telethon_proxy,
    resolve_default_telethon_platform,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
    wipe_account_sqlite_session,
)
from core.logger import log
from core.utils import (
    account_key_for_config,
    allocation_total_tokens,
    append_proxies_to_pool,
    as_dict,
    atomic_write_json,
    clear_account_auth_cooldowns,
    clear_account_channel_cooldowns,
    clear_account_cooldowns,
    collect_existing_tg_ids,
    default_config,
    extract_init_data_from_url,
    extract_proxy_host_and_subnet,
    extract_tg_user_id,
    format_allocation_summary,
    format_compact_number,
    format_duration_short,
    format_eligibility_summary,
    format_gram,
    format_league_summary,
    format_safety_summary,
    get_cooldown_entry,
    get_referrer_candidates,
    has_distinct_proxy_available,
    init_data_age_seconds,
    inspect_allocation_state,
    inspect_claim_timers,
    inspect_daily_state,
    inspect_league_state,
    inspect_safety_state,
    inspect_vault_state,
    is_in_cooldown,
    load_mtproto_proxy_pool,
    load_proxy_pool,
    normalize_allocation_snapshot,
    normalize_eligibility_snapshot,
    normalize_league_snapshot,
    normalize_phone,
    normalize_proxy_url,
    normalize_safety_snapshot,
    parse_gram_balance,
    parse_myage_invite_link,
    pick_unused_proxy,
    prune_pending_referrals,
    rebalance_account_proxies,
    record_pending_referral,
    set_cooldown,
    upsert_account_record,
)
from core.wallet import short_wallet_address


_SUMMARY_PERSIST_KEYS = (
    "final_points",
    "points_diff",
    "gram",
    "league",
    "alloc",
    "safety",
    "daily_claimed",
    "streak_day",
    "streak",
    "vault_claimed",
    "vault_claimed_amt",
    "vault_status",
    "vault_fill_pct",
    "vault_full_ts",
    "vault_duration_secs",
    "vault_ready_ts",
    "spin_ready_ts",
    "daily_ready_ts",
    "spins",
    "hunt_found",
    "hunt_total",
    "chests_open_count",
    "chests_total",
    "boss_status",
    "wallet",
    "eligibility",
    "invite_url",
    "friends_count",
    "friends_waiting",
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

    def __init__(self, bot_token: str, allowed_chat_id: str, bot_orchestrator=None):
        self.bot_token = bot_token.strip()
        self.allowed_chat_id = str(allowed_chat_id).strip()
        self.bot_orchestrator = bot_orchestrator
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"
        self._client: Optional[httpx.AsyncClient] = None
        self._dashboard_lock = asyncio.Lock()

        self.dashboard_message_id: Optional[int] = None
        self.active_view: str = "main"  # main | overview | settings | auth | proxy | confirm_delete | add_account
        self.selected_account_idx: int = 0
        self.user_state: Optional[str] = None
        self.temp_prompt_id: Optional[int] = None
        self._pending_auth: Dict[str, Any] = {}
        self._add_flow: Dict[str, Any] = {
            "referrer_mode": "auto",  # auto | manual | none
            "referrer_idx": None,
            "platform": None,
            "use_tg_proxy": None,
        }
        self._last_notice: Optional[str] = None

        self.is_running_cycle: bool = False
        self.cycle_progress: Optional[tuple[int, int]] = None
        self.daemon_paused: bool = False
        self.is_in_quiet_hours: bool = False
        self.next_run_timestamp: Optional[float] = None
        self.next_run_label: Optional[str] = None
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
        await self._close_pending_auth_helper()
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
                    if self.active_view not in ("main", "overview", "settings", "auth", "proxy"):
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
        res_d = as_dict(res)
        if res_d.get("success"):
            st = as_dict(res_d.get("stats"))
            is_quick = bool(res_d.get("quick_claim"))
            prev = dict(self.account_summaries.get(account_name) or {})
            v_claimed_amt = int(st.get("vault_claimed") or 0)
            v_status = st.get("vault_status")
            if not v_status:
                v_status = "claimed" if v_claimed_amt > 0 else (prev.get("vault_status") if is_quick else "unknown")
            raw_streak = st.get("streak")
            streak_val = (
                raw_streak
                if (isinstance(raw_streak, int) and not isinstance(raw_streak, bool) and raw_streak >= 0)
                else prev.get("streak")
            )
            raw_gram = st.get("gram")
            gram_val = (
                max(0.0, float(raw_gram))
                if (isinstance(raw_gram, (int, float)) and not isinstance(raw_gram, bool))
                else prev.get("gram")
            )
            league_now = normalize_league_snapshot(st.get("league"))
            league_val = league_now if league_now is not None else normalize_league_snapshot(prev.get("league"))
            alloc_now = normalize_allocation_snapshot(st.get("alloc"))
            alloc_val = alloc_now if alloc_now is not None else normalize_allocation_snapshot(prev.get("alloc"))
            safety_val = (
                normalize_safety_snapshot(st.get("safety"))
                if "safety" in st
                else normalize_safety_snapshot(prev.get("safety"))
            )

            if is_quick:
                new_diff = int(st.get("points_diff") or 0)
                spins_now = int(st.get("spins_count") or 0)
                elig_now = normalize_eligibility_snapshot(st.get("eligibility"))
                merged = dict(prev)
                merged.update(
                    {
                        "final_points": res_d.get("final_points"),
                        "points_diff": new_diff if new_diff != 0 else int(prev.get("points_diff") or 0),
                        "gram": gram_val,
                        "league": league_val,
                        "alloc": alloc_val,
                        "safety": safety_val,
                        "daily_claimed": bool(st.get("daily_claimed") or (st.get("daily_reward") or 0) > 0),
                        "streak_day": st.get("streak_day") or prev.get("streak_day") or 1,
                        "streak": streak_val,
                        "vault_claimed": v_claimed_amt > 0,
                        "vault_claimed_amt": v_claimed_amt,
                        "vault_status": v_status or "unknown",
                        "vault_fill_pct": st.get("vault_fill_pct"),
                        "vault_full_ts": st.get("vault_full_ts"),
                        "vault_duration_secs": (
                            st.get("vault_duration_seconds")
                            if st.get("vault_duration_seconds") is not None
                            else prev.get("vault_duration_secs")
                        ),
                        "vault_ready_ts": st.get("vault_ready_ts"),
                        "spin_ready_ts": st.get("spin_ready_ts"),
                        "daily_ready_ts": st.get("daily_ready_ts"),
                        "spins": spins_now if spins_now > 0 else int(prev.get("spins") or 0),
                        "hunt_found": prev.get("hunt_found", 0),
                        "hunt_total": prev.get("hunt_total", 10),
                        "chests_open_count": int(prev.get("chests_open_count") or 0),
                        "chests_total": int(prev.get("chests_total") or 0),
                        "boss_status": prev.get("boss_status") or "Standby",
                        "wallet": st.get("wallet") or prev.get("wallet"),
                        "eligibility": elig_now if elig_now is not None else prev.get("eligibility"),
                        "invite_url": st.get("invite_url") or prev.get("invite_url"),
                        "friends_count": int(
                            st.get("friends_count")
                            if st.get("friends_count") is not None
                            else (prev.get("friends_count") or 0)
                        ),
                        "friends_waiting": int(
                            st.get("friends_waiting")
                            if st.get("friends_waiting") is not None
                            else (prev.get("friends_waiting") or 0)
                        ),
                        "last_error": None,
                        "last_run_ts": st.get("last_run_ts") or time.time(),
                    }
                )
                self.account_summaries[account_name] = merged
            else:
                chests = st.get("chests")
                chests_open_cnt = st.get("chests_open_count")
                chests_tot = st.get("chests_total")
                if isinstance(chests, dict):
                    present_c = [k for k in ("age", "secret", "gold") if isinstance(chests.get(k), dict)]
                    chests_open_cnt = sum(1 for k in present_c if chests[k].get("open"))
                    chests_tot = len(present_c)
                elig_now = normalize_eligibility_snapshot(st.get("eligibility"))
                self.account_summaries[account_name] = {
                    "final_points": res_d.get("final_points"),
                    "points_diff": int(st.get("points_diff") or 0),
                    "gram": gram_val,
                    "league": league_val,
                    "alloc": alloc_val,
                    "safety": safety_val,
                    "daily_claimed": bool(st.get("daily_claimed") or (st.get("daily_reward") or 0) > 0),
                    "streak_day": st.get("streak_day") or 1,
                    "streak": streak_val,
                    "vault_claimed": v_claimed_amt > 0,
                    "vault_claimed_amt": v_claimed_amt,
                    "vault_status": v_status,
                    "vault_fill_pct": st.get("vault_fill_pct"),
                    "vault_full_ts": st.get("vault_full_ts"),
                    "vault_duration_secs": st.get("vault_duration_seconds"),
                    "vault_ready_ts": st.get("vault_ready_ts"),
                    "spin_ready_ts": st.get("spin_ready_ts"),
                    "daily_ready_ts": st.get("daily_ready_ts"),
                    "spins": st.get("spins_count") or 0,
                    "hunt_found": st.get("hunt_found") or 0,
                    "hunt_total": st.get("hunt_total") if st.get("hunt_total") is not None else 10,
                    "chests_open_count": int(chests_open_cnt or 0),
                    "chests_total": int(chests_tot or 0),
                    "boss_status": st.get("boss_status") or "Standby",
                    "wallet": st.get("wallet"),
                    "eligibility": elig_now if elig_now is not None else prev.get("eligibility"),
                    "invite_url": st.get("invite_url"),
                    "friends_count": int(st.get("friends_count") or 0),
                    "friends_waiting": int(st.get("friends_waiting") or 0),
                    "last_error": None,
                    "last_run_ts": st.get("last_run_ts") or time.time(),
                }
        else:
            prev = dict(self.account_summaries.get(account_name) or {})
            err = str(res_d.get("error") or "Cycle failed").strip()
            prev["last_error"] = err[:140] + ("..." if len(err) > 140 else "")
            prev["last_run_ts"] = time.time()
            self.account_summaries[account_name] = prev
        if save:
            self._save_state()

    def _record_session_snapshot(self, account_name: str, session_resp: Dict[str, Any]):
        sess = as_dict(session_resp)
        u = as_dict(sess.get("user"))
        points = u.get("points")
        if not isinstance(points, int):
            return
        d_state = inspect_daily_state(sess)
        hunt_raw = sess.get("hunt")
        hunt = as_dict(hunt_raw)
        boss = as_dict(sess.get("boss"))
        friends_obj = as_dict(sess.get("friends"))
        parsed_inv = parse_myage_invite_link(sess.get("invite"))
        now_ts = time.time()
        v_state = inspect_vault_state(sess, now_ts=now_ts)
        claim_timers = inspect_claim_timers(sess, now_ts=now_ts)
        self.record_account_result(
            account_name,
            {
                "success": True,
                "final_points": points,
                "stats": {
                    "points_diff": 0,
                    "daily_claimed": d_state["claimed"],
                    "streak_day": d_state["day"],
                    "streak": d_state["streak"],
                    "vault_claimed": 0,
                    "vault_status": v_state["status"],
                    "vault_fill_pct": v_state["fill_pct"],
                    "vault_duration_seconds": v_state["duration_seconds"],
                    "vault_full_ts": v_state["full_local_ts"],
                    "vault_ready_ts": claim_timers["vault_ready_ts"],
                    "spin_ready_ts": claim_timers["spin_ready_ts"],
                    "daily_ready_ts": claim_timers["daily_ready_ts"],
                    "spins_count": 0,
                    "hunt_found": int(hunt.get("found") or 0),
                    "hunt_total": int(hunt.get("total") or 10) if isinstance(hunt_raw, dict) else 0,
                    "chests": sess.get("chests") if isinstance(sess.get("chests"), dict) else None,
                    "boss_status": "Live" if boss.get("status") == "live" else "Event Ended",
                    "wallet": u.get("wallet"),
                    "gram": parse_gram_balance(sess),
                    "league": inspect_league_state(sess),
                    "alloc": inspect_allocation_state(sess),
                    "safety": inspect_safety_state(sess),
                    "invite_url": parsed_inv["url"] if parsed_inv else None,
                    "friends_count": int(friends_obj.get("count") or 0),
                    "friends_waiting": int(friends_obj.get("waiting") or 0),
                    "last_run_ts": now_ts,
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

    @classmethod
    def _safe_display_name(cls, name: str, max_len: int = 22) -> str:
        """Trims long display names, escapes HTML, and neutralizes Telegram $CASHTAG blue links."""
        trimmed = cls._short_label(name, max_len)
        escaped = html.escape(trimmed)
        return re.sub(r"\$(?=[A-Za-z])", "$\u200b", escaped)

    @staticmethod
    def _format_vault_status(summary: Dict[str, Any], short: bool = False) -> str:
        if not summary or ("final_points" not in summary and not summary.get("last_error")):
            return "⏳" if short else "Not synced"

        claimed_amt = int(summary.get("vault_claimed_amt") or 0)
        if summary.get("vault_claimed") or summary.get("vault_status") == "claimed":
            if claimed_amt > 0:
                return f"🏦 +{claimed_amt:,} ✅" if short else f"Claimed +{claimed_amt:,} ✅"
            return "🏦 ✅" if short else "Claimed ✅"

        v_status = summary.get("vault_status")
        if v_status == "filling":
            full_ts = summary.get("vault_full_ts")
            dur = summary.get("vault_duration_secs")
            if isinstance(full_ts, (int, float)):
                rem = max(0.0, float(full_ts) - time.time())
                if rem <= 0:
                    return "🏦 Ready" if short else "Ready (next run)"
                pct = summary.get("vault_fill_pct")
                if isinstance(dur, (int, float)) and dur > 0:
                    elapsed = max(0.0, dur - rem)
                    pct = min(99, max(0, int((elapsed * 100) // dur)))
                rem_txt = html.escape(format_duration_short(rem))
                pct_txt = f"{int(pct)}%" if pct is not None else "Filling"
                return f"🏦 {pct_txt}" if short else f"Filling {pct_txt} ({rem_txt})"
            return "🏦 Filling" if short else "Filling..."

        if v_status == "ready":
            return "🏦 Ready" if short else "Ready (next run)"
        if v_status == "empty":
            return "🏦 Empty" if short else "Empty"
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
        full_block = "<blockquote>\n" + "\n".join(overview_rows) + "\n</blockquote>"
        full_section = [heading, full_block, ""]
        full_len = sum(len(x) + 1 for x in full_section)
        if fixed_chars + full_len <= max_chars:
            return full_section

        budget = max(120, max_chars - fixed_chars - len(heading) - 130)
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
        sliced_block = "<blockquote>\n" + "\n".join(overview_rows[start : end + 1]) + "\n</blockquote>"
        return [heading, sliced_block, note, ""]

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
            status_icon = "🟢 Active"

        synced_points: List[int] = []
        synced_diffs: List[int] = []
        synced_grams: List[float] = []
        synced_alloc_tokens: List[int] = []
        eligible_count = 0
        flagged_count = 0
        for i, acc in enumerate(accounts):
            acc_name = acc.get("name", f"Account #{i + 1}")
            s = self.account_summaries.get(acc_name, {})
            if isinstance(s.get("final_points"), int):
                synced_points.append(s["final_points"])
                synced_diffs.append(int(s.get("points_diff") or 0))
            raw_g = s.get("gram")
            if isinstance(raw_g, (int, float)) and not isinstance(raw_g, bool):
                synced_grams.append(max(0.0, float(raw_g)))
            a_tot = allocation_total_tokens(s.get("alloc"))
            if a_tot > 0:
                synced_alloc_tokens.append(a_tot)
            elig_snap = normalize_eligibility_snapshot(s.get("eligibility") or acc.get("eligibility"))
            if elig_snap and elig_snap.get("eligible"):
                eligible_count += 1
            if normalize_safety_snapshot(s.get("safety")):
                flagged_count += 1

        header_rows = [f"<b>{status_icon}</b>"]
        if flagged_count > 0:
            header_rows.append(f"🚨 <b>Alerts:</b> <b>{flagged_count} flagged!</b>")
        if synced_points:
            tot_age = sum(synced_points)
            tot_diff = sum(synced_diffs)
            diff_str = f" (+{tot_diff:,})" if tot_diff > 0 else (f" ({tot_diff:,})" if tot_diff < 0 else "")
            tot_val = f"{tot_age:,} AGE{diff_str}"
            if len(tot_val) > 23 and tot_diff != 0:
                c_diff = format_compact_number(abs(tot_diff))
                sign = "+" if tot_diff > 0 else "-"
                tot_val = f"{tot_age:,} AGE ({sign}{c_diff})"
            header_rows.append(f"💰 <b>Total:</b> <code>{tot_val}</code>")
        if synced_alloc_tokens:
            tot_alloc = sum(synced_alloc_tokens)
            header_rows.append(f"🎁 <b>Alloc:</b> <code>{tot_alloc:,} $\u200bAGE</code>")
        if synced_grams:
            header_rows.append(f"🪙 <b>Total GRAM:</b> <code>{format_gram(sum(synced_grams))}</code>")

        if total_accs > 0:
            elig_tail = " ✅" if eligible_count == total_accs else ""
            header_rows.append(f"🎯 <b>Eligible:</b> <b>{eligible_count} / {total_accs}</b>{elig_tail}")
        else:
            header_rows.append("👥 <b>Accounts:</b> 0")

        return [
            "⚡ <b>MY AGE HUB</b>",
            "<blockquote>" + "\n".join(header_rows) + "</blockquote>\n",
        ]

    def _render_hub_footer(self, accounts: List[Dict[str, Any]]) -> List[str]:
        if not accounts:
            countdown_str = "Standby"
        elif self.next_run_timestamp and not self.daemon_paused:
            diff = max(0, int(self.next_run_timestamp - time.time()))
            hours, remainder = divmod(diff, 3600)
            minutes, _ = divmod(remainder, 60)
            if self.next_run_label and not self.is_in_quiet_hours:
                if hours > 0:
                    dur = f"{hours}h{minutes:02d}m"
                elif diff < 60:
                    dur = "<1m"
                else:
                    dur = f"{minutes}m"
                countdown_str = f"{dur} ({self.next_run_label})"
            else:
                countdown_str = f"{hours:02d}h {minutes:02d}m"
        else:
            countdown_str = "Paused" if self.daemon_paused else "Standby"

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        return [
            f"⏱ Next: <code>{html.escape(countdown_str)}</code> · 🕒 <code>{now_str}</code>",
        ]

    def render_main_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        accounts = config.get("accounts", [])
        total_accs = len(accounts)

        lines = self._render_hub_header(accounts)

        if not accounts:
            lines.append(
                "<blockquote>\n"
                "⚠️ <i>No accounts configured yet.</i>\n"
                "Tap <b>➕ Add Account</b> below to sign in via Phone + OTP, StringSession, or <code>initData</code>.\n"
                "</blockquote>\n"
            )
        else:
            idx, acc = self._get_selected_account(config)
            acc_name = acc.get("name", f"Account #{idx + 1}")
            is_enabled = bool(acc.get("enabled", True))
            safe_name = self._safe_display_name(acc_name, max_len=16 if not is_enabled else 22)
            summary = self.account_summaries.get(acc_name, {})

            points = summary.get("final_points")
            if isinstance(points, int):
                p_diff = int(summary.get("points_diff") or 0)
                diff_tail = f" (+{p_diff:,})" if p_diff > 0 else (f" ({p_diff:,})" if p_diff < 0 else "")
                points_str = f"{points:,} AGE{diff_tail}"
                if len(points_str) > 21 and p_diff != 0:
                    c_diff = format_compact_number(abs(p_diff))
                    sign = "+" if p_diff > 0 else "-"
                    points_str = f"{points:,} AGE ({sign}{c_diff})"
            else:
                points_str = "Waiting..."

            has_synced = bool(summary and "final_points" in summary)
            if has_synced:
                day = summary.get("streak_day", 1)
                real_streak = summary.get("streak")
                day_part = f"Day {day}/7 ✅" if summary.get("daily_claimed") else f"Day {day}/7 ⏳"
                if isinstance(real_streak, int) and not isinstance(real_streak, bool) and real_streak >= 0:
                    streak_str = f"{real_streak}d ({day_part})"
                else:
                    streak_str = day_part
                vault_str = self._format_vault_status(summary, short=False)
                h_tot = int(summary.get("hunt_total") if summary.get("hunt_total") is not None else 10)
                h_found = int(summary.get("hunt_found") or 0)
                c_tot = int(summary.get("chests_total") or 0)
                if c_tot > 0:
                    c_open = int(summary.get("chests_open_count") or 0)
                    c_badge = "✅" if c_open >= c_tot else "⏳"
                    if h_tot > 0:
                        codes_str = f"{h_found}/{h_tot} · 🎁 {c_open}/{c_tot} {c_badge}"
                    else:
                        codes_str = f"🎁 {c_open}/{c_tot} Chests {c_badge}"
                elif h_tot > 0:
                    codes_str = f"{h_found}/{h_tot} Done" if h_found >= h_tot else f"{h_found}/{h_tot}"
                else:
                    codes_str = "Event Ended"
                spins_str = f"{summary.get('spins', 0)} done"
                boss_str = html.escape(str(summary.get("boss_status", "Standby")))
            else:
                streak_str = "Not synced"
                vault_str = "Not synced"
                codes_str = "Not synced"
                spins_str = "Not synced"
                boss_str = "Standby"
                h_tot = 0
                c_tot = 0

            proxy_val = acc.get("proxy")
            proxy_str = f"<code>{html.escape(proxy_val.split('@')[-1])}</code>" if proxy_val else "<i>Direct</i>"

            has_telethon = bool((acc.get("telethon") or {}).get("session_str"))
            telethon_revoked = has_telethon and self._is_account_telethon_revoked(acc)
            age_secs = init_data_age_seconds(acc.get("init_data", ""))
            if age_secs is None:
                if telethon_revoked:
                    auth_str = "🔴 TG Revoked"
                elif has_telethon:
                    auth_str = "🟡 Auto (next run)"
                else:
                    auth_str = "🔴 No initData"
            else:
                rem_hours = max(0.0, 24.0 - (age_secs / 3600.0))
                if rem_hours <= 0.0:
                    if telethon_revoked:
                        auth_str = "🔴 TG Revoked"
                    elif has_telethon:
                        auth_str = "🟡 Auto (next run)"
                    else:
                        auth_str = "🔴 Expired"
                elif telethon_revoked:
                    auth_str = f"🔴 Revoked ({rem_hours:.1f}h)"
                elif has_telethon:
                    auth_str = f"🟢 Auto ({rem_hours:.1f}h)"
                else:
                    auth_str = f"🟡 Manual ({rem_hours:.1f}h)"

            wallet_raw = summary.get("wallet") or (acc.get("wallet") or {}).get("address")
            wallet_str = short_wallet_address(wallet_raw)

            ref_meta = as_dict(acc.get("referral"))
            elig_snap = normalize_eligibility_snapshot(summary.get("eligibility") or acc.get("eligibility"))
            waiting_cnt = max(int(summary.get("friends_waiting") or 0), int(ref_meta.get("friends_waiting") or 0))
            pending_list = ref_meta.get("pending_referees")
            pending_cnt = len(pending_list) if isinstance(pending_list, list) else 0
            if elig_snap and elig_snap.get("eligible"):
                elig_compact = f"✅ Yes ({elig_snap['days']}d · {elig_snap['friends']} ref)"
            elif elig_snap:
                elig_raw = format_eligibility_summary(
                    elig_snap,
                    friends_waiting=waiting_cnt,
                    pending_referrals=pending_cnt,
                    short=False,
                )
                elig_compact = (
                    elig_raw.replace("⏳ Needs: ", "⏳ ")
                    .replace(" waiting", "w")
                    .replace(" pending", "p")
                    .replace(" friend", " ref")
                    .replace(" wallet", " wal")
                )
            else:
                elig_compact = "Not checked"

            disabled_tag = " · <i>Off</i>" if not is_enabled else ""
            idx_prefix = f"<code>{idx + 1}/{total_accs}</code> · " if total_accs > 1 else ""
            lines.append(f"👤 {idx_prefix}<b>{safe_name}</b>{disabled_tag}")

            raw_gram = summary.get("gram")
            if isinstance(raw_gram, (int, float)) and not isinstance(raw_gram, bool):
                gram_str = format_gram(raw_gram)
            else:
                gram_str = "Waiting..."

            lg_snap = normalize_league_snapshot(summary.get("league"))
            if lg_snap:
                league_str = html.escape(format_league_summary(lg_snap))
            else:
                league_str = "—" if has_synced else "Not synced"

            alloc_snap = normalize_allocation_snapshot(summary.get("alloc"))
            alloc_str = format_allocation_summary(alloc_snap)
            safety_snap = normalize_safety_snapshot(summary.get("safety"))
            safety_str = format_safety_summary(safety_snap)

            card_rows = []
            if safety_str:
                card_rows.append(f"🚨 <b>Alert:</b> <code>{html.escape(safety_str)}</code>")
            card_rows.append(f"💰 <b>Balance:</b> <code>{points_str}</code>")
            if alloc_str:
                card_rows.append(f"🎁 <b>$\u200bAGE:</b> <code>{html.escape(alloc_str)}</code>")
                if alloc_snap and alloc_snap["real"] and alloc_snap.get("won", 0) > 0:
                    won_v = alloc_snap["won"]
                    won_txt = format_compact_number(won_v) if won_v >= 100_000 else f"{won_v:,}"
                    card_rows.append(f"🎮 <b>Games Won:</b> <code>+{won_txt} $\u200bAGE</code>")
                if alloc_snap and alloc_snap["in"] and alloc_snap["after"] > 0:
                    after_v = alloc_snap["after"]
                    after_txt = format_compact_number(after_v) if after_v >= 100_000 else f"{after_v:,}"
                    card_rows.append(f"⚡ <b>Post-Snap:</b> <code>+{after_txt} pts</code>")
            card_rows.extend(
                [
                    f"🪙 <b>GRAM:</b> <code>{gram_str}</code>",
                    f"🏆 <b>League:</b> {league_str}",
                    f"🔐 <b>Session:</b> {auth_str}",
                    f"💎 <b>Wallet:</b> <code>{html.escape(wallet_str)}</code>",
                    f"🎯 <b>Elig:</b> {html.escape(elig_compact)}",
                    f"📅 <b>Streak:</b> {streak_str}",
                    f"🏦 <b>Vault:</b> {vault_str}",
                    f"🎰 <b>Spins:</b> {spins_str}",
                ]
            )
            if has_synced and h_tot == 0 and c_tot == 0 and boss_str == "Event Ended":
                card_rows.append("⚔️ <b>Events:</b> Event Ended")
            else:
                card_rows.append(f"⏳ <b>Hunt:</b> {codes_str}")
                card_rows.append(f"⚔️ <b>Boss:</b> {boss_str}")
            if summary.get("last_error"):
                err_txt = str(summary["last_error"]).strip()
                err_short = (err_txt[:21].rstrip() + "…") if len(err_txt) > 22 else err_txt
                card_rows.append(f"⚠️ <b>Error:</b> <code>{html.escape(err_short)}</code>")
            card_rows.append(f"🌐 <b>Proxy:</b> {proxy_str}")

            lines.append("<blockquote>" + "\n".join(card_rows) + "</blockquote>\n")

        if self._last_notice:
            lines.append(f"{self._last_notice}\n")

        lines.extend(self._render_hub_footer(accounts))

        keyboard: List[List[Dict[str, str]]] = []
        if accounts:
            top_btn = (
                {"text": "⏳ Running...", "callback_data": "noop"}
                if self.is_running_cycle
                else {"text": "🔄 Run Now", "callback_data": "run_now"}
            )
            row1 = [top_btn]
            if total_accs > 1:
                row1.append({"text": f"📋 Accounts ({total_accs})", "callback_data": "view_overview"})
            keyboard.append(row1)

            row2 = []
            if total_accs > 1:
                row2.append({"text": "◀ Prev", "callback_data": "acc_prev"})
                row2.append({"text": "Next ▶", "callback_data": "acc_next"})
            row2.append({"text": "⚙️ Settings", "callback_data": "view_settings"})
            keyboard.append(row2)

        pause_text = "▶️ Resume" if self.daemon_paused else "⏸️ Pause"
        if accounts:
            keyboard.append([
                {"text": "➕ Add", "callback_data": "add_account"},
                {"text": pause_text, "callback_data": "toggle_pause"},
                {"text": "🔄 Refresh", "callback_data": "refresh_dashboard"},
            ])
        else:
            keyboard.append([
                {"text": "➕ Add Account", "callback_data": "add_account"},
            ])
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
            short_i = self._safe_display_name(name_i, 18)
            marker = "▶" if i == idx else "•"
            s_i = self.account_summaries.get(name_i, {})
            if not acc_i.get("enabled", True):
                overview_rows.append(f"{marker} <b>{i + 1}. {short_i}</b> — <i>Disabled</i>")
            elif isinstance(s_i.get("final_points"), int):
                pts_i = s_i["final_points"]
                d_i = int(s_i.get("points_diff") or 0)
                d_txt = f" (+{d_i:,})" if d_i > 0 else (f" ({d_i:,})" if d_i < 0 else "")
                a_tot_i = allocation_total_tokens(s_i.get("alloc"))
                if a_tot_i > 0:
                    mid_badge = f"🎁 {format_compact_number(a_tot_i)}"
                else:
                    mid_badge = self._format_vault_status(s_i, short=True)
                e_short = format_eligibility_summary(
                    s_i.get("eligibility") or acc_i.get("eligibility"),
                    short=True,
                )
                e_part = f" · {e_short}" if e_short else ""
                sf_short = format_safety_summary(s_i.get("safety"), short=True)
                sf_part = f" · {sf_short}" if sf_short else ""
                err_flag = " · ⚠️" if s_i.get("last_error") else ""
                overview_rows.append(
                    f"{marker} <b>{i + 1}. {short_i}</b>\n"
                    f"   <code>{pts_i:,}</code>{d_txt} · {mid_badge}{e_part}{sf_part}{err_flag}"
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
        s = as_dict(acc.get("settings"))
        iv = as_dict(config.get("intervals"))
        qh_on = bool(iv.get("quiet_hours_enabled", False))
        sc_on = bool(iv.get("smart_claim_enabled", True))
        proxy_val = acc.get("proxy")
        proxy_short = html.escape(proxy_val.split("@")[-1]) if proxy_val else "Direct"

        lines = [
            "⚙️ <b>SETTINGS</b>",
            f"<blockquote>\n👤 <b>{acc_name}</b>\n🌐 <b>Proxy:</b> <code>{proxy_short}</code>\n</blockquote>",
            "<i>Tap any toggle below:</i>",
        ]

        def icon(val: bool) -> str:
            return "✅" if val else "❌"

        keyboard = [
            [
                {"text": f"Daily {icon(s.get('auto_daily', True))}", "callback_data": "tog:auto_daily"},
                {"text": f"Vault {icon(s.get('auto_vault', True))}", "callback_data": "tog:auto_vault"},
            ],
            [
                {"text": f"Hunt {icon(s.get('auto_hunt_codes', True))}", "callback_data": "tog:auto_hunt_codes"},
                {"text": f"Spins {icon(s.get('auto_spin', True))}", "callback_data": "tog:auto_spin"},
            ],
            [
                {"text": f"Tasks {icon(s.get('auto_tasks', True))}", "callback_data": "tog:auto_tasks"},
                {"text": f"Achieve {icon(s.get('auto_achievements', True))}", "callback_data": "tog:auto_achievements"},
            ],
            [
                {"text": f"Name Tag {icon(s.get('auto_tag', True))}", "callback_data": "tog:auto_tag"},
                {"text": f"Bio Link {icon(s.get('auto_bio', True))}", "callback_data": "tog:auto_bio"},
            ],
            [
                {"text": f"Tower {icon(s.get('auto_tower', False))}", "callback_data": "tog:auto_tower"},
                {"text": f"Boss {icon(s.get('auto_boss', True))}", "callback_data": "tog:auto_boss"},
            ],
            [
                {"text": f"Clock {icon(s.get('auto_clock', False))}", "callback_data": "tog:auto_clock"},
            ],
            [
                {"text": f"Wallet {icon(s.get('auto_wallet', True))}", "callback_data": "tog:auto_wallet"},
                {"text": f"Join TG {icon(s.get('auto_join_channels', True))}", "callback_data": "tog:auto_join_channels"},
            ],
            [
                {"text": f"Eligibility {icon(s.get('auto_eligibility', True))}", "callback_data": "tog:auto_eligibility"},
                {"text": "🔍 Check Elig", "callback_data": "check_elig_now"},
            ],
            [
                {"text": f"🌙 Quiet Hrs {icon(qh_on)}", "callback_data": "tog_global:quiet_hours_enabled"},
                {"text": f"⚡ Smart Claim {icon(sc_on)}", "callback_data": "tog_global:smart_claim_enabled"},
            ],
            [
                {"text": "🌐 Proxy", "callback_data": "view_proxy"},
                {"text": "🔐 Auth & Session", "callback_data": "view_auth"},
            ],
            [
                {"text": "🗑️ Remove", "callback_data": "view_confirm_delete"},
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
            tg_state = "⚪ Not linked"
        elif revoked:
            tg_state = "🔴 REVOKED"
        else:
            method = tg.get("login_method")
            tg_state = f"🟢 Active ({html.escape(method)})" if method else "🟢 Active"

        age_secs = init_data_age_seconds(acc.get("init_data", ""))
        if age_secs is None:
            init_txt = "🔴 Missing"
        elif age_secs >= 86400:
            init_txt = f"🔴 Expired ({age_secs / 3600:.1f}h)"
        else:
            init_txt = f"🟢 Valid ({max(0.0, 24.0 - age_secs / 3600):.1f}h)"

        dev = normalize_device_profile(tg.get("device"), acc.get("platform", "tdesktop"))
        dev_txt = (
            f"{html.escape(dev['device_model'])} ({html.escape(dev['app_version'])})"
            if dev
            else "Unpinned"
        )

        mt_proxy, use_mt = resolve_account_telethon_proxy(acc)
        mt_host = extract_proxy_host_and_subnet(mt_proxy)[0] if (use_mt and mt_proxy) else "Direct"
        http_proxy = normalize_proxy_url(acc.get("proxy"))
        http_host = extract_proxy_host_and_subnet(http_proxy)[0] if http_proxy else "Direct"
        eff_platform = resolve_default_telethon_platform(acc)
        plat_note = (
            f"{acc.get('platform', 'tdesktop')} → {eff_platform}"
            if eff_platform != str(acc.get("platform", "tdesktop")).lower()
            else str(acc.get("platform", "tdesktop"))
        )

        ref_meta = as_dict(acc.get("referral"))
        inv_url = ref_meta.get("invite_url") or (self.account_summaries.get(acc.get("name", "")) or {}).get("invite_url")
        inv_txt = "Cached ✅" if parse_myage_invite_link(inv_url) else "Not synced"
        ref_by = ref_meta.get("referred_by_name")

        card_rows = [
            f"📱 <b>Phone:</b> <code>{html.escape(str(phone))}</code>",
            f"⚙️ <b>Platform:</b> <code>{html.escape(plat_note)}</code>",
            f"🛰 <b>Telethon:</b> {tg_state}",
            f"🔑 <b>initData:</b> {init_txt}",
            f"💻 <b>Device:</b> <code>{dev_txt}</code>",
            f"🔗 <b>Invite:</b> {inv_txt}",
        ]
        if ref_by:
            card_rows.append(f"🤝 <b>Referred By:</b> <code>{html.escape(str(ref_by))}</code>")
        card_rows.extend([
            f"🛡️ <b>TG Route:</b> <code>{html.escape(str(mt_host))}</code>",
            f"🌐 <b>HTTP Proxy:</b> <code>{html.escape(str(http_host))}</code>",
        ])

        lines = [
            "🔐 <b>AUTH &amp; SESSION</b>",
            f"👤 <b>{acc_name}</b>",
            "<blockquote>\n" + "\n".join(card_rows) + "\n</blockquote>",
        ]
        if self._last_notice:
            lines.append(f"\n{self._last_notice}")
        if has_sess and use_mt and mt_proxy and not has_telethon_proxy_backend():
            lines.append("\n⚠️ <i><code>python-socks</code> missing — proxied TG paused.</i>")

        toggle_target = "Android" if str(acc.get("platform", "tdesktop")).lower() != "android" else "Desktop"
        keyboard: List[List[Dict[str, str]]] = [
            [
                {"text": "📲 Phone + OTP", "callback_data": "auth_start_otp"},
                {"text": "🔑 Paste initData", "callback_data": "auth_paste_init"},
            ],
            [
                {"text": "🧩 StringSession", "callback_data": "auth_import_session"},
                {"text": f"📱 Use {toggle_target}", "callback_data": "auth_toggle_platform"},
            ],
        ]
        if use_mt and mt_proxy:
            keyboard.append([
                {"text": "🔌 TG Direct", "callback_data": "auth_tg_direct"},
                {"text": "🛡️ TG Proxy", "callback_data": "auth_tg_proxy_set"},
            ])
        else:
            route_row = [{"text": "🛡️ Set TG Proxy", "callback_data": "auth_tg_proxy_set"}]
            if http_proxy:
                route_row.append({"text": "🌐 Match HTTP", "callback_data": "auth_tg_use_http"})
            keyboard.append(route_row)

        orphans = find_orphan_sqlite_sessions(config, session_dir="sessions")
        orphan_lbl = f"🧹 Clean Orphans ({len(orphans)})" if orphans else "🧹 Clean Orphans"
        keyboard.append([{"text": orphan_lbl, "callback_data": "clean_orphan_sessions"}])

        keyboard.append([
            {"text": "◀ Settings", "callback_data": "view_settings"},
            {"text": "🏠 Main Hub", "callback_data": "view_main"},
        ])
        return "\n".join(lines), keyboard

    def render_proxy_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        proxy = acc.get("proxy")
        pool = load_proxy_pool()
        proxy_disp = f"<code>{html.escape(str(proxy).split('@')[-1])}</code>" if proxy else "<i>Direct (None)</i>"

        lines = [
            "🌐 <b>PROXY MANAGEMENT</b>",
            f"👤 <b>{acc_name}</b>",
            "<blockquote>\n"
            f"🌐 <b>Current:</b> {proxy_disp}\n"
            f"📦 <b>Pool:</b> {len(pool)} in <code>proxies.txt</code>\n"
            "</blockquote>",
        ]
        if not proxy:
            lines.append("<i>Formats: <code>IP:PORT:USER:PASS</code> or <code>socks5://user:pass@host:port</code></i>")

        keyboard: List[List[Dict[str, str]]] = []
        if pool:
            keyboard.append([{"text": f"🎲 Auto-Pick Pool ({len(pool)})", "callback_data": "proxy_auto_assign"}])
        keyboard.append([
            {"text": "✏️ Set Proxy", "callback_data": "proxy_set"},
            {"text": "➕ Add Pool", "callback_data": "proxy_pool_add"},
        ])
        if proxy:
            keyboard.append([{"text": "🗑️ Remove Proxy", "callback_data": "proxy_remove"}])
        keyboard.append([{"text": "◀ Settings", "callback_data": "view_settings"}])
        return "\n".join(lines), keyboard

    def render_confirm_delete_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        _, acc = self._get_selected_account(config)
        if not acc:
            return self.render_main_view(config)

        acc_name = html.escape(acc.get("name", "Account"))
        has_tg = bool((acc.get("telethon") or {}).get("session_str"))
        lines = [
            "⚠️ <b>REMOVE ACCOUNT</b>",
            f"👤 <b>{acc_name}</b>",
            "<blockquote>\n"
            "• Removes entry from <code>config.json</code>\n"
            "• Deletes <code>sessions/tg_*.session</code>\n"
            "• Clears cooldowns\n"
            "• Keeps <code>wallets.json</code> safe ✅\n"
            "</blockquote>",
        ]
        if has_tg:
            lines.append("<i>Use <b>Remove &amp; Log Out TG</b> to also drop this device from Telegram.</i>")

        keyboard: List[List[Dict[str, str]]] = [
            [{"text": "✅ Remove Local Session", "callback_data": "confirm_delete_yes"}],
        ]
        if has_tg:
            keyboard.append([{"text": "🚪 Remove & Log Out TG", "callback_data": "confirm_delete_logout"}])
        keyboard.append([{"text": "◀ Cancel", "callback_data": "view_settings"}])
        return "\n".join(lines), keyboard

    def _resolve_add_flow_state(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """Computes resolved referrer, platform, TG route, and HTTP proxy isolation preview for Add Account view."""
        needy, all_cands = get_referrer_candidates(config, summaries=self.account_summaries)
        mode = self._add_flow.get("referrer_mode") or "auto"
        ref_idx = self._add_flow.get("referrer_idx")

        selected: Optional[Dict[str, Any]] = None
        if mode == "none":
            selected = None
        elif mode == "manual" and ref_idx is not None:
            for c in all_cands:
                if c["idx"] == ref_idx:
                    selected = c
                    break
            if selected is None:
                mode = "auto"
                self._add_flow["referrer_mode"] = "auto"
                self._add_flow["referrer_idx"] = None
                selected = needy[0] if needy else None
        else:
            selected = needy[0] if needy else None

        platform = self._add_flow.get("platform") or resolve_default_telethon_platform(None)
        tg_dedicated = load_proxy_pool("proxies_tg.txt")
        use_tg_proxy = self._add_flow.get("use_tg_proxy")
        if use_tg_proxy is None:
            use_tg_proxy = bool(tg_dedicated)

        avoid_hosts = {selected["http_host"]} if (selected and selected.get("http_host")) else set()
        avoid_subnets = {selected["http_subnet"]} if (selected and selected.get("http_subnet")) else set()

        mt_proxy: Optional[str] = None
        if use_tg_proxy:
            tg_pool_file = "proxies_tg.txt" if tg_dedicated else "proxies.txt"
            mt_proxy = pick_unused_proxy(
                config,
                pool_path=tg_pool_file,
                cooldown_file=self.COOLDOWN_FILE,
                avoid_hosts=avoid_hosts,
                avoid_subnets=avoid_subnets,
            )
            if not mt_proxy:
                use_tg_proxy = False

        http_pool = load_proxy_pool("proxies.txt")
        distinct_http_ok, candidate_http = has_distinct_proxy_available(
            config,
            avoid_hosts=avoid_hosts,
            avoid_subnets=avoid_subnets,
            pool_path="proxies.txt",
            cooldown_file=self.COOLDOWN_FILE,
        )

        return {
            "mode": mode,
            "selected": selected,
            "needy": needy,
            "all_cands": all_cands,
            "platform": platform,
            "use_tg_proxy": bool(use_tg_proxy and mt_proxy),
            "mt_proxy": mt_proxy if (use_tg_proxy and mt_proxy) else None,
            "http_pool_count": len(http_pool),
            "distinct_http_ok": distinct_http_ok,
            "candidate_http": candidate_http,
            "has_tg_pool": bool(load_mtproto_proxy_pool()),
        }

    def render_add_account_view(self, config: Dict[str, Any]) -> tuple[str, List[List[Dict[str, str]]]]:
        st = self._resolve_add_flow_state(config)
        sel = st["selected"]
        needy = st["needy"]
        all_cands = st["all_cands"]

        if sel:
            tag = "auto" if st["mode"] == "auto" else "manual"
            ref_txt = (
                f"<b>{html.escape(self._short_label(sel['name'], 22))}</b> "
                f"({sel['friends']}/{sel['friends_need']} ref · {tag})"
            )
        elif st["mode"] == "none":
            ref_txt = "🚫 Direct (No Ref)"
        elif not all_cands:
            ref_txt = "⚠️ No cached invites yet"
        else:
            ref_txt = "✅ All accounts covered (Direct)"

        mt_host = (
            extract_proxy_host_and_subnet(st["mt_proxy"])[0]
            if (st["use_tg_proxy"] and st["mt_proxy"])
            else "Direct"
        )

        if st["http_pool_count"] == 0:
            http_txt = "⚠️ Pool empty (Direct)"
        elif sel and not st["distinct_http_ok"]:
            http_txt = "⚠️ No distinct /24 proxy left!"
        elif st["candidate_http"]:
            cand_host = extract_proxy_host_and_subnet(st["candidate_http"])[0] or "Proxy"
            http_txt = f"✅ <code>{html.escape(cand_host)}</code>"
        else:
            http_txt = "⚠️ Direct"

        enabled_existing = [a for a in (config.get("accounts") or []) if isinstance(a, dict) and a.get("enabled", True)]
        unsynced_cnt = sum(
            1 for a in enabled_existing
            if not parse_myage_invite_link(
                as_dict(a.get("referral")).get("invite_url")
                or as_dict(self.account_summaries.get(a.get("name", ""))).get("invite_url")
            )
        )

        card_rows = [
            f"🎯 <b>Referrer:</b> {ref_txt}",
            f"📱 <b>Platform:</b> <code>{html.escape(st['platform'])}</code>",
            f"🛡️ <b>TG Route:</b> <code>{html.escape(str(mt_host))}</code>",
            f"🌐 <b>HTTP Proxy:</b> {http_txt}",
        ]
        lines = [
            "➕ <b>ADD NEW ACCOUNT</b>",
            "<blockquote>\n" + "\n".join(card_rows) + "\n</blockquote>",
        ]
        if sel and sel.get("parsed_invite", {}).get("mode") == "main_app" and not has_main_webview_support():
            lines.append(
                "\n🛑 <b>Server Telethon too old for ?startapp= referrals!</b> "
                "Run <code>pip install -U telethon</code> first."
            )
        if unsynced_cnt > 0:
            lines.append(
                f"\n⚠️ <i>{unsynced_cnt} account(s) haven't synced invite links yet (tap Check Elig first).</i>"
            )
        elif needy:
            lines.append(f"\n<i>{len(needy)} account(s) still need 1 friend for eligibility.</i>")

        keyboard: List[List[Dict[str, str]]] = [
            [
                {"text": "📲 Phone + OTP", "callback_data": "add_start_otp"},
                {"text": "🧩 StringSession", "callback_data": "add_start_session"},
            ],
            [
                {"text": "🔑 Paste initData", "callback_data": "add_acc_init"},
            ],
        ]

        if all_cands:
            ref_row = [{"text": "🔄 Switch Ref", "callback_data": "add_cycle_referrer"}]
            if sel:
                ref_row.append({"text": "🚫 No Ref", "callback_data": "add_clear_referrer"})
            else:
                ref_row.append({"text": "🎯 Auto Ref", "callback_data": "add_auto_referrer"})
            keyboard.append(ref_row)

        plat_lbl = "Android" if st["platform"] == "android" else "Desktop"
        tg_lbl = "Proxy" if st["use_tg_proxy"] else "Direct"
        keyboard.append([
            {"text": f"📱 {plat_lbl}", "callback_data": "add_toggle_platform"},
            {"text": f"🛡️ TG: {tg_lbl}", "callback_data": "add_toggle_tg_route"},
        ])
        keyboard.append([{"text": "◀ Back to Hub", "callback_data": "view_main"}])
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
            elif self.active_view == "proxy":
                text, keyboard = self.render_proxy_view(cfg)
            elif self.active_view == "confirm_delete":
                text, keyboard = self.render_confirm_delete_view(cfg)
            elif self.active_view == "add_account":
                text, keyboard = self.render_add_account_view(cfg)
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

    async def _close_pending_auth_helper(self, helper: Any = None) -> None:
        target = helper if helper is not None else self._pending_auth.pop("otp_helper", None)
        close_fn = getattr(target, "close", None)
        if callable(close_fn):
            try:
                maybe_coro = close_fn()
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro
            except Exception:
                pass

    def _reset_pending_auth(self) -> None:
        helper = self._pending_auth.pop("otp_helper", None)
        self.user_state = None
        self._pending_auth.clear()
        if helper is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._close_pending_auth_helper(helper))
            except RuntimeError:
                pass

    async def _send_hub_otp_code(
        self, chat_id: str, phone: str, user_msg_id: Optional[int] = None
    ) -> None:
        if user_msg_id:
            await self.delete_message(chat_id, user_msg_id)
        await self._close_pending_auth_helper()
        pending = dict(self._pending_auth)
        otp = TelethonOTPLogin(
            api_id=pending["api_id"],
            api_hash=pending["api_hash"],
            phone=phone,
            proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
            platform=pending.get("platform", "tdesktop"),
            device_profile=pending.get("device_profile"),
            keep_connected=True,
            invite_url=pending.get("invite_url"),
            existing_tg_ids=set(pending.get("existing_tg_ids") or []) or None,
            referrer_tg_id=pending.get("referrer_tg_id"),
        )
        try:
            sent = await otp.send_code()
        except Exception as e:
            await self._close_pending_auth_helper(otp)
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
            "otp_helper": otp,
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

        avoid_hosts = {pending["referrer_http_host"]} if (matched_idx is None and pending.get("referrer_http_host")) else None
        avoid_subnets = {pending["referrer_http_subnet"]} if (matched_idx is None and pending.get("referrer_http_subnet")) else None
        was_new_account = matched_idx is None

        # Fail-closed referral guard: if a referrer was requested for a brand-new account and
        # Telegram did NOT embed start_param into signed initData, NEVER call POST /api/session
        # and NEVER leave it enabled (calling /api/session without start_param would permanently
        # register the account on My Age with no referrer).
        referral_failed_closed = bool(
            was_new_account
            and pending.get("invite_url")
            and not res.get("referral_blocked_reason")
            and not res.get("referral_param_embedded")
        )

        saved_idx = upsert_account_record(
            cfg,
            name=res.get("tg_name") or pending.get("account_name") or "Account",
            init_data="" if referral_failed_closed else (res.get("init_data") or ""),
            link_idx=matched_idx,
            proxy_url=None,
            user_agent=pinned_ua,
            auto_assign_proxy=was_new_account,
            platform=target_platform,
            telethon_cfg=telethon_cfg,
            avoid_proxy_hosts=avoid_hosts,
            avoid_proxy_subnets=avoid_subnets,
        )
        if pinned_ua and 0 <= saved_idx < len(cfg["accounts"]):
            cfg["accounts"][saved_idx]["user_agent"] = pinned_ua
        if referral_failed_closed and 0 <= saved_idx < len(cfg["accounts"]):
            cfg["accounts"][saved_idx]["enabled"] = False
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

        # Lightweight first POST /api/session handshake for brand-new accounts to lock in
        # Telegram-signed start_param attribution immediately via the new account's own proxy.
        notice: Optional[str] = None
        if referral_failed_closed:
            ref_err = res.get("referral_error") or "Telegram did not embed start_param into initData"
            ref_name = pending.get("referrer_name") or "Referrer"
            log.warning(f"Referral fail-closed for {saved_name} (kept untouched on My Age): {ref_err}")
            notice = (
                f"🛑 <i>Saved <b>{html.escape(saved_name)}</b> <b>PAUSED (untouched on My Age)</b> because "
                f"referral <code>start_param</code> failed to attach ({html.escape(str(ref_err))}). "
                f"Slot kept open for <b>{html.escape(ref_name)}</b> — upgrade Telethon or retry so the referral is not wasted.</i>"
            )
        elif was_new_account and res.get("init_data"):
            from core.api import MyAgeAPI

            handshake_client = MyAgeClient(
                init_data=res["init_data"],
                platform=saved_acc.get("platform", target_platform),
                proxy=normalize_proxy_url(saved_acc.get("proxy")),
                user_agent=saved_acc.get("user_agent"),
            )
            try:
                s_resp = as_dict(await MyAgeAPI(handshake_client).get_session())
                self._record_session_snapshot(saved_name, s_resp)
                cfg = self.load_config()
                accs_now = cfg.get("accounts", [])
                if 0 <= saved_idx < len(accs_now):
                    acc_now = accs_now[saved_idx]
                    ref_now = dict(as_dict(acc_now.get("referral")))
                    parsed_own_inv = parse_myage_invite_link(s_resp.get("invite"))
                    if parsed_own_inv:
                        ref_now["invite_url"] = parsed_own_inv["url"]
                    fr_obj = as_dict(s_resp.get("friends"))
                    if "count" in fr_obj:
                        ref_now["friends_count"] = int(fr_obj.get("count") or 0)
                    if "waiting" in fr_obj:
                        ref_now["friends_waiting"] = int(fr_obj.get("waiting") or 0)

                    welcome_claimed = bool(as_dict(s_resp.get("welcome")).get("claimed"))
                    req_invite = pending.get("invite_url")
                    ref_name = pending.get("referrer_name") or "Referrer"
                    blocked_reason = res.get("referral_blocked_reason")
                    param_embedded = bool(res.get("referral_param_embedded"))

                    if req_invite:
                        if blocked_reason == "self_referral":
                            notice = "🛡️ <i>Self-referral prevented — opened direct WebView.</i>"
                        elif blocked_reason == "existing_account":
                            notice = "ℹ️ <i>Account already existed in config — updated without referral.</i>"
                        elif welcome_claimed:
                            notice = (
                                f"ℹ️ <i>Added <b>{html.escape(saved_name)}</b>, but it already used My Age before "
                                f"— slot kept open for <b>{html.escape(ref_name)}</b>.</i>"
                            )
                        elif param_embedded:
                            ref_tg_id = pending.get("referrer_tg_id")
                            ref_slot_idx = pending.get("referrer_idx")
                            resolved_ref_idx: Optional[int] = None
                            for r_i, r_acc in enumerate(accs_now):
                                r_uid = extract_tg_user_id(r_acc.get("init_data", "")) or (r_acc.get("telethon") or {}).get("tg_id")
                                if ref_tg_id is not None and r_uid == ref_tg_id:
                                    resolved_ref_idx = r_i
                                    break
                            if resolved_ref_idx is None and isinstance(ref_slot_idx, int) and 0 <= ref_slot_idx < len(accs_now):
                                resolved_ref_idx = ref_slot_idx

                            ref_now["referred_by_tg_id"] = ref_tg_id
                            ref_now["referred_by_name"] = ref_name
                            ref_now["referred_at"] = int(time.time())
                            if resolved_ref_idx is not None and resolved_ref_idx != saved_idx:
                                record_pending_referral(cfg, resolved_ref_idx, target_uid, saved_name)
                            notice = (
                                f"🤝 <i>Added <b>{html.escape(saved_name)}</b> via <b>{html.escape(ref_name)}</b>'s invite! "
                                "Tap Run Now (turn Auto-Join TG ON in Settings if Step 1 includes channel tasks).</i>"
                            )
                        else:
                            notice = (
                                f"⚠️ <i>Added <b>{html.escape(saved_name)}</b>, but Telegram did not embed start_param "
                                f"— referrer slot kept open for <b>{html.escape(ref_name)}</b>.</i>"
                            )
                    else:
                        notice = f"✅ <i>Added new account <b>{html.escape(saved_name)}</b> (Direct mode).</i>"

                    if ref_now:
                        acc_now["referral"] = ref_now
                    self.save_config(cfg)
            except Exception as hs_err:
                log.warning(f"Post-login My Age handshake note for {saved_name}: {hs_err}")
                notice = f"✅ <i>Added <b>{html.escape(saved_name)}</b> (first sync will run next cycle).</i>"
            finally:
                await handshake_client.close()
        elif pending.get("invite_url") and not was_new_account:
            notice = f"ℹ️ <i><b>{html.escape(saved_name)}</b> already exists in config — refreshed session in-place (no referral applied).</i>"

        self._last_notice = notice
        await self._close_pending_auth_helper()
        await self._cleanup_prompt(chat_id, user_msg_id)
        self._reset_pending_auth()
        self.selected_account_idx = saved_idx
        self.active_view = "main" if was_new_account else "auth"
        self._save_state()
        await self.update_dashboard()
        return saved_idx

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

        if data not in ("refresh_dashboard", "noop") and not data.startswith(("tog:", "tog_global:")):
            self._last_notice = None

        preserve_auth_callbacks = {"otp_use_saved_phone"}
        if (
            self.user_state is not None
            and not data.startswith("tog:")
            and data != "cancel_input"
            and data not in preserve_auth_callbacks
        ):
            await self._close_pending_auth_helper()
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
            "view_proxy",
            "view_confirm_delete",
        ):
            view_map = {
                "view_main": "main",
                "view_overview": "overview",
                "view_settings": "settings",
                "view_auth": "auth",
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
                default_val = False if key in ("auto_tower", "auto_clock") else True
                current_val = settings.get(key, default_val)
                settings[key] = not current_val
                self.save_config(cfg)
                if key == "auto_join_channels" and settings[key]:
                    clear_account_channel_cooldowns(
                        account_key_for_config(acc),
                        cooldown_file=self.COOLDOWN_FILE,
                        fallback_name_key=f"name:{acc.get('name', 'Account')}",
                    )
                await self.answer_callback_query(cb_id, f"Toggled {key}!")
                await self.update_dashboard()

        elif data.startswith("tog_global:"):
            gkey = data.split("tog_global:", 1)[1]
            if gkey in ("quiet_hours_enabled", "smart_claim_enabled"):
                cfg = self.load_config()
                intervals = cfg.setdefault("intervals", {})
                default_val = False if gkey == "quiet_hours_enabled" else True
                new_val = not bool(intervals.get(gkey, default_val))
                intervals[gkey] = new_val
                self.save_config(cfg)
                if gkey == "quiet_hours_enabled":
                    if not new_val:
                        self.is_in_quiet_hours = False
                    toast = "🌙 Quiet Hours ON" if new_val else "☀️ Quiet Hours OFF — running 24/7"
                else:
                    toast = "⚡ Smart Claim ON" if new_val else "⚡ Smart Claim OFF"
                await self.answer_callback_query(cb_id, toast)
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

        elif data in ("confirm_delete_yes", "confirm_delete_logout"):
            logout_tg = data == "confirm_delete_logout"
            cfg = self.load_config()
            accs = cfg.get("accounts", [])
            idx, acc = self._get_selected_account(cfg)
            notice_msg = "Account removed."
            if acc:
                removed = accs.pop(idx)
                removed_name = removed.get("name", "Account")
                tg = removed.get("telethon") if isinstance(removed.get("telethon"), dict) else {}
                rem_uid = tg.get("tg_id")
                if rem_uid is None:
                    rem_uid = extract_tg_user_id(removed.get("init_data", ""))

                logout_note = ""
                if logout_tg and tg.get("session_str") and HAS_TELETHON:
                    api_id, api_hash = resolve_telethon_app_creds(cfg, account_cfg=removed)
                    mt_proxy, use_mt = resolve_account_telethon_proxy(removed)
                    if api_id and api_hash:
                        auth_helper = TelethonAuth(
                            api_id=api_id,
                            api_hash=api_hash,
                            session_str=tg.get("session_str"),
                            session_file=tg.get("session_file"),
                            phone=tg.get("phone"),
                            tg_id=rem_uid,
                            proxy=mt_proxy if use_mt else None,
                            platform=removed.get("platform", "tdesktop"),
                            use_proxy=bool(use_mt and mt_proxy),
                            device_profile=tg.get("device"),
                            bot_peer=tg.get("bot_peer"),
                        )
                        try:
                            ok_out, out_st = await asyncio.wait_for(auth_helper.logout_session(), timeout=15.0)
                            if ok_out:
                                logout_note = " · TG device logged out ✅"
                            else:
                                logout_note = f" · TG logout skipped ({out_st})"
                        except Exception as out_err:
                            logout_note = f" · TG logout skipped ({type(out_err).__name__})"

                self.account_summaries.pop(removed_name, None)
                self.save_config(cfg)

                wiped_cnt = wipe_account_sqlite_session(
                    tg_id=rem_uid,
                    phone=tg.get("phone"),
                    session_dir="sessions",
                    session_file=tg.get("session_file"),
                    session_str=tg.get("session_str"),
                )
                clear_account_cooldowns(
                    account_key_for_config(removed),
                    cooldown_file=self.COOLDOWN_FILE,
                    fallback_name_key=f"name:{removed_name}",
                )
                self.selected_account_idx = max(0, min(idx, len(accs) - 1)) if accs else 0
                sess_note = f" · deleted {wiped_cnt} session file(s)" if wiped_cnt > 0 else ""
                notice_msg = f"Removed {removed_name}"
                self._last_notice = (
                    f"🗑️ <i>Removed <b>{html.escape(removed_name)}</b>{sess_note}{html.escape(logout_note)} "
                    "(wallets.json preserved).</i>"
                )
            self.active_view = "main"
            self._save_state()
            await self.answer_callback_query(cb_id, notice_msg)
            await self.update_dashboard()

        elif data == "clean_orphan_sessions":
            cfg = self.load_config()
            removed_files = cleanup_orphan_sqlite_sessions(cfg, session_dir="sessions")
            if removed_files:
                toast = f"Cleaned {len(removed_files)} orphan session file(s)!"
                self._last_notice = f"🧹 <i>Deleted {len(removed_files)} orphan session file(s) from <code>sessions/</code>.</i>"
            else:
                toast = "No orphan session files found."
                self._last_notice = "🧹 <i>No orphan <code>tg_*.session</code> files found — sessions folder is clean.</i>"
            await self.answer_callback_query(cb_id, toast)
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
            self.user_state = "waiting_for_proxy_pool"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "📦 <b>Add Proxies to Pool (proxies.txt)</b>\n\n"
                "Paste one or multiple proxy lines (<code>IP:PORT:USER:PASS</code> or URLs). "
                "New accounts will auto-pick unused proxies from this pool.\n\n"
                "<i>(Send /cancel to abort)</i>"
            )

        elif data == "cancel_input":
            await self._close_pending_auth_helper()
            self._reset_pending_auth()
            await self._cleanup_prompt(chat_id)
            await self.answer_callback_query(cb_id, "Cancelled.")
            await self.update_dashboard()

        elif data in ("add_acc_init", "auth_paste_init"):
            await self._close_pending_auth_helper()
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

        elif data == "add_account":
            self._add_flow["referrer_mode"] = "auto"
            self._add_flow["referrer_idx"] = None
            self.active_view = "add_account"
            self._save_state()
            await self.answer_callback_query(cb_id)
            await self.update_dashboard()

        elif data == "add_cycle_referrer":
            cfg = self.load_config()
            st = self._resolve_add_flow_state(cfg)
            all_cands = st["all_cands"]
            if not all_cands:
                await self.answer_callback_query(cb_id, "No cached invite links yet — run 1 cycle first.")
                return
            cur_idx = st["selected"]["idx"] if st["selected"] else None
            pos = next((i for i, c in enumerate(all_cands) if c["idx"] == cur_idx), -1)
            nxt = all_cands[(pos + 1) % len(all_cands)]
            self._add_flow["referrer_mode"] = "manual"
            self._add_flow["referrer_idx"] = nxt["idx"]
            await self.answer_callback_query(cb_id, f"Referrer: {nxt['name']}")
            await self.update_dashboard()

        elif data == "add_clear_referrer":
            self._add_flow["referrer_mode"] = "none"
            self._add_flow["referrer_idx"] = None
            await self.answer_callback_query(cb_id, "Switched to Direct (no referral).")
            await self.update_dashboard()

        elif data == "add_auto_referrer":
            self._add_flow["referrer_mode"] = "auto"
            self._add_flow["referrer_idx"] = None
            await self.answer_callback_query(cb_id, "Auto-picking neediest referrer.")
            await self.update_dashboard()

        elif data == "add_toggle_platform":
            cur_plat = self._add_flow.get("platform") or resolve_default_telethon_platform(None)
            new_plat = "android" if cur_plat != "android" else "tdesktop"
            self._add_flow["platform"] = new_plat
            await self.answer_callback_query(cb_id, f"New account platform: {new_plat}")
            await self.update_dashboard()

        elif data == "add_toggle_tg_route":
            cfg = self.load_config()
            st = self._resolve_add_flow_state(cfg)
            if not st["use_tg_proxy"]:
                if not st["has_tg_pool"]:
                    await self.answer_callback_query(cb_id, "No proxies in proxies_tg.txt or proxies.txt.")
                    return
                if not has_telethon_proxy_backend():
                    await self.answer_callback_query(cb_id, "python-socks missing — keeping TG Direct.")
                    return
                self._add_flow["use_tg_proxy"] = True
                await self.answer_callback_query(cb_id, "TG MTProto route: Unique Proxy")
            else:
                self._add_flow["use_tg_proxy"] = False
                await self.answer_callback_query(cb_id, "TG MTProto route: Direct (VPS IP)")
            await self.update_dashboard()

        elif data in ("add_start_otp", "add_start_session"):
            if not HAS_TELETHON:
                await self.answer_callback_query(cb_id, "Telethon is not installed on the server.")
                return
            cfg = self.load_config()
            api_id, api_hash = resolve_telethon_app_creds(cfg)
            if not api_id or not api_hash:
                await self.answer_callback_query(cb_id, "TELEGRAM_API_ID/HASH not configured in .env.")
                return
            st = self._resolve_add_flow_state(cfg)
            if st["use_tg_proxy"] and st["mt_proxy"] and not has_telethon_proxy_backend():
                await self.answer_callback_query(cb_id, "python-socks missing! Switch TG route to Direct.")
                return
            eff_platform = st["platform"]
            pinned_device = pick_unique_telethon_device(
                cfg,
                seed=f"new:{int(time.time())}",
                platform=eff_platform,
            )
            sel_ref = st["selected"]
            existing_ids = collect_existing_tg_ids(cfg)
            self._pending_auth = {
                "mode": "new",
                "account_idx": None,
                "account_name": "New Account",
                "platform": eff_platform,
                "api_id": api_id,
                "api_hash": api_hash,
                "mtproto_proxy": st["mt_proxy"] if st["use_tg_proxy"] else None,
                "use_proxy": bool(st["use_tg_proxy"] and st["mt_proxy"]),
                "device_profile": pinned_device,
                "invite_url": sel_ref["invite_url"] if sel_ref else None,
                "referrer_idx": sel_ref["idx"] if sel_ref else None,
                "referrer_tg_id": sel_ref["tg_id"] if sel_ref else None,
                "referrer_name": sel_ref["name"] if sel_ref else None,
                "referrer_http_host": sel_ref["http_host"] if sel_ref else None,
                "referrer_http_subnet": sel_ref["http_subnet"] if sel_ref else None,
                "existing_tg_ids": sorted(existing_ids),
            }
            ref_line = (
                f"🎯 Referrer: <b>{html.escape(sel_ref['name'])}</b> ({sel_ref['friends']}/{sel_ref['friends_need']} friend)\n"
                if sel_ref
                else "🎯 Referrer: <i>Direct (No Referral)</i>\n"
            )
            mt_lbl = (
                extract_proxy_host_and_subnet(st["mt_proxy"])[0]
                if (st["use_tg_proxy"] and st["mt_proxy"])
                else "Direct (VPS IP)"
            )
            await self.answer_callback_query(cb_id)
            if data == "add_start_otp":
                self.user_state = "waiting_for_otp_phone"
                await self._send_prompt(
                    "📲 <b>Add New Account via Phone + OTP</b>\n\n"
                    f"{ref_line}"
                    f"Platform: <code>{html.escape(eff_platform)}</code>\n"
                    f"Device Profile: <code>{html.escape(pinned_device['device_model'])}</code>\n"
                    f"TG Route: <code>{html.escape(str(mt_lbl))}</code>\n\n"
                    "Send the new account's phone number with country code (e.g. <code>+234...</code>):",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
            else:
                self.user_state = "waiting_for_string_session"
                await self._send_prompt(
                    "🧩 <b>Add New Account via StringSession</b>\n\n"
                    f"{ref_line}"
                    f"Platform: <code>{html.escape(eff_platform)}</code>\n"
                    f"TG Route: <code>{html.escape(str(mt_lbl))}</code>\n\n"
                    "Paste a valid Telethon <code>StringSession</code> below.\n"
                    "<i>Your message will be deleted immediately after verification.</i>",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )

        elif data == "check_elig_now":
            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if not acc:
                await self.answer_callback_query(cb_id, "No account selected.")
                return
            await self.answer_callback_query(cb_id, "🔍 Checking $AGE eligibility...")
            from bot import AccountWorker

            worker = AccountWorker(
                acc,
                notifier=None,
                full_config=cfg,
                config_file=self.CONFIG_FILE,
                cooldown_file=self.COOLDOWN_FILE,
            )
            try:
                res = await worker.check_eligibility_now(quiet=False)
            except Exception as e:
                res = {"success": False, "error": str(e)}
            finally:
                await worker.close()
            acc_name = acc.get("name", "Account")
            if res.get("success") and res.get("eligibility"):
                snap = res["eligibility"]
                prev = dict(self.account_summaries.get(acc_name) or {})
                prev["eligibility"] = snap
                if res.get("invite_url"):
                    prev["invite_url"] = res["invite_url"]
                prev["friends_waiting"] = int(res.get("friends_waiting") or 0)
                self.account_summaries[acc_name] = prev
                self._last_notice = f"🎯 <i>{html.escape(acc_name)}: {html.escape(format_eligibility_summary(snap, friends_waiting=prev['friends_waiting']))}</i>"
                self.active_view = "main"
                self._save_state()
            else:
                self._last_notice = f"⚠️ <i>Eligibility check failed: {html.escape(str(res.get('error') or 'Unknown error'))}</i>"
            await self.update_dashboard()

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

        elif data == "auth_start_otp":
            if not HAS_TELETHON:
                await self.answer_callback_query(cb_id, "Telethon is not installed on the server.")
                return
            cfg = self.load_config()
            idx, acc = self._get_selected_account(cfg)
            if not acc:
                await self.answer_callback_query(cb_id, "No account selected.")
                return
            api_id, api_hash = resolve_telethon_app_creds(cfg, account_cfg=acc)
            if not api_id or not api_hash:
                await self.answer_callback_query(cb_id, "TELEGRAM_API_ID/HASH not configured in .env.")
                return
            mt_proxy, use_mt = resolve_account_telethon_proxy(acc)
            if use_mt and mt_proxy and not has_telethon_proxy_backend():
                await self.answer_callback_query(cb_id, "python-socks missing! Switch TG to Direct or install requirements.")
                return

            revoked = self._is_account_telethon_revoked(acc)
            eff_platform = resolve_default_telethon_platform(acc)
            saved_phone = normalize_phone((acc.get("telethon") or {}).get("phone"))
            base_seed = saved_phone or str(idx)
            dev_seed = f"{base_seed}:{int(time.time())}" if revoked else base_seed
            pinned_device = pick_unique_telethon_device(
                cfg,
                seed=dev_seed,
                platform=eff_platform,
                exclude_account_idx=None if revoked else idx,
            )
            self._pending_auth = {
                "account_idx": idx,
                "account_name": acc.get("name", "Account"),
                "platform": eff_platform,
                "api_id": api_id,
                "api_hash": api_hash,
                "mtproto_proxy": mt_proxy if use_mt else None,
                "use_proxy": bool(use_mt and mt_proxy),
                "device_profile": pinned_device,
                "saved_phone": saved_phone,
            }
            self.user_state = "waiting_for_otp_phone"
            await self.answer_callback_query(cb_id)
            kb = []
            if saved_phone:
                kb.append([{"text": f"📲 Send Code to {saved_phone}", "callback_data": "otp_use_saved_phone"}])
            kb.append([{"text": "❌ Cancel", "callback_data": "cancel_input"}])
            mt_lbl = extract_proxy_host_and_subnet(mt_proxy)[0] if (use_mt and mt_proxy) else "Direct (VPS IP)"
            await self._send_prompt(
                "📲 <b>Re-Link Account via Phone + OTP</b>\n\n"
                f"Account: <b>{html.escape(acc.get('name', 'Account'))}</b>\n"
                f"Platform: <code>{html.escape(eff_platform)}</code>\n"
                f"Device Profile: <code>{html.escape(pinned_device['device_model'])}</code>\n"
                f"TG Route: <code>{html.escape(str(mt_lbl))}</code>\n\n"
                "Send your phone number with country code (e.g. <code>+234...</code>) or tap below:",
                reply_markup={"inline_keyboard": kb},
            )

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

        elif data == "auth_import_session":
            if not HAS_TELETHON:
                await self.answer_callback_query(cb_id, "Telethon is not installed on the server.")
                return
            cfg = self.load_config()
            idx, acc = self._get_selected_account(cfg)
            if not acc:
                await self.answer_callback_query(cb_id, "No account selected.")
                return
            api_id, api_hash = resolve_telethon_app_creds(cfg, account_cfg=acc)
            if not api_id or not api_hash:
                await self.answer_callback_query(cb_id, "TELEGRAM_API_ID/HASH not configured in .env.")
                return
            mt_proxy, use_mt = resolve_account_telethon_proxy(acc)
            if use_mt and mt_proxy and not has_telethon_proxy_backend():
                await self.answer_callback_query(cb_id, "python-socks missing! Switch TG to Direct or install requirements.")
                return
            revoked = self._is_account_telethon_revoked(acc)
            eff_platform = resolve_default_telethon_platform(acc)
            saved_phone = normalize_phone((acc.get("telethon") or {}).get("phone"))
            base_seed = saved_phone or str(idx)
            dev_seed = f"{base_seed}:{int(time.time())}" if revoked else base_seed
            pinned_device = pick_unique_telethon_device(
                cfg,
                seed=dev_seed,
                platform=eff_platform,
                exclude_account_idx=None if revoked else idx,
            )
            self._pending_auth = {
                "account_idx": idx,
                "account_name": acc.get("name", "Account"),
                "platform": eff_platform,
                "api_id": api_id,
                "api_hash": api_hash,
                "mtproto_proxy": mt_proxy if use_mt else None,
                "use_proxy": bool(use_mt and mt_proxy),
                "device_profile": pinned_device,
            }
            self.user_state = "waiting_for_string_session"
            await self.answer_callback_query(cb_id)
            await self._send_prompt(
                "🧩 <b>Import Telethon StringSession</b>\n\n"
                f"Account: <b>{html.escape(acc.get('name', 'Account'))}</b>\n"
                "Paste a valid Telethon <code>StringSession</code> below.\n"
                "<i>Your message will be deleted immediately after verification.</i>",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
            )

    async def handle_message(self, msg: Dict[str, Any]):
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        msg_id = msg.get("message_id")

        if not chat_id or chat_id != self.allowed_chat_id or not text:
            return

        if text.startswith("/start") or text.startswith("/hub") or text.startswith("/dashboard"):
            await self._close_pending_auth_helper()
            self._reset_pending_auth()
            await self._cleanup_prompt(chat_id, msg_id)
            self.active_view = "main"
            await self.update_dashboard(force_new=True)
            return

        if text == "/cancel":
            await self._close_pending_auth_helper()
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
            added, invalid = append_proxies_to_pool(text)
            await self.delete_message(chat_id, msg_id)
            if added == 0 and invalid:
                await self._send_prompt(
                    "❌ <b>No valid proxies found.</b>\n"
                    "Paste lines like <code>192.168.1.10:8080:user:pass</code> or <code>socks5://...</code>\n"
                    "<i>(Send /cancel to abort)</i>"
                )
                return
            if added > 0:
                cfg = self.load_config()
                if rebalance_account_proxies(cfg):
                    self.save_config(cfg)
            await self._cleanup_prompt(chat_id)
            self.user_state = None
            self.active_view = "proxy"
            await self.update_dashboard()
            return

        # Handle TG MTProto Proxy Input
        if self.user_state == "waiting_for_tg_proxy":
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

            cfg = self.load_config()
            _, acc = self._get_selected_account(cfg)
            if acc:
                tg = dict(acc.get("telethon") or {})
                tg["mtproto_proxy"] = norm_proxy
                tg["use_proxy"] = True
                acc["telethon"] = tg
                self.save_config(cfg)
            await self._cleanup_prompt(chat_id)
            self._reset_pending_auth()
            self.active_view = "auth"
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
            otp = pending.get("otp_helper")
            if otp is None:
                otp = TelethonOTPLogin(
                    api_id=pending["api_id"],
                    api_hash=pending["api_hash"],
                    phone=pending.get("phone", ""),
                    proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
                    platform=pending.get("platform", "tdesktop"),
                    device_profile=pending.get("device_profile"),
                    temp_session_str=pending.get("temp_session_str"),
                    phone_code_hash=pending.get("phone_code_hash"),
                    keep_connected=True,
                    invite_url=pending.get("invite_url"),
                    existing_tg_ids=set(pending.get("existing_tg_ids") or []) or None,
                    referrer_tg_id=pending.get("referrer_tg_id"),
                )
                self._pending_auth["otp_helper"] = otp
            try:
                status, payload = await otp.submit_code(text)
            except ValueError as e:
                await self._send_prompt(
                    f"⚠️ <b>{html.escape(str(e))}</b>\n"
                    "Reply with reversed digits (e.g. <code>r47498</code>) or words (<code>eight nine...</code>), or /cancel.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                return
            except Exception as e:
                ename = type(e).__name__
                if "PhoneCodeInvalid" in ename:
                    await self._send_prompt(
                        "⚠️ <b>Incorrect OTP code.</b>\n"
                        "Check the latest code from Telegram and send again (reversed like <code>r47498</code>), or /cancel.",
                        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                    )
                    return
                await self._send_prompt(
                    f"❌ <b>OTP verification failed:</b> {html.escape(str(e))}\n"
                    "Please try starting Phone + OTP recovery again or /cancel.",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_input"}]]},
                )
                await self._close_pending_auth_helper()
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
            otp = pending.get("otp_helper")
            if otp is None:
                otp = TelethonOTPLogin(
                    api_id=pending["api_id"],
                    api_hash=pending["api_hash"],
                    phone=pending.get("phone", ""),
                    proxy_url=pending.get("mtproto_proxy") if pending.get("use_proxy") else None,
                    platform=pending.get("platform", "tdesktop"),
                    device_profile=pending.get("device_profile"),
                    temp_session_str=pending.get("temp_session_str"),
                    keep_connected=True,
                    invite_url=pending.get("invite_url"),
                    existing_tg_ids=set(pending.get("existing_tg_ids") or []) or None,
                    referrer_tg_id=pending.get("referrer_tg_id"),
                )
                self._pending_auth["otp_helper"] = otp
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
                await self._close_pending_auth_helper()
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
                    invite_url=pending.get("invite_url"),
                    existing_tg_ids=set(pending.get("existing_tg_ids") or []) or None,
                    referrer_tg_id=pending.get("referrer_tg_id"),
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
                u = as_dict(as_dict(s_resp).get("user"))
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
                    parsed_inv_s = parse_myage_invite_link(as_dict(s_resp).get("invite"))
                    fr_s = as_dict(as_dict(s_resp).get("friends"))
                    if parsed_inv_s or fr_s:
                        ref_s = dict(as_dict(accs[saved_idx].get("referral")))
                        if parsed_inv_s:
                            ref_s["invite_url"] = parsed_inv_s["url"]
                        if "count" in fr_s:
                            ref_s["friends_count"] = int(fr_s.get("count") or 0)
                        if "waiting" in fr_s:
                            ref_s["friends_waiting"] = int(fr_s.get("waiting") or 0)
                        accs[saved_idx]["referral"] = ref_s
                        self.save_config(updated_cfg)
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
