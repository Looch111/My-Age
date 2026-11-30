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
    TelethonQRLogin,
    has_telethon_proxy_backend,
    render_qr_terminal,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
)
from core.client import MyAgeClient, ProxyPacer
from core.logger import log, set_console_verbosity
from core.notifier import TelegramNotifier
from core.telegram_hub import TelegramHub
from core.wallet import short_wallet_address
from core.utils import (
    atomic_write_json,
    default_config,
    extract_tg_user_id,
    init_data_age_seconds,
    load_env_file,
    load_proxy_pool,
    merge_config_defaults,
    normalize_phone,
    normalize_proxy_url,
    pick_unused_proxy,
    rebalance_account_proxies,
    resolve_bot_creds,
    resolve_routine_interval,
    update_env_values,
    upsert_account_record,
)
from bot import AccountWorker


CONFIG_FILE = "config.json"
PROXY_POOL_FILE = "proxies.txt"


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
    if not iv.get("quiet_hours_enabled", True):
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


def _warn_missing_telethon_proxy_backend(cfg: Dict[str, Any]) -> None:
    if not HAS_TELETHON or has_telethon_proxy_backend():
        return
    needs_proxy = any(
        a.get("enabled", True)
        and (a.get("telethon") or {}).get("session_str")
        and a.get("proxy")
        and (a.get("telethon") or {}).get("use_proxy", True)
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
    tg_linked = sum(1 for a in enabled if (a.get("telethon") or {}).get("session_str"))
    wallets_linked = sum(1 for a in enabled if _has_connected_wallet(a))
    pool_count = len(load_proxy_pool(PROXY_POOL_FILE))
    iv = cfg.get("intervals") or {}
    interval_h = float(resolve_routine_interval(cfg)) / 3600.0
    quiet_txt = (
        f"{iv.get('quiet_hours_start', '00:00')}–{iv.get('quiet_hours_end', '06:00')} UTC+{iv.get('quiet_hours_tz_offset', 1)}"
        if iv.get("quiet_hours_enabled", True)
        else "Off"
    )
    print(
        "\n⚡ MY AGE AUTOMATION\n"
        f"  Accounts: {len(enabled)} enabled ({len(accounts)} total) · "
        f"QR Auto-Refresh: {tg_linked}/{len(enabled)} · "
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
                res = {"success": False, "error": str(e)}
            finally:
                await worker.close()

        async with progress_lock:
            completed_count += 1
            done_now = completed_count
            results.append({"account": acc_name, "result": res})
            if on_account_complete is not None:
                try:
                    await on_account_complete(acc_name, res, done_now, total_enabled)
                except Exception as cb_err:
                    log.debug(f"Hub live update callback note: {cb_err}")

    await asyncio.gather(*(_run_one(acc, staggers[i]) for i, acc in enumerate(enabled_accounts)))
    return results


async def run_daemon(config: Dict[str, Any]):
    """
    Continuous background loop with integrated Telegram Living Bubble Hub.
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
                    await hub.update_dashboard()
                log.info(f"😴 Quiet hours active. Sleeping for {quiet_secs / 3600:.2f} hours before resuming...")
                quiet_end = time.time() + quiet_secs
                while time.time() < quiet_end and not stop_event.is_set():
                    if hub and (hub.daemon_paused or hub.is_running_cycle):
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
                hub.set_cycle_progress(0, enabled_count)
                await hub.update_dashboard()

            async def _on_account_done(acc_name: str, res: Dict[str, Any], done: int, total: int) -> None:
                if hub:
                    hub.record_account_result(acc_name, res)
                    hub.set_cycle_progress(done, total)
                    await hub.update_dashboard()

            notifier = TelegramNotifier(bot_token, chat_id) if (bot_token and chat_id) else None
            try:
                await run_single_round(
                    accounts,
                    notifier=notifier,
                    full_config=current_cfg,
                    on_account_complete=_on_account_done if hub else None,
                )
            finally:
                if hub:
                    hub.is_running_cycle = False
                    hub.clear_cycle_progress()

            # Sleep until next scheduled run (+/- 25% natural drift around routine_interval)
            drift_span = max(300.0, routine_interval * 0.25)
            jitter = random.uniform(-drift_span, drift_span)
            sleep_time = max(900.0, routine_interval + jitter)

            if hub:
                hub.next_run_timestamp = time.time() + sleep_time
                await hub.update_dashboard()

            hours = sleep_time / 3600
            log.info(f"💤 Round complete · next run in {hours:.2f}h")

            # Sleep in 5-second intervals to respond quickly if paused or stopped
            sleep_end = time.time() + sleep_time
            while time.time() < sleep_end and not stop_event.is_set():
                if hub and hub.daemon_paused:
                    break
                await asyncio.sleep(min(5, max(1, sleep_end - time.time())))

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
        linked = "QR/Telethon Linked" if tg.get("session_str") else "No Telethon session"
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


async def _resolve_qr_proxy_choice(
    link_idx: Optional[int], cfg: Dict[str, Any]
) -> Tuple[Optional[str], bool]:
    """
    Tests account/pool proxy reachability for Telegram MTProto login and lets the
    user enter a working proxy, pick from proxies.txt, or connect directly for TG.
    """
    accounts = cfg.get("accounts", [])
    saved_proxy = normalize_proxy_url(accounts[link_idx].get("proxy")) if link_idx is not None else None
    candidate_proxy = saved_proxy or pick_unused_proxy(
        cfg, pool_path=PROXY_POOL_FILE, exclude_account_idx=link_idx
    )
    tried_proxies = set()

    while True:
        if not candidate_proxy:
            raw = await _prompt_line(
                "Proxy URL / IP:PORT:USER:PASS (press Enter for direct Telegram connection): "
            )
            if not raw:
                return None, False
            norm = normalize_proxy_url(raw)
            if not norm:
                print("❌ Invalid proxy format. Example: 192.168.1.10:8080:user:pass")
                continue
            candidate_proxy = norm

        tried_proxies.add(candidate_proxy)
        print(f"Testing proxy {candidate_proxy.split('@')[-1]} against Telegram DC...")
        ok, info = await test_proxy_connectivity(candidate_proxy)
        if ok:
            print(f"✅ {info}")
            return candidate_proxy, True

        print(f"⚠️ {info}")
        print(
            "Options:\n"
            "  [1] Enter a new working proxy (saves to account)\n"
            "  [2] Pick another proxy from proxies.txt\n"
            "  [3] Connect directly for Telegram QR/refresh (keeps HTTP proxy untouched)"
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
            pool = load_proxy_pool(PROXY_POOL_FILE)
            if not pool or all(p in tried_proxies for p in pool):
                print("❌ No more untried proxies left in proxies.txt.")
            else:
                candidate_proxy = pick_unused_proxy(
                    cfg,
                    pool_path=PROXY_POOL_FILE,
                    exclude_proxies=tried_proxies,
                    exclude_account_idx=link_idx,
                )
        else:
            return (saved_proxy or candidate_proxy), False


async def run_qr_onboarding(ask_start_at_end: bool = True) -> bool:
    """
    Interactive multi-account terminal QR-code onboarding wizard.
    Returns True if the user chooses to start the 24/7 daemon right afterwards.
    """
    cfg = load_config()
    api_id, api_hash = resolve_telethon_app_creds(cfg)
    if not api_id or not api_hash:
        print("\nTelegram API credentials (from https://my.telegram.org) are required for QR login.")
        raw_id = await _prompt_line("Enter TELEGRAM_API_ID: ")
        raw_hash = await _prompt_line("Enter TELEGRAM_API_HASH: ")
        if not raw_id.isdigit() or not raw_hash:
            log.error("Valid TELEGRAM_API_ID and TELEGRAM_API_HASH are required.")
            return False
        update_env_values({"TELEGRAM_API_ID": raw_id, "TELEGRAM_API_HASH": raw_hash})
        api_id, api_hash = int(raw_id), raw_hash

    print("\n📱 Telegram QR Multi-Account Onboarding")
    print("On your phone: Telegram -> Settings -> Devices -> Link Desktop Device")

    while True:
        _print_accounts_status(cfg)
        entry = await _prompt_line(
            "\nEnter phone number (e.g. +234...) or account # to connect (or type 'done' to finish): "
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

        chosen_proxy, use_tg_proxy = await _resolve_qr_proxy_choice(link_idx, cfg)
        qr_helper = TelethonQRLogin(
            api_id=api_id,
            api_hash=api_hash,
            proxy_url=chosen_proxy if use_tg_proxy else None,
            platform=platform,
            seed=expected_phone or str(link_idx or 0),
        )

        def _show_qr(url: str, attempt: int) -> None:
            print(f"\n--- Scan QR Code (attempt {attempt}, wait ~25s auto-refresh) ---")
            print(render_qr_terminal(url))
            print("Open Telegram on phone -> Settings -> Devices -> Link Desktop Device\n")

        async def _ask_2fa() -> str:
            return await asyncio.to_thread(
                getpass.getpass, "🔐 Two-Step Verification active. Enter 2FA password: "
            )

        try:
            res = await qr_helper.login_interactive(on_qr_url=_show_qr, on_need_2fa=_ask_2fa)
        except Exception as e:
            print(f"❌ QR login failed: {e}")
            continue

        scanned_phone = res.get("phone") or ""
        if expected_phone and scanned_phone and expected_phone.lstrip("+") != scanned_phone.lstrip("+"):
            confirm = await _prompt_line(
                f"⚠️ Scanned phone {scanned_phone} differs from entered {expected_phone}. "
                f"Save anyway as {res.get('tg_name')}? [Y/n]: "
            )
            if confirm.lower() in ("n", "no"):
                print("Skipped saving this scan.")
                continue

        # Preserve matched account's existing platform & UA when QR uid hits an existing slot.
        matched_slot = link_idx
        if matched_slot is None and res.get("tg_id") is not None:
            for i, acc in enumerate(accounts):
                uid = extract_tg_user_id(acc.get("init_data", "")) or (acc.get("telethon") or {}).get("tg_id")
                if uid == res["tg_id"]:
                    matched_slot = i
                    break

        target_platform = (
            accounts[matched_slot].get("platform", "tdesktop")
            if matched_slot is not None
            else platform
        )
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

        saved_idx = upsert_account_record(
            cfg,
            name=res.get("tg_name") or expected_phone or "Account",
            init_data=res.get("init_data") or "",
            link_idx=matched_slot,
            proxy_url=chosen_proxy,
            user_agent=pinned_ua,
            auto_assign_proxy=(matched_slot is None),
            platform=target_platform if matched_slot is None else None,
            telethon_cfg={
                "phone": scanned_phone or expected_phone or None,
                "tg_id": res.get("tg_id"),
                "session_str": res.get("session_str"),
                "use_proxy": use_tg_proxy,
            },
        )
        atomic_write_json(CONFIG_FILE, cfg)
        saved_acc = cfg["accounts"][saved_idx]
        init_status = "YES" if res.get("init_data") else "NO (will retry next cycle)"
        print(
            f"✅ Connected [{saved_idx + 1}] {saved_acc.get('name')} "
            f"({scanned_phone or expected_phone or 'No phone'}) | Fresh initData: {init_status}"
        )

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
        if not acc.get("settings", {}).get("auto_wallet", True):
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
        ans = await _prompt_line("No accounts configured yet. Add account(s) via QR now? [Y/n]: ")
        want_qr = ans.lower() not in ("n", "no")
    else:
        prompt_timeout = float((cfg.get("intervals") or {}).get("startup_prompt_timeout_seconds", 10.0))
        if prompt_timeout > 0:
            secs_lbl = f"{int(prompt_timeout) if prompt_timeout.is_integer() else prompt_timeout:.1f}".rstrip("0").rstrip(".")
            ans, _ = await _prompt_line_with_timeout(
                f"Add or connect Telegram accounts via QR? [y/N] (auto-start in {secs_lbl}s): ",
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
        if a.get("settings", {}).get("auto_wallet", True) and not _has_connected_wallet(a)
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


def main():
    parser = argparse.ArgumentParser(description="My Age Telegram Mini App Automation Tool")
    parser.add_argument("--login", action="store_true", help="Connect Telegram accounts interactively via QR code")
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
            print("\nQR onboarding interrupted.")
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
