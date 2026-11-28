import asyncio
import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import signal
import sys
import time
import random
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List, Optional, Tuple
from core.auth import (
    TelethonQRLogin,
    render_qr_terminal,
    resolve_telethon_app_creds,
    test_proxy_connectivity,
)
from core.client import MyAgeClient
from core.logger import log
from core.notifier import TelegramNotifier
from core.telegram_hub import TelegramHub
from core.utils import (
    atomic_write_json,
    extract_tg_user_id,
    init_data_age_seconds,
    load_env_file,
    load_proxy_pool,
    normalize_phone,
    normalize_proxy_url,
    pick_unused_proxy,
    resolve_bot_creds,
    resolve_routine_interval,
    update_env_values,
    upsert_account_record,
)
from bot import AccountWorker


CONFIG_FILE = "config.json"


def _default_config() -> Dict[str, Any]:
    return {
        "accounts": [],
        "intervals": {
            "routine_check_interval_seconds": 14400,
            "vault_boss_check_interval_seconds": 1800,
            "account_delay_min_seconds": 45.0,
            "account_delay_max_seconds": 135.0,
            "quiet_hours_enabled": True,
            "quiet_hours_start": "00:00",
            "quiet_hours_end": "06:00",
            "quiet_hours_tz_offset": 1,
        },
    }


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
            return json.load(f)
    except Exception as e:
        log.error(f"Failed to parse '{CONFIG_FILE}': {e}")
        sys.exit(1)


async def run_single_round(
    accounts: List[Dict[str, Any]],
    notifier: Optional[TelegramNotifier] = None,
    full_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Executes one cycle across all enabled accounts in randomized order with natural spacing.
    """
    enabled_accounts = [a for a in accounts if a.get("enabled", True)]
    for acc in accounts:
        if not acc.get("enabled", True):
            log.info(f"Skipping disabled account: {acc.get('name', 'Account')}")

    random.shuffle(enabled_accounts)
    _audit_shared_infrastructure(enabled_accounts)
    intervals = (full_config or {}).get("intervals") or {}
    delay_min = float(intervals.get("account_delay_min_seconds", 45.0))
    delay_max = max(delay_min, float(intervals.get("account_delay_max_seconds", 135.0)))

    results = []
    for i, acc in enumerate(enabled_accounts):
        worker = AccountWorker(acc, notifier=notifier, full_config=full_config, config_file=CONFIG_FILE)
        try:
            res = await worker.run_cycle()
            results.append({"account": acc.get("name"), "result": res})
        except Exception as e:
            log.error(f"Error during cycle for {acc.get('name')}: {e}", exc_info=True)
        finally:
            await worker.close()

        # Spread out requests across accounts to avoid burst correlation
        if i < len(enabled_accounts) - 1:
            delay = random.uniform(delay_min, delay_max)
            log.info(f"Waiting {delay:.1f}s before processing next account...")
            await asyncio.sleep(delay)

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
        log.info("📱 Launching Telegram Living Bubble Hub...")
        hub = TelegramHub(bot_token, chat_id, bot_orchestrator=True)
        poller_task = asyncio.create_task(hub.run_polling())
    else:
        log.info("ℹ️ Telegram Bot Token or Chat ID not configured. Running in headless scheduler mode.")

    log.info(f"🚀 My Age Automation Daemon active. Scheduled interval: {routine_interval / 3600:.1f} hours.")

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
            if hub:
                hub.is_in_quiet_hours = False
                hub.is_running_cycle = True
                await hub.update_dashboard()

            notifier = TelegramNotifier(bot_token, chat_id) if (bot_token and chat_id) else None
            results = await run_single_round(accounts, notifier=notifier, full_config=current_cfg)

            # Update Hub with per-account results (both successes and auth/network errors)
            if hub:
                hub.is_running_cycle = False
                for item in results:
                    res = item.get("result") or {}
                    acc_name = item.get("account")
                    if acc_name:
                        hub.record_account_result(acc_name, res)

            # Sleep until next scheduled run (+/- 25% natural drift around routine_interval)
            drift_span = max(300.0, routine_interval * 0.25)
            jitter = random.uniform(-drift_span, drift_span)
            sleep_time = max(900.0, routine_interval + jitter)

            if hub:
                hub.next_run_timestamp = time.time() + sleep_time
                await hub.update_dashboard()

            hours = sleep_time / 3600
            log.info(f"💤 All accounts processed. Sleeping for {hours:.2f} hours until next round...")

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


def _read_stdin_line(prompt_text: str) -> str:
    sys.stdout.write(prompt_text)
    sys.stdout.flush()
    raw = sys.stdin.buffer.readline()
    if not raw:
        raise EOFError("Console input stream closed (non-interactive terminal).")
    return raw.decode("utf-8", errors="replace").strip()


async def _prompt_line(prompt_text: str) -> str:
    return await asyncio.to_thread(_read_stdin_line, prompt_text)


async def _prompt_line_optional(prompt_text: str, default: Optional[str] = None) -> Optional[str]:
    try:
        return await _prompt_line(prompt_text)
    except EOFError:
        return default


async def _resolve_qr_proxy_choice(
    link_idx: Optional[int], cfg: Dict[str, Any], force_direct: bool = False
) -> Tuple[Optional[str], bool]:
    """
    Tests account/pool proxy reachability for Telegram MTProto login and lets the
    user enter a working proxy, pick from proxies.txt, or connect directly for TG.
    """
    accounts = cfg.get("accounts", [])
    saved_proxy = normalize_proxy_url(accounts[link_idx].get("proxy")) if link_idx is not None else None
    candidate_proxy = saved_proxy or pick_unused_proxy(cfg)
    if force_direct:
        return saved_proxy, False
    tried_proxies = set()

    while True:
        if not candidate_proxy:
            raw = await _prompt_line_optional(
                "Proxy URL / IP:PORT:USER:PASS (press Enter for direct Telegram connection): ",
                default="",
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
        choice = (await _prompt_line_optional("Select [1/2/3] (default 3): ", default="3") or "3").strip()
        if choice == "1":
            raw = await _prompt_line_optional("Enter working proxy (IP:PORT:USER:PASS or socks5://...): ", default="")
            norm = normalize_proxy_url(raw)
            if not norm:
                print("❌ Invalid proxy format.")
                continue
            candidate_proxy = norm
        elif choice == "2":
            remaining_pool = [p for p in load_proxy_pool() if p not in tried_proxies]
            if remaining_pool:
                candidate_proxy = remaining_pool[0]
            else:
                print("❌ No more untried proxies left in proxies.txt.")
        else:
            return saved_proxy, False


async def run_qr_onboarding(
    preset_phones: Optional[List[str]] = None,
    force_direct: bool = False,
) -> bool:
    """
    Interactive (or --phone scripted) multi-account terminal QR-code onboarding wizard.
    Handles non-interactive container consoles cleanly without crashing on EOFError.
    Returns True if the user chooses to start the 24/7 daemon right afterwards.
    """
    cfg = load_config()
    api_id, api_hash = resolve_telethon_app_creds(cfg)
    if not api_id or not api_hash:
        print("\nTelegram API credentials (from https://my.telegram.org) are required for QR login.")
        try:
            raw_id = await _prompt_line("Enter TELEGRAM_API_ID: ")
            raw_hash = await _prompt_line("Enter TELEGRAM_API_HASH: ")
        except EOFError:
            print(
                "\n⚠️ Console has no interactive input stream. Add TELEGRAM_API_ID and TELEGRAM_API_HASH "
                "to .env, then start the bot and link accounts via Telegram Hub (+ Add / Update Account -> QR Code)."
            )
            return False
        if not raw_id.isdigit() or not raw_hash:
            log.error("Valid TELEGRAM_API_ID and TELEGRAM_API_HASH are required.")
            return False
        update_env_values({"TELEGRAM_API_ID": raw_id, "TELEGRAM_API_HASH": raw_hash})
        api_id, api_hash = int(raw_id), raw_hash

    print("\n📱 Telegram QR Multi-Account Onboarding")
    print("On your phone: Telegram -> Settings -> Devices -> Link Desktop Device")

    queued_entries: List[str] = []
    for item in preset_phones or []:
        for part in str(item).split(","):
            if part.strip():
                queued_entries.append(part.strip())
    using_preset = bool(queued_entries)
    linked_this_run = 0

    while True:
        _print_accounts_status(cfg)
        if using_preset:
            if not queued_entries:
                break
            entry = queued_entries.pop(0)
            print(f"\nConnecting target: {entry}")
        else:
            try:
                entry = await _prompt_line(
                    "\nEnter phone number (e.g. +234...) or account # to connect (or type 'done' to finish): "
                )
            except EOFError:
                print(
                    "\n⚠️ This server console closed stdin (non-interactive PTY).\n"
                    "Two easy ways to connect accounts on a hosted panel:\n"
                    "  1. Start your server normally (`python main.py --daemon`), open your Telegram Hub bot, "
                    "and tap '➕ Add / Update Account' -> '📱 QR Code Login'.\n"
                    "  2. Or pass the phone directly: `python main.py --login --phone +234...`"
                )
                return False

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
                phone_in = await _prompt_line_optional(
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

        chosen_proxy, use_tg_proxy = await _resolve_qr_proxy_choice(
            link_idx, cfg, force_direct=force_direct
        )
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
            confirm = await _prompt_line_optional(
                f"⚠️ Scanned phone {scanned_phone} differs from entered {expected_phone}. "
                f"Save anyway as {res.get('tg_name')}? [Y/n]: ",
                default="y",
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
        if existing_ua and MyAgeClient._is_ua_compatible(existing_ua, target_platform):
            pinned_ua = existing_ua
        else:
            pinned_ua = MyAgeClient._deterministic_agent(
                res.get("init_data") or str(res.get("tg_id") or expected_phone),
                platform=target_platform,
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
        linked_this_run += 1
        saved_acc = cfg["accounts"][saved_idx]
        init_status = "YES" if res.get("init_data") else "NO (will retry next cycle)"
        print(
            f"✅ Connected [{saved_idx + 1}] {saved_acc.get('name')} "
            f"({scanned_phone or expected_phone or 'No phone'}) | Fresh initData: {init_status}"
        )

    _print_accounts_status(cfg)
    if using_preset and linked_this_run > 0:
        launch = await _prompt_line_optional("\nStart 24/7 daemon & Telegram Hub monitoring now? [y/N]: ", default="n")
        return (launch or "").lower() in ("y", "yes")
    launch = await _prompt_line_optional("\nStart 24/7 daemon & Telegram Hub monitoring now? [Y/n]: ", default="n")
    if launch is None:
        return False
    return launch.lower() not in ("n", "no")


def main():
    parser = argparse.ArgumentParser(description="My Age Telegram Mini App Automation Tool")
    parser.add_argument("--login", action="store_true", help="Connect Telegram accounts interactively via QR code")
    parser.add_argument(
        "--phone",
        action="append",
        help="Optional phone number or account # for non-interactive --login (repeatable)",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Connect Telegram MTProto directly during --login without routing Telegram through proxy",
    )
    parser.add_argument("--once", action="store_true", help="Run a single automation round and exit")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in background with Telegram Hub")
    parser.add_argument("--account", type=str, help="Run only for a specific account name")
    args = parser.parse_args()

    if args.login:
        try:
            should_start = asyncio.run(
                run_qr_onboarding(preset_phones=args.phone, force_direct=args.direct)
            )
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

    if args.once:
        log.info("Running in Single-Run Mode (--once)...")
        asyncio.run(run_single_round(config.get("accounts", []), full_config=config))
    else:
        # Default or --daemon runs 24/7 with Telegram Hub
        asyncio.run(run_daemon(config))


if __name__ == "__main__":
    main()
