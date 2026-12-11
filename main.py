import asyncio
import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import select
import signal
import sys
import time
import random
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from core.auth import (
    HAS_TELETHON,
    TelethonOTPLogin,
    TelethonQRLogin,
    TelethonSessionImporter,
    _LEGACY_DESKTOP_PROFILES,
    _parse_api_apps_env,
    _resolve_sqlite_path,
    has_main_webview_support,
    has_telethon_proxy_backend,
    normalize_device_profile,
    pick_unique_telethon_device,
    render_qr_terminal,
    resolve_account_telethon_proxy,
    resolve_default_telethon_platform,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
)
from core.client import HAS_CURL_CFFI, MyAgeClient, ProxyPacer
from core.logger import log, set_console_verbosity
from core.notifier import TelegramNotifier
from core.telegram_hub import TelegramHub
from core.wallet import has_ton_wallet_support, short_wallet_address
from core.utils import (
    account_key_for_config,
    as_dict,
    atomic_write_json,
    clear_account_auth_cooldowns,
    collect_existing_tg_ids,
    default_config,
    extract_proxy_host_and_subnet,
    extract_tg_user_id,
    format_duration_short,
    format_eligibility_summary,
    get_cooldown_entry,
    get_referrer_candidates,
    init_data_age_seconds,
    is_in_cooldown,
    load_env_file,
    load_mtproto_proxy_pool,
    load_proxy_pool,
    merge_config_defaults,
    normalize_phone,
    normalize_proxy_url,
    parse_myage_invite_link,
    pick_unused_proxy,
    rebalance_account_proxies,
    record_pending_referral,
    resolve_bot_creds,
    resolve_routine_interval,
    update_env_values,
    upsert_account_record,
)
from bot import AccountWorker


CONFIG_FILE = "config.json"
PROXY_POOL_FILE = "proxies.txt"
TG_PROXY_POOL_FILE = "proxies_tg.txt"
COOLDOWN_FILE = "sessions/cooldowns.json"


def _default_config() -> Dict[str, Any]:
    return default_config()


def _parse_hhmm_minutes(val: Any, default_mins: int) -> int:
    try:
        parts = str(val).strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return default_mins


def quiet_hours_remaining_seconds(
    intervals: Optional[Dict[str, Any]],
    now_utc: Optional[datetime] = None,
    daily_jitter_mins: Optional[int] = None,
) -> float:
    """
    Returns remaining seconds in the configured daily quiet window (0.0 if active hours).
    Uses deterministic per-day jitter (+/- 25m) so sleep/wake boundaries shift naturally.
    """
    iv = intervals or {}
    if not iv.get("quiet_hours_enabled", False):
        return 0.0

    tz_offset = float(iv.get("quiet_hours_tz_offset", 1))
    tz = timezone(timedelta(hours=tz_offset))
    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    local_dt = ref_utc.astimezone(tz)

    if daily_jitter_mins is None:
        day_seed = local_dt.strftime("%Y-%m-%d")
        h = int(hashlib.sha256(day_seed.encode("utf-8")).hexdigest(), 16)
        jitter = (h % 51) - 25  # -25..+25 minutes
    else:
        jitter = int(daily_jitter_mins)

    start_mins = (_parse_hhmm_minutes(iv.get("quiet_hours_start", "00:00"), 0) + jitter) % 1440
    end_mins = (_parse_hhmm_minutes(iv.get("quiet_hours_end", "06:00"), 360) + jitter) % 1440
    if start_mins == end_mins:
        return 0.0

    cur_mins = local_dt.hour * 60 + local_dt.minute
    cur_secs_offset = local_dt.second

    if start_mins < end_mins:
        in_quiet = start_mins <= cur_mins < end_mins
        rem_mins = (end_mins - cur_mins) if in_quiet else 0
    else:
        in_quiet = cur_mins >= start_mins or cur_mins < end_mins
        if not in_quiet:
            rem_mins = 0
        elif cur_mins >= start_mins:
            rem_mins = (1440 - cur_mins) + end_mins
        else:
            rem_mins = end_mins - cur_mins

    if not in_quiet:
        return 0.0
    return max(0.0, float(rem_mins * 60 - cur_secs_offset))


def _audit_shared_infrastructure(accounts: List[Dict[str, Any]]) -> None:
    """Logs warnings once per round if enabled accounts share proxies, /24 subnets, or UAs."""
    hosts: Dict[str, List[str]] = {}
    subnets: Dict[str, List[str]] = {}
    uas: Dict[str, List[str]] = {}

    for acc in accounts:
        name = acc.get("name", "Account")
        raw_proxy = normalize_proxy_url(acc.get("proxy"))
        if raw_proxy:
            host = urllib.parse.urlparse(raw_proxy).hostname or ""
            if host:
                hosts.setdefault(host, []).append(name)
                try:
                    ip = ipaddress.ip_address(host)
                    if ip.version == 4:
                        subnet = ".".join(host.split(".")[:3]) + ".0/24"
                        subnets.setdefault(subnet, []).append(name)
                except ValueError:
                    pass
        ua = acc.get("user_agent")
        if ua:
            uas.setdefault(ua, []).append(name)

    for host, owners in hosts.items():
        if len(owners) > 1:
            log.warning(f"Anti-Sybil Notice: {len(owners)} enabled accounts share proxy host {host}: {owners}")
    for subnet, owners in subnets.items():
        if len(owners) > 1:
            log.warning(f"Anti-Sybil Notice: {len(owners)} enabled accounts share /24 subnet {subnet}: {owners}")
    for ua, owners in uas.items():
        if len(owners) > 1:
            log.warning(f"Fingerprint Notice: {len(owners)} enabled accounts share the exact same User-Agent: {owners}")


def load_config() -> Dict[str, Any]:
    load_env_file()
    if not os.path.exists(CONFIG_FILE):
        cfg = _default_config()
        atomic_write_json(CONFIG_FILE, cfg)
        log.info(f"Created clean '{CONFIG_FILE}' for accounts (secrets loaded from .env).")
        return cfg

    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("Top-level config must be a JSON object")
        defaults_changed = merge_config_defaults(cfg)
        reassigned = rebalance_account_proxies(cfg, pool_path=PROXY_POOL_FILE)
        ua_rebalanced = MyAgeClient.rebalance_user_agents(cfg)
        if defaults_changed or reassigned or ua_rebalanced:
            atomic_write_json(CONFIG_FILE, cfg)
            if defaults_changed:
                log.info(f"Updated '{CONFIG_FILE}' with new default settings (existing values preserved).")
            if reassigned:
                moves = ", ".join(
                    f"{c['account']} ({c['old_host']} -> {c['new_host']})" for c in reassigned
                )
                log.info(
                    f"🌐 Auto-rebalanced {len(reassigned)} proxy assignment(s) from {PROXY_POOL_FILE}: {moves}"
                )
            if ua_rebalanced:
                log.info(
                    f"🕵️ Assigned unique User-Agent fingerprint(s) for {len(ua_rebalanced)} account(s): "
                    f"{', '.join(ua_rebalanced)}"
                )
        return cfg
    except Exception as e:
        log.error(f"Failed to parse '{CONFIG_FILE}': {e}")
        sys.exit(1)


def _has_connected_wallet(acc: Dict[str, Any]) -> bool:
    """Returns True once an account has a cached connected TON wallet in config.json."""
    w = acc.get("wallet") or {}
    return bool(w.get("connected") or w.get("address"))


def _is_account_revoked(acc: Dict[str, Any], cooldown_file: str = COOLDOWN_FILE) -> bool:
    tg = acc.get("telethon") or {}
    sess = tg.get("session_str") or ""
    if not sess:
        return False
    acct_key = account_key_for_config(acc)
    fp = hashlib.sha256(sess.encode("utf-8", errors="replace")).hexdigest()[:16]
    entry = get_cooldown_entry(acct_key, "telethon_revoked", cooldown_file=cooldown_file)
    return (
        isinstance(entry, dict)
        and entry.get("fp") == fp
        and is_in_cooldown(acct_key, "telethon_revoked", cooldown_file=cooldown_file)
    )


def _warn_missing_telethon_proxy_backend(cfg: Dict[str, Any]) -> None:
    if not HAS_TELETHON or has_telethon_proxy_backend():
        return
    needs_proxy = any(
        a.get("enabled", True)
        and (a.get("telethon") or {}).get("session_str")
        and resolve_account_telethon_proxy(a)[1]
        for a in cfg.get("accounts", [])
    )
    if needs_proxy:
        log.warning(
            "⚠️ 'python-socks' is not installed — proxied Telethon sessions are paused to prevent bare-IP leaks. "
            "Run: pip install -r requirements.txt"
        )


def _print_startup_banner(cfg: Dict[str, Any]) -> None:
    """Displays a concise single-screen status overview at startup."""
    accounts = cfg.get("accounts", [])
    enabled = [a for a in accounts if a.get("enabled", True)]
    tg_revoked = sum(1 for a in enabled if _is_account_revoked(a))
    tg_active = sum(
        1 for a in enabled if (a.get("telethon") or {}).get("session_str") and not _is_account_revoked(a)
    )
    wallets_linked = sum(1 for a in enabled if _has_connected_wallet(a))
    pool_count = len(load_proxy_pool(PROXY_POOL_FILE))
    iv = cfg.get("intervals") or {}
    interval_h = float(resolve_routine_interval(cfg)) / 3600.0
    quiet_txt = (
        f"{iv.get('quiet_hours_start', '00:00')}–{iv.get('quiet_hours_end', '06:00')} UTC+{iv.get('quiet_hours_tz_offset', 1)}"
        if iv.get("quiet_hours_enabled", False)
        else "Off (24/7)"
    )
    tg_label = f"{tg_active}/{len(enabled)}" + (f" ({tg_revoked} REVOKED)" if tg_revoked else "")
    print(
        "\n⚡ MY AGE AUTOMATION\n"
        f"  Accounts: {len(enabled)} enabled ({len(accounts)} total) · "
        f"TG Sessions: {tg_label} · "
        f"TON Wallets: {wallets_linked}/{len(enabled)}\n"
        f"  Proxies: {pool_count} in pool · Interval: ~{interval_h:.1f}h · Quiet Hours: {quiet_txt}\n"
    )
    _warn_missing_telethon_proxy_backend(cfg)


async def run_single_round(
    accounts: List[Dict[str, Any]],
    notifier: Optional[TelegramNotifier] = None,
    full_config: Optional[Dict[str, Any]] = None,
    on_account_complete: Optional[Callable[[str, Dict[str, Any], int, int], Awaitable[None]]] = None,
) -> List[Dict[str, Any]]:
    """
    Executes one cycle across all enabled accounts concurrently with randomized startup
    stagger delays, shuffled per-account steps, and per-exit-IP request pacing.
    """
    enabled_accounts = [a for a in accounts if a.get("enabled", True)]
    for acc in accounts:
        if not acc.get("enabled", True):
            log.debug(f"Skipping disabled account: {acc.get('name', 'Account')}")

    if not enabled_accounts:
        return []

    random.shuffle(enabled_accounts)
    _audit_shared_infrastructure(enabled_accounts)

    intervals = (full_config or {}).get("intervals") or {}
    total_enabled = len(enabled_accounts)
    max_conc = max(1, int(intervals.get("max_concurrent_accounts", 10)))
    default_stagger = min(300.0, max(20.0, (total_enabled - 1) * 18.0))
    stagger_max = (
        max(0.0, float(intervals.get("startup_stagger_max_seconds", default_stagger)))
        if total_enabled > 1
        else 0.0
    )
    gap_min = max(0.0, float(intervals.get("shared_proxy_gap_min_seconds", 1.5)))
    gap_max = max(gap_min, float(intervals.get("shared_proxy_gap_max_seconds", 3.5)))
    proxy_pacer = ProxyPacer(min_gap_seconds=gap_min, max_gap_seconds=gap_max)

    if total_enabled > 1:
        log.info(
            f"🎲 Running {total_enabled} accounts concurrently "
            f"(concurrency: {min(max_conc, total_enabled)}, spread: ~{stagger_max:.0f}s)..."
        )

    staggers: List[float] = []
    for idx in range(total_enabled):
        if total_enabled == 1 or stagger_max <= 0:
            staggers.append(0.0)
        elif idx == 0:
            staggers.append(random.uniform(0.0, min(6.0, stagger_max)))
        else:
            staggers.append(random.uniform(min(3.0, stagger_max), stagger_max))

    semaphore = asyncio.Semaphore(max_conc)
    progress_lock = asyncio.Lock()
    completed_count = 0
    results: List[Dict[str, Any]] = []

    async def _run_one(acc: Dict[str, Any], stagger: float) -> None:
        nonlocal completed_count
        acc_name = acc.get("name", "Account")
        if stagger > 0:
            log.debug(f"[{acc_name}] Staggered start in {stagger:.1f}s...")
            await asyncio.sleep(stagger)

        res: Dict[str, Any]
        async with semaphore:
            worker = AccountWorker(
                acc,
                notifier=notifier,
                full_config=full_config,
                config_file=CONFIG_FILE,
                proxy_pacer=proxy_pacer,
                proxy_pool_file=PROXY_POOL_FILE,
            )
            try:
                res = await worker.run_cycle()
            except Exception as e:
                log.error(f"Error during cycle for {acc_name}: {e}")
                log.debug(f"Cycle traceback for {acc_name}:", exc_info=True)
                res = {"success": False, "error": str(e)}
            finally:
                await worker.close()

        async with progress_lock:
            completed_count += 1
            done_now = completed_count
            results.append(
                {
                    "account": acc_name,
                    "key": account_key_for_config(acc),
                    "result": res,
                }
            )
            if on_account_complete is not None:
                try:
                    await on_account_complete(acc_name, res, done_now, total_enabled)
                except Exception as cb_err:
                    log.debug(f"Hub live update callback note: {cb_err}")

    await asyncio.gather(*(_run_one(acc, staggers[i]) for i, acc in enumerate(enabled_accounts)))
    return results


def compute_next_smart_wakeup(
    acc: Dict[str, Any],
    stats: Optional[Dict[str, Any]],
    intervals: Optional[Dict[str, Any]] = None,
    last_quick_ts: Optional[float] = None,
    now_ts: Optional[float] = None,
    jitter_fn: Optional[Callable[[float, float], float]] = None,
) -> Optional[Tuple[float, str]]:
    """
    Computes the next humanized smart-claim wakeup `(wake_ts, label)` for a single account
    from its `vault_ready_ts`, `spin_ready_ts`, and `daily_ready_ts` timers.

    Anti-bot invariants:
      - Adds random human grace jitter (`smart_claim_jitter_min_seconds..max`, default 2-8m)
        after the timer reaches zero so claims never snipe at 00:00:00.
      - Enforces a per-account anti-spam floor (`smart_claim_min_gap_seconds`, default 10m)
        after `last_quick_ts` so an unready or stuck timer can never cause rapid retries.
    """
    if not isinstance(acc, dict) or not acc.get("enabled", True):
        return None
    iv = intervals or {}
    if not iv.get("smart_claim_enabled", True):
        return None
    if not isinstance(stats, dict):
        return None

    settings = as_dict(acc.get("settings"))
    candidates: List[Tuple[float, int, str]] = []
    checks = (
        ("auto_vault", "vault_ready_ts", 0, "Vault"),
        ("auto_spin", "spin_ready_ts", 1, "Spin"),
        ("auto_daily", "daily_ready_ts", 2, "Daily"),
    )
    for toggle_key, ts_key, prio, label in checks:
        if not settings.get(toggle_key, True):
            continue
        raw_ts = stats.get(ts_key)
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0:
            candidates.append((float(raw_ts), prio, label))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1]))
    due_ts, _, label = candidates[0]

    ref_now = time.time() if now_ts is None else float(now_ts)
    try:
        j_min = max(0.0, float(iv.get("smart_claim_jitter_min_seconds", 120.0)))
    except (TypeError, ValueError):
        j_min = 120.0
    try:
        j_max = max(j_min, float(iv.get("smart_claim_jitter_max_seconds", 480.0)))
    except (TypeError, ValueError):
        j_max = max(j_min, 480.0)
    try:
        min_gap = max(60.0, float(iv.get("smart_claim_min_gap_seconds", 600.0)))
    except (TypeError, ValueError):
        min_gap = 600.0

    rng = jitter_fn or random.uniform
    jitter = max(0.0, float(rng(j_min, j_max)))
    wake_ts = max(due_ts, ref_now) + jitter

    if isinstance(last_quick_ts, (int, float)) and not isinstance(last_quick_ts, bool) and last_quick_ts > 0:
        wake_ts = max(wake_ts, float(last_quick_ts) + min_gap)

    return (wake_ts, label)


async def run_smart_quick_claims(
    due_entries: List[Tuple[Dict[str, Any], str]],
    notifier: Optional[TelegramNotifier] = None,
    full_config: Optional[Dict[str, Any]] = None,
    on_account_complete: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
) -> List[Dict[str, Any]]:
    """
    Runs lightweight `AccountWorker.run_quick_claim()` ONLY for accounts whose
    Vault, Free Spin, or Daily Streak just became ready.
    """
    if not due_entries:
        return []

    items = list(due_entries)
    if len(items) > 1:
        random.shuffle(items)

    intervals = (full_config or {}).get("intervals") or {}
    max_conc = max(1, int(intervals.get("max_concurrent_accounts", 10)))
    gap_min = max(0.0, float(intervals.get("shared_proxy_gap_min_seconds", 1.5)))
    gap_max = max(gap_min, float(intervals.get("shared_proxy_gap_max_seconds", 3.5)))
    proxy_pacer = ProxyPacer(min_gap_seconds=gap_min, max_gap_seconds=gap_max)

    staggers: List[float] = []
    acc_delay = 0.0
    for idx in range(len(items)):
        if idx == 0:
            staggers.append(0.0)
        else:
            acc_delay = min(90.0, acc_delay + random.uniform(8.0, 20.0))
            staggers.append(acc_delay)

    semaphore = asyncio.Semaphore(max_conc)
    progress_lock = asyncio.Lock()
    results: List[Dict[str, Any]] = []

    async def _run_one(acc: Dict[str, Any], reason: str, stagger: float) -> None:
        acc_name = acc.get("name", "Account")
        if stagger > 0:
            log.debug(f"[{acc_name}] Smart quick-claim ({reason}) staggered in {stagger:.1f}s...")
            await asyncio.sleep(stagger)

        res: Dict[str, Any]
        async with semaphore:
            worker = AccountWorker(
                acc,
                notifier=notifier,
                full_config=full_config,
                config_file=CONFIG_FILE,
                proxy_pacer=proxy_pacer,
                proxy_pool_file=PROXY_POOL_FILE,
            )
            try:
                res = await worker.run_quick_claim(reason=reason)
            except Exception as e:
                log.error(f"Error during smart quick-claim ({reason}) for {acc_name}: {e}")
                log.debug(f"Quick-claim traceback for {acc_name}:", exc_info=True)
                res = {"success": False, "error": str(e), "quick_claim": True}
            finally:
                await worker.close()

        async with progress_lock:
            results.append(
                {
                    "account": acc_name,
                    "key": account_key_for_config(acc),
                    "reason": reason,
                    "result": res,
                }
            )
            if on_account_complete is not None:
                try:
                    await on_account_complete(acc_name, res)
                except Exception as cb_err:
                    log.debug(f"Hub quick-claim update callback note: {cb_err}")

    await asyncio.gather(*(_run_one(acc, reason, staggers[i]) for i, (acc, reason) in enumerate(items)))
    return results


def _read_config_snapshot(fallback: Dict[str, Any]) -> Dict[str, Any]:
    """Reads config.json without mutating it, falling back cleanly on transient errors."""
    if not os.path.exists(CONFIG_FILE):
        return fallback
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return fallback


async def run_daemon(config: Dict[str, Any]):
    """
    Continuous background loop with integrated Telegram Living Bubble Hub
    and event-driven smart claim wakeups (Vault / Free Spin / Daily Streak).
    """
    routine_interval = resolve_routine_interval(config)
    bot_token, chat_id = resolve_bot_creds(config)

    hub: Optional[TelegramHub] = None
    poller_task: Optional[asyncio.Task] = None
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    if bot_token and chat_id:
        hub = TelegramHub(bot_token, chat_id, bot_orchestrator=True)
        poller_task = asyncio.create_task(hub.run_polling())
        log.info(f"🚀 Daemon & Telegram Hub active · interval ~{routine_interval / 3600:.1f}h")
    else:
        log.info(f"🚀 Headless daemon active (no Telegram Hub configured) · interval ~{routine_interval / 3600:.1f}h")
    _warn_missing_telethon_proxy_backend(config)

    smart_schedule: Dict[str, Dict[str, Any]] = {}
    last_activity_ts: Dict[str, float] = {}
    seen_summary_ts: Dict[str, float] = {}

    def _pick_next_wakeup(
        sleep_end_ts: float,
        active_keys: set[str],
        intervals_cfg: Dict[str, Any],
    ) -> Tuple[float, Optional[str]]:
        if not intervals_cfg.get("smart_claim_enabled", True):
            return (sleep_end_ts, None)
        earliest_ts: Optional[float] = None
        earliest_label: Optional[str] = None
        for key, entry in smart_schedule.items():
            if key not in active_keys:
                continue
            w_ts = float(entry.get("wake_ts") or 0.0)
            if w_ts <= 0 or w_ts >= sleep_end_ts - 60.0:
                continue
            if earliest_ts is None or w_ts < earliest_ts:
                earliest_ts = w_ts
                earliest_label = str(entry.get("label") or "Claim")
        if earliest_ts is not None:
            return (earliest_ts, earliest_label)
        return (sleep_end_ts, None)

    empty_logged = False
    try:
        while not stop_event.is_set():
            # Check if user paused daemon or triggered a manual run via Telegram button
            if hub and (hub.daemon_paused or hub.is_running_cycle):
                await asyncio.sleep(5)
                continue

            current_cfg = load_config()
            routine_interval = resolve_routine_interval(current_cfg)
            accounts = current_cfg.get("accounts", [])

            if not accounts:
                if not empty_logged:
                    log.info("No accounts configured yet. Manage everything from the Telegram Hub...")
                    empty_logged = True
                await asyncio.sleep(5)
                continue
            empty_logged = False

            # Respect natural overnight quiet window (manual Hub 'Run Now' still works anytime)
            quiet_secs = quiet_hours_remaining_seconds(current_cfg.get("intervals"))
            if quiet_secs > 0:
                if hub:
                    hub.is_in_quiet_hours = True
                    hub.next_run_timestamp = time.time() + quiet_secs
                    hub.next_run_label = None
                    await hub.update_dashboard()
                log.info(f"😴 Quiet hours active. Sleeping for {quiet_secs / 3600:.2f} hours before resuming...")
                quiet_end = time.time() + quiet_secs
                quiet_cfg_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
                while time.time() < quiet_end and not stop_event.is_set():
                    if hub and (hub.daemon_paused or hub.is_running_cycle):
                        break
                    try:
                        cur_q_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
                    except OSError:
                        cur_q_mtime = quiet_cfg_mtime
                    if cur_q_mtime != quiet_cfg_mtime:
                        quiet_cfg_mtime = cur_q_mtime
                        reloaded_cfg = _read_config_snapshot(current_cfg)
                        if quiet_hours_remaining_seconds(reloaded_cfg.get("intervals")) <= 0:
                            log.info("☀️ Quiet hours disabled — resuming 24/7 automation.")
                            break
                    await asyncio.sleep(min(5, max(1, quiet_end - time.time())))
                if hub:
                    hub.is_in_quiet_hours = False
                continue

            # Run routine cycle
            enabled_count = sum(1 for a in accounts if a.get("enabled", True))
            if hub:
                hub.is_in_quiet_hours = False
                hub.is_running_cycle = True
                hub.next_run_label = None
                hub.set_cycle_progress(0, enabled_count)
                await hub.update_dashboard()

            async def _on_account_done(acc_name: str, res: Dict[str, Any], done: int, total: int) -> None:
                if hub:
                    hub.record_account_result(acc_name, res)
                    hub.set_cycle_progress(done, total)
                    await hub.update_dashboard()

            notifier = TelegramNotifier(bot_token, chat_id) if (bot_token and chat_id) else None
            round_results: List[Dict[str, Any]] = []
            try:
                round_results = await run_single_round(
                    accounts,
                    notifier=notifier,
                    full_config=current_cfg,
                    on_account_complete=_on_account_done if hub else None,
                )
            finally:
                if hub:
                    hub.is_running_cycle = False
                    hub.clear_cycle_progress()

            # Refresh per-account smart claim timers from round results
            intervals_cfg = as_dict(current_cfg.get("intervals"))
            enabled_by_key = {
                account_key_for_config(a): a
                for a in accounts
                if a.get("enabled", True)
            }
            now_after_round = time.time()
            for item in round_results:
                key = item.get("key")
                acc_obj = enabled_by_key.get(key) if key else None
                res_obj = as_dict(item.get("result"))
                if not key or not acc_obj:
                    continue
                st_obj = as_dict(res_obj.get("stats"))
                run_ts = float(st_obj.get("last_run_ts") or now_after_round)
                last_activity_ts[key] = run_ts
                seen_summary_ts[key] = run_ts
                if res_obj.get("success"):
                    nxt = compute_next_smart_wakeup(
                        acc_obj,
                        st_obj,
                        intervals=intervals_cfg,
                        last_quick_ts=run_ts,
                        now_ts=now_after_round,
                    )
                    if nxt:
                        smart_schedule[key] = {
                            "wake_ts": nxt[0],
                            "label": nxt[1],
                            "name": acc_obj.get("name", "Account"),
                        }
                    else:
                        smart_schedule.pop(key, None)
                else:
                    smart_schedule.pop(key, None)

            for stale_key in list(smart_schedule.keys()):
                if stale_key not in enabled_by_key:
                    smart_schedule.pop(stale_key, None)

            # Sleep until next scheduled full run (+/- 25% natural drift around routine_interval)
            drift_span = max(300.0, routine_interval * 0.25)
            jitter = random.uniform(-drift_span, drift_span)
            sleep_time = max(900.0, routine_interval + jitter)
            sleep_end = time.time() + sleep_time

            next_ts, next_label = _pick_next_wakeup(sleep_end, set(enabled_by_key.keys()), intervals_cfg)
            if hub:
                hub.next_run_timestamp = next_ts
                hub.next_run_label = next_label
                await hub.update_dashboard()

            hours = sleep_time / 3600
            if next_label:
                smart_in = format_duration_short(max(0.0, next_ts - time.time()))
                log.info(
                    f"💤 Round complete · next full run in {hours:.2f}h · "
                    f"⚡ smart claim ({next_label}) in ~{smart_in}"
                )
            else:
                log.info(f"💤 Round complete · next run in {hours:.2f}h")

            # Sleep in 5-second intervals, executing targeted smart quick-claims as timers mature
            last_cfg_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
            last_shown_target = (round(next_ts), next_label)

            while time.time() < sleep_end and not stop_event.is_set():
                if hub and hub.daemon_paused:
                    break

                # Reload config snapshot if user modified accounts/toggles via Hub during sleep
                try:
                    cur_mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0.0
                except OSError:
                    cur_mtime = last_cfg_mtime
                if cur_mtime != last_cfg_mtime:
                    last_cfg_mtime = cur_mtime
                    current_cfg = _read_config_snapshot(current_cfg)
                    intervals_cfg = as_dict(current_cfg.get("intervals"))
                    accounts = current_cfg.get("accounts", [])
                    enabled_by_key = {
                        account_key_for_config(a): a
                        for a in accounts
                        if a.get("enabled", True)
                    }
                    label_to_toggle = {"Vault": "auto_vault", "Spin": "auto_spin", "Daily": "auto_daily"}
                    for stale_key in list(smart_schedule.keys()):
                        if stale_key not in enabled_by_key:
                            smart_schedule.pop(stale_key, None)
                            continue
                        t_key = label_to_toggle.get(str(smart_schedule[stale_key].get("label") or ""))
                        acc_obj = enabled_by_key[stale_key]
                        if t_key and not as_dict(acc_obj.get("settings")).get(t_key, True):
                            summ = hub.account_summaries.get(acc_obj.get("name", "")) if hub else None
                            nxt = compute_next_smart_wakeup(
                                acc_obj,
                                summ,
                                intervals=intervals_cfg,
                                last_quick_ts=last_activity_ts.get(stale_key),
                                now_ts=time.time(),
                            )
                            if nxt:
                                smart_schedule[stale_key] = {
                                    "wake_ts": nxt[0],
                                    "label": nxt[1],
                                    "name": acc_obj.get("name", "Account"),
                                }
                            else:
                                smart_schedule.pop(stale_key, None)

                # If Quiet Hours start mid-sleep, break out so outer loop handles Quiet Hours cleanly
                if quiet_hours_remaining_seconds(intervals_cfg) > 0:
                    break

                # Wait out manual Hub 'Run Now' cycles before touching any account
                if hub and hub.is_running_cycle:
                    await asyncio.sleep(3)
                    continue

                # Sync timers refreshed by manual Hub 'Run Now' or newly linked accounts
                if hub:
                    now_sync = time.time()
                    for key, acc_obj in enabled_by_key.items():
                        acc_name = acc_obj.get("name", "Account")
                        summ = hub.account_summaries.get(acc_name)
                        if not isinstance(summ, dict):
                            continue
                        s_ts = float(summ.get("last_run_ts") or 0.0)
                        if s_ts > seen_summary_ts.get(key, 0.0):
                            seen_summary_ts[key] = s_ts
                            last_activity_ts[key] = max(last_activity_ts.get(key, 0.0), s_ts)
                            if summ.get("last_error"):
                                smart_schedule.pop(key, None)
                            else:
                                nxt = compute_next_smart_wakeup(
                                    acc_obj,
                                    summ,
                                    intervals=intervals_cfg,
                                    last_quick_ts=last_activity_ts[key],
                                    now_ts=now_sync,
                                )
                                if nxt:
                                    smart_schedule[key] = {
                                        "wake_ts": nxt[0],
                                        "label": nxt[1],
                                        "name": acc_name,
                                    }
                                else:
                                    smart_schedule.pop(key, None)

                # Fire smart quick-claims for any account(s) whose timer has matured
                now_tick = time.time()
                if intervals_cfg.get("smart_claim_enabled", True):
                    due_keys = [
                        key
                        for key, entry in smart_schedule.items()
                        if key in enabled_by_key
                        and float(entry.get("wake_ts") or 0.0) <= now_tick
                        and float(entry.get("wake_ts") or 0.0) < sleep_end - 60.0
                    ]
                    if due_keys:
                        # Coalesce any sibling accounts due within the next 60s into one staggered burst
                        burst_keys = [
                            key
                            for key, entry in smart_schedule.items()
                            if key in enabled_by_key
                            and float(entry.get("wake_ts") or 0.0) <= now_tick + 60.0
                            and float(entry.get("wake_ts") or 0.0) < sleep_end - 60.0
                        ]
                        due_entries = [
                            (enabled_by_key[k], str(smart_schedule[k].get("label") or "Claim"))
                            for k in burst_keys
                        ]
                        if due_entries:
                            if hub:
                                hub.is_running_cycle = True
                                hub.set_cycle_progress(0, len(due_entries))
                                await hub.update_dashboard()

                            quick_done = 0

                            async def _on_quick_done(acc_name: str, res: Dict[str, Any]) -> None:
                                nonlocal quick_done
                                quick_done += 1
                                if hub:
                                    hub.record_account_result(acc_name, res)
                                    hub.set_cycle_progress(quick_done, len(due_entries))
                                    await hub.update_dashboard()

                            quick_results: List[Dict[str, Any]] = []
                            try:
                                quick_results = await run_smart_quick_claims(
                                    due_entries,
                                    notifier=notifier,
                                    full_config=current_cfg,
                                    on_account_complete=_on_quick_done if hub else None,
                                )
                            finally:
                                if hub:
                                    hub.is_running_cycle = False
                                    hub.clear_cycle_progress()

                            after_quick_ts = time.time()
                            for item in quick_results:
                                key = item.get("key")
                                acc_obj = enabled_by_key.get(key) if key else None
                                res_obj = as_dict(item.get("result"))
                                if not key or not acc_obj:
                                    continue
                                st_obj = as_dict(res_obj.get("stats"))
                                run_ts = float(st_obj.get("last_run_ts") or after_quick_ts)
                                last_activity_ts[key] = run_ts
                                seen_summary_ts[key] = run_ts
                                if res_obj.get("success"):
                                    nxt = compute_next_smart_wakeup(
                                        acc_obj,
                                        st_obj,
                                        intervals=intervals_cfg,
                                        last_quick_ts=run_ts,
                                        now_ts=after_quick_ts,
                                    )
                                    if nxt:
                                        smart_schedule[key] = {
                                            "wake_ts": nxt[0],
                                            "label": nxt[1],
                                            "name": acc_obj.get("name", "Account"),
                                        }
                                    else:
                                        smart_schedule.pop(key, None)
                                else:
                                    # Back off failing account until next full routine round
                                    smart_schedule.pop(key, None)

                            # Force dashboard refresh so header immediately returns to Active with updated next timer
                            last_shown_target = (-1, None)

                next_ts, next_label = _pick_next_wakeup(sleep_end, set(enabled_by_key.keys()), intervals_cfg)
                cur_target = (round(next_ts), next_label)
                if hub and cur_target != last_shown_target:
                    hub.next_run_timestamp = next_ts
                    hub.next_run_label = next_label
                    last_shown_target = cur_target
                    await hub.update_dashboard()

                wait_target = min(sleep_end, next_ts)
                await asyncio.sleep(min(5, max(1, wait_target - time.time())))

    except asyncio.CancelledError:
        log.info("Daemon received cancellation. Shutting down gracefully...")
    finally:
        if poller_task and not poller_task.done():
            poller_task.cancel()
            try:
                await poller_task
            except asyncio.CancelledError:
                pass
        if hub:
            await hub.close()


def _print_accounts_status(cfg: Dict[str, Any]) -> None:
    accounts = cfg.get("accounts", [])
    print("\n=== Configured My Age Accounts ===")
    if not accounts:
        print("  (No accounts yet)")
    for idx, acc in enumerate(accounts, start=1):
        tg = acc.get("telethon") or {}
        phone = tg.get("phone") or "-"
        tg_proxy, use_tg_proxy = resolve_account_telethon_proxy(acc)
        tg_host = extract_proxy_host_and_subnet(tg_proxy)[0] if (use_tg_proxy and tg_proxy) else "Direct"
        dev = tg.get("device") or {}
        dev_label = dev.get("device_model") or "Default"
        if not tg.get("session_str"):
            linked = "⚪ No Telethon session"
        elif _is_account_revoked(acc):
            linked = f"🔴 REVOKED (Re-Link Needed) [{tg_host}]"
        else:
            linked = f"🟢 Active ({tg_host} · {dev_label})"
        age = init_data_age_seconds(acc.get("init_data", ""))
        if age is None:
            ttl = "No initData"
        elif age >= 86400:
            ttl = f"Expired ({age / 3600:.1f}h old)"
        else:
            ttl = f"Valid ({24.0 - age / 3600:.1f}h left)"
        print(f"  [{idx}] {acc.get('name', 'Account')} | Phone: {phone} | {linked} | {ttl}")
    print("==================================")


async def _prompt_line(prompt_text: str) -> str:
    return (await asyncio.to_thread(input, prompt_text)).strip()


async def _prompt_line_with_timeout(
    prompt_text: str,
    timeout: Optional[float],
    default: str = "",
) -> Tuple[str, bool]:
    """
    Prompts on stdin cleanly. When timeout is provided on a readable fd, waits via
    event-loop reader (no leaked background threads) and returns (default, True) on timeout.
    """
    if timeout is None:
        return await _prompt_line(prompt_text), False

    timeout_s = max(0.0, float(timeout))
    if timeout_s <= 0.0:
        print(f"{prompt_text}{default} (auto-continuing)")
        return default, True

    fd: Optional[int] = None
    try:
        fd = sys.stdin.fileno()
    except Exception:
        fd = None

    if fd is None:
        try:
            res = await asyncio.wait_for(_prompt_line(prompt_text), timeout=timeout_s)
            return res, False
        except asyncio.TimeoutError:
            print(f"{default} (auto-continuing)")
            return default, True

    print(prompt_text, end="", flush=True)
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    def _on_stdin_ready() -> None:
        ready.set()

    added_reader = False
    try:
        loop.add_reader(fd, _on_stdin_ready)
        added_reader = True
    except (NotImplementedError, PermissionError, OSError):
        added_reader = False

    try:
        if added_reader:
            await asyncio.wait_for(ready.wait(), timeout=timeout_s)
        else:
            deadline = time.monotonic() + timeout_s
            while True:
                slice_s = min(0.25, max(0.01, deadline - time.monotonic()))
                rlist, _, _ = await asyncio.to_thread(select.select, [fd], [], [], slice_s)
                if rlist:
                    break
                if time.monotonic() >= deadline:
                    raise asyncio.TimeoutError()
        return sys.stdin.readline().strip(), False
    except asyncio.TimeoutError:
        print(f"{default} (auto-continuing)")
        return default, True
    finally:
        if added_reader:
            try:
                loop.remove_reader(fd)
            except Exception:
                pass


def _build_tg_proxy_dedup_view(
    cfg: Dict[str, Any], exclude_account_idx: Optional[int] = None
) -> Dict[str, Any]:
    """Builds a non-mutating proxy usage view covering both HTTP and pinned MTProto proxies."""
    accounts = cfg.get("accounts", [])
    view_accs: List[Dict[str, Any]] = []
    seen_other_http: set[str] = set()
    extra_mtproto: List[Dict[str, Any]] = []
    for idx, acc in enumerate(accounts):
        if not isinstance(acc, dict):
            view_accs.append({})
            continue
        http_p = normalize_proxy_url(acc.get("proxy"))
        view_accs.append({"enabled": acc.get("enabled", True), "proxy": http_p})
        if exclude_account_idx is not None and idx == exclude_account_idx:
            continue
        if http_p:
            seen_other_http.add(http_p)
        mt_p, use_mt = resolve_account_telethon_proxy(acc)
        if use_mt and mt_p and mt_p not in seen_other_http:
            extra_mtproto.append({"enabled": acc.get("enabled", True), "proxy": mt_p})
    return {"accounts": [*view_accs, *extra_mtproto]}


async def _resolve_qr_proxy_choice(
    link_idx: Optional[int], cfg: Dict[str, Any]
) -> Tuple[Optional[str], bool]:
    """
    Tests account/pool proxy reachability for Telegram MTProto login and lets the
    user enter a custom proxy, pick from proxies_tg.txt/proxies.txt, or go Direct.
    """
    accounts = cfg.get("accounts", [])
    tg_pool = load_proxy_pool(TG_PROXY_POOL_FILE)
    active_pool_file = TG_PROXY_POOL_FILE if tg_pool else PROXY_POOL_FILE
    dedup_cfg = _build_tg_proxy_dedup_view(cfg, exclude_account_idx=link_idx)

    saved_proxy: Optional[str] = None
    if link_idx is not None and 0 <= link_idx < len(accounts):
        acc = accounts[link_idx]
        tg = acc.get("telethon") or {}
        if tg.get("mtproto_proxy"):
            saved_proxy = normalize_proxy_url(tg.get("mtproto_proxy"))
        elif tg.get("use_proxy") is False:
            saved_proxy = None
        elif tg_pool:
            saved_proxy = pick_unused_proxy(
                dedup_cfg, pool_path=TG_PROXY_POOL_FILE, exclude_account_idx=link_idx
            )
        else:
            saved_proxy = normalize_proxy_url(acc.get("proxy"))

    candidate_proxy = saved_proxy or pick_unused_proxy(
        dedup_cfg, pool_path=active_pool_file, exclude_account_idx=link_idx
    )
    tried_proxies = set()

    while True:
        if not candidate_proxy:
            raw = await _prompt_line(
                "Telegram MTProto Proxy URL / IP:PORT:USER:PASS (press Enter for Direct connection): "
            )
            if not raw:
                return None, False
            norm = normalize_proxy_url(raw)
            if not norm:
                print("❌ Invalid proxy format. Example: 192.168.1.10:8080:user:pass")
                continue
            candidate_proxy = norm

        tried_proxies.add(candidate_proxy)
        print(f"Testing Telegram MTProto proxy {candidate_proxy.split('@')[-1]} against Telegram DC...")
        ok, info = await test_proxy_connectivity(candidate_proxy)
        if ok:
            print(f"✅ {info}")
            return candidate_proxy, True

        print(f"⚠️ {info}")
        print(
            "Options:\n"
            "  [1] Enter a new working Telegram proxy (pinned as MTProto proxy)\n"
            f"  [2] Pick another proxy from {active_pool_file}\n"
            "  [3] Connect directly for Telegram login/refresh (keeps HTTP WebApp proxy untouched)"
        )
        choice = await _prompt_line("Select [1/2/3] (default 3): ")
        if choice == "1":
            raw = await _prompt_line("Enter working proxy (IP:PORT:USER:PASS or socks5://...): ")
            norm = normalize_proxy_url(raw)
            if not norm:
                print("❌ Invalid proxy format.")
                continue
            candidate_proxy = norm
        elif choice == "2":
            pool = load_proxy_pool(active_pool_file)
            if not pool or all(p in tried_proxies for p in pool):
                print(f"❌ No more untried proxies left in {active_pool_file}.")
                candidate_proxy = None
            else:
                candidate_proxy = pick_unused_proxy(
                    dedup_cfg,
                    pool_path=active_pool_file,
                    exclude_proxies=tried_proxies,
                    exclude_account_idx=link_idx,
                )
        else:
            return None, False


async def run_qr_onboarding(ask_start_at_end: bool = True) -> bool:
    """
    Interactive multi-account Telegram onboarding & revocation-recovery wizard
    supporting QR Code Scan, Phone + OTP Code, and StringSession Import, with
    pinned InitConnection device profiles and strict HTTP/MTProto proxy isolation.
    Returns True if the user chooses to start the 24/7 daemon right afterwards.
    """
    cfg = load_config()
    if not HAS_TELETHON:
        print("\n❌ Telethon is not installed. Run: pip install -r requirements.txt")
        return False

    api_id, api_hash = resolve_telethon_app_creds(cfg)
    if not api_id or not api_hash:
        print("\nTelegram API credentials (from https://my.telegram.org) are required.")
        raw_id = await _prompt_line("Enter TELEGRAM_API_ID: ")
        raw_hash = await _prompt_line("Enter TELEGRAM_API_HASH: ")
        if not raw_id.isdigit() or not raw_hash:
            log.error("Valid TELEGRAM_API_ID and TELEGRAM_API_HASH are required.")
            return False
        update_env_values({"TELEGRAM_API_ID": raw_id, "TELEGRAM_API_HASH": raw_hash})
        api_id, api_hash = int(raw_id), raw_hash

    print("\n📱 Telegram Multi-Account Onboarding & Session Recovery")
    print("Tip: Keep Telegram on a sticky residential/ISP proxy or clean Direct IP (proxies_tg.txt).")

    while True:
        _print_accounts_status(cfg)
        entry = await _prompt_line(
            "\nEnter phone number (e.g. +234...) or account # to link/recover (or 'done'): "
        )
        if not entry or entry.lower() in ("done", "exit", "quit", "q", "start"):
            break

        accounts = cfg.get("accounts", [])
        link_idx: Optional[int] = None
        expected_phone = ""
        platform = "tdesktop"

        if entry.isdigit() and 1 <= int(entry) <= len(accounts):
            link_idx = int(entry) - 1
            existing = accounts[link_idx]
            platform = existing.get("platform", "tdesktop")
            expected_phone = normalize_phone((existing.get("telethon") or {}).get("phone"))
            if not expected_phone:
                phone_in = await _prompt_line(
                    f"Optional phone label for '{existing.get('name')}' (Enter to skip): "
                )
                expected_phone = normalize_phone(phone_in)
        else:
            expected_phone = normalize_phone(entry)
            if not expected_phone:
                print("❌ Enter a valid phone number with country code, account #, or 'done'.")
                continue
            for idx, existing in enumerate(accounts):
                ex_phone = normalize_phone((existing.get("telethon") or {}).get("phone"))
                if ex_phone and ex_phone == expected_phone:
                    link_idx = idx
                    platform = existing.get("platform", "tdesktop")
                    break

        target_acc_cfg = accounts[link_idx] if link_idx is not None else None
        platform = resolve_default_telethon_platform(target_acc_cfg)
        acc_api_id, acc_api_hash = resolve_telethon_app_creds(cfg, account_cfg=target_acc_cfg)
        acc_api_id = acc_api_id or api_id
        acc_api_hash = acc_api_hash or api_hash

        print(
            "\nClient platform (should match what you chose on https://my.telegram.org):\n"
            f"  [1] Desktop / Windows-macOS-Linux ({'default' if platform != 'android' else 'switch'})\n"
            f"  [2] Android ({'default' if platform == 'android' else 'use if your my.telegram.org app is Android'})"
        )
        plat_choice = await _prompt_line(f"Platform [1/2] (default {'2' if platform == 'android' else '1'}): ")
        if plat_choice == "2":
            platform = "android"
        elif plat_choice == "1":
            platform = "tdesktop"

        # Routing selection for Telegram MTProto (strictly isolated from MyAge HTTP proxy)
        tg_pool = load_proxy_pool(TG_PROXY_POOL_FILE)
        print(
            "\nTelegram MTProto routing:\n"
            f"  [1] Sticky Proxy ({TG_PROXY_POOL_FILE if tg_pool else PROXY_POOL_FILE} / saved) (default)\n"
            "  [2] Direct Telegram connection (no MTProto proxy; keeps HTTP WebApp proxy)\n"
            "  [3] Enter custom ISP/Residential proxy for Telegram"
        )
        route_choice = await _prompt_line("Routing [1/2/3] (default 1): ")
        used_dedicated_tg_pool = bool(tg_pool)
        if route_choice == "2":
            chosen_mtproto_proxy, use_tg_proxy = None, False
        elif route_choice == "3":
            chosen_mtproto_proxy, use_tg_proxy = None, False
            while True:
                raw_custom = await _prompt_line("Enter custom Telegram proxy (IP:PORT:USER:PASS or socks5://...): ")
                if not raw_custom:
                    break
                norm_custom = normalize_proxy_url(raw_custom)
                if not norm_custom:
                    print("❌ Invalid proxy format.")
                    continue
                print(f"Testing Telegram MTProto proxy {norm_custom.split('@')[-1]}...")
                ok_c, info_c = await test_proxy_connectivity(norm_custom)
                if ok_c:
                    print(f"✅ {info_c}")
                    chosen_mtproto_proxy, use_tg_proxy = norm_custom, True
                    used_dedicated_tg_pool = True  # Don't overwrite general HTTP proxy
                    break
                print(f"⚠️ {info_c}")
                retry_c = await _prompt_line("Try another proxy? [Y/n]: ")
                if retry_c.lower() in ("n", "no"):
                    break
        else:
            chosen_mtproto_proxy, use_tg_proxy = await _resolve_qr_proxy_choice(link_idx, cfg)

        if use_tg_proxy and chosen_mtproto_proxy and not has_telethon_proxy_backend():
            print(
                "❌ 'python-socks' is not installed on this machine — Telegram cannot use proxies without it.\n"
                "   Run: pip install -r requirements.txt  (or choose Direct connection [2])."
            )
            continue

        # Optional auto-referral selection for brand-new accounts (never applied to existing accounts)
        selected_referrer: Optional[Dict[str, Any]] = None
        existing_tg_ids = collect_existing_tg_ids(cfg)
        if link_idx is None:
            needy_refs, all_refs = get_referrer_candidates(cfg)
            if needy_refs:
                top_ref = needy_refs[0]
                print(
                    "\nReferral target for this brand-new account:\n"
                    f"  [1] Auto-Refer -> {top_ref['name']} ({top_ref['friends']}/{top_ref['friends_need']} friend, "
                    f"{top_ref['days']}/{top_ref['days_need']}d) (default)\n"
                    "  [2] Pick another existing account\n"
                    "  [3] Direct (no referral)"
                )
                ref_choice = (await _prompt_line("Referral [1/2/3] (default 1): ")) or "1"
                if ref_choice == "1":
                    selected_referrer = top_ref
                elif ref_choice == "2":
                    for r_pos, cand in enumerate(all_refs, start=1):
                        need_tag = "needs friend" if cand["needs_friend"] else "covered/eligible"
                        print(f"    ({r_pos}) {cand['name']} [{cand['friends']}/{cand['friends_need']} friend · {need_tag}]")
                    pick_raw = await _prompt_line(f"Select referrer [1-{len(all_refs)}] (Enter for none): ")
                    if pick_raw.isdigit() and 1 <= int(pick_raw) <= len(all_refs):
                        selected_referrer = all_refs[int(pick_raw) - 1]
            elif all_refs:
                print(
                    "\nReferral target (all existing accounts are already eligible or have pending referrals):\n"
                    "  [1] Direct (no referral) (default)\n"
                    "  [2] Pick an existing account anyway"
                )
                ref_choice = (await _prompt_line("Referral [1/2] (default 1): ")) or "1"
                if ref_choice == "2":
                    for r_pos, cand in enumerate(all_refs, start=1):
                        print(f"    ({r_pos}) {cand['name']} [{cand['friends']}/{cand['friends_need']} friend]")
                    pick_raw = await _prompt_line(f"Select referrer [1-{len(all_refs)}] (Enter for none): ")
                    if pick_raw.isdigit() and 1 <= int(pick_raw) <= len(all_refs):
                        selected_referrer = all_refs[int(pick_raw) - 1]

        ref_invite_url = selected_referrer["invite_url"] if selected_referrer else None
        ref_tg_id = selected_referrer["tg_id"] if selected_referrer else None

        # Method choice: QR Code vs Phone+OTP vs StringSession Import
        def_method = "2" if platform == "android" else "1"
        print(
            "\nLogin method:\n"
            f"  [1] QR Code Scan ({'recommended for Desktop API ID' if def_method == '1' else 'Desktop scan'})\n"
            f"  [2] Phone + OTP Code ({'default — matches Android API ID' if def_method == '2' else 'use if QR sessions get revoked'})\n"
            "  [3] Paste existing Telethon StringSession"
        )
        method_choice = (await _prompt_line(f"Method [1/2/3] (default {def_method}): ")) or def_method

        was_revoked = bool(target_acc_cfg and _is_account_revoked(target_acc_cfg))
        base_seed = expected_phone or str(link_idx if link_idx is not None else len(accounts))
        dev_seed = f"{base_seed}:{int(time.time())}" if was_revoked else base_seed
        pinned_device = pick_unique_telethon_device(
            cfg,
            seed=dev_seed,
            platform=platform,
            exclude_account_idx=None if was_revoked else link_idx,
        )

        async def _ask_2fa() -> str:
            return await asyncio.to_thread(
                getpass.getpass, "🔐 Two-Step Verification active. Enter 2FA password: "
            )

        res: Optional[Dict[str, Any]] = None
        if method_choice == "2":
            otp_phone = expected_phone
            if not otp_phone:
                raw_p = await _prompt_line("Enter phone number with country code (e.g. +234...): ")
                otp_phone = normalize_phone(raw_p)
            if not otp_phone:
                print("❌ Valid phone number with country code is required for Phone + OTP login.")
                continue
            expected_phone = otp_phone

            otp_helper = TelethonOTPLogin(
                api_id=acc_api_id,
                api_hash=acc_api_hash,
                phone=otp_phone,
                proxy_url=chosen_mtproto_proxy if use_tg_proxy else None,
                platform=platform,
                device_profile=pinned_device,
                keep_connected=True,
                invite_url=ref_invite_url,
                existing_tg_ids=existing_tg_ids if ref_invite_url else None,
                referrer_tg_id=ref_tg_id,
            )
            try:
                try:
                    sent = await otp_helper.send_code()
                    print(f"📩 Code sent {sent['delivery']} to {otp_phone}.")
                except Exception as e:
                    print(f"❌ Failed to send OTP code: {e}")
                    continue

                for code_try in range(1, 4):
                    code_in = await _prompt_line("Enter Telegram verification code (or 'cancel'): ")
                    if not code_in or code_in.lower() == "cancel":
                        break
                    try:
                        status, payload = await otp_helper.submit_code(code_in)
                        if status == "ok":
                            res = payload
                            break
                        if status == "2fa_needed":
                            for pw_try in range(1, 4):
                                pw = await _ask_2fa()
                                try:
                                    res = await otp_helper.submit_2fa(pw)
                                    break
                                except Exception as pw_err:
                                    if "PasswordHashInvalid" in type(pw_err).__name__ and pw_try < 3:
                                        print("⚠️ Incorrect 2FA password. Try again.")
                                        continue
                                    raise
                            break
                    except ValueError as val_err:
                        if code_try < 3:
                            print(f"⚠️ {val_err}")
                            continue
                        print(f"❌ Phone OTP login failed: {val_err}")
                        break
                    except Exception as otp_err:
                        ename = type(otp_err).__name__
                        if "PhoneCodeInvalid" in ename and code_try < 3:
                            print("⚠️ Invalid OTP code. Please try again.")
                            continue
                        print(f"❌ Phone OTP login failed: {otp_err}")
                        break
            finally:
                await otp_helper.close()
            if res is None:
                continue

        elif method_choice == "3":
            raw_sess = await asyncio.to_thread(
                getpass.getpass, "Paste Telethon StringSession (hidden input): "
            )
            try:
                res = await TelethonSessionImporter.verify_and_extract(
                    api_id=acc_api_id,
                    api_hash=acc_api_hash,
                    session_str=raw_sess,
                    proxy_url=chosen_mtproto_proxy if use_tg_proxy else None,
                    platform=platform,
                    device_profile=pinned_device,
                    invite_url=ref_invite_url,
                    existing_tg_ids=existing_tg_ids if ref_invite_url else None,
                    referrer_tg_id=ref_tg_id,
                )
            except Exception as imp_err:
                print(f"❌ StringSession import failed: {imp_err}")
                continue

        else:
            qr_helper = TelethonQRLogin(
                api_id=acc_api_id,
                api_hash=acc_api_hash,
                proxy_url=chosen_mtproto_proxy if use_tg_proxy else None,
                platform=platform,
                seed=dev_seed,
                device_profile=pinned_device,
                invite_url=ref_invite_url,
                existing_tg_ids=existing_tg_ids if ref_invite_url else None,
                referrer_tg_id=ref_tg_id,
            )

            def _show_qr(url: str, attempt: int) -> None:
                print(f"\n--- Scan QR Code (attempt {attempt}, wait ~25s auto-refresh) ---")
                print(render_qr_terminal(url))
                print("Open Telegram on phone -> Settings -> Devices -> Link Desktop Device\n")

            try:
                res = await qr_helper.login_interactive(on_qr_url=_show_qr, on_need_2fa=_ask_2fa)
            except Exception as e:
                print(f"❌ QR login failed: {e}")
                continue

        scanned_phone = res.get("phone") or ""
        if expected_phone and scanned_phone and expected_phone.lstrip("+") != scanned_phone.lstrip("+"):
            confirm = await _prompt_line(
                f"⚠️ Logged-in phone {scanned_phone} differs from entered {expected_phone}. "
                f"Save anyway as {res.get('tg_name')}? [Y/n]: "
            )
            if confirm.lower() in ("n", "no"):
                print("Skipped saving this session.")
                continue

        # Preserve matched account's existing platform & UA when uid hits an existing slot.
        matched_slot = link_idx
        if matched_slot is None and res.get("tg_id") is not None:
            for i, acc in enumerate(accounts):
                uid = extract_tg_user_id(acc.get("init_data", "")) or (acc.get("telethon") or {}).get("tg_id")
                if uid == res["tg_id"]:
                    matched_slot = i
                    break

        target_platform = platform
        existing_ua = accounts[matched_slot].get("user_agent") if matched_slot is not None else None
        other_uas = {
            a.get("user_agent")
            for idx_u, a in enumerate(accounts)
            if idx_u != matched_slot and a.get("user_agent")
        }
        if existing_ua and MyAgeClient._is_ua_compatible(existing_ua, target_platform) and existing_ua not in other_uas:
            pinned_ua = existing_ua
        else:
            pinned_ua = MyAgeClient.pick_unique_agent(
                cfg,
                res.get("init_data") or str(res.get("tg_id") or expected_phone),
                platform=target_platform,
                exclude_account_idx=matched_slot,
            )

        existing_http_proxy = (
            accounts[matched_slot].get("proxy") if matched_slot is not None else None
        )
        existing_locked_direct = (
            bool(accounts[matched_slot].get("proxy_locked_direct"))
            if matched_slot is not None
            else False
        )
        http_proxy_arg = (
            chosen_mtproto_proxy
            if (use_tg_proxy and not used_dedicated_tg_pool and not existing_http_proxy and not existing_locked_direct)
            else None
        )
        auto_assign_http = (matched_slot is None) or (not existing_http_proxy and not existing_locked_direct)

        was_new_slot = matched_slot is None
        avoid_ref_hosts = (
            {selected_referrer["http_host"]}
            if (was_new_slot and selected_referrer and selected_referrer.get("http_host"))
            else None
        )
        avoid_ref_subnets = (
            {selected_referrer["http_subnet"]}
            if (was_new_slot and selected_referrer and selected_referrer.get("http_subnet"))
            else None
        )
        if was_new_slot and http_proxy_arg and (avoid_ref_hosts or avoid_ref_subnets):
            cand_h, cand_s = extract_proxy_host_and_subnet(http_proxy_arg)
            if (avoid_ref_hosts and cand_h in avoid_ref_hosts) or (avoid_ref_subnets and cand_s in avoid_ref_subnets):
                http_proxy_arg = None

        referral_failed_closed = bool(
            was_new_slot
            and selected_referrer
            and not res.get("referral_blocked_reason")
            and not res.get("referral_param_embedded")
        )

        saved_idx = upsert_account_record(
            cfg,
            name=res.get("tg_name") or expected_phone or "Account",
            init_data="" if referral_failed_closed else (res.get("init_data") or ""),
            link_idx=matched_slot,
            proxy_url=http_proxy_arg,
            user_agent=pinned_ua,
            auto_assign_proxy=auto_assign_http,
            platform=target_platform,
            telethon_cfg={
                "phone": scanned_phone or expected_phone or None,
                "tg_id": res.get("tg_id"),
                "session_str": res.get("session_str"),
                "use_proxy": bool(use_tg_proxy and chosen_mtproto_proxy),
                "mtproto_proxy": chosen_mtproto_proxy if use_tg_proxy else None,
                "device": res.get("device") or pinned_device,
                "bot_peer": res.get("bot_peer"),
                "app_id": res.get("app_id") or acc_api_id,
                "login_method": res.get("login_method"),
                "linked_at": res.get("linked_at"),
            },
            avoid_proxy_hosts=avoid_ref_hosts,
            avoid_proxy_subnets=avoid_ref_subnets,
        )
        if pinned_ua and 0 <= saved_idx < len(cfg["accounts"]):
            cfg["accounts"][saved_idx]["user_agent"] = pinned_ua
        if referral_failed_closed and 0 <= saved_idx < len(cfg["accounts"]):
            cfg["accounts"][saved_idx]["enabled"] = False
        atomic_write_json(CONFIG_FILE, cfg)
        saved_acc = cfg["accounts"][saved_idx]

        # Lightweight first POST /api/session handshake for new accounts to lock in referral attribution
        ref_summary_line = ""
        if referral_failed_closed:
            ref_err = res.get("referral_error") or "Telegram did not embed start_param into initData"
            ref_summary_line = (
                f"   🛑 PAUSED (untouched on My Age) — referral start_param did not attach ({ref_err}). "
                f"Referrer slot kept open for {selected_referrer['name']}."
            )
        elif was_new_slot and res.get("init_data"):
            from core.api import MyAgeAPI

            hs_client = MyAgeClient(
                init_data=res["init_data"],
                platform=saved_acc.get("platform", target_platform),
                proxy=normalize_proxy_url(saved_acc.get("proxy")),
                user_agent=saved_acc.get("user_agent"),
            )
            try:
                s_resp = as_dict(await MyAgeAPI(hs_client).get_session())
                ref_now = dict(as_dict(saved_acc.get("referral")))
                parsed_own = parse_myage_invite_link(s_resp.get("invite"))
                if parsed_own:
                    ref_now["invite_url"] = parsed_own["url"]
                fr_obj = as_dict(s_resp.get("friends"))
                if "count" in fr_obj:
                    ref_now["friends_count"] = int(fr_obj.get("count") or 0)
                if "waiting" in fr_obj:
                    ref_now["friends_waiting"] = int(fr_obj.get("waiting") or 0)

                welcome_claimed = bool(as_dict(s_resp.get("welcome")).get("claimed"))
                if selected_referrer:
                    ref_name = selected_referrer["name"]
                    blocked_reason = res.get("referral_blocked_reason")
                    if blocked_reason:
                        ref_summary_line = f"   🛡️ Referral skipped ({blocked_reason}) — opened direct WebView."
                    elif welcome_claimed:
                        ref_summary_line = (
                            f"   ℹ️ Account already used My Age previously — referrer slot kept open for {ref_name}."
                        )
                    elif res.get("referral_param_embedded"):
                        ref_now["referred_by_tg_id"] = selected_referrer.get("tg_id")
                        ref_now["referred_by_name"] = ref_name
                        ref_now["referred_at"] = int(time.time())
                        ref_slot = selected_referrer["idx"]
                        if 0 <= ref_slot < len(cfg["accounts"]) and ref_slot != saved_idx:
                            record_pending_referral(cfg, ref_slot, res.get("tg_id"), saved_acc.get("name", "Account"))
                        ref_summary_line = (
                            f"   🤝 Referred by {ref_name} (locks in after 1 spin + task on first cycle)."
                        )
                    else:
                        ref_summary_line = (
                            f"   ⚠️ Telegram did not embed start_param in initData — referrer slot kept open for {ref_name}."
                        )
                if ref_now:
                    saved_acc["referral"] = ref_now
                    atomic_write_json(CONFIG_FILE, cfg)
            except Exception as hs_err:
                log.debug(f"Post-login My Age handshake note: {hs_err}")
            finally:
                await hs_client.close()

        clear_account_auth_cooldowns(
            account_key_for_config(saved_acc),
            cooldown_file=COOLDOWN_FILE,
            fallback_name_key=f"name:{saved_acc.get('name', 'Account')}",
        )
        tg_host = (
            extract_proxy_host_and_subnet(chosen_mtproto_proxy)[0]
            if (use_tg_proxy and chosen_mtproto_proxy)
            else "Direct"
        )
        dev_lbl = ((saved_acc.get("telethon") or {}).get("device") or {}).get("device_model", "Pinned")
        init_status = "YES" if res.get("init_data") else "NO (will retry next cycle)"
        print(
            f"✅ Connected [{saved_idx + 1}] {saved_acc.get('name')} "
            f"({scanned_phone or expected_phone or 'No phone'}) | "
            f"Method: {res.get('login_method', 'qr')} | Device: {dev_lbl} | "
            f"TG: {tg_host} | Fresh initData: {init_status}"
        )
        if ref_summary_line:
            print(ref_summary_line)

    if not ask_start_at_end:
        return True
    _print_accounts_status(cfg)
    launch = await _prompt_line("\nStart 24/7 daemon & Telegram Hub monitoring now? [Y/n]: ")
    return launch.lower() not in ("n", "no")


async def run_connect_wallets(
    accounts: List[Dict[str, Any]],
    notifier: Optional[TelegramNotifier] = None,
    full_config: Optional[Dict[str, Any]] = None,
    only_pending: bool = True,
    print_summary: bool = True,
) -> List[Dict[str, Any]]:
    """
    Connects unique TON WalletV4R2 wallets (with ton_proof verification) strictly for
    enabled accounts not yet marked as connected in config.json. Previously connected
    accounts are skipped immediately with zero HTTP checks.
    """
    enabled_accounts = [a for a in accounts if a.get("enabled", True)]
    skipped_cached = 0
    pending_accounts: List[Dict[str, Any]] = []
    for acc in enabled_accounts:
        if not (acc.get("settings") or {}).get("auto_wallet", True):
            continue
        if only_pending and _has_connected_wallet(acc):
            skipped_cached += 1
            continue
        pending_accounts.append(acc)

    if not pending_accounts:
        if print_summary:
            log.info(f"💎 TON wallets already linked ({skipped_cached}/{len(enabled_accounts)} cached; skipped).")
        return []

    random.shuffle(pending_accounts)
    _audit_shared_infrastructure(pending_accounts)

    intervals = (full_config or {}).get("intervals") or {}
    delay_min = float(intervals.get("account_delay_min_seconds", 45.0))
    delay_max = max(delay_min, float(intervals.get("account_delay_max_seconds", 135.0)))

    outcomes: List[Dict[str, Any]] = []
    for i, acc in enumerate(pending_accounts):
        acc_name = acc.get("name", "Account")
        worker = AccountWorker(acc, notifier=notifier, full_config=full_config, config_file=CONFIG_FILE)
        try:
            res = await worker.connect_wallet_if_needed()
            outcomes.append({"account": acc_name, **res})
        except Exception as e:
            log.error(f"Error connecting wallet for {acc_name}: {e}")
            outcomes.append({"account": acc_name, "status": "error", "error": str(e)})
        finally:
            await worker.close()

        if i < len(pending_accounts) - 1:
            delay = random.uniform(delay_min, delay_max)
            log.info(f"⏳ [{i + 1}/{len(pending_accounts)}] Next wallet check in {delay:.0f}s...")
            await asyncio.sleep(delay)

    if print_summary and outcomes:
        summary_lines = [
            f"  • {item['account']}: {item.get('status', 'error')} ({short_wallet_address(item.get('address')) if item.get('address') else item.get('error', '-')})"
            for item in outcomes
        ]
        log.info("💎 Wallet sync finished:\n" + "\n".join(summary_lines))
    return outcomes


async def run_interactive_startup(initial_config: Dict[str, Any]) -> None:
    """
    Unified single-command interactive entry: optional QR account addition ->
    wallet link pass strictly for accounts lacking a cached wallet -> 24/7 Hub daemon.
    """
    cfg = initial_config
    _print_startup_banner(cfg)

    accounts = cfg.get("accounts", [])
    if not accounts:
        ans = await _prompt_line("No accounts configured yet. Add account(s) via QR/OTP now? [Y/n]: ")
        want_qr = ans.lower() not in ("n", "no")
    else:
        prompt_timeout = float((cfg.get("intervals") or {}).get("startup_prompt_timeout_seconds", 10.0))
        if prompt_timeout > 0:
            secs_lbl = f"{int(prompt_timeout) if prompt_timeout.is_integer() else prompt_timeout:.1f}".rstrip("0").rstrip(".")
            ans, _ = await _prompt_line_with_timeout(
                f"Add or recover Telegram accounts (QR / Phone OTP)? [y/N] (auto-start in {secs_lbl}s): ",
                timeout=prompt_timeout,
                default="n",
            )
            want_qr = ans.lower() in ("y", "yes")
        else:
            want_qr = False

    if want_qr:
        await run_qr_onboarding(ask_start_at_end=False)
        cfg = load_config()
        accounts = cfg.get("accounts", [])

    enabled = [a for a in accounts if a.get("enabled", True)]
    cached_count = sum(1 for a in enabled if _has_connected_wallet(a))
    pending = [
        a for a in enabled
        if (a.get("settings") or {}).get("auto_wallet", True) and not _has_connected_wallet(a)
    ]
    if pending:
        log.info(f"💎 Linking TON wallets for {len(pending)} unconnected account(s) ({cached_count} already linked, skipped)...")
        bot_token, chat_id = resolve_bot_creds(cfg)
        notifier = TelegramNotifier(bot_token, chat_id) if (bot_token and chat_id) else None
        await run_connect_wallets(accounts, notifier=notifier, full_config=cfg, only_pending=True, print_summary=True)
        cfg = load_config()
    elif enabled:
        log.debug(f"All {cached_count} enabled account(s) already have connected wallets cached; skipped.")

    await run_daemon(cfg)


def run_doctor(config: Dict[str, Any]) -> Dict[str, int]:
    """
    Audits runtime dependencies, proxy separation, API credentials, pinned device
    uniqueness, SQLite/bot_peer session health, and revocation flags (zero secrets printed).
    """
    critical = 0
    warnings = 0
    ok_count = 0

    print("\n🩺 MY AGE ANTI-REVOCATION DIAGNOSTICS (--doctor)")
    print("=" * 56)

    # 1. Runtime Dependencies
    has_socks = has_telethon_proxy_backend()
    has_main_wv = has_main_webview_support()
    has_ton = has_ton_wallet_support()
    print("[Dependencies]")
    print(f"  • telethon       : {'✅ Installed' if HAS_TELETHON else '🔴 MISSING'}")
    if HAS_TELETHON:
        print(
            "  • MainWebView TL : "
            + ("✅ Supported (?startapp= referrals ready)" if has_main_wv else "⚠️ Missing (run: pip install -U telethon for ?startapp= referrals)")
        )
        if not has_main_wv:
            warnings += 1
    print(f"  • python-socks   : {'✅ Installed' if has_socks else '🔴 MISSING (Telethon proxies disabled!)'}")
    print(f"  • curl_cffi      : {'✅ Installed' if HAS_CURL_CFFI else '🔴 MISSING'}")
    print(f"  • pytoniq (TON)  : {'✅ Installed' if has_ton else '⚠️ Missing (wallet linking unavailable)'}")
    if not HAS_TELETHON or not HAS_CURL_CFFI:
        critical += 1
    if not has_socks:
        warnings += 1

    # 2. Credentials & API App Distribution
    load_env_file()
    app_pool = _parse_api_apps_env(os.getenv("TELEGRAM_API_APPS"))
    def_api_id, def_api_hash = resolve_telethon_app_creds(config)
    if def_api_id and def_api_id not in app_pool and def_api_hash:
        app_pool[def_api_id] = def_api_hash
    bot_token, chat_id = resolve_bot_creds(config)
    accounts = config.get("accounts", [])
    enabled = [a for a in accounts if a.get("enabled", True)]

    print("\n[Credentials & App Pool]")
    if def_api_id and def_api_hash:
        app_ids_lbl = ", ".join(str(k) for k in sorted(app_pool.keys()))
        print(f"  • Telegram API   : ✅ {len(app_pool)} app(s) configured (IDs: {app_ids_lbl})")
        ok_count += 1
    else:
        print("  • Telegram API   : 🔴 Not configured (run --login or set TELEGRAM_API_ID/HASH in .env)")
        critical += 1

    if len(enabled) >= 4 and len(app_pool) == 1:
        print(
            "  • App Spreading  : ⚠️ Only 1 TELEGRAM_API_ID across "
            f"{len(enabled)} accounts (optional tip: set TELEGRAM_API_APPS in .env)"
        )
        warnings += 1

    print(
        "  • Telegram Hub   : "
        + ("✅ Bot token & chat ID ready" if (bot_token and chat_id) else "⚠️ Not configured (headless mode)")
    )

    # 3. Proxy Pools
    http_pool = load_proxy_pool(PROXY_POOL_FILE)
    tg_pool = load_proxy_pool(TG_PROXY_POOL_FILE)
    print("\n[Proxy Pools]")
    print(f"  • HTTP Pool ({PROXY_POOL_FILE})    : {len(http_pool)} loaded")
    if tg_pool:
        print(f"  • MTProto Pool ({TG_PROXY_POOL_FILE}): ✅ {len(tg_pool)} dedicated TG proxy/proxies loaded")
    else:
        print(
            f"  • MTProto Pool ({TG_PROXY_POOL_FILE}): ℹ️ Not present (using pinned MTProto proxies / Direct / {PROXY_POOL_FILE})"
        )

    # 4. Per-Account Audit
    print(f"\n[Accounts ({len(accounts)} total, {len(enabled)} enabled)]")
    http_hosts: Dict[str, List[str]] = {}
    mt_hosts: Dict[str, List[str]] = {}
    dev_models: Dict[str, List[str]] = {}
    uas: Dict[str, List[str]] = {}
    legacy_sigs = {(p["device_model"], p["app_version"]) for p in _LEGACY_DESKTOP_PROFILES}

    for idx, acc in enumerate(accounts, start=1):
        name = acc.get("name", f"Account #{idx}")
        is_enabled = acc.get("enabled", True)
        tg = acc.get("telethon") or {}
        has_sess = bool(tg.get("session_str"))
        revoked = _is_account_revoked(acc)
        mt_proxy, use_mt = resolve_account_telethon_proxy(acc)
        http_proxy = normalize_proxy_url(acc.get("proxy"))
        http_host = extract_proxy_host_and_subnet(http_proxy)[0] if http_proxy else "Direct"
        mt_host = extract_proxy_host_and_subnet(mt_proxy)[0] if (use_mt and mt_proxy) else "Direct"

        if is_enabled and http_host != "Direct":
            http_hosts.setdefault(http_host, []).append(name)
        if is_enabled and mt_host != "Direct":
            mt_hosts.setdefault(mt_host, []).append(name)

        dev = normalize_device_profile(tg.get("device"), acc.get("platform", "tdesktop"))
        dev_model = dev["device_model"] if dev else None
        if is_enabled and dev_model:
            dev_models.setdefault(dev_model, []).append(name)
        if is_enabled and acc.get("user_agent"):
            uas.setdefault(acc["user_agent"], []).append(name)

        sql_path = _resolve_sqlite_path(
            tg_id=tg.get("tg_id"),
            phone=tg.get("phone"),
            session_str=tg.get("session_str"),
            session_file=tg.get("session_file"),
        )
        has_sql = bool(sql_path and (os.path.exists(sql_path) or os.path.exists(f"{sql_path}.session")))
        has_peer = bool(isinstance(tg.get("bot_peer"), dict) and tg["bot_peer"].get("access_hash"))
        age = init_data_age_seconds(acc.get("init_data", ""))
        ttl_lbl = (
            "None"
            if age is None
            else (f"Expired ({age / 3600:.1f}h)" if age >= 86400 else f"{24.0 - age / 3600:.1f}h left")
        )

        acc_issues: List[str] = []
        if has_sess and revoked:
            acc_issues.append("🔴 REVOKED (re-link via --login or Hub)")
            critical += 1
        elif not has_sess:
            acc_issues.append("⚠️ No Telethon session")
            warnings += 1
        else:
            ok_count += 1

        if has_sess and use_mt and mt_proxy and not has_socks:
            acc_issues.append("🔴 Proxied session blocked until python-socks installed")
            critical += 1
        if has_sess and not dev:
            acc_issues.append("⚠️ Unpinned device profile")
            warnings += 1
        elif dev and (dev["device_model"], dev["app_version"]) in legacy_sigs:
            acc_issues.append("ℹ️ Legacy device pinned (safe while alive)")

        env_plat = (os.getenv("TELEGRAM_API_PLATFORM") or "").lower().strip()
        if env_plat == "desktop":
            env_plat = "tdesktop"
        acc_plat = str(acc.get("platform", "tdesktop")).lower().strip()
        if env_plat in ("android", "tdesktop", "ios", "macos") and acc_plat != env_plat:
            acc_issues.append(f"⚠️ Platform mismatch: account='{acc_plat}' vs TELEGRAM_API_PLATFORM='{env_plat}'")
            warnings += 1

        status_tag = "Disabled" if not is_enabled else ("Revoked" if revoked else ("Active" if has_sess else "No-TG"))
        dev_txt = f"{dev['device_model']} / {dev['app_version']}" if dev else "Unpinned"
        ref_meta = as_dict(acc.get("referral"))
        elig_lbl = format_eligibility_summary(
            acc.get("eligibility"),
            friends_waiting=int(ref_meta.get("friends_waiting") or 0),
            pending_referrals=len(ref_meta.get("pending_referees") or []) if isinstance(ref_meta.get("pending_referees"), list) else 0,
            short=False,
        )
        inv_cached = "cached" if parse_myage_invite_link(ref_meta.get("invite_url")) else "pending"
        ref_by_tail = f" | Referred by: {ref_meta['referred_by_name']}" if ref_meta.get("referred_by_name") else ""
        print(f"  [{idx}] {name} [{status_tag}]")
        print(f"      HTTP: {http_host} | MTProto: {mt_host} | initData: {ttl_lbl}")
        print(
            f"      Device: {dev_txt} | bot_peer: {'cached' if has_peer else 'pending'} | "
            f"SQLite: {'ready' if has_sql else 'will-hydrate'}"
        )
        print(f"      $AGE Eligibility: {elig_lbl} | Invite: {inv_cached}{ref_by_tail}")
        for note in acc_issues:
            print(f"      -> {note}")

    print("\n[Collision Audit]")
    collision_found = False
    for label, buckets in (
        ("HTTP proxy host", http_hosts),
        ("MTProto proxy host", mt_hosts),
        ("Telethon device_model", dev_models),
        ("WebApp User-Agent", uas),
    ):
        for val, owners in buckets.items():
            if len(owners) > 1:
                print(f"  ⚠️ Shared {label} '{val}': {owners}")
                warnings += 1
                collision_found = True

    # Referral IP /24 subnet isolation audit
    by_uid: Dict[int, Dict[str, Any]] = {}
    for acc in accounts:
        raw_uid = extract_tg_user_id(acc.get("init_data", "")) or (acc.get("telethon") or {}).get("tg_id")
        try:
            if raw_uid is not None and not isinstance(raw_uid, bool):
                by_uid[int(raw_uid)] = acc
        except (TypeError, ValueError):
            continue
    for acc in enabled:
        ref_meta = as_dict(acc.get("referral"))
        raw_ref_uid = ref_meta.get("referred_by_tg_id")
        try:
            ref_uid = int(raw_ref_uid) if (raw_ref_uid is not None and not isinstance(raw_ref_uid, bool)) else None
        except (TypeError, ValueError):
            ref_uid = None
        if ref_uid is None or ref_uid not in by_uid:
            continue
        parent_acc = by_uid[ref_uid]
        c_host, c_sub = extract_proxy_host_and_subnet(acc.get("proxy"))
        p_host, p_sub = extract_proxy_host_and_subnet(parent_acc.get("proxy"))
        if (c_host and p_host and c_host == p_host) or (c_sub and p_sub and c_sub == p_sub):
            print(
                f"  ⚠️ Referral subnet overlap: '{acc.get('name')}' ({c_host}) shares /24 subnet "
                f"with referrer '{parent_acc.get('name')}' ({p_host}) — assign a distinct proxy!"
            )
            warnings += 1
            collision_found = True

    if not collision_found:
        print("  ✅ Zero HTTP, MTProto, referral-subnet, device_model, or User-Agent collisions detected.")

    print(f"\nSummary: {critical} critical | {warnings} warning(s) | {ok_count} check(s) healthy")
    print("=" * 56)
    return {"critical": critical, "warnings": warnings, "ok": ok_count}


def main():
    parser = argparse.ArgumentParser(description="My Age Telegram Mini App Automation Tool")
    parser.add_argument("--login", action="store_true", help="Connect/recover Telegram accounts via QR, Phone+OTP, or StringSession")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Run anti-revocation diagnostics on dependencies, proxies, pinned devices, and sessions",
    )
    parser.add_argument(
        "--connect-wallets",
        action="store_true",
        help="Generate & connect unique TON wallets (ton_proof) for unconnected accounts",
    )
    parser.add_argument("--once", action="store_true", help="Run a single automation round and exit")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in background with Telegram Hub")
    parser.add_argument("--account", type=str, help="Run only for a specific account name")
    parser.add_argument("--verbose", action="store_true", help="Show detailed debug logs on terminal")
    args = parser.parse_args()

    if args.verbose:
        set_console_verbosity(True)

    if args.login:
        try:
            should_start = asyncio.run(run_qr_onboarding())
        except KeyboardInterrupt:
            print("\nLogin wizard interrupted.")
            return
        if not should_start:
            return
        config = load_config()
        asyncio.run(run_daemon(config))
        return

    config = load_config()

    if args.account:
        config["accounts"] = [a for a in config.get("accounts", []) if a.get("name") == args.account]
        if not config["accounts"]:
            log.error(f"Account '{args.account}' not found in configuration.")
            sys.exit(1)

    if args.doctor:
        report = run_doctor(config)
        if report["critical"] > 0:
            sys.exit(1)
        return

    if args.connect_wallets:
        bot_token, chat_id = resolve_bot_creds(config)
        notifier = TelegramNotifier(bot_token, chat_id) if (bot_token and chat_id) else None
        asyncio.run(run_connect_wallets(config.get("accounts", []), notifier=notifier, full_config=config, only_pending=True))
        return

    if args.once:
        log.info("Running single automation round (--once)...")
        asyncio.run(run_single_round(config.get("accounts", []), full_config=config))
        return

    if args.daemon or args.account or not sys.stdin.isatty():
        asyncio.run(run_daemon(config))
        return

    try:
        asyncio.run(run_interactive_startup(config))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
