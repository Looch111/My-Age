import errno
import ipaddress
import json
import math
import os
import re
import tempfile
import time
import urllib.parse
from typing import Any, Dict, Optional, Tuple

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


_PLACEHOLDER_VALUES = {
    "",
    "PASTE_YOUR_BOTFATHER_TOKEN_HERE",
    "PASTE_YOUR_TELEGRAM_CHAT_ID_HERE",
}


def as_dict(val: Any) -> Dict[str, Any]:
    """Returns val if it is a dict, otherwise an empty dict (guards JSON null)."""
    return val if isinstance(val, dict) else {}


def as_list(val: Any) -> list[Any]:
    """Returns val if it is a list, otherwise an empty list (guards JSON null)."""
    return val if isinstance(val, list) else []


def extract_init_data_from_url(raw_text: str) -> str:
    """Extracts decoded tgWebAppData from a Telegram WebApp URL, or returns raw initData."""
    text = raw_text.strip()
    if "#tgWebAppData=" in text:
        fragment = text.split("#tgWebAppData=", 1)[1]
        raw = fragment.split("&", 1)[0]
        return urllib.parse.unquote(raw)
    if "tgWebAppData=" in text:
        match = re.search(r"tgWebAppData=([^&#]+)", text)
        if match:
            return urllib.parse.unquote(match.group(1))
    return text


def extract_tg_user_id(init_data: str) -> Optional[int]:
    """Extracts the numeric Telegram user ID from an initData query string, if present."""
    if not init_data:
        return None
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


def extract_init_data_auth_date(init_data: str) -> Optional[int]:
    """Extracts the Unix timestamp auth_date embedded in Telegram initData, if present."""
    if not init_data:
        return None
    try:
        params = urllib.parse.parse_qs(init_data)
        raw_ts = params.get("auth_date", [None])[0]
        if raw_ts is not None:
            return int(raw_ts)
    except Exception:
        pass
    return None


def extract_tg_language_code(init_data: str) -> Optional[str]:
    """Extracts the Telegram user's language_code from initData, if present."""
    if not init_data:
        return None
    try:
        params = urllib.parse.parse_qs(init_data)
        user_raw = params.get("user", [None])[0]
        if user_raw:
            lang = (json.loads(user_raw) or {}).get("language_code")
            return str(lang).strip() if lang else None
    except Exception:
        pass
    return None


def init_data_age_seconds(init_data: str, now_ts: Optional[float] = None) -> Optional[float]:
    """Returns age of initData in seconds relative to now_ts, or None if auth_date is missing."""
    auth_date = extract_init_data_auth_date(init_data)
    if auth_date is None:
        return None
    ref_now = time.time() if now_ts is None else float(now_ts)
    return max(0.0, ref_now - float(auth_date))


def normalize_phone(raw_phone: Optional[str]) -> str:
    """Normalizes a phone string into '+<digits>' format, or '' if no digits exist."""
    if not raw_phone:
        return ""
    digits = re.sub(r"\D", "", str(raw_phone))
    return f"+{digits}" if digits else ""


def _atomic_write_text(path: str, content: str) -> None:
    """Writes text atomically via temp file + os.replace, with EBUSY fallback for Docker mounts."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp_path, abs_path)
        except OSError as e:
            if e.errno == errno.EBUSY:
                with open(abs_path, "w", encoding="utf-8") as direct_f:
                    direct_f.write(content)
                    direct_f.flush()
                    os.fsync(direct_f.fileno())
                os.remove(tmp_path)
            else:
                raise
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_json(path: str, data: Any, indent: int = 2) -> None:
    """Atomically writes JSON to disk to prevent corruption on crash or interrupt."""
    _atomic_write_text(path, json.dumps(data, indent=indent) + "\n")


def load_env_file(env_path: str = ".env") -> None:
    """Loads environment variables from .env without overriding explicit shell env vars."""
    if load_dotenv and os.path.exists(env_path):
        load_dotenv(env_path, override=False)


def _format_env_value(val: str) -> str:
    val = str(val).replace("\n", "").replace("\r", "").strip()
    if any(ch in val for ch in (" ", "#", "'", '"')):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return val


def update_env_values(updates: Dict[str, Any], env_path: str = ".env") -> None:
    """Updates or appends KEY=VALUE pairs in .env and refreshes os.environ immediately."""
    existing_lines = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            existing_lines = f.read().splitlines()

    remaining = {k: str(v) if v is not None else "" for k, v in updates.items()}
    new_lines = []
    key_pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

    for line in existing_lines:
        m = key_pattern.match(line)
        if m and m.group(1) in remaining:
            k = m.group(1)
            val = remaining.pop(k)
            new_lines.append(f"{k}={_format_env_value(val)}")
            os.environ[k] = val
        else:
            new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for k, val in remaining.items():
            new_lines.append(f"{k}={_format_env_value(val)}")
            os.environ[k] = val

    _atomic_write_text(env_path, "\n".join(new_lines) + "\n")


def _clean_secret(val: Optional[Any]) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return None if s in _PLACEHOLDER_VALUES else s


def resolve_bot_creds(config: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Optional[str]]:
    """Resolves (bot_token, chat_id) preferring .env/environment vars over config.json."""
    load_env_file()
    notif = (config or {}).get("telegram_notifications") or {}
    token = _clean_secret(os.getenv("TELEGRAM_BOT_TOKEN")) or _clean_secret(notif.get("bot_token"))
    chat_id = _clean_secret(os.getenv("TELEGRAM_CHAT_ID")) or _clean_secret(notif.get("chat_id"))
    return token, chat_id


def resolve_routine_interval(config: Optional[Dict[str, Any]] = None) -> int:
    """Resolves routine interval in seconds preferring ROUTINE_INTERVAL_SECONDS env var."""
    load_env_file()
    env_val = _clean_secret(os.getenv("ROUTINE_INTERVAL_SECONDS"))
    if env_val:
        try:
            return max(60, int(env_val))
        except ValueError:
            pass
    intervals = (config or {}).get("intervals") or {}
    try:
        return max(60, int(intervals.get("routine_check_interval_seconds", 14400)))
    except (ValueError, TypeError):
        return 14400


def normalize_proxy_url(raw_proxy: Optional[str], default_scheme: str = "socks5") -> Optional[str]:
    """
    Normalizes proxy formats into a standard URL, returning None if invalid.
    Supports:
      - socks5://user:pass@host:port / http://user:pass@host:port / socks5h://... / socks4://...
      - host:port:user:pass (Webshare format -> socks5://user:pass@host:port)
      - host:port
      - user:pass@host:port
    """
    if not raw_proxy:
        return None
    s = raw_proxy.strip()
    if not s or s.startswith("#"):
        return None

    candidate = s
    if "://" not in s:
        if "@" in s:
            candidate = f"{default_scheme}://{s}"
        else:
            parts = s.split(":")
            if len(parts) == 4:
                host, port_str, user, password = parts
                if not (host and port_str.isdigit()):
                    return None
                u_enc = urllib.parse.quote(user, safe="")
                p_enc = urllib.parse.quote(password, safe="")
                candidate = f"{default_scheme}://{u_enc}:{p_enc}@{host}:{port_str}"
            elif len(parts) == 2:
                host, port_str = parts
                if not (host and port_str.isdigit()):
                    return None
                candidate = f"{default_scheme}://{host}:{port_str}"
            else:
                return None

    parsed = urllib.parse.urlparse(candidate)
    try:
        port = parsed.port
    except ValueError:
        return None
    valid_scheme = (parsed.scheme or "").lower() in ("socks5", "socks5h", "socks4", "http", "https")
    if not valid_scheme or not parsed.hostname or not port or not (1 <= port <= 65535):
        return None
    return candidate


def is_valid_proxy_url(proxy_url: str) -> bool:
    """Validates proxy URL or IP:PORT:USER:PASS format."""
    return normalize_proxy_url(proxy_url) is not None


def load_proxy_pool(pool_path: str = "proxies.txt") -> list[str]:
    """Loads and normalizes all valid proxies from proxies.txt (preserving order, deduplicated)."""
    if not os.path.exists(pool_path):
        return []
    proxies: list[str] = []
    seen = set()
    with open(pool_path, "r", encoding="utf-8") as f:
        for line in f:
            norm = normalize_proxy_url(line)
            if norm and norm not in seen:
                proxies.append(norm)
                seen.add(norm)
    return proxies


def append_proxies_to_pool(raw_lines: str, pool_path: str = "proxies.txt") -> Tuple[int, list[str]]:
    """
    Parses multi-line proxy entries, appends new unique proxies to proxies.txt,
    and returns (added_count, invalid_lines).
    """
    existing = load_proxy_pool(pool_path)
    seen = set(existing)
    added = 0
    invalid: list[str] = []
    new_raw_lines: list[str] = []

    if os.path.exists(pool_path):
        with open(pool_path, "r", encoding="utf-8") as f:
            new_raw_lines = [l.rstrip("\r\n") for l in f]

    for line in raw_lines.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        norm = normalize_proxy_url(stripped)
        if not norm:
            invalid.append(stripped)
            continue
        if norm not in seen:
            seen.add(norm)
            new_raw_lines.append(stripped)
            added += 1

    if added > 0 or not os.path.exists(pool_path):
        content = "\n".join(new_raw_lines) + ("\n" if new_raw_lines else "")
        _atomic_write_text(pool_path, content)
    return added, invalid


def load_mtproto_proxy_pool(
    tg_pool_path: str = "proxies_tg.txt",
    fallback_path: str = "proxies.txt",
) -> list[str]:
    """
    Loads dedicated proxies for Telegram MTProto if proxies_tg.txt exists and has
    valid entries (e.g. residential/ISP proxies), falling back to proxies.txt.
    """
    tg_proxies = load_proxy_pool(tg_pool_path)
    if tg_proxies:
        return tg_proxies
    return load_proxy_pool(fallback_path)


def extract_proxy_host_and_subnet(proxy_url: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """
    Returns (lowercase hostname, IPv4 /24 subnet string or None) from a proxy URL.
    Used to prevent accounts from sharing the same exit IP or /24 subnet.
    """
    norm = normalize_proxy_url(proxy_url) if proxy_url else None
    if not norm:
        return None, None
    parsed = urllib.parse.urlparse(norm)
    host = (parsed.hostname or "").strip().lower() or None
    subnet: Optional[str] = None
    if host:
        try:
            ip = ipaddress.ip_address(host)
            if ip.version == 4:
                subnet = ".".join(host.split(".")[:3]) + ".0/24"
        except ValueError:
            pass
    return host, subnet


def _collect_proxy_usage(
    accounts: list[Dict[str, Any]],
    exclude_account_idx: Optional[int] = None,
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, int], Dict[str, int], Dict[str, int]]:
    enabled_hosts: Dict[str, int] = {}
    enabled_subnets: Dict[str, int] = {}
    all_urls: Dict[str, int] = {}
    all_hosts: Dict[str, int] = {}
    all_subnets: Dict[str, int] = {}

    for idx, acc in enumerate(accounts):
        if exclude_account_idx is not None and idx == exclude_account_idx:
            continue
        if not isinstance(acc, dict):
            continue
        norm = normalize_proxy_url(acc.get("proxy"))
        if not norm:
            continue
        all_urls[norm] = all_urls.get(norm, 0) + 1
        host, subnet = extract_proxy_host_and_subnet(norm)
        is_enabled = acc.get("enabled", True)
        if host:
            all_hosts[host] = all_hosts.get(host, 0) + 1
            if is_enabled:
                enabled_hosts[host] = enabled_hosts.get(host, 0) + 1
        if subnet:
            all_subnets[subnet] = all_subnets.get(subnet, 0) + 1
            if is_enabled:
                enabled_subnets[subnet] = enabled_subnets.get(subnet, 0) + 1

    return enabled_hosts, enabled_subnets, all_hosts, all_subnets, all_urls


def _collect_bad_proxy_hosts(
    cooldown_file: Optional[str] = "sessions/cooldowns.json",
    now_ts: Optional[float] = None,
) -> set[str]:
    if not cooldown_file:
        return set()
    ref_now = time.time() if now_ts is None else float(now_ts)
    bucket = load_cooldowns(cooldown_file).get("__proxies__") or {}
    bad: set[str] = set()
    for key, entry in bucket.items():
        if not str(key).startswith("bad_host:"):
            continue
        until = entry.get("until", 0) if isinstance(entry, dict) else (entry or 0)
        try:
            if float(until) > ref_now:
                bad.add(str(key)[len("bad_host:") :].lower())
        except (TypeError, ValueError):
            continue
    return bad


def mark_proxy_bad(
    proxy_url: Optional[str],
    ttl_seconds: float = 7200.0,
    cooldown_file: str = "sessions/cooldowns.json",
) -> None:
    """Marks a proxy host temporarily unhealthy in cooldowns so other accounts avoid it."""
    host, _ = extract_proxy_host_and_subnet(proxy_url)
    if not host:
        return
    set_cooldown(
        "__proxies__",
        f"bad_host:{host}",
        ttl_seconds,
        cooldown_file=cooldown_file,
    )


def _proxy_conflict_score(
    proxy_url: Optional[str],
    usage: Tuple[Dict[str, int], Dict[str, int], Dict[str, int], Dict[str, int], Dict[str, int]],
    bad_hosts: Optional[set[str]] = None,
    avoid_hosts: Optional[set[str]] = None,
    avoid_subnets: Optional[set[str]] = None,
) -> Tuple[int, int, int, int, int, int, int, int]:
    """
    Lower score = cleaner, healthy proxy. Penalizes temporarily failed proxy hosts first,
    then strictly avoids referrer/excluded hosts & /24 subnets, then avoids sharing an IP
    host, then IPv4 /24 subnet, then exact duplicate URLs.
    """
    norm = normalize_proxy_url(proxy_url) if proxy_url else None
    if not norm:
        return (999999, 999999, 999999, 999999, 999999, 999999, 999999, 999999)
    enabled_hosts, enabled_subnets, all_hosts, all_subnets, all_urls = usage
    host, subnet = extract_proxy_host_and_subnet(norm)
    is_bad = 1 if (host and bad_hosts and host in bad_hosts) else 0
    is_avoid_host = 1 if (host and avoid_hosts and host in avoid_hosts) else 0
    is_avoid_subnet = 1 if (subnet and avoid_subnets and subnet in avoid_subnets) else 0
    return (
        is_bad,
        is_avoid_host,
        is_avoid_subnet,
        enabled_hosts.get(host, 0) if host else 0,
        enabled_subnets.get(subnet, 0) if subnet else 0,
        all_hosts.get(host, 0) if host else 0,
        all_subnets.get(subnet, 0) if subnet else 0,
        all_urls.get(norm, 0),
    )


def pick_unused_proxy(
    config: Dict[str, Any],
    pool_path: str = "proxies.txt",
    exclude_proxies: Optional[set[str]] = None,
    exclude_account_idx: Optional[int] = None,
    cooldown_file: Optional[str] = "sessions/cooldowns.json",
    avoid_hosts: Optional[set[str]] = None,
    avoid_subnets: Optional[set[str]] = None,
) -> Optional[str]:
    """
    Picks the cleanest healthy proxy from proxies.txt:
    1) Healthy unused host & unused /24 subnet (and distinct from avoid_hosts/avoid_subnets)
    2) Healthy unused host (if unique /24 subnets are exhausted)
    3) Least-shared proxy when pool capacity is smaller than account count
    """
    pool = load_proxy_pool(pool_path)
    if not pool:
        return None

    accounts = config.get("accounts") or []
    usage = _collect_proxy_usage(accounts, exclude_account_idx=exclude_account_idx)
    bad_hosts = _collect_bad_proxy_hosts(cooldown_file)
    norm_avoid_hosts = {str(h).strip().lower() for h in (avoid_hosts or set()) if h}
    norm_avoid_subnets = {str(s).strip().lower() for s in (avoid_subnets or set()) if s}
    excluded = {
        norm
        for raw in (exclude_proxies or set())
        for norm in [normalize_proxy_url(raw)]
        if norm
    }
    candidates = [p for p in pool if p not in excluded] or pool

    best_idx = min(
        range(len(candidates)),
        key=lambda idx: (
            *_proxy_conflict_score(
                candidates[idx],
                usage,
                bad_hosts=bad_hosts,
                avoid_hosts=norm_avoid_hosts,
                avoid_subnets=norm_avoid_subnets,
            ),
            idx,
        ),
    )
    return candidates[best_idx]


def rebalance_account_proxies(
    config: Dict[str, Any],
    pool_path: str = "proxies.txt",
    cooldown_file: Optional[str] = "sessions/cooldowns.json",
) -> list[Dict[str, str]]:
    """
    Non-destructively ensures no two accounts share the same proxy URL, IP host, or /24
    subnet whenever proxies.txt has cleaner alternatives, and fills missing proxies
    unless an account was explicitly set to direct mode ('proxy_locked_direct').
    Returns a list of changes: [{'account': ..., 'old_host': ..., 'new_host': ...}, ...].
    """
    pool = load_proxy_pool(pool_path)
    accounts = config.get("accounts") or []
    if not pool or not accounts:
        return []

    bad_hosts = _collect_bad_proxy_hosts(cooldown_file)
    ordered_indices = [
        i for i, a in enumerate(accounts) if isinstance(a, dict) and a.get("enabled", True)
    ] + [
        i for i, a in enumerate(accounts) if isinstance(a, dict) and not a.get("enabled", True)
    ]

    claimed_urls: set[str] = set()
    claimed_hosts: set[str] = set()
    claimed_subnets: set[str] = set()
    needs_repair: list[int] = []

    for idx in ordered_indices:
        acc = accounts[idx]
        cur_norm = normalize_proxy_url(acc.get("proxy"))
        if not cur_norm:
            if not acc.get("proxy_locked_direct"):
                needs_repair.append(idx)
            continue
        host, subnet = extract_proxy_host_and_subnet(cur_norm)
        is_dup = (
            (cur_norm in claimed_urls)
            or (host is not None and host in claimed_hosts)
            or (subnet is not None and subnet in claimed_subnets)
            or (host is not None and host in bad_hosts)
        )
        if is_dup:
            needs_repair.append(idx)
        else:
            claimed_urls.add(cur_norm)
            if host:
                claimed_hosts.add(host)
            if subnet:
                claimed_subnets.add(subnet)

    changes: list[Dict[str, str]] = []
    for idx in needs_repair:
        acc = accounts[idx]
        cur_norm = normalize_proxy_url(acc.get("proxy"))
        usage = _collect_proxy_usage(accounts, exclude_account_idx=idx)
        cur_score = _proxy_conflict_score(cur_norm, usage, bad_hosts=bad_hosts)

        exclude_set = {cur_norm} if cur_norm else None
        best = pick_unused_proxy(
            config,
            pool_path=pool_path,
            exclude_proxies=exclude_set,
            exclude_account_idx=idx,
            cooldown_file=cooldown_file,
        )
        if not best or best == cur_norm:
            continue
        best_score = _proxy_conflict_score(best, usage, bad_hosts=bad_hosts)
        if best_score < cur_score:
            old_host, _ = extract_proxy_host_and_subnet(cur_norm)
            new_host, _ = extract_proxy_host_and_subnet(best)
            acc["proxy"] = best
            acc.pop("proxy_locked_direct", None)
            changes.append({
                "account": acc.get("name", f"Account #{idx + 1}"),
                "old_host": old_host or "Direct",
                "new_host": new_host or "Proxy",
            })

    return changes


def default_account_settings() -> Dict[str, Any]:
    """Returns default automation settings for a newly added My Age account."""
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
        "auto_tag": True,
        "auto_bio": True,
        "auto_join_channels": True,
        "auto_wallet": True,
        "auto_eligibility": True,
        "boss_min_charges": 10,
        "auto_tower": False,
        "tower_stake": 1000,
        "tower_target_floor": 1,
        "tower_mode": "normal",
        "auto_clock": False,
        "clock_free_only": True,
        "clock_target_round": 5,
        "clock_max_games": 3,
        "clock_max_daily_loss": 3000,
    }


def default_intervals() -> Dict[str, Any]:
    """Returns canonical default scheduler, concurrency, and pacing settings."""
    return {
        "routine_check_interval_seconds": 14400,
        "vault_boss_check_interval_seconds": 1800,
        "account_delay_min_seconds": 45.0,
        "account_delay_max_seconds": 135.0,
        "max_concurrent_accounts": 10,
        "step_delay_min_seconds": 4.0,
        "step_delay_max_seconds": 12.0,
        "shared_proxy_gap_min_seconds": 1.5,
        "shared_proxy_gap_max_seconds": 3.5,
        "init_data_refresh_seconds": 75600,
        "mtproto_min_gap_seconds": 15.0,
        "mtproto_max_gap_seconds": 32.0,
        "smart_claim_enabled": True,
        "smart_claim_jitter_min_seconds": 120.0,
        "smart_claim_jitter_max_seconds": 480.0,
        "smart_claim_min_gap_seconds": 600.0,
        "startup_prompt_timeout_seconds": 10,
        "quiet_hours_enabled": False,
        "quiet_hours_start": "00:00",
        "quiet_hours_end": "06:00",
        "quiet_hours_tz_offset": 1,
    }


def default_config() -> Dict[str, Any]:
    """Returns a clean default config.json structure."""
    return {
        "accounts": [],
        "intervals": default_intervals(),
    }


def merge_config_defaults(cfg: Dict[str, Any]) -> bool:
    """
    Non-destructively populates missing interval/account defaults and pins any
    legacy active Telethon sessions' MTProto proxy + device fingerprint BEFORE HTTP
    proxy rebalancing runs, so existing Telegram auth keys never mutate unexpectedly.
    """
    changed = False
    if not isinstance(cfg.get("accounts"), list):
        cfg["accounts"] = []
        changed = True
    if not isinstance(cfg.get("intervals"), dict):
        cfg["intervals"] = {}
        changed = True

    intervals = cfg["intervals"]
    for key, val in default_intervals().items():
        if key not in intervals:
            intervals[key] = val
            changed = True

    acc_defaults = default_account_settings()
    legacy_fn = None
    norm_dev_fn = None
    for acc in cfg["accounts"]:
        if not isinstance(acc, dict):
            continue
        if not isinstance(acc.get("settings"), dict):
            acc["settings"] = {}
            changed = True
        settings = acc["settings"]
        for sk, sv in acc_defaults.items():
            if sk not in settings:
                settings[sk] = sv
                changed = True

        tg = acc.get("telethon")
        if isinstance(tg, dict) and tg.get("session_str"):
            if "mtproto_proxy" not in tg:
                if tg.get("use_proxy") is False:
                    tg["mtproto_proxy"] = None
                else:
                    tg["mtproto_proxy"] = normalize_proxy_url(acc.get("proxy"))
                changed = True
            if norm_dev_fn is None or legacy_fn is None:
                from core.auth import legacy_telethon_device_kwargs, normalize_device_profile

                legacy_fn = legacy_telethon_device_kwargs
                norm_dev_fn = normalize_device_profile
            if not norm_dev_fn(tg.get("device"), acc.get("platform", "tdesktop")):
                seed = str(tg.get("phone") or str(tg["session_str"])[:24])
                tg["device"] = legacy_fn(acc.get("platform", "tdesktop"), seed)
                changed = True

    return changed


def load_cooldowns(cooldown_file: str = "sessions/cooldowns.json") -> Dict[str, Dict[str, Any]]:
    """Loads persisted per-account cooldown timestamps."""
    if not os.path.exists(cooldown_file):
        return {}
    try:
        with open(cooldown_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def is_in_cooldown(
    account_key: str,
    action_key: str,
    now_ts: Optional[float] = None,
    cooldown_file: str = "sessions/cooldowns.json",
) -> bool:
    """Returns True if action_key for account_key is still within an active cooldown."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    data = load_cooldowns(cooldown_file)
    entry = (data.get(str(account_key)) or {}).get(action_key)
    if isinstance(entry, dict):
        until = entry.get("until", 0)
    else:
        until = entry or 0
    try:
        return float(until) > ref_now
    except (TypeError, ValueError):
        return False


def get_cooldown_entry(
    account_key: str,
    action_key: str,
    cooldown_file: str = "sessions/cooldowns.json",
) -> Any:
    """Returns raw stored cooldown entry for inspection (e.g. checking failed token hash)."""
    data = load_cooldowns(cooldown_file)
    return (data.get(str(account_key)) or {}).get(action_key)


def set_cooldown(
    account_key: str,
    action_key: str,
    ttl_seconds: float,
    meta: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
    cooldown_file: str = "sessions/cooldowns.json",
) -> None:
    """Sets or clears (if ttl_seconds <= 0) a persistent cooldown entry."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    data = load_cooldowns(cooldown_file)
    acct = data.setdefault(str(account_key), {})
    if ttl_seconds <= 0:
        acct.pop(action_key, None)
    else:
        payload: Dict[str, Any] = {"until": ref_now + float(ttl_seconds)}
        if meta:
            payload.update(meta)
        acct[action_key] = payload
    atomic_write_json(cooldown_file, data)


def account_key_for_config(acc: Dict[str, Any]) -> str:
    """Returns canonical cooldown key ('tg:<id>' or 'name:<name>') for an account dict."""
    uid = extract_tg_user_id(acc.get("init_data", "")) or (acc.get("telethon") or {}).get("tg_id")
    return f"tg:{uid}" if uid is not None else f"name:{acc.get('name', 'Account')}"


def clear_account_auth_cooldowns(
    account_key: str,
    cooldown_file: str = "sessions/cooldowns.json",
    fallback_name_key: Optional[str] = None,
) -> None:
    """Clears persisted telethon_revoked / auth_paused / auth_alert entries after re-auth."""
    if not cooldown_file or not os.path.exists(cooldown_file):
        return
    data = load_cooldowns(cooldown_file)
    changed = False
    keys = [str(account_key)]
    if fallback_name_key and str(fallback_name_key) not in keys:
        keys.append(str(fallback_name_key))
    for k in keys:
        bucket = data.get(k)
        if isinstance(bucket, dict):
            for ak in ("telethon_revoked", "auth_paused", "auth_alert"):
                if ak in bucket:
                    bucket.pop(ak, None)
                    changed = True
    if changed:
        atomic_write_json(cooldown_file, data)


def clear_account_channel_cooldowns(
    account_key: str,
    cooldown_file: str = "sessions/cooldowns.json",
    fallback_name_key: Optional[str] = None,
) -> None:
    """Clears persisted channel:* cooldown entries (e.g. when Auto-Join TG is switched ON)."""
    if not cooldown_file or not os.path.exists(cooldown_file):
        return
    data = load_cooldowns(cooldown_file)
    changed = False
    keys = [str(account_key)]
    if fallback_name_key and str(fallback_name_key) not in keys:
        keys.append(str(fallback_name_key))
    for k in keys:
        bucket = data.get(k)
        if isinstance(bucket, dict):
            to_drop = [ak for ak in list(bucket.keys()) if str(ak).startswith("channel:")]
            for ak in to_drop:
                bucket.pop(ak, None)
                changed = True
    if changed:
        atomic_write_json(cooldown_file, data)


def clear_account_cooldowns(
    account_key: str,
    cooldown_file: str = "sessions/cooldowns.json",
    fallback_name_key: Optional[str] = None,
) -> bool:
    """Removes all persisted cooldown entries for a deleted account from cooldowns.json."""
    if not cooldown_file or not os.path.exists(cooldown_file):
        return False
    data = load_cooldowns(cooldown_file)
    changed = False
    keys = [str(account_key)]
    if fallback_name_key and str(fallback_name_key) not in keys:
        keys.append(str(fallback_name_key))
    for k in keys:
        if k in data:
            data.pop(k, None)
            changed = True
    if changed:
        atomic_write_json(cooldown_file, data)
    return changed


def parse_telegram_join_target(raw_link: Optional[str]) -> Optional[Dict[str, str]]:
    """
    Parses a Telegram channel/group/bot URL or @username into a structured join target:
      - https://t.me/+HASH or https://t.me/joinchat/HASH -> {'kind': 'invite', 'hash': HASH}
      - https://t.me/SomeBot?start=PARAM                 -> {'kind': 'bot', 'username': 'SomeBot', 'start_param': PARAM}
      - https://t.me/s/channel or https://t.me/channel/9 -> {'kind': 'public', 'username': 'channel'}
      - @channel                                         -> {'kind': 'public', 'username': 'channel'}
    Returns None for non-Telegram URLs or non-joinable links (share/boost/addlist/proxy).
    """
    if not isinstance(raw_link, str):
        return None
    text = raw_link.strip()
    if not text:
        return None
    if text.startswith("@"):
        uname = text.lstrip("@").split("/")[0].split("?")[0].strip()
        if uname and not any(ch.isspace() for ch in uname):
            return {"kind": "public", "username": uname}
        return None

    candidate = text
    if "://" not in candidate and candidate.lower().startswith(("t.me/", "telegram.me/")):
        candidate = "https://" + candidate
    parsed = urllib.parse.urlparse(candidate)
    host = (parsed.hostname or "").strip().lower()
    if host not in ("t.me", "telegram.me", "www.t.me", "www.telegram.me"):
        return None

    parts = [p.strip() for p in (parsed.path or "").split("/") if p.strip()]
    if not parts:
        return None

    first_l = parts[0].lower()
    if first_l in ("share", "boost", "addlist", "addstickers", "addemoji", "proxy", "socks", "iv", "c"):
        return None

    if parts[0].startswith("+"):
        inv_hash = parts[0][1:].strip()
        return {"kind": "invite", "hash": inv_hash} if inv_hash else None

    if first_l == "joinchat":
        inv_hash = parts[1].strip() if len(parts) >= 2 else ""
        return {"kind": "invite", "hash": inv_hash} if inv_hash else None

    if first_l == "s" and len(parts) >= 2:
        uname = parts[1].lstrip("@").strip()
    else:
        uname = parts[0].lstrip("@").strip()
    if not uname:
        return None

    qs = urllib.parse.parse_qs(parsed.query or "", keep_blank_values=False)
    start_vals = qs.get("start") or []
    startapp_vals = qs.get("startapp") or []
    if start_vals and start_vals[0].strip():
        return {"kind": "bot", "username": uname, "start_param": start_vals[0].strip()}
    if startapp_vals and startapp_vals[0].strip():
        return {"kind": "bot_app", "username": uname, "start_param": startapp_vals[0].strip()}

    return {"kind": "public", "username": uname}


def upsert_account_record(
    config: Dict[str, Any],
    name: str,
    init_data: str,
    link_idx: Optional[int] = None,
    proxy_url: Optional[str] = None,
    user_agent: Optional[str] = None,
    auto_assign_proxy: bool = True,
    platform: Optional[str] = None,
    telethon_cfg: Optional[Dict[str, Any]] = None,
    avoid_proxy_hosts: Optional[set[str]] = None,
    avoid_proxy_subnets: Optional[set[str]] = None,
) -> int:
    """Updates an existing account (by index or Telegram user ID) or appends a new account."""
    accounts = config.setdefault("accounts", [])
    target_uid = extract_tg_user_id(init_data) if init_data else None
    if target_uid is None and telethon_cfg and telethon_cfg.get("tg_id") is not None:
        try:
            target_uid = int(telethon_cfg["tg_id"])
        except (TypeError, ValueError):
            target_uid = None

    matched_idx = link_idx
    if matched_idx is None and target_uid is not None:
        for i, existing in enumerate(accounts):
            existing_uid = extract_tg_user_id(existing.get("init_data", ""))
            if existing_uid is None:
                existing_uid = (existing.get("telethon") or {}).get("tg_id")
            if existing_uid == target_uid:
                matched_idx = i
                break

    norm_proxy = normalize_proxy_url(proxy_url) if proxy_url else None

    if matched_idx is not None and 0 <= matched_idx < len(accounts):
        acc = accounts[matched_idx]
        if init_data:
            acc["init_data"] = init_data
        if name and (not acc.get("name") or str(acc.get("name", "")).startswith("Account #")):
            acc["name"] = name
        if platform:
            acc["platform"] = platform
        elif not acc.get("platform"):
            acc["platform"] = "tdesktop"
        if telethon_cfg:
            merged_tg = dict(acc.get("telethon") or {})
            new_sess = telethon_cfg.get("session_str")
            old_sess = merged_tg.get("session_str")
            if new_sess and old_sess and new_sess != old_sess:
                # Fresh auth_key: drop cached entities/device belonging to the replaced session
                merged_tg.pop("bot_peer", None)
                merged_tg.pop("device", None)
            for k, v in telethon_cfg.items():
                if k in ("mtproto_proxy", "use_proxy"):
                    merged_tg[k] = v
                elif v is not None:
                    merged_tg[k] = v
            if merged_tg.get("use_proxy") is False:
                merged_tg["mtproto_proxy"] = None
            acc["telethon"] = merged_tg
        if norm_proxy:
            acc["proxy"] = norm_proxy
            acc.pop("proxy_locked_direct", None)
        elif auto_assign_proxy and not acc.get("proxy") and not acc.get("proxy_locked_direct"):
            acc["proxy"] = pick_unused_proxy(
                config,
                exclude_account_idx=matched_idx,
                avoid_hosts=avoid_proxy_hosts,
                avoid_subnets=avoid_proxy_subnets,
            )
        return matched_idx

    if not norm_proxy and auto_assign_proxy:
        norm_proxy = pick_unused_proxy(
            config,
            avoid_hosts=avoid_proxy_hosts,
            avoid_subnets=avoid_proxy_subnets,
        )

    resolved_platform = (platform or "tdesktop").strip() or "tdesktop"
    new_acc: Dict[str, Any] = {
        "name": name,
        "enabled": True,
        "init_data": init_data,
        "platform": resolved_platform,
        "proxy": norm_proxy,
        "settings": default_account_settings(),
    }
    if user_agent:
        new_acc["user_agent"] = user_agent
    if telethon_cfg:
        clean_tg = {
            k: v
            for k, v in telethon_cfg.items()
            if (v is not None or k in ("mtproto_proxy", "use_proxy"))
        }
        if clean_tg.get("use_proxy") is False:
            clean_tg["mtproto_proxy"] = None
        if clean_tg:
            new_acc["telethon"] = clean_tg
    accounts.append(new_acc)
    return len(accounts) - 1


def format_duration_short(seconds: float) -> str:
    """Formats a non-negative second count concisely (e.g. '2h 15m', '42m', '<1m')."""
    if seconds <= 0:
        return "0m"
    if seconds < 60:
        return "<1m"
    total_mins = int(round(seconds / 60.0))
    hours, mins = divmod(total_mins, 60)
    if hours >= 1 and mins >= 1:
        return f"{hours}h {mins}m"
    if hours >= 1:
        return f"{hours}h"
    return f"{mins}m"


def _parse_int_field(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _parse_float_field(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def inspect_vault_state(
    session_resp: Dict[str, Any],
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Evaluates passive Vault readiness strictly from /api/session timing fields.
    Only marks the vault ready when serverNow >= fullAt (or an explicit bool
    readiness flag is True when fullAt is unavailable) and accrued balance >= 1.
    """
    v = (session_resp or {}).get("vault")
    if not isinstance(v, dict):
        v = {}

    now_ms = _parse_int_field((session_resp or {}).get("serverNow"))
    start_ms = _parse_int_field(v.get("startedAt"))
    full_ms = _parse_int_field(v.get("fullAt"))
    per_hour_f = _parse_float_field(v.get("perHour"))

    if now_ms is not None and now_ms <= 0:
        now_ms = None
    if start_ms is not None and start_ms <= 0:
        start_ms = None
    if full_ms is not None and full_ms <= 0:
        full_ms = None

    bool_ready: Optional[bool] = None
    for flag_key in ("full", "isFull", "ready"):
        if isinstance(v.get(flag_key), bool):
            bool_ready = v[flag_key]
            break

    ref_ts = time.time() if now_ts is None else float(now_ts)

    if now_ms is not None and full_ms is not None:
        remaining_ms = max(0, full_ms - now_ms)
        duration_ms = (full_ms - start_ms) if (start_ms is not None and full_ms > start_ms) else None
        if start_ms is not None:
            raw_elapsed = max(0, now_ms - start_ms)
            elapsed_ms = min(raw_elapsed, duration_ms) if duration_ms is not None else raw_elapsed
        else:
            elapsed_ms = None

        if duration_ms:
            fill_pct = min(100, max(0, int((elapsed_ms * 100) // duration_ms)))
        else:
            fill_pct = 100 if remaining_ms == 0 else 0

        est_amount = (
            int(per_hour_f * elapsed_ms / 3_600_000)
            if (per_hour_f is not None and elapsed_ms is not None)
            else None
        )

        if remaining_ms > 0:
            ready = False
            status = "filling"
        elif est_amount is not None and est_amount < 1:
            ready = False
            status = "empty"
        elif bool_ready is False:
            ready = False
            status = "filling"
        else:
            ready = True
            status = "ready"

        rem_secs = int(math.ceil(remaining_ms / 1000.0)) if remaining_ms > 0 else 0
        return {
            "ready": ready,
            "status": status,
            "fill_pct": fill_pct,
            "remaining_seconds": rem_secs,
            "duration_seconds": int(duration_ms // 1000) if duration_ms is not None else None,
            "full_local_ts": ref_ts + (remaining_ms / 1000.0),
            "est_amount": est_amount,
        }

    est_amount = (
        int(per_hour_f * max(0, now_ms - start_ms) / 3_600_000)
        if (now_ms is not None and start_ms is not None and per_hour_f is not None)
        else None
    )
    if bool_ready is True and (est_amount is None or est_amount >= 1):
        return {
            "ready": True,
            "status": "ready",
            "fill_pct": 100,
            "remaining_seconds": 0,
            "duration_seconds": None,
            "full_local_ts": ref_ts,
            "est_amount": est_amount,
        }

    return {
        "ready": False,
        "status": "empty" if (est_amount is not None and est_amount < 1) else "unknown",
        "fill_pct": None,
        "remaining_seconds": 0,
        "duration_seconds": None,
        "full_local_ts": None,
        "est_amount": est_amount,
    }


def _resolve_relative_or_epoch_ts(
    obj: Dict[str, Any],
    server_now_ms: Optional[int],
    ref_ts: float,
) -> Optional[float]:
    """
    Extracts next readiness Unix timestamp from a My Age sub-object (spin / daily)
    supporting relative ms fields (`resetInMs`, `leftMs`, `inMs`) and epoch ms fields
    (`nextAt`, `readyAt`). Returns None when no positive countdown exists.
    """
    if not isinstance(obj, dict):
        return None
    for rel_key in ("resetInMs", "leftMs", "inMs", "nextInMs"):
        rel_ms = _parse_int_field(obj.get(rel_key))
        if rel_ms is not None and rel_ms > 0:
            return ref_ts + (rel_ms / 1000.0)
    for abs_key in ("nextAt", "readyAt", "resetAt"):
        abs_ms = _parse_int_field(obj.get(abs_key))
        if abs_ms is not None and abs_ms > 0:
            if server_now_ms is not None:
                rem_ms = max(0, abs_ms - server_now_ms)
                return ref_ts + (rem_ms / 1000.0) if rem_ms > 0 else ref_ts
            return abs_ms / 1000.0 if abs_ms > 10_000_000_000 else float(abs_ms)
    return None


def inspect_claim_timers(
    session_resp: Dict[str, Any],
    now_ts: Optional[float] = None,
) -> Dict[str, Optional[float]]:
    """
    Extracts exact local readiness timestamps for time-sensitive claims from /api/session:
      - vault_ready_ts (from vault.fullAt / serverNow)
      - spin_ready_ts  (from spin.ready / spin.bonus / spin.resetInMs)
      - daily_ready_ts (from daily.ready / daily.resetInMs)
    """
    ref_ts = time.time() if now_ts is None else float(now_ts)
    sess = as_dict(session_resp)
    server_now_ms = _parse_int_field(sess.get("serverNow"))

    v_state = inspect_vault_state(sess, now_ts=ref_ts)
    vault_ready_ts: Optional[float] = None
    if v_state["ready"]:
        vault_ready_ts = ref_ts
    elif v_state["status"] == "filling" and isinstance(v_state.get("full_local_ts"), (int, float)):
        vault_ready_ts = float(v_state["full_local_ts"])

    spin_obj = as_dict(sess.get("spin"))
    spin_ready_ts: Optional[float] = None
    if spin_obj.get("ready") or ((_parse_int_field(spin_obj.get("bonus")) or 0) > 0):
        spin_ready_ts = ref_ts
    else:
        spin_ready_ts = _resolve_relative_or_epoch_ts(spin_obj, server_now_ms, ref_ts)

    daily_obj = as_dict(sess.get("daily"))
    daily_ready_ts: Optional[float] = None
    if daily_obj.get("ready"):
        daily_ready_ts = ref_ts
    else:
        daily_ready_ts = _resolve_relative_or_epoch_ts(daily_obj, server_now_ms, ref_ts)

    return {
        "vault_ready_ts": vault_ready_ts,
        "spin_ready_ts": spin_ready_ts,
        "daily_ready_ts": daily_ready_ts,
    }


def inspect_daily_state(session_resp: Dict[str, Any]) -> Dict[str, Any]:
    """
    Parses My Age `S.daily` state accurately:
      - `ready`: bool (whether today's daily check-in is currently claimable)
      - `claimed`: bool (`not ready`)
      - `day`: 1..7 weekly reward slot (uses `claimedDay` when already claimed so it is not off-by-one)
      - `streak`: real consecutive daily streak count (0+ int, or None when unavailable)
    """
    daily = as_dict(as_dict(session_resp).get("daily"))
    ready = bool(daily.get("ready", True))
    if ready:
        raw_day = _parse_int_field(daily.get("day"))
    else:
        raw_day = _parse_int_field(daily.get("claimedDay"))
        if raw_day is None or raw_day <= 0:
            raw_day = _parse_int_field(daily.get("day"))
    day = raw_day if (raw_day is not None and raw_day > 0) else 1

    raw_streak = _parse_int_field(daily.get("streak"))
    streak = max(0, raw_streak) if raw_streak is not None else None
    return {
        "ready": ready,
        "claimed": not ready,
        "day": day,
        "streak": streak,
    }


def parse_gram_balance(session_resp: Dict[str, Any]) -> Optional[float]:
    """Extracts non-negative `user.gram` balance from /api/session (None if absent/invalid)."""
    user = as_dict(as_dict(session_resp).get("user"))
    val = _parse_float_field(user.get("gram"))
    if val is None or not math.isfinite(val):
        return None
    return max(0.0, float(val))


def format_gram(amount: Any) -> str:
    """
    Formats GRAM balances matching My Age's frontend:
    truncates to 4 decimals (floor), adds commas, and trims trailing zeros.
    """
    val = _parse_float_field(amount)
    if val is None or not math.isfinite(val) or val <= 0:
        return "0"
    truncated = math.floor((val + 1e-12) * 10_000) / 10_000
    formatted = f"{truncated:,.4f}".rstrip("0").rstrip(".")
    return formatted or "0"


def normalize_league_snapshot(raw: Any) -> Optional[Dict[str, Any]]:
    """Normalizes a My Age `S.league` object or persisted snapshot into a clean dict."""
    if not isinstance(raw, dict):
        return None
    name_raw = raw.get("name")
    if not isinstance(name_raw, str) or not name_raw.strip():
        return None
    name = name_raw.strip()
    raw_tier = _parse_int_field(raw.get("tier"))
    tier = max(0, raw_tier) if raw_tier is not None else 0
    joined = bool(raw.get("joined"))
    raw_place = _parse_int_field(raw.get("place"))
    place = raw_place if (joined and raw_place is not None and raw_place > 0) else None
    raw_size = _parse_int_field(raw.get("size"))
    size = raw_size if (raw_size is not None and raw_size > 0) else None
    return {
        "name": name,
        "tier": tier,
        "joined": joined,
        "place": place,
        "size": size,
    }


def inspect_league_state(session_resp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extracts normalized AGE League info (`name`, `tier`, `joined`, `place`, `size`) from /api/session."""
    return normalize_league_snapshot(as_dict(session_resp).get("league"))


def format_league_summary(league: Any) -> str:
    """
    Formats an AGE League snapshot concisely for Telegram Hub mobile cards:
      - Joined:   `Golden · #3/30 ⬆️` / `Diamond · #1/30` / `Bronze · #28/30 ⬇️`
      - Unjoined: `Stone · Unranked`
    """
    snap = normalize_league_snapshot(league)
    if not snap:
        return "Not synced"
    name = re.sub(r"\s+Age$", "", snap["name"], flags=re.IGNORECASE).strip() or snap["name"]
    tier = snap["tier"]
    place = snap["place"]
    size = snap["size"]
    if snap["joined"] and place is not None:
        pos = f"#{place}/{size}" if size else f"#{place}"
        zone = ""
        if place <= 5 and tier < 4:
            zone = " ⬆️"
        elif size is not None and size >= 15 and tier > 0 and place > size - 5:
            zone = " ⬇️"
        return f"{name} · {pos}{zone}"
    return f"{name} · Unranked"


def format_compact_number(val: Any) -> str:
    """Formats large integer counts compactly for tight mobile rows (e.g. 12500 -> '12.5K')."""
    n = _parse_float_field(val)
    if n is None or not math.isfinite(n):
        return "0"
    sign = "-" if n < 0 else ""
    a = abs(n)
    if a >= 1_000_000_000:
        s = f"{a / 1_000_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{sign}{s}B"
    if a >= 1_000_000:
        s = f"{a / 1_000_000:.2f}".rstrip("0").rstrip(".")
        return f"{sign}{s}M"
    if a >= 10_000:
        s = f"{a / 1_000:.1f}".rstrip("0").rstrip(".")
        return f"{sign}{s}K"
    return f"{sign}{int(round(a)):,}"


def normalize_allocation_snapshot(raw: Any) -> Optional[Dict[str, Any]]:
    """
    Normalizes My Age `S.alloc` (Dec 17 snapshot allocation, Games `$AGE` winnings,
    and post-snapshot pool) into a clean, JSON-safe snapshot dict.
    """
    if not isinstance(raw, dict):
        return None
    if not any(k in raw for k in ("in", "tokens", "after", "points", "ready", "won")):
        return None

    in_snap = bool(raw.get("in"))
    real_ok = bool(raw.get("real"))
    base_ok = bool(raw.get("base"))
    ready = bool(raw.get("ready"))
    wallet_ok = bool(raw.get("wallet"))
    tokens = max(0, _parse_int_field(raw.get("tokens")) or 0)
    won = max(0, _parse_int_field(raw.get("won")) or 0)
    points = max(0, _parse_int_field(raw.get("points")) or 0)
    counted = max(0, _parse_int_field(raw.get("counted")) or 0)
    after = max(0, _parse_int_field(raw.get("after")) or 0)
    ahead_raw = _parse_int_field(raw.get("ahead"))
    ahead = ahead_raw if (ahead_raw is not None and 0 <= ahead_raw <= 100) else None
    og_score = _parse_int_field(raw.get("ogScore") if "ogScore" in raw else raw.get("og_score"))
    pass_pct = _parse_int_field(raw.get("passPct") if "passPct" in raw else raw.get("pass_pct")) or 0
    cleaning = bool(raw.get("clean") or raw.get("cleaning"))

    return {
        "in": in_snap,
        "real": real_ok,
        "base": base_ok,
        "ready": ready,
        "wallet": wallet_ok,
        "tokens": tokens,
        "won": won,
        "points": points,
        "counted": counted,
        "after": after,
        "ahead": ahead,
        "og_score": og_score,
        "pass_pct": max(0, pass_pct),
        "cleaning": cleaning,
    }


def allocation_total_tokens(alloc: Any) -> int:
    """
    Returns total credited `$AGE` tokens (Dec 17 snapshot + Games fund winnings)
    matching My Age's frontend logic (`snap + a.won` when `a.real` is true).
    """
    snap = normalize_allocation_snapshot(alloc)
    if not snap or not snap["real"]:
        return 0
    snap_tokens = snap["tokens"] if (snap["in"] and snap["base"] and snap["ready"]) else 0
    return snap_tokens + snap["won"]


def inspect_allocation_state(session_resp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extracts normalized `$AGE` snapshot allocation (`S.alloc`) from /api/session."""
    return normalize_allocation_snapshot(as_dict(session_resp).get("alloc"))


def format_allocation_summary(alloc: Any) -> Optional[str]:
    """
    Formats `$AGE` allocation compactly (<= 22 chars) so it never wraps on mobile:
      - Ready + top half: `24,100 (Top 18%)`
      - Ready (cleaning): `24,100 ⏳`
      - Failed check:     `⚠️ Not in pool`
      - Post-snap joiner: `Post-snap (+3,200)`
    """
    snap = normalize_allocation_snapshot(alloc)
    if not snap:
        return None
    if not snap["in"]:
        after = snap["after"]
        if after > 0:
            after_txt = format_compact_number(after) if after >= 100_000 else f"{after:,}"
            return f"Post-snap (+{after_txt})"
        return "Post-snap pool"
    if not snap["real"] or not snap["base"]:
        return "⚠️ Not in pool"
    if not snap["ready"]:
        return "⏳ Preparing..."

    tok = snap["tokens"]
    tok_txt = format_compact_number(tok) if tok >= 10_000_000 else f"{tok:,}"
    ahead = snap.get("ahead")
    if ahead is not None and ahead >= 50:
        top_pct = max(1, 100 - int(ahead))
        res = f"{tok_txt} (Top {top_pct}%)"
        if len(res) <= 21:
            return res
    suffix = " ⏳" if snap.get("cleaning") else ""
    return f"{tok_txt}{suffix}"


def normalize_safety_snapshot(raw: Any) -> Optional[Dict[str, Any]]:
    """
    Normalizes My Age anti-script safety flags (`S.scriptWarn` / `S.gamesOff`) into
    a clean JSON-safe dict, or returns None when the account is completely clean.
    """
    if not isinstance(raw, dict):
        return None
    script_warn = bool(raw.get("script_warn") or raw.get("scriptWarn"))
    games_off = bool(raw.get("games_off") or raw.get("gamesOff"))
    if not script_warn and not games_off:
        return None

    warn_taken: Optional[int] = None
    if "warn_taken" in raw:
        parsed_taken = _parse_int_field(raw.get("warn_taken"))
        if parsed_taken is not None:
            warn_taken = max(0, parsed_taken)
    elif isinstance(raw.get("scriptWarn"), dict):
        parsed_taken = _parse_int_field(raw["scriptWarn"].get("taken"))
        if parsed_taken is not None:
            warn_taken = max(0, parsed_taken)

    return {
        "script_warn": script_warn,
        "warn_taken": warn_taken,
        "games_off": games_off,
    }


def inspect_safety_state(session_resp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Read-only extractor for My Age anti-script flags (`S.scriptWarn` and `S.gamesOff`)
    directly from `/api/session` (zero extra network requests).
    Returns None when clean.
    """
    sess = as_dict(session_resp)
    raw_warn = sess.get("scriptWarn")
    script_warn = bool(raw_warn)
    games_off = bool(sess.get("gamesOff"))
    if not script_warn and not games_off:
        return None
    warn_taken = _parse_int_field(raw_warn.get("taken")) if isinstance(raw_warn, dict) else None
    if warn_taken is not None:
        warn_taken = max(0, warn_taken)
    return {
        "script_warn": script_warn,
        "warn_taken": warn_taken,
        "games_off": games_off,
    }


def format_safety_summary(safety: Any, short: bool = False) -> Optional[str]:
    """
    Formats My Age safety flags concisely so Telegram Hub cards never wrap on mobile.
    Returns None when account is clean.
    """
    snap = normalize_safety_snapshot(safety)
    if not snap:
        return None

    if short:
        return "🚨WARN" if snap["script_warn"] else "🚫Games"

    taken = snap.get("warn_taken")
    has_taken = isinstance(taken, int) and taken > 0
    if snap["script_warn"] and snap["games_off"]:
        if has_taken:
            t_txt = format_compact_number(taken) if taken >= 10_000 else f"{taken:,}"
            cand = f"Warn -{t_txt} · GamesOff"
            if len(cand) <= 22:
                return cand
            return f"Warn -{format_compact_number(taken)} · Off"
        return "Script Warn · GamesOff"

    if snap["script_warn"]:
        if has_taken:
            t_txt = format_compact_number(taken) if taken >= 10_000 else f"{taken:,}"
            cand = f"Script (-{t_txt} $\u200bAGE)"
            if len(cand.replace("\u200b", "")) <= 22:
                return cand
            return f"Script (-{format_compact_number(taken)} $\u200bAGE)"
        return "Script Warning!"

    return "Games Shadow-Banned"


PENDING_REFERRAL_TTL_SECONDS = 48 * 3600
RECENT_REFERRAL_CHAIN_GUARD_SECONDS = 24 * 3600


def parse_myage_invite_link(invite_url: Optional[str]) -> Optional[Dict[str, str]]:
    """
    Parses a My Age Telegram invite link (from S.invite) into structured WebView launch args:
      - https://t.me/MyAgeApp?startapp=<CODE>             -> mode='main_app'
      - https://t.me/MyAgeApp/<short>?startapp=<CODE>     -> mode='named_app'
      - https://t.me/MyAgeApp?start=<CODE>                -> mode='bot_start'
    Returns None for invalid/empty URLs or missing start parameter.
    """
    if not isinstance(invite_url, str):
        return None
    raw = invite_url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    if "://" not in raw and raw.lower().startswith(("t.me/", "telegram.me/")):
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    if host not in ("t.me", "telegram.me", "www.t.me", "www.telegram.me"):
        return None
    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts:
        return None
    bot_username = parts[0].lstrip("@").strip()
    if not bot_username:
        return None
    short_name = parts[1].strip() if len(parts) >= 2 else ""

    qs = urllib.parse.parse_qs(parsed.query or "", keep_blank_values=False)
    startapp_vals = qs.get("startapp") or []
    start_vals = qs.get("start") or []

    if startapp_vals and startapp_vals[0].strip():
        sp = startapp_vals[0].strip()
        if len(sp) > 512 or any(ch.isspace() for ch in sp):
            return None
        if short_name:
            return {
                "mode": "named_app",
                "bot": bot_username,
                "short_name": short_name,
                "start_param": sp,
                "url": raw,
            }
        return {
            "mode": "main_app",
            "bot": bot_username,
            "start_param": sp,
            "url": raw,
        }

    if start_vals and start_vals[0].strip():
        sp = start_vals[0].strip()
        if len(sp) > 512 or any(ch.isspace() for ch in sp):
            return None
        return {
            "mode": "bot_start",
            "bot": bot_username,
            "start_param": sp,
            "url": raw,
        }

    return None


def normalize_eligibility_snapshot(
    raw: Any,
    checked_at: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Normalizes either a live GET /api/eligibility payload or an already-cached
    config.json eligibility dict into a consistent non-secret snapshot.
    """
    if not isinstance(raw, dict) or not raw:
        return None
    if not any(
        k in raw
        for k in ("eligible", "real", "wallet", "days", "daysNeed", "days_need", "friends", "friendsNeed", "friends_need")
    ):
        return None

    days_need_raw = raw.get("daysNeed") if raw.get("daysNeed") is not None else raw.get("days_need")
    friends_need_raw = raw.get("friendsNeed") if raw.get("friendsNeed") is not None else raw.get("friends_need")
    days_need = _parse_int_field(days_need_raw)
    friends_need = _parse_int_field(friends_need_raw)
    days = _parse_int_field(raw.get("days"))
    friends = _parse_int_field(raw.get("friends"))
    window = _parse_int_field(raw.get("window"))
    ts_val = checked_at if checked_at is not None else raw.get("checked_at")
    try:
        ts_int = int(float(ts_val)) if ts_val is not None else int(time.time())
    except (TypeError, ValueError):
        ts_int = int(time.time())

    return {
        "eligible": bool(raw.get("eligible")),
        "real": bool(raw.get("real")),
        "wallet": bool(raw.get("wallet")),
        "days": max(0, days if days is not None else 0),
        "days_need": max(1, days_need if days_need is not None else 5),
        "window": max(1, window if window is not None else 30),
        "friends": max(0, friends if friends is not None else 0),
        "friends_need": max(0, friends_need if friends_need is not None else 1),
        "checked_at": ts_int,
    }


def format_eligibility_summary(
    elig: Any,
    friends_waiting: int = 0,
    pending_referrals: int = 0,
    short: bool = False,
) -> str:
    """Formats normalized eligibility state concisely for Telegram Hub and CLI."""
    snap = normalize_eligibility_snapshot(elig)
    if not snap:
        return "" if short else "Not checked yet"

    days = snap["days"]
    days_need = snap["days_need"]
    friends = snap["friends"]
    friends_need = snap["friends_need"]

    if snap["eligible"]:
        if short:
            return "✅"
        return f"✅ Eligible ({days}/{days_need}d · {friends}/{friends_need} friend)"

    if short:
        if not snap["real"]:
            return "⏳"
        if not snap["wallet"]:
            return "💎0"
        if friends < friends_need:
            return f"👥{friends}/{friends_need}"
        if days < days_need:
            return f"📅{days}/{days_need}"
        return "⏳"

    missing: list[str] = []
    if not snap["real"]:
        missing.append("Check")
    if not snap["wallet"]:
        missing.append("Wallet")
    if friends < friends_need:
        in_flight = max(int(friends_waiting or 0), int(pending_referrals or 0))
        f_txt = f"{friends}/{friends_need} friend"
        if in_flight > 0:
            f_txt += f" ({in_flight} pending)"
        missing.append(f_txt)
    if days < days_need:
        missing.append(f"{days}/{days_need}d")
    if not missing:
        return "⏳ Pending verification"
    return "⏳ Needs: " + " · ".join(missing)


def collect_existing_tg_ids(
    config: Dict[str, Any],
    exclude_idx: Optional[int] = None,
) -> set[int]:
    """Returns all Telegram user IDs currently configured in config['accounts']."""
    ids: set[int] = set()
    for i, acc in enumerate(config.get("accounts") or []):
        if exclude_idx is not None and i == exclude_idx:
            continue
        if not isinstance(acc, dict):
            continue
        uid = extract_tg_user_id(acc.get("init_data", ""))
        if uid is None:
            raw_uid = (acc.get("telethon") or {}).get("tg_id")
            uid = _parse_int_field(raw_uid)
        if uid is not None:
            ids.add(int(uid))
    return ids


def prune_pending_referrals(
    acc: Dict[str, Any],
    now_ts: Optional[float] = None,
    ttl_seconds: float = PENDING_REFERRAL_TTL_SECONDS,
) -> bool:
    """
    Removes expired (>48h) or already-converted pending referral slots from acc['referral'].
    Returns True if the pending list changed.
    """
    if not isinstance(acc, dict):
        return False
    ref = acc.get("referral")
    if not isinstance(ref, dict):
        return False
    pending = ref.get("pending_referees")
    if not isinstance(pending, list) or not pending:
        return False

    ref_now = time.time() if now_ts is None else float(now_ts)
    elig = normalize_eligibility_snapshot(acc.get("eligibility"))
    confirmed_friends = max(
        _parse_int_field(ref.get("friends_count")) or 0,
        elig["friends"] if elig else 0,
    )
    friends_need = elig["friends_need"] if elig else (_parse_int_field(ref.get("friends_need")) or 1)
    if elig and elig["eligible"]:
        ref["pending_referees"] = []
        return True
    if friends_need > 0 and confirmed_friends >= friends_need:
        ref["pending_referees"] = []
        return True

    kept: list[Dict[str, Any]] = []
    for item in pending:
        if not isinstance(item, dict):
            continue
        created = _parse_float_field(item.get("created_at"))
        if created is None or (ref_now - created) > ttl_seconds:
            continue
        baseline = _parse_int_field(item.get("baseline_friends"))
        if baseline is not None and confirmed_friends > baseline:
            # At least one pending referral after this baseline converted to a confirmed friend.
            continue
        kept.append(item)

    if len(kept) != len(pending):
        ref["pending_referees"] = kept
        return True
    return False


def record_pending_referral(
    config: Dict[str, Any],
    referrer_idx: int,
    referee_tg_id: Optional[int],
    referee_name: str,
    now_ts: Optional[float] = None,
) -> bool:
    """
    Reserves an in-flight referral slot on accounts[referrer_idx] so back-to-back
    onboarding does not waste multiple new accounts on one referrer before spin+tasks finish.
    """
    accounts = config.get("accounts") or []
    if not isinstance(referrer_idx, int) or not (0 <= referrer_idx < len(accounts)):
        return False
    acc = accounts[referrer_idx]
    if not isinstance(acc, dict):
        return False
    ref_now = int(time.time() if now_ts is None else now_ts)
    prune_pending_referrals(acc, now_ts=ref_now)
    ref = acc.setdefault("referral", {})
    elig = normalize_eligibility_snapshot(acc.get("eligibility"))
    baseline = max(
        _parse_int_field(ref.get("friends_count")) or 0,
        elig["friends"] if elig else 0,
    )
    pending = ref.setdefault("pending_referees", [])
    if not isinstance(pending, list):
        pending = []
        ref["pending_referees"] = pending

    if referee_tg_id is not None:
        for existing in pending:
            if isinstance(existing, dict) and existing.get("tg_id") == int(referee_tg_id):
                existing["created_at"] = ref_now
                existing["name"] = referee_name
                return True

    pending.append({
        "tg_id": int(referee_tg_id) if referee_tg_id is not None else None,
        "name": str(referee_name or "New Account"),
        "created_at": ref_now,
        "baseline_friends": baseline,
    })
    return True


def get_referrer_candidates(
    config: Dict[str, Any],
    summaries: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> Tuple[list[Dict[str, Any]], list[Dict[str, Any]]]:
    """
    Returns (needy_candidates, all_invite_candidates) among enabled accounts that have
    a cached, valid My Age invite URL.
    needy_candidates excludes accounts that are already eligible or already have enough
    confirmed + pending friends to satisfy friends_need, and prioritizes established
    accounts (not recently referred, wallet connected, highest active days) first.
    """
    ref_now = time.time() if now_ts is None else float(now_ts)
    accounts = config.get("accounts") or []
    needy: list[Dict[str, Any]] = []
    all_valid: list[Dict[str, Any]] = []

    for idx, acc in enumerate(accounts):
        if not isinstance(acc, dict) or not acc.get("enabled", True):
            continue
        ref = acc.get("referral") if isinstance(acc.get("referral"), dict) else {}
        summary = (summaries or {}).get(acc.get("name", ""), {})
        if not isinstance(summary, dict):
            summary = {}

        invite_url = ref.get("invite_url") or summary.get("invite_url")
        parsed_inv = parse_myage_invite_link(invite_url)
        if not parsed_inv:
            continue

        # Work on a shallow copy for read-only pruning calculation without mutating caller unexpectedly
        acc_copy = {
            "eligibility": acc.get("eligibility") or summary.get("eligibility"),
            "referral": {
                **ref,
                "pending_referees": list(ref.get("pending_referees") or []),
            },
        }
        prune_pending_referrals(acc_copy, now_ts=ref_now)
        active_pending = acc_copy["referral"]["pending_referees"]

        elig = normalize_eligibility_snapshot(acc_copy.get("eligibility"))
        friends_need = elig["friends_need"] if elig else (_parse_int_field(ref.get("friends_need")) or 1)
        friends_confirmed = max(
            _parse_int_field(ref.get("friends_count")) or 0,
            elig["friends"] if elig else 0,
        )
        friends_waiting = max(
            _parse_int_field(ref.get("friends_waiting")) or 0,
            _parse_int_field(summary.get("friends_waiting")) or 0,
        )
        pending_count = max(len(active_pending), friends_waiting)
        effective_friends = friends_confirmed + pending_count
        is_eligible = bool(elig and elig["eligible"])
        days = elig["days"] if elig else 0
        days_need = elig["days_need"] if elig else 5
        wallet_ok = bool(
            (elig and elig["wallet"])
            or (acc.get("wallet") or {}).get("connected")
            or (acc.get("wallet") or {}).get("address")
            or summary.get("wallet")
        )
        referred_at = _parse_float_field(ref.get("referred_at"))
        recently_referred = bool(
            referred_at is not None and (ref_now - referred_at) < RECENT_REFERRAL_CHAIN_GUARD_SECONDS
        )
        uid = extract_tg_user_id(acc.get("init_data", "")) or _parse_int_field((acc.get("telethon") or {}).get("tg_id"))
        http_host, http_subnet = extract_proxy_host_and_subnet(acc.get("proxy"))
        needs_friend = (not is_eligible) and (friends_need > 0) and (effective_friends < friends_need)

        cand = {
            "idx": idx,
            "name": acc.get("name", f"Account #{idx + 1}"),
            "tg_id": uid,
            "invite_url": parsed_inv["url"],
            "parsed_invite": parsed_inv,
            "eligible": is_eligible,
            "friends": friends_confirmed,
            "friends_need": friends_need,
            "friends_waiting": friends_waiting,
            "pending_count": len(active_pending),
            "effective_friends": effective_friends,
            "days": days,
            "days_need": days_need,
            "wallet_ok": wallet_ok,
            "http_host": http_host,
            "http_subnet": http_subnet,
            "needs_friend": needs_friend,
            "recently_referred": recently_referred,
        }
        all_valid.append(cand)
        if needs_friend:
            needy.append(cand)

    def _sort_key(c: Dict[str, Any]) -> Tuple[int, int, int, int, int]:
        return (
            1 if c["recently_referred"] else 0,
            0 if c["wallet_ok"] else 1,
            -int(c["days"]),
            int(c["effective_friends"]),
            int(c["idx"]),
        )

    needy.sort(key=_sort_key)
    all_valid.sort(key=lambda c: (0 if c["needs_friend"] else 1, *_sort_key(c)))
    return needy, all_valid


def get_needy_referrer_candidates(
    config: Dict[str, Any],
    summaries: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> list[Dict[str, Any]]:
    """Convenience wrapper returning prioritized needy referrer candidates only."""
    needy, _ = get_referrer_candidates(config, summaries=summaries, now_ts=now_ts)
    return needy


def has_distinct_proxy_available(
    config: Dict[str, Any],
    avoid_hosts: Optional[set[str]] = None,
    avoid_subnets: Optional[set[str]] = None,
    pool_path: str = "proxies.txt",
    cooldown_file: Optional[str] = "sessions/cooldowns.json",
) -> Tuple[bool, Optional[str]]:
    """
    Checks whether proxies.txt has at least one healthy proxy whose host and /24 subnet
    are distinct from avoid_hosts / avoid_subnets (e.g. a referrer's HTTP proxy).
    Returns (is_distinct, candidate_proxy_url_or_None).
    """
    picked = pick_unused_proxy(
        config,
        pool_path=pool_path,
        cooldown_file=cooldown_file,
        avoid_hosts=avoid_hosts,
        avoid_subnets=avoid_subnets,
    )
    if not picked:
        return False, None
    host, subnet = extract_proxy_host_and_subnet(picked)
    norm_hosts = {str(h).strip().lower() for h in (avoid_hosts or set()) if h}
    norm_subnets = {str(s).strip().lower() for s in (avoid_subnets or set()) if s}
    if host and host in norm_hosts:
        return False, picked
    if subnet and subnet in norm_subnets:
        return False, picked
    return True, picked

