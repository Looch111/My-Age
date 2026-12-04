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
    """Returns val if it is a dict, otherwise {} (protects against JSON null values)."""
    return val if isinstance(val, dict) else {}


def as_list(val: Any) -> list:
    """Returns val if it is a list, otherwise [] (protects against JSON null values)."""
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
) -> Tuple[int, int, int, int, int, int]:
    """
    Lower score = cleaner, healthy proxy. Penalizes temporarily failed proxy hosts first,
    then avoids sharing an IP host, then IPv4 /24 subnet, then exact duplicate URLs.
    """
    norm = normalize_proxy_url(proxy_url) if proxy_url else None
    if not norm:
        return (999999, 999999, 999999, 999999, 999999, 999999)
    enabled_hosts, enabled_subnets, all_hosts, all_subnets, all_urls = usage
    host, subnet = extract_proxy_host_and_subnet(norm)
    is_bad = 1 if (host and bad_hosts and host in bad_hosts) else 0
    return (
        is_bad,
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
) -> Optional[str]:
    """
    Picks the cleanest healthy proxy from proxies.txt:
    1) Healthy unused host & unused /24 subnet
    2) Healthy unused host (if unique /24 subnets are exhausted)
    3) Least-shared proxy when pool capacity is smaller than account count
    """
    pool = load_proxy_pool(pool_path)
    if not pool:
        return None

    accounts = config.get("accounts") or []
    usage = _collect_proxy_usage(accounts, exclude_account_idx=exclude_account_idx)
    bad_hosts = _collect_bad_proxy_hosts(cooldown_file)
    excluded = {
        norm
        for raw in (exclude_proxies or set())
        for norm in [normalize_proxy_url(raw)]
        if norm
    }
    candidates = [p for p in pool if p not in excluded] or pool

    best_idx = min(
        range(len(candidates)),
        key=lambda idx: (*_proxy_conflict_score(candidates[idx], usage, bad_hosts=bad_hosts), idx),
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
        "auto_join_channels": False,
        "auto_wallet": True,
        "boss_min_charges": 10,
        "auto_tower": False,
        "tower_stake": 1000,
        "tower_target_floor": 1,
        "tower_mode": "normal",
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
        "startup_prompt_timeout_seconds": 10,
        "quiet_hours_enabled": True,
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
            acc["proxy"] = pick_unused_proxy(config, exclude_account_idx=matched_idx)
        return matched_idx

    if not norm_proxy and auto_assign_proxy:
        norm_proxy = pick_unused_proxy(config)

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
