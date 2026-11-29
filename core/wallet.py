import base64
import hashlib
import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from core.utils import atomic_write_json

try:
    import nacl.signing
    import pytoniq  # noqa: F401
    from pytoniq.contract.wallets.wallet import WALLET_V4_R2_CODE, WalletV4R2
    from pytoniq_core import Address, Cell, StateInit, WalletV4Data
    from pytoniq_core.crypto.keys import (
        mnemonic_is_valid,
        mnemonic_new,
        mnemonic_to_private_key,
    )
    from pytoniq_core.crypto.signature import sign_message

    HAS_TON_WALLET = True
except ImportError:  # pragma: no cover
    HAS_TON_WALLET = False


def has_ton_wallet_support() -> bool:
    """Returns True when pytoniq and PyNaCl are installed and importable."""
    return HAS_TON_WALLET


def normalize_mnemonic(mnemonic: Union[str, Iterable[str]]) -> List[str]:
    """Parses and validates a 24-word TON mnemonic list."""
    if isinstance(mnemonic, str):
        words = [w.strip().lower() for w in mnemonic.split() if w.strip()]
    else:
        words = [str(w).strip().lower() for w in mnemonic if str(w).strip()]

    if not HAS_TON_WALLET:
        raise RuntimeError("pytoniq is not installed. Run: .venv/bin/pip install -r requirements.txt")
    if len(words) != 24 or not mnemonic_is_valid(words):
        raise ValueError("Invalid 24-word TON mnemonic phrase.")
    return words


def _derive_v4r2_materials(
    mnemonic: Union[str, Iterable[str]],
) -> Tuple[List[str], bytes, bytes, "Cell", str, str]:
    words = normalize_mnemonic(mnemonic)
    pub_key, priv_key = mnemonic_to_private_key(words)
    data_cell = WalletV4R2.create_data_cell(public_key=pub_key, wc=0)
    state_init = StateInit(code=WALLET_V4_R2_CODE, data=data_cell)
    si_cell = state_init.serialize()
    addr = Address((0, si_cell.hash))
    raw_addr = addr.to_str(is_user_friendly=False)
    friendly_addr = addr.to_str(is_user_friendly=True, is_bounceable=False)
    return words, pub_key, priv_key, si_cell, raw_addr, friendly_addr


def derive_wallet_v4r2(mnemonic: Union[str, Iterable[str]]) -> Dict[str, Any]:
    """Derives WalletV4R2 addresses, public key, and StateInit BOC from a 24-word mnemonic."""
    words, pub_key, _, si_cell, raw_addr, friendly_addr = _derive_v4r2_materials(mnemonic)
    return {
        "mnemonic": " ".join(words),
        "raw_address": raw_addr,
        "friendly_address": friendly_addr,
        "state_init_b64": base64.b64encode(si_cell.to_boc()).decode("ascii"),
        "public_key_hex": pub_key.hex(),
        "version": "v4r2",
    }


def generate_wallet_v4r2() -> Dict[str, Any]:
    """Generates a brand-new cryptographically random TON WalletV4R2 + 24-word seed."""
    if not HAS_TON_WALLET:
        raise RuntimeError("pytoniq is not installed. Run: .venv/bin/pip install -r requirements.txt")
    words = mnemonic_new(24)
    return derive_wallet_v4r2(words)


def _ton_proof_digest(
    raw_address: str,
    domain: str,
    timestamp: int,
    payload: str,
) -> bytes:
    """Computes the exact SHA-256 TonConnect 2.0 ton_proof digest."""
    if ":" not in raw_address:
        parsed = Address(raw_address)
        raw_address = parsed.to_str(is_user_friendly=False)
    wc_str, hex_hash = raw_address.split(":", 1)
    workchain_bytes = int(wc_str).to_bytes(4, "big", signed=True)
    addr_hash_bytes = bytes.fromhex(hex_hash)

    domain_bytes = domain.encode("utf-8")
    domain_len_bytes = len(domain_bytes).to_bytes(4, "little")
    ts_bytes = int(timestamp).to_bytes(8, "little")
    payload_bytes = str(payload).encode("utf-8")

    inner = (
        b"ton-proof-item-v2/"
        + workchain_bytes
        + addr_hash_bytes
        + domain_len_bytes
        + domain_bytes
        + ts_bytes
        + payload_bytes
    )
    full_msg = b"\xff\xff" + b"ton-connect" + hashlib.sha256(inner).digest()
    return hashlib.sha256(full_msg).digest()


def build_ton_proof(
    mnemonic: Union[str, Iterable[str]],
    payload: str,
    domain: str = "myageapp.xyz",
    timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Constructs and signs a TonConnect v2 payload for POST /api/wallet.
    """
    _, _, priv_key, si_cell, raw_addr, friendly_addr = _derive_v4r2_materials(mnemonic)
    ts = int(time.time()) if timestamp is None else int(timestamp)
    digest = _ton_proof_digest(raw_addr, domain, ts, payload)
    sig_bytes = sign_message(digest, priv_key)

    domain_len = len(domain.encode("utf-8"))
    return {
        "address": raw_addr,
        "friendly_address": friendly_addr,
        "stateInit": base64.b64encode(si_cell.to_boc()).decode("ascii"),
        "proof": {
            "timestamp": ts,
            "domain": {
                "lengthBytes": domain_len,
                "value": domain,
            },
            "signature": base64.b64encode(sig_bytes).decode("ascii"),
            "payload": payload,
        },
    }


def verify_ton_proof_locally(proof_body: Dict[str, Any]) -> bool:
    """
    Verifies a generated TonConnect v2 ton_proof payload locally against its
    serialized WalletV4R2 StateInit BOC and Ed25519 signature.
    """
    if not HAS_TON_WALLET:
        return False
    try:
        si_bytes = base64.b64decode(proof_body["stateInit"])
        si_cell = Cell.one_from_boc(si_bytes)
        si = StateInit.deserialize(si_cell.begin_parse())
        derived_addr = Address((0, si_cell.hash)).to_str(is_user_friendly=False)
        if derived_addr != proof_body["address"]:
            return False

        wallet_data = WalletV4Data.deserialize(si.data.begin_parse())
        proof = proof_body["proof"]
        domain = proof["domain"]["value"]
        if len(domain.encode("utf-8")) != proof["domain"]["lengthBytes"]:
            return False

        digest = _ton_proof_digest(
            proof_body["address"],
            domain,
            int(proof["timestamp"]),
            proof["payload"],
        )
        sig_bytes = base64.b64decode(proof["signature"])
        nacl.signing.VerifyKey(wallet_data.public_key).verify(digest, sig_bytes)
        return True
    except Exception:
        return False


def load_wallet_vault(vault_path: str = "sessions/wallets.json") -> Dict[str, Dict[str, Any]]:
    """Loads persisted wallet seed records from disk (gitignored 0600)."""
    if not os.path.exists(vault_path):
        return {}
    try:
        with open(vault_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_or_create_account_wallet(
    account_key: str,
    existing_cfg_wallet: Optional[Dict[str, Any]] = None,
    excluded_addresses: Optional[Set[str]] = None,
    vault_path: str = "sessions/wallets.json",
) -> Dict[str, Any]:
    """
    Returns an existing valid wallet from config/vault for account_key, or generates
    a fresh unique WalletV4R2 and persists its mnemonic atomically to vault_path BEFORE
    any network call happens.
    """
    vault = load_wallet_vault(vault_path)
    excluded = {a.strip().lower() for a in (excluded_addresses or set()) if a}

    # Check inline mnemonic first (if user manually provided one), then vault entry.
    for candidate in (existing_cfg_wallet, vault.get(str(account_key))):
        if isinstance(candidate, dict) and candidate.get("mnemonic"):
            derived = derive_wallet_v4r2(candidate["mnemonic"])
            if (
                str(account_key) not in vault
                or vault[str(account_key)].get("mnemonic") != derived["mnemonic"]
            ):
                vault[str(account_key)] = {
                    "friendly_address": derived["friendly_address"],
                    "raw_address": derived["raw_address"],
                    "version": derived["version"],
                    "mnemonic": derived["mnemonic"],
                }
                atomic_write_json(vault_path, vault)
            return derived

    # Also exclude addresses already stored in vault for other accounts.
    for other_key, other_val in vault.items():
        if other_key == str(account_key) or not isinstance(other_val, dict):
            continue
        for k in ("raw_address", "friendly_address", "address"):
            if other_val.get(k):
                excluded.add(str(other_val[k]).strip().lower())

    while True:
        fresh = generate_wallet_v4r2()
        if (
            fresh["raw_address"].lower() not in excluded
            and fresh["friendly_address"].lower() not in excluded
        ):
            break

    vault[str(account_key)] = {
        "friendly_address": fresh["friendly_address"],
        "raw_address": fresh["raw_address"],
        "version": fresh["version"],
        "mnemonic": fresh["mnemonic"],
    }
    atomic_write_json(vault_path, vault)
    return fresh


def short_wallet_address(addr: Optional[str]) -> str:
    """Formats a TON address cleanly for logs and Telegram Hub UI."""
    if not addr:
        return "Not connected"
    s = str(addr).strip()
    if len(s) <= 14:
        return s
    return f"{s[:6]}…{s[-4:]}"

