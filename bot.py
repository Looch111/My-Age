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
    get_cooldown_entry,
    init_data_age_seconds,
    inspect_vault_state,
    is_in_cooldown,
    mark_proxy_bad,
    normalize_proxy_url,
    pick_unused_proxy,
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
        self.auto_join_channels = self.settings.get("auto_join_channels", False)
        self.auto_wallet = self.settings.get("auto_wallet", True)
        self.boss_min_charges = self.settings.get("boss_min_charges", 10)
        self.auto_tower = self.settings.get("auto_tower", False)
        self.tower_stake = self.settings.get("tower_stake", 1000)
        self.tower_target_floor = self.settings.get("tower_target_floor", 1)
        self.tower_mode = self.settings.get("tower_mode", "normal")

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
        res = as_dict(result)
        fb = as_dict(fallback_state)
        slice_idx = res.get("slice")
        slices = as_list(res.get("slices")) or as_list(fb.get("slices"))
        if isinstance(slice_idx, int) and 0 <= slice_idx < len(slices) and isinstance(slices[slice_idx], dict):
            sl = slices[slice_idx]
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
        if not isinstance(state, dict) or (state.get("daily") or 0) <= 0:
            return 0
        if state.get("paidToday"):
            log.info(f"[{self.name}] {label} already paid today (Streak: {state.get('streak') or 1}d).")
            return 0
        if cooldown_key and is_in_cooldown(self._acct_key, cooldown_key, cooldown_file=self.cooldown_file):
            log.debug(f"[{self.name}] {label} in 20h cooldown after prior 400 response. Skipping.")
            return 0

        try:
            res = as_dict(await claim_fn())
            reward = res.get("reward") if res.get("reward") is not None else (state.get("daily") or 0)
            streak = res.get("streak") or 1
            if cooldown_key:
                set_cooldown(self._acct_key, cooldown_key, 0, cooldown_file=self.cooldown_file)
            log.info(f"[{self.name}] ✅ {label} claimed! -> +{int(reward):,} AGE (Streak: {streak}d)")
            return int(reward)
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
                stats["streak_day"] = daily_res.get("day", stats["streak_day"])
                stats["streak"] = daily_res.get("streak", stats["streak"])
                log.info(f"[{self.name}] ✅ Daily claimed! Day {stats['streak_day']}/7 (Streak: {stats['streak']} days) -> +{stats['daily_reward']:,} AGE")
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
        hunt_raw = session_resp.get("hunt")
        hunt_state = as_dict(hunt_raw)
        found = stats["hunt_found"]
        total = stats["hunt_total"]
        spots = list(as_list(hunt_state.get("spots")))
        chests_state = session_resp.get("chests")
        if hunt_state:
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
                        hu = redeem_res.get("hunt")
                        if isinstance(hu, dict):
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
        elif total > 0 and found >= total:
            log.debug(f"[{self.name}] 🏆 All {total}/{total} secret codes have been collected!")
        elif not isinstance(hunt_raw, dict):
            log.debug(f"[{self.name}] No active hourglass hunt right now.")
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
        if task.get("claimed") or task.get("done"):
            return "skip"
        if (task.get("waitLeftMs") or 0) > 0:
            return "skip"
        kind = task.get("kind")
        if kind in ("upload", "kyc", "proof"):
            return "skip"
        if kind == "x_follow" and not x_linked:
            return "skip"
        if kind == "offer":
            offer_state = as_dict(task.get("offer")).get("state", "play")
            return "offer" if offer_state == "play" else "skip"
        if kind == "drama":
            return "drama"
        if kind == "channel":
            return "channel"
        return "claim"

    async def _run_tasks(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            tasks_data = as_dict(await self.api.get_tasks())
            tasks_list = [t for t in as_list(tasks_data.get("tasks")) if isinstance(t, dict)]
            x_linked = bool(as_dict(session_resp.get("x")).get("linked"))
            actionable = []
            for task in tasks_list:
                mode = self._classify_task(task, x_linked)
                if mode != "skip":
                    actionable.append((mode, task))

            if actionable:
                random.shuffle(actionable)
                log.debug(f"[{self.name}] Found {len(actionable)} actionable quests...")
                for mode, task in actionable:
                    t_id = task.get("id")
                    t_title = task.get("title", t_id)

                    if mode == "channel":
                        ch_key = f"channel:{t_id}"
                        if is_in_cooldown(self._acct_key, ch_key, cooldown_file=self.cooldown_file):
                            log.debug(f"[{self.name}] Channel task '{t_title}' in 24h verify cooldown. Skipping.")
                            continue
                        if self.auto_join_channels and self.telethon.is_configured and task.get("url"):
                            log.debug(f"[{self.name}] Joining channel for task '{t_title}'...")
                            if await self.telethon.join_channel(task["url"]):
                                await asyncio.sleep(random.uniform(3.0, 6.0))
                        elif not self.auto_join_channels:
                            log.debug(f"[{self.name}] Checking channel task '{t_title}' once (auto_join_channels=False).")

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

                        req_presses = task.get("pressesRequired") or 1
                        done_presses = task.get("presses") or 0
                        needed_presses = max(1, req_presses - done_presses)

                        completed = False
                        for p in range(needed_presses):
                            current_step = done_presses + p + 1
                            if req_presses > 1:
                                log.debug(f"[{self.name}] Task '{t_title}': sending click {current_step}/{req_presses}...")
                            else:
                                log.debug(f"[{self.name}] Attempting task: {t_title}...")

                            t_res = as_dict(await self.api.claim_task(t_id))
                            task_obj = as_dict(t_res.get("task"))
                            if task_obj.get("done") or t_res.get("reward") or t_res.get("ok"):
                                stats["tasks_done"] += 1
                                completed = True
                                log.info(f"[{self.name}] ✅ Task completed: {t_title}")
                                break
                            await asyncio.sleep(random.uniform(2.5, 4.8))

                        if not completed:
                            log.debug(f"[{self.name}] Task '{t_title}' awaiting verification.")
                            if mode == "channel":
                                set_cooldown(self._acct_key, f"channel:{t_id}", 86400, cooldown_file=self.cooldown_file)
                    except MyAgeAPIError as e:
                        log.warning(f"[{self.name}] Task '{t_title}' note: {e}")
                        if mode == "channel":
                            set_cooldown(self._acct_key, f"channel:{t_id}", 86400, cooldown_file=self.cooldown_file)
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
                state=as_dict(session_resp.get("bio")),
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
            if not isinstance(session_resp, dict):
                return {"status": "error", "error": err or "Auth failed"}

        existing_wallet = as_dict(session_resp.get("user")).get("wallet")
        if existing_wallet:
            if not self._has_connected_wallet_cached(self.config) or not (self.config.get("wallet") or {}).get("connected"):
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
            challenge = await self.api.get_wallet_payload()
            payload = (challenge or {}).get("payload")
            if not payload:
                log.warning(f"[{self.name}] /api/wallet did not return a tonProof payload.")
                return {"status": "error", "error": "Missing tonProof payload"}

            proof_body = build_ton_proof(wallet_entry["mnemonic"], payload)
            conn_res = as_dict(
                await self.api.connect_wallet(
                    proof_body["address"],
                    proof_body["stateInit"],
                    proof_body["proof"],
                )
            )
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

    async def run_cycle(self) -> Dict[str, Any]:
        """
        Executes a complete routine cycle for this account with randomized task ordering.
        """
        log.debug(f"[{self.name}] Starting routine cycle...")

        session_resp, err = await self._load_session_with_refresh()
        if not isinstance(session_resp, dict):
            return {"success": False, "error": err or "Session error"}

        user = as_dict(session_resp.get("user"))
        initial_points = int(user.get("points") or 0)
        gram_balance = user.get("gram") or 0
        user_id = user.get("id") or "Unknown"
        user_name = user.get("name") or "Unknown"

        log.debug(f"[{self.name}] Logged in as: {user_name} (ID: {user_id}) | Balance: {initial_points:,} AGE | {gram_balance} GRAM")

        daily_state = as_dict(session_resp.get("daily"))
        hunt_raw = session_resp.get("hunt")
        hunt_state = as_dict(hunt_raw)
        v_state = inspect_vault_state(session_resp)
        stats = {
            "initial_points": initial_points,
            "points_diff": 0,
            "daily_reward": 0,
            "daily_claimed": not daily_state.get("ready", True),
            "streak_day": daily_state.get("day") or 1,
            "streak": daily_state.get("streak") or 1,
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
            "last_run_ts": None,
        }

        # 1. Welcome Bonus Check (one-time onboarding)
        welcome = as_dict(session_resp.get("welcome"))
        if welcome and not welcome.get("claimed"):
            try:
                w_resp = as_dict(await self.api.claim_welcome())
                if w_resp.get("welcome"):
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

        # 3. Time Tower Game (Optional)
        if self.auto_tower:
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
                    while isinstance(run, dict) and run.get("status") == "open" and steps < max_steps:
                        steps += 1
                        current_floor = run.get("floor") or 0
                        if current_floor >= self.tower_target_floor:
                            log.info(f"[{self.name}] 💰 Target floor {current_floor} reached! Cashing out winnings...")
                            cash_res = as_dict(await self.api.cash_tower(run.get("id")))
                            payout = as_dict(cash_res.get("run")).get("payout") or 0
                            log.info(f"[{self.name}] ✅ Tower climb cashed out! Payout: {payout:,} AGE")
                            break

                        max_slot = 1 if self.tower_mode == "risky" else 2
                        chosen_slot = random.randint(0, max_slot)
                        log.info(f"[{self.name}] Climbing floor {current_floor + 1}: picking glass {chosen_slot}...")
                        await asyncio.sleep(random.uniform(1.5, 3.0))
                        pick_res = as_dict(await self.api.pick_tower(run.get("id"), current_floor, chosen_slot))
                        run = pick_res.get("run") if isinstance(pick_res.get("run"), dict) else None

                        if isinstance(run, dict) and run.get("status") == "lost":
                            log.warning(f"[{self.name}] ❌ Glass cracked on floor {current_floor + 1}. Stake burned (-{self.tower_stake:,} AGE).")
                            break
                        elif isinstance(run, dict) and run.get("status") == "top":
                            log.info(f"[{self.name}] 🏆 Reached top of the tower! Payout: {(run.get('payout') or 0):,} AGE")
                            break
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Time Tower error: {e}")

        # Final state refresh only when an action changed state (avoids redundant /session calls)
        had_activity = self.auto_tower or stats.get("wallet_connected") or any(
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
        if had_activity:
            try:
                final_session = as_dict(await self.api.get_session())
                final_user = as_dict(final_session.get("user"))
                pts = final_user.get("points")
                current_points = int(pts) if isinstance(pts, (int, float)) else initial_points
            except Exception:
                current_points = initial_points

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

        stats["points_diff"] = diff
        stats["last_run_ts"] = time.time()

        return {"success": True, "stats": stats, "final_points": current_points}

    async def close(self):
        await self.client.close()

