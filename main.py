import asyncio
import argparse
import json
import os
import signal
import sys
import time
import random
from typing import Dict, Any, List, Optional
from core.logger import log
from core.notifier import TelegramNotifier
from core.telegram_hub import TelegramHub
from core.utils import (
    atomic_write_json,
    load_env_file,
    resolve_bot_creds,
    resolve_routine_interval,
)
from bot import AccountWorker


CONFIG_FILE = "config.json"


def _default_config() -> Dict[str, Any]:
    return {
        "accounts": [],
        "intervals": {
            "routine_check_interval_seconds": 14400,
            "vault_boss_check_interval_seconds": 1800,
        },
    }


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
    intervals = (full_config or {}).get("intervals") or {}
    delay_min = float(intervals.get("account_delay_min_seconds", 25.0))
    delay_max = max(delay_min, float(intervals.get("account_delay_max_seconds", 75.0)))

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

            # Run routine cycle
            if hub:
                hub.is_running_cycle = True
                await hub.update_dashboard()

            results = await run_single_round(accounts, full_config=current_cfg)

            # Update Hub with per-account results
            if hub:
                hub.is_running_cycle = False
                for item in results:
                    res = item.get("result") or {}
                    acc_name = item.get("account")
                    if acc_name and res.get("success"):
                        hub.record_account_result(acc_name, res)

            # Sleep until next scheduled run
            jitter = random.uniform(-300, 300)
            sleep_time = max(600, routine_interval + jitter)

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


def main():
    parser = argparse.ArgumentParser(description="My Age Telegram Mini App Automation Tool")
    parser.add_argument("--once", action="store_true", help="Run a single automation round and exit")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in background with Telegram Hub")
    parser.add_argument("--account", type=str, help="Run only for a specific account name")
    args = parser.parse_args()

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
