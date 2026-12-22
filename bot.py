import asyncio
import hashlib
import html
import json
import os
import random
import time
from typing import Any, Dict, Optional, Tuple
from core.client import MyAgeClient, MyAgeAPIError, ProxyPacer
from core.api import MyAgeAPI
from core.auth import (
    TelethonAuth,
    resolve_account_telethon_proxy,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
)
from core.notifier import TelegramNotifier
from core.logger import log
from core.utils import (
    as_dict,
    as_list,
    atomic_write_json,
    extract_proxy_host_and_subnet,
    extract_tg_user_id,
    format_duration_short,
    format_eligibility_summary,
    format_safety_summary,
    get_cooldown_entry,
    init_data_age_seconds,
    inspect_allocation_state,
    inspect_claim_timers,
    inspect_daily_state,
    inspect_league_state,
    inspect_safety_state,
    inspect_vault_state,
    is_in_cooldown,
    mark_proxy_bad,
    normalize_eligibility_snapshot,
    normalize_proxy_url,
    parse_gram_balance,
    parse_myage_invite_link,
    parse_telegram_join_target,
    pick_unused_proxy,
    prune_pending_referrals,
    set_cooldown,
)
from core.wallet import (
    build_ton_proof,
    get_or_create_account_wallet,
    has_ton_wallet_support,
    load_wallet_vault,
    short_wallet_address,
)


class AccountWorker:
    """
    Manages and executes all daily automation routines for a single Telegram account.
    """
    def __init__(
        self,
        account_config: Dict[str, Any],
        notifier: Optional[TelegramNotifier] = None,
        full_config: Optional[Dict[str, Any]] = None,
        config_file: str = "config.json",
        cooldown_file: str = "sessions/cooldowns.json",
        wallet_file: str = "sessions/wallets.json",
        proxy_pacer: Optional[ProxyPacer] = None,
        proxy_pool_file: str = "proxies.txt",
    ):
        self.config = account_config
        self.full_config = full_config
        self.config_file = config_file
        self.cooldown_file = cooldown_file
        self.wallet_file = wallet_file
        self.proxy_pool_file = proxy_pool_file
        self.name = account_config.get("name", "Account")
        self.notifier = notifier
        self._last_telethon_status: Optional[str] = None

        # Init settings
        self.settings = as_dict(account_config.get("settings"))
        self.auto_daily = self.settings.get("auto_daily", True)
        self.auto_vault = self.settings.get("auto_vault", True)
        self.auto_spin = self.settings.get("auto_spin", True)
        self.auto_mystery = self.settings.get("auto_mystery", True)
        self.auto_hunt = self.settings.get("auto_hunt_codes", True)
        self.auto_boss = self.settings.get("auto_boss", True)
        self.auto_tasks = self.settings.get("auto_tasks", True)
        self.auto_achievements = self.settings.get("auto_achievements", True)
        self.auto_votes = self.settings.get("auto_votes", True)
        self.auto_story = self.settings.get("auto_story", True)
        self.auto_tag = self.settings.get("auto_tag", True)
        self.auto_bio = self.settings.get("auto_bio", True)
        self.auto_join_channels = self.settings.get("auto_join_channels", True)
        self.auto_wallet = self.settings.get("auto_wallet", True)
        self.auto_eligibility = self.settings.get("auto_eligibility", True)
        self.boss_min_charges = self.settings.get("boss_min_charges", 10)
        self.auto_tower = self.settings.get("auto_tower", False)
        self.tower_stake = self.settings.get("tower_stake", 1000)
        self.tower_target_floor = self.settings.get("tower_target_floor", 1)
        self.tower_mode = self.settings.get("tower_mode", "normal")
        self.auto_clock = self.settings.get("auto_clock", False)
        self._clock_daily_loss: Dict[str, int] = {}
        self._clock_lead_ms = float(self.settings.get("clock_lead_ms", 0) or 0)

        normalized_proxy = normalize_proxy_url(account_config.get("proxy"))
        platform = account_config.get("platform", "tdesktop")

        telethon_cfg = account_config.get("telethon") or {}
        api_id, api_hash = resolve_telethon_app_creds(full_config, account_config)
        tg_proxy, use_tg_proxy = resolve_account_telethon_proxy(account_config)
        intervals = (full_config or {}).get("intervals") or {}
        self.telethon = TelethonAuth(
            api_id=api_id,
            api_hash=api_hash,
            session_str=telethon_cfg.get("session_str"),
            session_file=telethon_cfg.get("session_file"),
            phone=telethon_cfg.get("phone"),
            tg_id=telethon_cfg.get("tg_id"),
            proxy=tg_proxy,
            platform=platform,
            use_proxy=use_tg_proxy,
            device_profile=telethon_cfg.get("device"),
            bot_peer=telethon_cfg.get("bot_peer"),
            mtproto_min_gap_seconds=intervals.get("mtproto_min_gap_seconds", 15.0),
            mtproto_max_gap_seconds=intervals.get("mtproto_max_gap_seconds", 32.0),
        )

        init_data = account_config.get("init_data", "")
        self.client = MyAgeClient(
            init_data=init_data,
            platform=platform,
            proxy=normalized_proxy,
            user_agent=account_config.get("user_agent"),
            proxy_pacer=proxy_pacer,
        )
        self.api = MyAgeAPI(self.client)
        uid = extract_tg_user_id(self.client.init_data) or telethon_cfg.get("tg_id")
        self._acct_key = f"tg:{uid}" if uid is not None else f"name:{self.name}"

    @staticmethod
    def _format_wheel_reward(result: Dict[str, Any], fallback_state: Dict[str, Any]) -> str:
        res_d = as_dict(result)
        fb_d = as_dict(fallback_state)
        slice_idx = res_d.get("slice")
        slices = as_list(res_d.get("slices") or fb_d.get("slices"))
        if isinstance(slice_idx, int) and 0 <= slice_idx < len(slices):
            sl = as_dict(slices[slice_idx])
            return f"{sl.get('amount', '')} {sl.get('kind', 'points')}".strip()
        return f"slice #{slice_idx}"

    async def _claim_profile_daily_bonus(
        self,
        label: str,
        state: Optional[Dict[str, Any]],
        claim_fn,
        missing_hint: str,
        cooldown_key: Optional[str] = None,
    ) -> int:
        """Claims daily profile bonuses (Name Tag or Link-in-Bio) if eligible and not paid today."""
        state_d = as_dict(state)
        if not state_d or (state_d.get("daily") or 0) <= 0:
            return 0
        if state_d.get("paidToday"):
            log.info(f"[{self.name}] {label} already paid today (Streak: {state_d.get('streak') or 1}d).")
            return 0
        if cooldown_key and is_in_cooldown(self._acct_key, cooldown_key, cooldown_file=self.cooldown_file):
            log.debug(f"[{self.name}] {label} in 20h cooldown after prior 400 response. Skipping.")
            return 0

        try:
            res = as_dict(await claim_fn())
            reward = res.get("reward")
            if reward is None:
                reward = state_d.get("daily") or 0
            streak = res.get("streak") or 1
            if cooldown_key:
                set_cooldown(self._acct_key, cooldown_key, 0, cooldown_file=self.cooldown_file)
            log.info(f"[{self.name}] ✅ {label} claimed! -> +{reward:,} AGE (Streak: {streak}d)")
            return reward
        except MyAgeAPIError as e:
            if e.status_code == 400:
                log.debug(f"[{self.name}] {label} skipped: {e} ({missing_hint})")
                if cooldown_key:
                    set_cooldown(self._acct_key, cooldown_key, 20 * 3600, cooldown_file=self.cooldown_file)
            else:
                log.warning(f"[{self.name}] {label} check failed: {e}")
            return 0

    def _matches_config_account(self, acc: Dict[str, Any], target_uid: Optional[int] = None) -> bool:
        uid = (
            target_uid
            if target_uid is not None
            else (
                extract_tg_user_id(self.client.init_data)
                or (self.config.get("telethon") or {}).get("tg_id")
            )
        )
        existing_uid = extract_tg_user_id(acc.get("init_data", "")) or (acc.get("telethon") or {}).get("tg_id")
        acc_session = (self.config.get("telethon") or {}).get("session_str")
        same_uid = uid is not None and existing_uid == uid
        same_session = bool(acc_session and (acc.get("telethon") or {}).get("session_str") == acc_session)
        return same_uid or same_session or acc.get("name") == self.name

    def _update_config_account(self, mutator, target_uid: Optional[int] = None, label: str = "config") -> None:
        if not self.config_file or not os.path.exists(self.config_file):
            return
        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            updated = False
            for acc in cfg.get("accounts", []):
                if self._matches_config_account(acc, target_uid=target_uid):
                    mutator(acc)
                    updated = True
                    break
            if updated:
                atomic_write_json(self.config_file, cfg)
        except Exception as e:
            log.debug(f"[{self.name}] Could not persist {label}: {e}")

    def _persist_refreshed_init_data(self, fresh_data: str) -> None:
        """Atomically writes refreshed init_data and any updated Telethon peer/session metadata."""
        self.config["init_data"] = fresh_data
        target_uid = extract_tg_user_id(fresh_data)
        latest_peer = getattr(self.telethon, "latest_bot_peer", None)
        latest_sess = getattr(self.telethon, "latest_session_str", None)
        latest_ident = getattr(self.telethon, "latest_identity", None)

        def _apply_refresh(acc: Dict[str, Any]) -> None:
            acc["init_data"] = fresh_data
            if latest_peer or latest_sess or latest_ident:
                tg = dict(acc.get("telethon") or {})
                if latest_peer:
                    tg["bot_peer"] = latest_peer
                if latest_sess:
                    tg["session_str"] = latest_sess
                if isinstance(latest_ident, dict):
                    if latest_ident.get("tg_id") is not None and not tg.get("tg_id"):
                        tg["tg_id"] = latest_ident["tg_id"]
                    if latest_ident.get("phone") and not tg.get("phone"):
                        tg["phone"] = latest_ident["phone"]
                acc["telethon"] = tg

        self._update_config_account(
            _apply_refresh,
            target_uid=target_uid,
            label="refreshed init_data",
        )

    @staticmethod
    def _has_connected_wallet_cached(acc_cfg: Dict[str, Any]) -> bool:
        """Returns True when config.json already records a connected TON wallet."""
        w = acc_cfg.get("wallet") or {}
        return bool(w.get("connected") or w.get("address"))

    def _persist_wallet_info(self, friendly_addr: str, raw_addr: str = "", version: str = "v4r2") -> None:
        """Saves public TON wallet metadata to config.json (never stores mnemonic there)."""
        existing = dict(self.config.get("wallet") or {})
        wallet_meta: Dict[str, Any] = {
            "address": friendly_addr,
            "connected": True,
            "version": existing.get("version") or version,
        }
        if raw_addr or existing.get("raw_address"):
            wallet_meta["raw_address"] = raw_addr or existing["raw_address"]
        if existing.get("mnemonic"):
            wallet_meta["mnemonic"] = existing["mnemonic"]

        self.config["wallet"] = wallet_meta
        self._update_config_account(
            lambda acc: acc.__setitem__("wallet", dict(wallet_meta)),
            label="wallet info",
        )

    def _collect_other_wallet_addresses(self) -> set[str]:
        """Collects TON wallet addresses belonging to other accounts so addresses never collide."""
        used: set[str] = set()
        if self.config_file and os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                for acc in cfg.get("accounts", []):
                    if self._matches_config_account(acc):
                        continue
                    w = acc.get("wallet") or {}
                    for k in ("address", "raw_address", "friendly_address"):
                        if w.get(k):
                            used.add(str(w[k]).strip().lower())
            except Exception:
                pass
        for key, w_entry in load_wallet_vault(self.wallet_file).items():
            if key == self._acct_key or not isinstance(w_entry, dict):
                continue
            for k in ("address", "raw_address", "friendly_address"):
                if w_entry.get(k):
                    used.add(str(w_entry[k]).strip().lower())
        return used

    def _session_fingerprint(self) -> str:
        raw = self.telethon.session_str or ""
        return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16] if raw else "empty"

    def _auth_state_fp(self) -> str:
        return f"{self._init_fingerprint()}:{self._session_fingerprint()}"

    def _is_telethon_revoked(self) -> bool:
        if not self.telethon.session_str:
            return False
        entry = get_cooldown_entry(self._acct_key, "telethon_revoked", cooldown_file=self.cooldown_file)
        if not isinstance(entry, dict) or entry.get("fp") != self._session_fingerprint():
            return False
        return is_in_cooldown(self._acct_key, "telethon_revoked", cooldown_file=self.cooldown_file)

    async def _refresh_init_data_via_telethon(self) -> bool:
        """Requests fresh initData from @MyAgeApp WebView via saved Telethon StringSession."""
        if not self.telethon.is_configured:
            self._last_telethon_status = "not_configured"
            return False
        if self._is_telethon_revoked():
            self._last_telethon_status = "revoked"
            return False

        fresh_data, status = await self.telethon.get_fresh_init_data_detailed()
        self._last_telethon_status = status
        if status == "revoked":
            set_cooldown(
                self._acct_key,
                "telethon_revoked",
                7 * 24 * 3600,
                meta={"fp": self._session_fingerprint()},
                cooldown_file=self.cooldown_file,
            )
            return False
        if not fresh_data:
            return False

        set_cooldown(self._acct_key, "telethon_revoked", 0, cooldown_file=self.cooldown_file)
        self.client.update_init_data(fresh_data)
        self._persist_refreshed_init_data(fresh_data)
        return True

    async def _notify_auth_issue(self, reason: str, alert_kind: str = "auth") -> None:
        if not (self.notifier and self.notifier.enabled):
            return
        alert_fp = f"{self._auth_state_fp()}:{alert_kind}"
        entry = get_cooldown_entry(self._acct_key, "auth_alert", cooldown_file=self.cooldown_file)
        if (
            isinstance(entry, dict)
            and entry.get("fp") == alert_fp
            and is_in_cooldown(self._acct_key, "auth_alert", cooldown_file=self.cooldown_file)
        ):
            return

        sent = await self.notifier.send_message(
            f"⚠️ <b>Auth Alert — {html.escape(str(self.name))}</b>\n{html.escape(str(reason))}"
        )
        if sent:
            set_cooldown(
                self._acct_key,
                "auth_alert",
                12 * 3600,
                meta={"fp": alert_fp},
                cooldown_file=self.cooldown_file,
            )

    async def _notify_safety_issue(self, safety: Optional[Dict[str, Any]]) -> None:
        """
        Read-only watcher for My Age anti-script flags (`S.scriptWarn` / `S.gamesOff`).
        Logs immediately and sends a deduplicated Telegram push alert (24h cooldown per
        unique flag state) without ever calling `/api/warn`.
        """
        if not safety:
            existing = get_cooldown_entry(self._acct_key, "safety_alert", cooldown_file=self.cooldown_file)
            if existing is not None:
                set_cooldown(self._acct_key, "safety_alert", 0, cooldown_file=self.cooldown_file)
            return

        summary_txt = format_safety_summary(safety) or "Flagged"
        log.error(f"[{self.name}] 🚨 MY AGE SAFETY ALERT: {summary_txt} (games automation blocked)")

        if not (self.notifier and self.notifier.enabled):
            return

        alert_fp = f"{int(bool(safety.get('script_warn')))}:{safety.get('warn_taken')}:{int(bool(safety.get('games_off')))}"
        entry = get_cooldown_entry(self._acct_key, "safety_alert", cooldown_file=self.cooldown_file)
        if (
            isinstance(entry, dict)
            and entry.get("fp") == alert_fp
            and is_in_cooldown(self._acct_key, "safety_alert", cooldown_file=self.cooldown_file)
        ):
            return

        safe_name = html.escape(str(self.name))
        msg_lines = [f"🚨 <b>MY AGE SAFETY ALERT — {safe_name}</b>"]
        if safety.get("script_warn"):
            msg_lines.append("• <b>Last Script Warning (<code>S.scriptWarn</code>)</b> detected on /session")
            taken = safety.get("warn_taken")
            if isinstance(taken, int) and taken > 0:
                msg_lines.append(f"• Removed from allocation: <code>-{taken:,} $\u200bAGE</code>")
            msg_lines.append("• <i>Next violation risks banning this account &amp; entire referral network!</i>")
        if safety.get("games_off"):
            msg_lines.append("• <b>Games Shadow-Ban (<code>S.gamesOff</code>)</b>: Games tab silently disabled.")
        msg_lines.append(
            "\n🛡️ <i>Games automation (Tower/Clock) is blocked for this account. "
            "Keep all game bots OFF and open the app manually if you need to review the notice.</i>"
        )
        sent = await self.notifier.send_message("\n".join(msg_lines))
        if sent:
            set_cooldown(
                self._acct_key,
                "safety_alert",
                24 * 3600,
                meta={"fp": alert_fp},
                cooldown_file=self.cooldown_file,
            )

    def _init_fingerprint(self) -> str:
        raw = self.client.init_data or ""
        return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16] if raw else "empty"

    def _is_auth_paused(self) -> bool:
        entry = get_cooldown_entry(self._acct_key, "auth_paused", cooldown_file=self.cooldown_file)
        if not isinstance(entry, dict):
            return False
        if entry.get("fp") != self._auth_state_fp():
            return False
        return is_in_cooldown(self._acct_key, "auth_paused", cooldown_file=self.cooldown_file)

    def _clear_auth_failures(self) -> None:
        set_cooldown(self._acct_key, "auth_paused", 0, cooldown_file=self.cooldown_file)
        set_cooldown(self._acct_key, "auth_alert", 0, cooldown_file=self.cooldown_file)

    def _pause_and_build_auth_message(self) -> Tuple[str, str]:
        status = self._last_telethon_status
        if status == "missing_proxy_dep":
            msg = (
                "Telethon proxy requires 'python-socks'. Run: pip install -r requirements.txt "
                "(or paste fresh initData in Telegram Hub)."
            )
            return msg, "missing_proxy_dep"
        if status == "revoked" or self._is_telethon_revoked():
            msg = (
                "Telegram QR session was revoked and initData expired. Re-link via "
                "'python main.py --login' or paste fresh initData in Telegram Hub."
            )
            return msg, "revoked"
        if self.telethon.is_configured:
            msg = (
                "Session expired (~24h TTL) and Telethon auto-refresh failed. "
                "Re-link via 'python main.py --login' or paste initData in Telegram Hub."
            )
            return msg, "refresh_failed"
        msg = "Session expired (~24h TTL). Link QR via 'python main.py --login' or paste fresh initData."
        return msg, "manual_expired"

    async def ensure_valid_auth(self) -> bool:
        """Ensures init_data is present and proactively refreshes with staggered timing before 24h expiry."""
        intervals = (self.full_config or {}).get("intervals") or {}
        base_refresh = float(intervals.get("init_data_refresh_seconds", 75600))  # 21h default
        if base_refresh >= 72000:
            acct_offset = float(
                int(hashlib.sha256(self._acct_key.encode("utf-8", errors="replace")).hexdigest(), 16) % 2700
            )
            refresh_after = min(81900.0, base_refresh + acct_offset)
        else:
            refresh_after = base_refresh
        can_telethon_refresh = self.telethon.is_configured and not self._is_telethon_revoked()

        if self._is_auth_paused() and not can_telethon_refresh:
            log.debug(f"[{self.name}] Auth paused until QR re-link or fresh initData.")
            return False

        if not self.client.init_data:
            if can_telethon_refresh and await self._refresh_init_data_via_telethon():
                self._clear_auth_failures()
                return True
            msg, alert_kind = self._pause_and_build_auth_message()
            if not self.telethon.is_configured and alert_kind == "manual_expired":
                msg = "No valid initData or Telethon session. Run startup QR prompt or paste initData in Telegram Hub."
            log.error(f"[{self.name}] {msg}")
            set_cooldown(
                self._acct_key,
                "auth_paused",
                12 * 3600,
                meta={"fp": self._auth_state_fp()},
                cooldown_file=self.cooldown_file,
            )
            await self._notify_auth_issue(msg, alert_kind=alert_kind)
            return False

        age_secs = init_data_age_seconds(self.client.init_data)
        if age_secs is not None and age_secs >= refresh_after and can_telethon_refresh:
            log.debug(
                f"[{self.name}] initData is {age_secs / 3600:.1f}h old (>= {refresh_after / 3600:.0f}h); "
                "proactively refreshing via Telethon..."
            )
            if not await self._refresh_init_data_via_telethon():
                if self._last_telethon_status == "revoked":
                    log.warning(
                        f"[{self.name}] Telethon session revoked; run '--login' to restore auto-refresh "
                        "(still attempting current initData)."
                    )
                else:
                    log.warning(f"[{self.name}] Proactive Telethon refresh failed; will attempt current token.")
        return True

    @staticmethod
    def _estimate_vault_amount(session_resp: Dict[str, Any]) -> Optional[int]:
        """Estimates current Vault balance from session timing fields (None if unavailable)."""
        return inspect_vault_state(session_resp).get("est_amount")

    async def _run_daily(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        daily_state = as_dict(session_resp.get("daily"))
        if daily_state.get("ready"):
            log.debug(f"[{self.name}] Claiming Daily streak reward...")
            try:
                daily_res = as_dict(await self.api.claim_daily())
                stats["daily_reward"] = daily_res.get("reward") or 0
                stats["daily_claimed"] = True
                res_day = daily_res.get("day")
                if isinstance(res_day, int) and not isinstance(res_day, bool) and res_day > 0:
                    stats["streak_day"] = res_day
                res_streak = daily_res.get("streak")
                if isinstance(res_streak, int) and not isinstance(res_streak, bool) and res_streak >= 0:
                    stats["streak"] = res_streak
                streak_lbl = f"{stats['streak']} days" if stats.get("streak") is not None else "n/a"
                log.info(
                    f"[{self.name}] ✅ Daily claimed! Day {stats['streak_day']}/7 "
                    f"(Streak: {streak_lbl}) -> +{stats['daily_reward']:,} AGE"
                )
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Daily check-in failed: {e}")
        else:
            log.debug(f"[{self.name}] Daily check-in already claimed for today.")

    async def _run_vault(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        v_state = inspect_vault_state(session_resp)
        stats["vault_status"] = v_state["status"]
        stats["vault_fill_pct"] = v_state["fill_pct"]
        stats["vault_remaining_seconds"] = v_state["remaining_seconds"]
        stats["vault_duration_seconds"] = v_state["duration_seconds"]
        stats["vault_full_ts"] = v_state["full_local_ts"]

        if not v_state["ready"]:
            if v_state["status"] == "filling":
                pct_txt = f"{v_state['fill_pct']}%" if v_state["fill_pct"] is not None else "in progress"
                rem_txt = format_duration_short(v_state["remaining_seconds"])
                log.debug(f"[{self.name}] 🏦 Vault filling ({pct_txt} · ~{rem_txt} left until full). Skipping claim.")
            elif v_state["status"] == "empty":
                log.debug(f"[{self.name}] 🏦 Vault empty (0 AGE accumulated yet). Skipping claim.")
            else:
                log.debug(f"[{self.name}] 🏦 Vault completion timing unavailable. Skipping claim.")
            return

        try:
            v_res = as_dict(await self.api.claim_vault())
            claimed_amt = v_res.get("amount") or 0
            stats["vault_claimed"] = claimed_amt
            if claimed_amt > 0:
                stats["vault_status"] = "claimed"
                stats["vault_fill_pct"] = 100
                stats["vault_remaining_seconds"] = 0
                stats["vault_full_ts"] = None
                log.info(f"[{self.name}] 🏦 Vault claimed! -> +{claimed_amt:,} AGE")
            else:
                stats["vault_status"] = "empty"
                log.debug(f"[{self.name}] Vault returned +0 AGE.")
        except MyAgeAPIError as e:
            log.debug(f"[{self.name}] Vault note: {e}")

    async def _run_spin_and_mystery(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        if self.auto_spin:
            spin_state = as_dict(session_resp.get("spin"))
            can_spin = bool(spin_state.get("ready") or ((spin_state.get("bonus") or 0) > 0))
            while can_spin:
                log.debug(f"[{self.name}] 🎰 Spinning wheel of fortune...")
                try:
                    s_res = as_dict(await self.api.spin())
                    stats["spins_count"] += 1
                    win_desc = self._format_wheel_reward(s_res, spin_state)
                    log.info(f"[{self.name}] 🎰 Spin result: Won {win_desc}!")
                    bonus_left = s_res.get("bonus") or 0
                    can_spin = bonus_left > 0
                    await asyncio.sleep(random.uniform(2.5, 4.5))
                except MyAgeAPIError as e:
                    log.debug(f"[{self.name}] Spin ended: {e}")
                    break

        if self.auto_mystery:
            mystery_state = as_dict(session_resp.get("mystery"))
            if mystery_state.get("ready") or ((mystery_state.get("bonus") or 0) > 0):
                log.debug(f"[{self.name}] 🎁 Opening mystery box...")
                try:
                    m_res = as_dict(await self.api.mystery())
                    win_desc = self._format_wheel_reward(m_res, mystery_state)
                    log.info(f"[{self.name}] 🎁 Mystery reward: {win_desc}")
                    await asyncio.sleep(random.uniform(2.0, 3.5))
                except MyAgeAPIError as e:
                    log.debug(f"[{self.name}] Mystery box note: {e}")

    @staticmethod
    def _summarize_chests(chests_data: Any) -> Tuple[int, int]:
        if not isinstance(chests_data, dict):
            return 0, 0
        keys = ("age", "secret", "gold")
        present = [k for k in keys if isinstance(chests_data.get(k), dict)]
        opened = sum(1 for k in present if chests_data[k].get("open"))
        return opened, len(present)

    @staticmethod
    def _format_chest_utc_date(ms_ts: Any) -> str:
        try:
            sec = float(ms_ts) / 1000.0
            from datetime import datetime, timezone

            return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%b %d")
        except Exception:
            return "soon"

    async def _open_due_chests(self, chests_data: Any, stats: Dict[str, Any]) -> None:
        if not isinstance(chests_data, dict):
            return
        due: List[Tuple[int, str]] = []
        for chest_num, key in ((1, "age"), (2, "secret"), (3, "gold")):
            entry = chests_data.get(key)
            if isinstance(entry, dict) and not entry.get("open"):
                due.append((chest_num, key))
        if not due:
            return

        random.shuffle(due)
        latest_chests = dict(chests_data)
        for idx_c, (chest_num, key) in enumerate(due):
            try:
                res = await self.api.open_chest(chest_num)
                stats["chests_opened"] += 1
                updated = res.get("chests") if isinstance(res, dict) else None
                if isinstance(updated, dict):
                    latest_chests = updated
                else:
                    latest_chests[key] = {**dict(latest_chests.get(key) or {}), "open": True}

                info_entry = latest_chests.get(key) if isinstance(latest_chests.get(key), dict) else {}
                if chest_num == 1:
                    amt = int(info_entry.get("amount") or (res.get("amount") if isinstance(res, dict) else 0) or 0)
                    pct = info_entry.get("pct")
                    pct_lbl = f" +{pct}%" if pct is not None else ""
                    log.info(f"[{self.name}] 🎁 Opened Hunt Chest #1 (AGE{pct_lbl}) -> +{amt:,} AGE!")
                elif chest_num == 2:
                    dt_lbl = self._format_chest_utc_date(info_entry.get("at"))
                    log.info(f"[{self.name}] 🔒 Opened Hunt Chest #2 (Secret Reward) -> opens {dt_lbl} UTC!")
                else:
                    dt_lbl = self._format_chest_utc_date(info_entry.get("at"))
                    log.info(f"[{self.name}] 🏆 Opened Hunt Chest #3 (Gold Activity) -> starts {dt_lbl} UTC!")
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Could not open hunt chest #{chest_num} ({key}): {e}")
            if idx_c < len(due) - 1:
                await asyncio.sleep(random.uniform(1.8, 3.8))

        stats["chests"] = latest_chests

    async def _run_hunt(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        hunt_obj = as_dict(session_resp.get("hunt"))
        found = stats["hunt_found"]
        total = stats["hunt_total"]
        spots = list(as_list(hunt_obj.get("spots")))
        chests_state = session_resp.get("chests")
        log.debug(f"[{self.name}] ⏳ Hourglass Hunt Progress: {found}/{total} codes found.")
        if spots:
            random.shuffle(spots)
            log.debug(f"[{self.name}] ⏳ Found {len(spots)} active hidden hourglasses today: {spots}")
            for spot in spots:
                try:
                    code_res = as_dict(await self.api.find_hunt_code(spot))
                    code = code_res.get("code")
                    if code:
                        log.debug(f"[{self.name}] Found secret code '{code}' at spot '{spot}'. Redeeming...")
                        await asyncio.sleep(random.uniform(2.0, 4.5))
                        redeem_res = as_dict(await self.api.redeem_code(code))
                        stats["codes_redeemed"] += 1
                        hu = as_dict(redeem_res.get("hunt"))
                        if hu:
                            stats["hunt_found"] = int(hu.get("found") if hu.get("found") is not None else (stats["hunt_found"] + 1))
                            stats["hunt_total"] = int(hu.get("total") if hu.get("total") is not None else stats["hunt_total"])
                        else:
                            stats["hunt_found"] += 1
                        if isinstance(redeem_res.get("chests"), dict):
                            chests_state = redeem_res["chests"]
                            stats["chests"] = chests_state
                        log.info(f"[{self.name}] 🎉 Hourglass code redeemed! ({stats['hunt_found']}/{stats['hunt_total']})")
                except MyAgeAPIError as e:
                    log.debug(f"[{self.name}] Hunt spot '{spot}' error: {e}")
                await asyncio.sleep(random.uniform(1.8, 4.0))
        elif hunt_obj and found >= total:
            log.debug(f"[{self.name}] 🏆 All {total}/{total} secret codes have been collected!")
        else:
            log.debug(f"[{self.name}] No new hourglasses hidden right now.")

        if not chests_state and stats["hunt_total"] > 0 and stats["hunt_found"] >= stats["hunt_total"] and stats["codes_redeemed"] > 0:
            try:
                refreshed = as_dict(await self.api.get_session())
                if isinstance(refreshed.get("chests"), dict):
                    chests_state = refreshed["chests"]
                    stats["chests"] = chests_state
            except Exception:
                pass

        if isinstance(chests_state, dict):
            await self._open_due_chests(chests_state, stats)

    async def _run_boss(self, _session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            boss_data = as_dict(await self.api.get_boss())
            boss = as_dict(boss_data.get("boss"))
            if not boss or boss.get("status") != "live":
                stats["boss_status"] = "Event Ended"
                title = boss.get("title") or "Previous Boss"
                log.debug(f"[{self.name}] ⚔️ Boss Status: No live boss fight right now ({title}).")
            else:
                stats["boss_status"] = "Live"
                me_boss = as_dict(boss.get("me"))
                charges = int(me_boss.get("charges") or 0) + int(me_boss.get("bonus") or 0)
                log.debug(f"[{self.name}] ⚔️ Boss Status: {charges} charges available (Threshold: {self.boss_min_charges})")
                if charges >= self.boss_min_charges:
                    while charges > 0:
                        batch = min(10, charges)
                        log.debug(f"[{self.name}] Attacking boss with batch of {batch} hits...")
                        await self.api.attack_boss(batch)
                        stats["boss_hits"] += batch
                        charges -= batch
                        await asyncio.sleep(random.uniform(1.5, 2.8))
                    log.info(f"[{self.name}] ⚔️ Boss raid attacks: {stats['boss_hits']} hits")
        except MyAgeAPIError as e:
            log.warning(f"[{self.name}] Boss attack note: {e}")

    @staticmethod
    def _classify_task(task: Dict[str, Any], x_linked: bool) -> str:
        """Maps a task object to the real web UI's actionable quest state."""
        task_d = as_dict(task)
        if not task_d or task_d.get("claimed") or task_d.get("done"):
            return "skip"
        if (task_d.get("waitLeftMs") or 0) > 0:
            return "skip"
        kind = str(task_d.get("kind") or "").strip().lower()
        if kind in ("upload", "kyc", "proof"):
            return "skip"
        if kind == "x_follow" and not x_linked:
            return "skip"
        if kind == "offer":
            offer_state = as_dict(task_d.get("offer")).get("state") or "play"
            return "offer" if offer_state == "play" else "skip"
        if kind == "drama":
            return "drama"
        tg_url = task_d.get("url") or task_d.get("link") or task_d.get("channel")
        if kind in ("channel", "tg", "telegram", "chat", "subscribe", "join"):
            return "channel"
        if parse_telegram_join_target(tg_url) and (
            task_d.get("checked")
            or str(task_d.get("icon") or "").strip().lower() in ("tg", "chat")
        ):
            return "channel"
        return "claim"

    async def _run_tasks(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            tasks_data = as_dict(await self.api.get_tasks())
            tasks_list = [t for t in as_list(tasks_data.get("tasks")) if isinstance(t, dict)]
            x_linked = bool(as_dict(session_resp.get("x")).get("linked"))
            step1_actionable = []
            other_actionable = []
            for task in tasks_list:
                mode = self._classify_task(task, x_linked)
                if mode != "skip":
                    if task.get("step") == 1:
                        step1_actionable.append((mode, task))
                    else:
                        other_actionable.append((mode, task))

            random.shuffle(step1_actionable)
            random.shuffle(other_actionable)
            actionable = step1_actionable + other_actionable

            if actionable:
                log.debug(f"[{self.name}] Found {len(actionable)} actionable quests ({len(step1_actionable)} in Step 1)...")
                for mode, task in actionable:
                    t_id = task.get("id")
                    t_title = task.get("title", t_id)
                    tg_url = task.get("url") or task.get("link") or task.get("channel")
                    joined_ok = False

                    if mode == "channel":
                        ch_key = f"channel:{t_id}"
                        if is_in_cooldown(self._acct_key, ch_key, cooldown_file=self.cooldown_file):
                            cd_entry = get_cooldown_entry(self._acct_key, ch_key, cooldown_file=self.cooldown_file)
                            was_joined_before = isinstance(cd_entry, dict) and bool(cd_entry.get("joined"))
                            if not (self.auto_join_channels and self.telethon.is_configured and not was_joined_before):
                                log.debug(f"[{self.name}] Channel task '{t_title}' in verify cooldown. Skipping.")
                                continue
                            log.info(f"[{self.name}] Retrying channel task '{t_title}' now that Auto-Join TG is enabled...")

                        if self.auto_join_channels and self.telethon.is_configured and tg_url:
                            log.info(f"[{self.name}] 📣 Joining Telegram target for task '{t_title}'...")
                            joined_ok = await self.telethon.join_channel(tg_url)
                            if joined_ok:
                                await asyncio.sleep(random.uniform(4.0, 7.0))
                        elif not self.auto_join_channels:
                            log.debug(f"[{self.name}] Checking channel task '{t_title}' once (auto_join_channels=False).")
                        elif not self.telethon.is_configured:
                            log.debug(f"[{self.name}] Cannot auto-join '{t_title}' (no Telethon session linked).")

                    try:
                        if mode == "offer":
                            log.debug(f"[{self.name}] Activating game quest: {t_title}...")
                            await self.api.claim_task(t_id, action="play")
                            await asyncio.sleep(random.uniform(2.0, 4.0))
                            continue

                        if mode == "drama" and not task.get("opened"):
                            log.debug(f"[{self.name}] Watching drama quest: {t_title}...")
                            await self.api.claim_task(t_id, action="watch")
                            await asyncio.sleep(random.uniform(4.0, 7.5))

                        req_presses = task.get("pressesRequired", 1) or 1
                        done_presses = task.get("presses", 0) or 0
                        needed_presses = max(1, req_presses - done_presses)
                        # After a fresh Telegram join, allow 1 extra check retry for Bot API propagation lag
                        total_attempts = needed_presses + (1 if (mode == "channel" and joined_ok) else 0)

                        completed = False
                        for p in range(total_attempts):
                            current_step = done_presses + p + 1
                            if req_presses > 1:
                                log.debug(f"[{self.name}] Task '{t_title}': sending click {current_step}/{req_presses}...")
                            else:
                                log.debug(f"[{self.name}] Attempting task: {t_title}...")

                            try:
                                t_res = as_dict(await self.api.claim_task(t_id))
                            except MyAgeAPIError as claim_err:
                                if mode == "channel" and joined_ok and p < total_attempts - 1:
                                    log.debug(f"[{self.name}] Channel verify pending for '{t_title}' ({claim_err}); retrying after delay...")
                                    await asyncio.sleep(random.uniform(4.5, 7.0))
                                    continue
                                raise

                            task_obj = as_dict(t_res.get("task"))
                            if task_obj.get("done") or t_res.get("reward") or t_res.get("ok"):
                                stats["tasks_done"] += 1
                                completed = True
                                if mode == "channel":
                                    set_cooldown(self._acct_key, f"channel:{t_id}", 0, cooldown_file=self.cooldown_file)
                                log.info(f"[{self.name}] ✅ Task completed: {t_title}")
                                break
                            await asyncio.sleep(random.uniform(3.5, 6.0) if (mode == "channel" and joined_ok) else random.uniform(2.5, 4.8))

                        if not completed:
                            log.debug(f"[{self.name}] Task '{t_title}' awaiting verification.")
                            if mode == "channel":
                                ttl = 7200 if (self.auto_join_channels and not joined_ok) else 86400
                                set_cooldown(
                                    self._acct_key,
                                    f"channel:{t_id}",
                                    ttl,
                                    meta={"joined": joined_ok},
                                    cooldown_file=self.cooldown_file,
                                )
                    except MyAgeAPIError as e:
                        log.warning(f"[{self.name}] Task '{t_title}' note: {e}")
                        if mode == "channel":
                            ttl = 7200 if (self.auto_join_channels and not joined_ok) else 86400
                            set_cooldown(
                                self._acct_key,
                                f"channel:{t_id}",
                                ttl,
                                meta={"joined": joined_ok},
                                cooldown_file=self.cooldown_file,
                            )
                    await asyncio.sleep(random.uniform(2.0, 4.5))
        except MyAgeAPIError as e:
            log.warning(f"[{self.name}] Error loading tasks: {e}")

    async def _run_achievements(self, _session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            ach_data = as_dict(await self.api.get_achievements())
            ach_list = [a for a in as_list(ach_data.get("list")) if isinstance(a, dict)]
            ready_ach = [a for a in ach_list if (a.get("done") or a.get("ready")) and not a.get("claimed")]
            if ready_ach:
                random.shuffle(ready_ach)
                log.debug(f"[{self.name}] Found {len(ready_ach)} achievements ready to claim!")
                for ach in ready_ach:
                    k = ach.get("key")
                    try:
                        await self.api.claim_achievement(k)
                        stats["achievements_claimed"] += 1
                        log.info(f"[{self.name}] 🏆 Achievement claimed: {k}")
                    except MyAgeAPIError as e:
                        log.debug(f"[{self.name}] Achievement '{k}' note: {e}")
                    await asyncio.sleep(random.uniform(1.5, 3.0))
        except MyAgeAPIError as e:
            log.debug(f"[{self.name}] Achievements note: {e}")

    async def _run_votes(self, _session_resp: Dict[str, Any], _stats: Dict[str, Any]) -> None:
        try:
            votes_data = as_dict(await self.api.get_votes())
            open_votes = [v for v in as_list(votes_data.get("votes")) if isinstance(v, dict)]
            random.shuffle(open_votes)
            for v in open_votes:
                if not v.get("voted") and v.get("status") == "open":
                    v_id = v.get("id")
                    options = v.get("options")
                    choice = random.randrange(len(options)) if isinstance(options, list) and len(options) > 0 else 0
                    try:
                        await self.api.cast_vote(v_id, option=choice)
                        log.info(f"[{self.name}] 🗳️ Voted on ballot: {v_id} (option {choice})")
                    except MyAgeAPIError as e:
                        log.debug(f"[{self.name}] Vote '{v_id}' note: {e}")
                    await asyncio.sleep(random.uniform(1.2, 2.5))
        except MyAgeAPIError as e:
            log.debug(f"[{self.name}] Votes note: {e}")

    async def _run_profile_bonuses(self, session_resp: Dict[str, Any], _stats: Dict[str, Any]) -> None:
        if self.auto_tag:
            tag_state = as_dict(session_resp.get("tag"))
            tag_emoji = tag_state.get("emoji") or "⏳MY AGE APP"
            await self._claim_profile_daily_bonus(
                label=f"Name Tag ({tag_emoji})",
                state=tag_state,
                claim_fn=self.api.check_tag,
                missing_hint=f"Put '{tag_emoji}' in your Telegram display name",
                cooldown_key="profile_tag",
            )
            await asyncio.sleep(random.uniform(1.2, 2.5))

        if self.auto_bio:
            await self._claim_profile_daily_bonus(
                label="Link in Bio",
                state=session_resp.get("bio"),
                claim_fn=self.api.check_bio,
                missing_hint="Put your My Age referral link in your Telegram bio",
                cooldown_key="profile_bio",
            )
            await asyncio.sleep(random.uniform(1.2, 2.5))

        if self.auto_story:
            story_state = as_dict(session_resp.get("story"))
            if not story_state.get("done") and (story_state.get("reward") or 0) > 0:
                try:
                    await self.api.claim_story("story")
                    log.info(f"[{self.name}] 📸 Story share reward claimed!")
                except Exception:
                    pass
            x_state = as_dict(session_resp.get("xShare"))
            if x_state and not x_state.get("done") and (x_state.get("reward") or 0) > 0:
                try:
                    x_res = as_dict(await self.api.claim_story("x"))
                    if (x_res.get("reward") or 0) > 0:
                        log.info(f"[{self.name}] 𝕏 X share reward claimed -> +{x_res.get('reward'):,} AGE!")
                except Exception:
                    pass

    def _load_cfg_for_proxy_lookup(self) -> Dict[str, Any]:
        if self.config_file and os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
        return self.full_config if isinstance(self.full_config, dict) else {"accounts": [self.config]}

    async def _attempt_proxy_failover(self) -> bool:
        """
        Marks an unreachable proxy as temporarily bad and switches to the first
        verified reachable spare proxy in proxies.txt.
        """
        cur_proxy = self.client.proxy
        if not cur_proxy or not self.proxy_pool_file or not os.path.exists(self.proxy_pool_file):
            return False

        old_host, _ = extract_proxy_host_and_subnet(cur_proxy)
        mark_proxy_bad(cur_proxy, ttl_seconds=7200.0, cooldown_file=self.cooldown_file)

        cfg = self._load_cfg_for_proxy_lookup()
        accs = cfg.get("accounts") or []
        exclude_idx = next((i for i, a in enumerate(accs) if self._matches_config_account(a)), None)

        tried = {cur_proxy}
        for _ in range(3):
            cand = pick_unused_proxy(
                cfg,
                pool_path=self.proxy_pool_file,
                exclude_proxies=tried,
                exclude_account_idx=exclude_idx,
                cooldown_file=self.cooldown_file,
            )
            if not cand or cand in tried:
                break
            tried.add(cand)
            ok, _ = await test_proxy_connectivity(cand, target_host="myageapp.xyz", target_port=443, timeout=6.0)
            if not ok:
                mark_proxy_bad(cand, ttl_seconds=7200.0, cooldown_file=self.cooldown_file)
                continue

            await self.client.update_proxy(cand)
            self.config["proxy"] = cand

            prior_tg_proxy = getattr(self.telethon, "_raw_proxy_url", None)

            def _apply_proxy(acc: Dict[str, Any]) -> None:
                tg = acc.get("telethon")
                if isinstance(tg, dict) and tg.get("session_str") and "mtproto_proxy" not in tg:
                    # Freeze existing MTProto proxy BEFORE changing HTTP proxy so active
                    # Telegram sessions never jump exit IPs on WebApp HTTP failover.
                    tg["mtproto_proxy"] = prior_tg_proxy if tg.get("use_proxy", True) else None
                acc["proxy"] = cand
                acc.pop("proxy_locked_direct", None)

            self._update_config_account(_apply_proxy, label="failover proxy")
            new_host, _ = extract_proxy_host_and_subnet(cand)
            log.info(
                f"[{self.name}] 🌐 Switched unreachable proxy {old_host or 'proxy'} -> {new_host or 'spare proxy'}"
            )
            return True
        return False

    async def _handle_session_401(self, raw_err: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        already_dead_telethon = (
            self._last_telethon_status in ("revoked", "missing_proxy_dep")
            or self._is_telethon_revoked()
        )
        if self.telethon.is_configured and not already_dead_telethon:
            log.warning(f"[{self.name}] Session expired (401). Auto-refreshing initData via Telethon...")
            if await self._refresh_init_data_via_telethon():
                try:
                    session_resp = await self.api.get_session()
                    self._clear_auth_failures()
                    return session_resp, None
                except MyAgeAPIError as retry_err:
                    log.error(f"[{self.name}] Session check failed after refresh: {retry_err}")
                    await self._notify_auth_issue(
                        f"Session check failed after Telethon refresh: {retry_err}",
                        alert_kind="post_refresh_fail",
                    )
                    return None, str(retry_err)

        msg, alert_kind = self._pause_and_build_auth_message()
        log.error(f"[{self.name}] {msg}")
        set_cooldown(
            self._acct_key,
            "auth_paused",
            12 * 3600,
            meta={"fp": self._auth_state_fp()},
            cooldown_file=self.cooldown_file,
        )
        await self._notify_auth_issue(msg, alert_kind=alert_kind)
        short_err = (
            "Telethon session revoked"
            if alert_kind == "revoked"
            else ("Proxy dependency missing" if alert_kind == "missing_proxy_dep" else (raw_err or "Session expired"))
        )
        return None, short_err

    async def _load_session_with_refresh(self) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Ensures auth, loads /api/session, handles dead-proxy failover and 401 refresh."""
        if not await self.ensure_valid_auth():
            return None, "No valid authentication"

        try:
            session_resp = await self.api.get_session()
            self._clear_auth_failures()
            return session_resp, None
        except MyAgeAPIError as e:
            if e.is_network_error and await self._attempt_proxy_failover():
                try:
                    session_resp = await self.api.get_session()
                    self._clear_auth_failures()
                    return session_resp, None
                except MyAgeAPIError as retry_err:
                    e = retry_err

            if e.status_code == 401:
                return await self._handle_session_401(str(e))
            log.error(f"[{self.name}] Error loading session: {e}")
            return None, str(e)

    async def connect_wallet_if_needed(self, session_resp: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Generates and binds a unique TON WalletV4R2 via ton_proof only when this account
        does not already have a connected wallet recorded in config.json or on myageapp.xyz.
        """
        if session_resp is None and self._has_connected_wallet_cached(self.config):
            cached_addr = (self.config.get("wallet") or {}).get("address")
            return {"status": "already_connected", "address": cached_addr}

        if session_resp is None:
            session_resp, err = await self._load_session_with_refresh()
            if session_resp is None:
                return {"status": "error", "error": err or "Auth failed"}

        existing_wallet = as_dict(session_resp.get("user")).get("wallet")
        if existing_wallet:
            if not self._has_connected_wallet_cached(self.config) or not as_dict(self.config.get("wallet")).get("connected"):
                self._persist_wallet_info(existing_wallet)
            log.debug(f"[{self.name}] TON Wallet already connected on server: {short_wallet_address(existing_wallet)}")
            return {"status": "already_connected", "address": existing_wallet}

        if not has_ton_wallet_support():
            msg = "pytoniq is not installed; skipping automatic TON wallet connection."
            log.warning(f"[{self.name}] {msg}")
            return {"status": "error", "error": msg}

        try:
            wallet_entry = get_or_create_account_wallet(
                self._acct_key,
                existing_cfg_wallet=self.config.get("wallet"),
                excluded_addresses=self._collect_other_wallet_addresses(),
                vault_path=self.wallet_file,
            )
            await asyncio.sleep(random.uniform(1.8, 4.0))
            challenge = as_dict(await self.api.get_wallet_payload())
            payload = challenge.get("payload")
            if not payload:
                log.warning(f"[{self.name}] /api/wallet did not return a tonProof payload.")
                return {"status": "error", "error": "Missing tonProof payload"}

            proof_body = build_ton_proof(wallet_entry["mnemonic"], payload)
            conn_res = as_dict(await self.api.connect_wallet(
                proof_body["address"],
                proof_body["stateInit"],
                proof_body["proof"],
            ))
            bound_addr = conn_res.get("address") or wallet_entry["friendly_address"]
            self._persist_wallet_info(
                bound_addr,
                raw_addr=wallet_entry["raw_address"],
                version=wallet_entry["version"],
            )
            log.info(
                f"[{self.name}] 💎 Connected new TON wallet -> "
                f"{short_wallet_address(bound_addr)} ({bound_addr})"
            )
            return {"status": "connected", "address": bound_addr}
        except MyAgeAPIError as e:
            log.warning(f"[{self.name}] TON wallet connect note: {e}")
            return {"status": "error", "error": str(e)}
        except Exception as e:
            log.warning(f"[{self.name}] TON wallet setup error: {e}")
            return {"status": "error", "error": str(e)}

    async def _run_wallet_connect(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        res = await self.connect_wallet_if_needed(session_resp=session_resp)
        if res.get("address"):
            stats["wallet"] = res["address"]
        if res.get("status") == "connected":
            stats["wallet_connected"] = True

    def _sync_referral_from_session(self, session_resp: Dict[str, Any]) -> Dict[str, Any]:
        """Caches non-secret S.invite and S.friends counts from /api/session into config.json."""
        sess = as_dict(session_resp)
        parsed_inv = parse_myage_invite_link(sess.get("invite"))
        invite_url = parsed_inv["url"] if parsed_inv else None

        friends_obj = as_dict(sess.get("friends"))
        elig_bars = as_dict(sess.get("elig"))

        def _safe_int(val: Any, default: int = 0) -> int:
            if isinstance(val, bool) or val is None:
                return default
            if isinstance(val, list):
                return len(val)
            try:
                return int(val)
            except (TypeError, ValueError):
                return default

        cur_ref = dict(as_dict(self.config.get("referral")))
        old_count = _safe_int(cur_ref.get("friends_count"), 0)
        new_count = _safe_int(friends_obj.get("count"), old_count) if "count" in friends_obj else old_count
        new_waiting = (
            _safe_int(friends_obj.get("waiting"), _safe_int(cur_ref.get("friends_waiting"), 0))
            if "waiting" in friends_obj
            else _safe_int(cur_ref.get("friends_waiting"), 0)
        )
        friends_need = elig_bars.get("friends")

        changed = False
        if invite_url and cur_ref.get("invite_url") != invite_url:
            cur_ref["invite_url"] = invite_url
            changed = True
        if "count" in friends_obj and cur_ref.get("friends_count") != new_count:
            cur_ref["friends_count"] = new_count
            changed = True
        if "waiting" in friends_obj and cur_ref.get("friends_waiting") != new_waiting:
            cur_ref["friends_waiting"] = new_waiting
            changed = True
        if isinstance(friends_need, int) and not isinstance(friends_need, bool) and cur_ref.get("friends_need") != friends_need:
            cur_ref["friends_need"] = friends_need
            changed = True

        self.config["referral"] = cur_ref
        pruned_local = prune_pending_referrals(self.config)
        if changed or pruned_local:
            ref_snapshot = dict(self.config["referral"])

            def _apply_ref(acc: Dict[str, Any]) -> None:
                existing_ref = dict(as_dict(acc.get("referral")))
                for k in ("invite_url", "friends_count", "friends_waiting", "friends_need"):
                    if k in ref_snapshot and ref_snapshot[k] is not None:
                        existing_ref[k] = ref_snapshot[k]
                acc["referral"] = existing_ref
                prune_pending_referrals(acc)

            self._update_config_account(_apply_ref, label="referral metadata")

        return {
            "invite_url": (self.config.get("referral") or {}).get("invite_url"),
            "friends_count": new_count,
            "friends_waiting": new_waiting,
            "friends_changed": new_count != old_count,
        }

    def _persist_eligibility(self, snap: Dict[str, Any]) -> None:
        """Persists normalized GET /api/eligibility snapshot into config.json."""
        self.config["eligibility"] = dict(snap)
        prune_pending_referrals(self.config)

        def _apply_elig(acc: Dict[str, Any]) -> None:
            acc["eligibility"] = dict(snap)
            ref = dict(as_dict(acc.get("referral")))
            if snap.get("friends") is not None:
                ref["friends_count"] = max(int(ref.get("friends_count") or 0), int(snap["friends"]))
            if snap.get("friends_need") is not None:
                ref["friends_need"] = int(snap["friends_need"])
            if ref:
                acc["referral"] = ref
            prune_pending_referrals(acc)

        self._update_config_account(_apply_elig, label="eligibility snapshot")

    async def check_eligibility_now(self, quiet: bool = False) -> Dict[str, Any]:
        """On-demand live GET /api/eligibility check (used by Hub button and worker)."""
        session_resp, err = await self._load_session_with_refresh()
        if session_resp is None:
            return {"success": False, "error": err or "Session error"}
        ref_sync = self._sync_referral_from_session(session_resp)
        if not session_resp.get("elig"):
            return {
                "success": False,
                "error": "Eligibility check is not active on My Age right now.",
                "invite_url": ref_sync.get("invite_url"),
            }
        try:
            raw = as_dict(await self.api.get_eligibility(quiet=quiet))
            snap = normalize_eligibility_snapshot(raw)
            if not snap:
                return {"success": False, "error": "Empty eligibility response"}
            self._persist_eligibility(snap)
            return {
                "success": True,
                "eligibility": snap,
                "invite_url": ref_sync.get("invite_url"),
                "friends_waiting": ref_sync.get("friends_waiting", 0),
            }
        except MyAgeAPIError as e:
            return {"success": False, "error": str(e)}

    async def _run_eligibility_check(
        self,
        session_resp: Dict[str, Any],
        stats: Dict[str, Any],
        milestone_changed: bool = False,
    ) -> None:
        """
        Throttled GET /api/eligibility poller:
        - First check: GET /api/eligibility
        - Ineligible: quiet (?q=1) re-check every 6h or right after a milestone
          (wallet connected, daily/welcome claimed, or friend count changed)
        - Already eligible: quiet (?q=1) re-verify at most once every 24h
        """
        cached = normalize_eligibility_snapshot(self.config.get("eligibility"))
        if cached:
            stats["eligibility"] = cached

        if not self.auto_eligibility or not session_resp.get("elig"):
            return

        now_ts = time.time()
        should_fetch = False
        use_quiet = False
        if cached is None:
            should_fetch = True
            use_quiet = False
        elif cached["eligible"]:
            if (now_ts - cached["checked_at"]) >= 24 * 3600:
                should_fetch = True
                use_quiet = True
        else:
            if milestone_changed or (now_ts - cached["checked_at"]) >= 6 * 3600:
                should_fetch = True
                use_quiet = True

        if not should_fetch:
            return

        try:
            raw = as_dict(await self.api.get_eligibility(quiet=use_quiet))
            snap = normalize_eligibility_snapshot(raw, checked_at=now_ts)
            if not snap:
                return
            was_eligible = bool(cached and cached.get("eligible"))
            self._persist_eligibility(snap)
            stats["eligibility"] = snap
            stats["friends_count"] = max(int(stats.get("friends_count") or 0), snap["friends"])
            if snap["eligible"] and not was_eligible:
                log.info(f"[{self.name}] 🎉 Account is now ELIGIBLE for $AGE! ({format_eligibility_summary(snap)})")
            elif cached is None or (
                cached.get("friends") != snap["friends"]
                or cached.get("days") != snap["days"]
                or cached.get("wallet") != snap["wallet"]
            ):
                log.info(f"[{self.name}] 🎯 $AGE Eligibility: {format_eligibility_summary(snap, friends_waiting=stats.get('friends_waiting', 0))}")
        except MyAgeAPIError as e:
            log.debug(f"[{self.name}] Eligibility check note: {e}")

    async def run_cycle(self) -> Dict[str, Any]:
        """
        Executes a complete routine cycle for this account with randomized task ordering.
        """
        log.debug(f"[{self.name}] Starting routine cycle...")

        session_resp, err = await self._load_session_with_refresh()
        if session_resp is None:
            return {"success": False, "error": err or "Session error"}
        if not isinstance(session_resp, dict):
            return {"success": False, "error": "Invalid /session response"}

        user = as_dict(session_resp.get("user"))
        initial_points = int(user.get("points") or 0)
        gram_balance = user.get("gram") or 0
        user_id = user.get("id", "Unknown")
        user_name = user.get("name", "Unknown")

        log.debug(f"[{self.name}] Logged in as: {user_name} (ID: {user_id}) | Balance: {initial_points:,} AGE | {gram_balance} GRAM")

        d_state = inspect_daily_state(session_resp)
        hunt_raw = session_resp.get("hunt")
        hunt_state = as_dict(hunt_raw)
        v_state = inspect_vault_state(session_resp)
        safety_state = inspect_safety_state(session_resp)
        ref_sync = self._sync_referral_from_session(session_resp)
        stats = {
            "initial_points": initial_points,
            "points_diff": 0,
            "daily_reward": 0,
            "daily_claimed": d_state["claimed"],
            "streak_day": d_state["day"],
            "streak": d_state["streak"],
            "vault_claimed": 0,
            "vault_status": v_state["status"],
            "vault_fill_pct": v_state["fill_pct"],
            "vault_remaining_seconds": v_state["remaining_seconds"],
            "vault_duration_seconds": v_state["duration_seconds"],
            "vault_full_ts": v_state["full_local_ts"],
            "spins_count": 0,
            "boss_hits": 0,
            "boss_status": "Unknown",
            "hunt_found": int(hunt_state.get("found") or 0),
            "hunt_total": int(hunt_state.get("total") or 10) if isinstance(hunt_raw, dict) else 0,
            "tasks_done": 0,
            "codes_redeemed": 0,
            "chests_opened": 0,
            "chests": session_resp.get("chests") if isinstance(session_resp.get("chests"), dict) else None,
            "achievements_claimed": 0,
            "wallet": user.get("wallet") or as_dict(self.config.get("wallet")).get("address"),
            "wallet_connected": False,
            "gram": parse_gram_balance(session_resp),
            "league": inspect_league_state(session_resp),
            "alloc": inspect_allocation_state(session_resp),
            "safety": safety_state,
            "invite_url": ref_sync.get("invite_url"),
            "friends_count": ref_sync.get("friends_count", 0),
            "friends_waiting": ref_sync.get("friends_waiting", 0),
            "eligibility": normalize_eligibility_snapshot(self.config.get("eligibility")),
            "last_run_ts": None,
        }
        await self._notify_safety_issue(safety_state)

        # 1. Welcome Bonus Check (one-time onboarding)
        welcome_claimed = False
        welcome = as_dict(session_resp.get("welcome"))
        if welcome and not welcome.get("claimed"):
            try:
                w_resp = as_dict(await self.api.claim_welcome())
                if w_resp.get("welcome"):
                    welcome_claimed = True
                    log.info(f"[{self.name}] 🎉 Welcome bonus claimed!")
            except Exception as e:
                log.debug(f"[{self.name}] Welcome claim note: {e}")

        # 2. Shuffle active routine steps per cycle so each account doesn't repeat one rigid sequence
        routine_steps = []
        if self.auto_daily:
            routine_steps.append(self._run_daily)
        if self.auto_vault:
            routine_steps.append(self._run_vault)
        if self.auto_spin or self.auto_mystery:
            routine_steps.append(self._run_spin_and_mystery)
        if self.auto_hunt:
            routine_steps.append(self._run_hunt)
        if self.auto_boss:
            routine_steps.append(self._run_boss)
        if self.auto_tasks:
            routine_steps.append(self._run_tasks)
        if self.auto_achievements:
            routine_steps.append(self._run_achievements)
        if self.auto_votes:
            routine_steps.append(self._run_votes)
        if self.auto_tag or self.auto_bio or self.auto_story:
            routine_steps.append(self._run_profile_bonuses)
        # Strict skip: once config records a connected wallet, never re-check or schedule wallet step.
        if self.auto_wallet and not self._has_connected_wallet_cached(self.config):
            routine_steps.append(self._run_wallet_connect)

        intervals = (self.full_config or {}).get("intervals") or {}
        step_min = max(0.0, float(intervals.get("step_delay_min_seconds", 4.0)))
        step_max = max(step_min, float(intervals.get("step_delay_max_seconds", 12.0)))

        random.shuffle(routine_steps)
        for step_idx, step in enumerate(routine_steps):
            await step(session_resp, stats)
            if step_idx < len(routine_steps) - 1 and step_max > 0:
                await asyncio.sleep(random.uniform(step_min, step_max))

        # 3. Time Tower Game (Optional — blocked automatically if safety flag active)
        ran_tower = False
        if self.auto_tower:
            if safety_state:
                log.warning(f"[{self.name}] 🛡️ Skipping Time Tower because account safety flag is active.")
            else:
                ran_tower = True
                try:
                    tw = as_dict(await self.api.get_tower())
                    pause = as_dict(tw.get("pause"))
                    if (pause.get("leftMs") or 0) > 0:
                        log.info(f"[{self.name}] 🏰 Time Tower in cooldown ({(pause.get('leftMs') or 0)/1000:.0f}s left). Skipping.")
                    else:
                        run = tw.get("run") if isinstance(tw.get("run"), dict) else None
                        if not run:
                            if initial_points < self.tower_stake:
                                log.info(f"[{self.name}] 🏰 Skipping Time Tower: balance ({initial_points:,} AGE) below stake ({self.tower_stake:,} AGE).")
                            else:
                                log.info(f"[{self.name}] 🏰 Starting Time Tower (Stake: {self.tower_stake:,} AGE, Mode: {self.tower_mode})...")
                                start_res = as_dict(await self.api.start_tower(mode=self.tower_mode, stake=self.tower_stake))
                                run = start_res.get("run") if isinstance(start_res.get("run"), dict) else None

                        max_steps = 25
                        steps = 0
                        while run and run.get("status") == "open" and steps < max_steps:
                            steps += 1
                            current_floor = run.get("floor") or 0
                            if current_floor >= self.tower_target_floor:
                                log.info(f"[{self.name}] 💰 Target floor {current_floor} reached! Cashing out winnings...")
                                cash_res = as_dict(await self.api.cash_tower(run.get("id")))
                                payout = int(as_dict(cash_res.get("run")).get("payout") or 0)
                                log.info(f"[{self.name}] ✅ Tower climb cashed out! Payout: {payout:,} AGE")
                                break

                            max_slot = 1 if self.tower_mode == "risky" else 2
                            chosen_slot = random.randint(0, max_slot)
                            log.info(f"[{self.name}] Climbing floor {current_floor + 1}: picking glass {chosen_slot}...")
                            await asyncio.sleep(random.uniform(1.5, 3.0))
                            pick_res = as_dict(await self.api.pick_tower(run.get("id"), current_floor, chosen_slot))
                            run = pick_res.get("run") if isinstance(pick_res.get("run"), dict) else None

                            if run and run.get("status") == "lost":
                                log.warning(f"[{self.name}] ❌ Glass cracked on floor {current_floor + 1}. Stake burned (-{self.tower_stake:,} AGE).")
                                break
                            elif run and run.get("status") == "top":
                                log.info(f"[{self.name}] 🏆 Reached top of the tower! Payout: {(run.get('payout') or 0):,} AGE")
                                break
                except MyAgeAPIError as e:
                    log.warning(f"[{self.name}] Time Tower error: {e}")

        # 4. Stop the Clock (Optional — blocked automatically if safety flag active)
        ran_clock = False
        if self.auto_clock:
            if safety_state:
                log.warning(f"[{self.name}] 🛡️ Skipping Stop the Clock because account safety flag is active.")
            else:
                ran_clock = True
                try:
                    from core.clock_player import ClockPlayer, config_from_settings

                    ccfg = config_from_settings(self.settings)
                    ccfg.lead_ms = self._clock_lead_ms
                    player = ClockPlayer(self.api, self.name, ccfg, daily_loss=self._clock_daily_loss)
                    cs = await player.play()
                    self._clock_lead_ms = cs.lead_ms
                    if cs.games or cs.skipped:
                        log.info(
                            f"[{self.name}] 🕒 Stop the Clock: {cs.games} game(s), {cs.wins} won, "
                            f"{cs.misses} missed, +{cs.age_won:,} $AGE, -{cs.points_burned:,} pts"
                            + (f" · {cs.skipped}" if cs.skipped else "")
                        )
                    stats["clock_games"] = cs.games
                except MyAgeAPIError as e:
                    log.warning(f"[{self.name}] Stop the Clock error: {e}")
                except Exception as e:  # never let a mini-game break the routine cycle
                    log.warning(f"[{self.name}] Stop the Clock failed: {e}")

        # Final state refresh only when an action changed state (avoids redundant /session calls)
        had_activity = ran_tower or ran_clock or stats.get("wallet_connected") or any(
            stats[k] > 0
            for k in (
                "daily_reward",
                "vault_claimed",
                "spins_count",
                "boss_hits",
                "tasks_done",
                "codes_redeemed",
                "chests_opened",
                "achievements_claimed",
            )
        )
        current_points = initial_points
        latest_session = session_resp
        if had_activity:
            try:
                final_session = as_dict(await self.api.get_session())
                if final_session:
                    latest_session = final_session
                    ref_sync2 = self._sync_referral_from_session(final_session)
                    stats["invite_url"] = ref_sync2.get("invite_url") or stats.get("invite_url")
                    stats["friends_count"] = ref_sync2.get("friends_count", stats.get("friends_count", 0))
                    stats["friends_waiting"] = ref_sync2.get("friends_waiting", stats.get("friends_waiting", 0))
                    if isinstance(final_session.get("daily"), dict):
                        d_final = inspect_daily_state(final_session)
                        stats["daily_claimed"] = d_final["claimed"] or stats["daily_claimed"]
                        stats["streak_day"] = d_final["day"]
                        if d_final["streak"] is not None:
                            stats["streak"] = d_final["streak"]
                    if ref_sync2.get("friends_changed"):
                        ref_sync["friends_changed"] = True
                    gram_final = parse_gram_balance(final_session)
                    if gram_final is not None:
                        stats["gram"] = gram_final
                    league_final = inspect_league_state(final_session)
                    if league_final is not None:
                        stats["league"] = league_final
                    alloc_final = inspect_allocation_state(final_session)
                    if alloc_final is not None:
                        stats["alloc"] = alloc_final
                    safety_final = inspect_safety_state(final_session)
                    stats["safety"] = safety_final
                    if safety_final != safety_state:
                        await self._notify_safety_issue(safety_final)
                final_user = as_dict(final_session.get("user"))
                pts = final_user.get("points")
                if isinstance(pts, (int, float)):
                    current_points = int(pts)
            except Exception:
                current_points = initial_points

        milestone_changed = bool(
            welcome_claimed
            or stats.get("wallet_connected")
            or (stats.get("daily_reward") or 0) > 0
            or ref_sync.get("friends_changed")
        )
        await self._run_eligibility_check(latest_session, stats, milestone_changed=milestone_changed)

        diff = current_points - initial_points
        summary_parts = []
        if stats["daily_reward"] > 0:
            summary_parts.append(f"daily:+{stats['daily_reward']:,}")
        if stats["vault_claimed"] > 0:
            summary_parts.append(f"vault:+{stats['vault_claimed']:,}")
        if stats["spins_count"] > 0:
            summary_parts.append(f"spins:{stats['spins_count']}")
        if stats["boss_hits"] > 0:
            summary_parts.append(f"boss:{stats['boss_hits']}")
        if stats["tasks_done"] > 0:
            summary_parts.append(f"tasks:{stats['tasks_done']}")
        if stats["codes_redeemed"] > 0:
            summary_parts.append(f"codes:{stats['codes_redeemed']}")
        if stats["chests_opened"] > 0:
            summary_parts.append(f"chests:{stats['chests_opened']}")
        if stats.get("wallet_connected") and stats.get("wallet"):
            summary_parts.append(f"wallet:{short_wallet_address(stats['wallet'])}")
        tail = (" · " + " | ".join(summary_parts)) if summary_parts else ""
        log.info(f"[{self.name}] ✓ {current_points:,} AGE (+{diff:,}){tail}")

        done_ts = time.time()
        claim_timers = inspect_claim_timers(latest_session, now_ts=done_ts)
        # If an action just succeeded but final_session refresh failed, avoid scheduling immediate re-claim on stale ready flags
        if stats["vault_claimed"] > 0 and latest_session is session_resp:
            claim_timers["vault_ready_ts"] = None
        if stats["spins_count"] > 0 and latest_session is session_resp:
            claim_timers["spin_ready_ts"] = None
        if stats["daily_reward"] > 0 and latest_session is session_resp:
            claim_timers["daily_ready_ts"] = None

        stats["vault_ready_ts"] = claim_timers["vault_ready_ts"]
        stats["spin_ready_ts"] = claim_timers["spin_ready_ts"]
        stats["daily_ready_ts"] = claim_timers["daily_ready_ts"]
        stats["points_diff"] = diff
        stats["last_run_ts"] = done_ts

        return {"success": True, "stats": stats, "final_points": current_points}

    async def run_quick_claim(self, reason: Optional[str] = None) -> Dict[str, Any]:
        """
        Lightweight, targeted smart-wakeup cycle that checks /api/session and claims
        only time-sensitive ready rewards (Vault, Free Spin/Mystery, Daily Streak)
        without running heavy tasks/boss/hunt/achievements scans.
        """
        tag = f" ({reason})" if reason else ""
        log.debug(f"[{self.name}] Starting smart quick-claim{tag}...")

        session_resp, err = await self._load_session_with_refresh()
        if session_resp is None:
            return {"success": False, "error": err or "Session error", "quick_claim": True}
        if not isinstance(session_resp, dict):
            return {"success": False, "error": "Invalid /session response", "quick_claim": True}

        user = as_dict(session_resp.get("user"))
        initial_points = int(user.get("points") or 0)
        daily_state = as_dict(session_resp.get("daily"))
        d_state = inspect_daily_state(session_resp)
        spin_state = as_dict(session_resp.get("spin"))
        mystery_state = as_dict(session_resp.get("mystery"))
        v_state = inspect_vault_state(session_resp)
        safety_state = inspect_safety_state(session_resp)
        ref_sync = self._sync_referral_from_session(session_resp)

        stats: Dict[str, Any] = {
            "initial_points": initial_points,
            "points_diff": 0,
            "daily_reward": 0,
            "daily_claimed": d_state["claimed"],
            "streak_day": d_state["day"],
            "streak": d_state["streak"],
            "vault_claimed": 0,
            "vault_status": v_state["status"],
            "vault_fill_pct": v_state["fill_pct"],
            "vault_remaining_seconds": v_state["remaining_seconds"],
            "vault_duration_seconds": v_state["duration_seconds"],
            "vault_full_ts": v_state["full_local_ts"],
            "spins_count": 0,
            "wallet": user.get("wallet") or as_dict(self.config.get("wallet")).get("address"),
            "gram": parse_gram_balance(session_resp),
            "league": inspect_league_state(session_resp),
            "alloc": inspect_allocation_state(session_resp),
            "safety": safety_state,
            "invite_url": ref_sync.get("invite_url"),
            "friends_count": ref_sync.get("friends_count", 0),
            "friends_waiting": ref_sync.get("friends_waiting", 0),
            "eligibility": normalize_eligibility_snapshot(self.config.get("eligibility")),
            "last_run_ts": None,
        }
        await self._notify_safety_issue(safety_state)

        quick_steps = []
        if self.auto_vault and v_state["ready"]:
            quick_steps.append(self._run_vault)
        if (self.auto_spin and (spin_state.get("ready") or (spin_state.get("bonus") or 0) > 0)) or (
            self.auto_mystery and (mystery_state.get("ready") or (mystery_state.get("bonus") or 0) > 0)
        ):
            quick_steps.append(self._run_spin_and_mystery)
        if self.auto_daily and daily_state.get("ready"):
            quick_steps.append(self._run_daily)

        random.shuffle(quick_steps)
        for s_idx, step in enumerate(quick_steps):
            await step(session_resp, stats)
            if s_idx < len(quick_steps) - 1:
                await asyncio.sleep(random.uniform(2.0, 4.8))

        had_claim = bool(
            stats["vault_claimed"] > 0
            or stats["spins_count"] > 0
            or stats["daily_reward"] > 0
        )
        current_points = initial_points
        latest_session = session_resp
        if had_claim:
            try:
                final_session = as_dict(await self.api.get_session())
                if final_session:
                    latest_session = final_session
                    ref_sync2 = self._sync_referral_from_session(final_session)
                    stats["invite_url"] = ref_sync2.get("invite_url") or stats.get("invite_url")
                    stats["friends_count"] = ref_sync2.get("friends_count", stats.get("friends_count", 0))
                    stats["friends_waiting"] = ref_sync2.get("friends_waiting", stats.get("friends_waiting", 0))
                    if isinstance(final_session.get("daily"), dict):
                        d_final = inspect_daily_state(final_session)
                        stats["daily_claimed"] = d_final["claimed"] or stats["daily_claimed"]
                        stats["streak_day"] = d_final["day"]
                        if d_final["streak"] is not None:
                            stats["streak"] = d_final["streak"]
                    gram_final = parse_gram_balance(final_session)
                    if gram_final is not None:
                        stats["gram"] = gram_final
                    league_final = inspect_league_state(final_session)
                    if league_final is not None:
                        stats["league"] = league_final
                    alloc_final = inspect_allocation_state(final_session)
                    if alloc_final is not None:
                        stats["alloc"] = alloc_final
                    safety_final = inspect_safety_state(final_session)
                    stats["safety"] = safety_final
                    if safety_final != safety_state:
                        await self._notify_safety_issue(safety_final)
                    final_user = as_dict(final_session.get("user"))
                    pts = final_user.get("points")
                    if isinstance(pts, (int, float)):
                        current_points = int(pts)
            except Exception:
                current_points = initial_points

            if stats["daily_reward"] > 0:
                await self._run_eligibility_check(latest_session, stats, milestone_changed=True)

        diff = current_points - initial_points
        parts = []
        if stats["vault_claimed"] > 0:
            parts.append(f"vault:+{stats['vault_claimed']:,}")
        if stats["spins_count"] > 0:
            parts.append(f"spins:{stats['spins_count']}")
        if stats["daily_reward"] > 0:
            parts.append(f"daily:+{stats['daily_reward']:,}")
        if parts:
            log.info(f"[{self.name}] ⚡ Quick-claim{tag}: {current_points:,} AGE (+{diff:,}) · {' | '.join(parts)}")
        else:
            log.debug(f"[{self.name}] Quick-claim{tag}: nothing ready yet ({current_points:,} AGE).")

        done_ts = time.time()
        claim_timers = inspect_claim_timers(latest_session, now_ts=done_ts)
        if stats["vault_claimed"] > 0 and latest_session is session_resp:
            claim_timers["vault_ready_ts"] = None
        if stats["spins_count"] > 0 and latest_session is session_resp:
            claim_timers["spin_ready_ts"] = None
        if stats["daily_reward"] > 0 and latest_session is session_resp:
            claim_timers["daily_ready_ts"] = None

        stats["vault_ready_ts"] = claim_timers["vault_ready_ts"]
        stats["spin_ready_ts"] = claim_timers["spin_ready_ts"]
        stats["daily_ready_ts"] = claim_timers["daily_ready_ts"]
        stats["points_diff"] = diff
        stats["last_run_ts"] = done_ts

        return {
            "success": True,
            "stats": stats,
            "final_points": current_points,
            "quick_claim": True,
        }

    async def close(self):
        await self.client.close()

