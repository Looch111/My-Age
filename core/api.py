from typing import Any, Dict, Optional
from core.client import MyAgeClient


class MyAgeAPI:
    """
    High-level API client implementing all actions in the My Age Telegram Mini App.
    """
    def __init__(self, client: MyAgeClient):
        self.client = client

    # ───────────── 1. Core Profile & Session ─────────────

    async def get_session(self) -> Dict[str, Any]:
        """
        POST /api/session
        Returns full state: user balances, streak, vault, spin, mystery, hunt, boss, etc.
        """
        return await self.client.request("POST", "session", body={})

    async def claim_welcome(self) -> Dict[str, Any]:
        """
        POST /api/welcome
        Claims onboarding/welcome bonus if eligible.
        """
        return await self.client.request("POST", "welcome", body={})

    async def get_eligibility(self, quiet: bool = False) -> Dict[str, Any]:
        """
        GET /api/eligibility (or GET /api/eligibility?q=1 when quiet=True)
        Returns live $AGE airdrop eligibility status and requirement counters.
        """
        endpoint = "eligibility?q=1" if quiet else "eligibility"
        return await self.client.request("GET", endpoint)

    async def get_wallet_payload(self) -> Dict[str, Any]:
        """
        GET /api/wallet
        Fetches a fresh TonConnect ton_proof challenge payload.
        """
        return await self.client.request("GET", "wallet")

    async def connect_wallet(
        self, address: str, state_init: str, proof: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        POST /api/wallet
        Verifies TonConnect ton_proof and binds the TON wallet address to this account.
        """
        return await self.client.request(
            "POST",
            "wallet",
            body={"address": address, "stateInit": state_init, "proof": proof},
        )

    # ───────────── 2. Daily Streak & Check-in ─────────────

    async def claim_daily(self) -> Dict[str, Any]:
        """
        POST /api/daily
        Claims 24-hour streak check-in reward.
        """
        return await self.client.request("POST", "daily", body={})

    # ───────────── 3. Vault (Passive Drip) ─────────────

    async def claim_vault(self) -> Dict[str, Any]:
        """
        POST /api/vault
        Claims accumulated passive AGE tokens from the vault drip.
        """
        return await self.client.request("POST", "vault", body={})

    # ───────────── 4. Spins & Mystery Box ─────────────

    async def spin(self) -> Dict[str, Any]:
        """
        POST /api/spin
        Spins the wheel for AGE, GRAM, or Whitelist Pass.
        """
        return await self.client.request("POST", "spin", body={})

    async def mystery(self) -> Dict[str, Any]:
        """
        POST /api/mystery
        Spins the mystery box / wheel.
        """
        return await self.client.request("POST", "mystery", body={})

    # ───────────── 5. Hourglass Hunt & Codes ─────────────

    async def find_hunt_code(self, spot: str) -> Dict[str, Any]:
        """
        POST /api/code with {"spot": spot}
        Gets the secret code found at an hourglass spot.
        """
        return await self.client.request("POST", "code", body={"spot": spot})

    async def redeem_code(self, code: str) -> Dict[str, Any]:
        """
        POST /api/code with {"code": code}
        Redeems a code for bonus AGE tokens and gifts.
        """
        return await self.client.request("POST", "code", body={"code": code})

    async def open_chest(self, chest_num: int) -> Dict[str, Any]:
        """
        POST /api/chests with {"chest": 1|2|3}
        Opens one of the three hunt-completion reward chests (1=AGE, 2=Secret, 3=Gold).
        """
        return await self.client.request("POST", "chests", body={"chest": int(chest_num)})

    # ───────────── 6. Boss Raid Battle ─────────────

    async def get_boss(self) -> Dict[str, Any]:
        """
        GET /api/boss
        Returns current boss HP, phase, charges available, and recharge countdowns.
        """
        return await self.client.request("GET", "boss")

    async def attack_boss(self, hits: int) -> Dict[str, Any]:
        """
        POST /api/boss with {"hits": hits}
        Batches up to 10 hits per request.
        """
        return await self.client.request("POST", "boss", body={"hits": hits})

    # ───────────── 7. Tasks & Quests ─────────────

    async def get_tasks(self) -> Dict[str, Any]:
        """
        GET /api/tasks
        Returns all active tasks, their states, and requirements.
        """
        return await self.client.request("GET", "tasks")

    async def claim_task(self, task_id: str, action: Optional[str] = None) -> Dict[str, Any]:
        """
        POST /api/tasks with {"taskId": id, ["action": "watch"|"play"]}
        Claims or advances a task.
        """
        body = {"taskId": task_id}
        if action:
            body["action"] = action
        return await self.client.request("POST", "tasks", body=body)

    # ───────────── 8. Achievements ─────────────

    async def get_achievements(self) -> Dict[str, Any]:
        """
        GET /api/achievements
        Returns achievements list.
        """
        return await self.client.request("GET", "achievements")

    async def claim_achievement(self, key: str) -> Dict[str, Any]:
        """
        POST /api/achievements with {"key": key}
        Claims achievement points.
        """
        return await self.client.request("POST", "achievements", body={"key": key})

    # ───────────── 9. Community Voting ─────────────

    async def get_votes(self) -> Dict[str, Any]:
        """
        GET /api/votes
        Returns open community polls and ballots.
        """
        return await self.client.request("GET", "votes")

    async def cast_vote(self, vote_id: str, option: int = 0) -> Dict[str, Any]:
        """
        POST /api/votes with {"id": vote_id, "option": option}
        Casts a vote on an active ballot.
        """
        return await self.client.request("POST", "votes", body={"id": vote_id, "option": option})

    # ───────────── 10. Social & Verification ─────────────

    async def claim_story(self, target: str = "story") -> Dict[str, Any]:
        """
        POST /api/story with {"to": "story" | "x"}
        Claims story or X share reward.
        """
        return await self.client.request("POST", "story", body={"to": target})

    async def check_tag(self) -> Dict[str, Any]:
        """
        POST /api/tag
        Verifies $AGE tag in Telegram name.
        """
        return await self.client.request("POST", "tag", body={})

    async def check_bio(self) -> Dict[str, Any]:
        """
        POST /api/bio
        Verifies referral link in Telegram bio.
        """
        return await self.client.request("POST", "bio", body={})

    # ───────────── 11. Time Tower Mini-Game ─────────────

    async def get_tower(self) -> Dict[str, Any]:
        """
        GET /api/tower
        Returns current tower status, available stakes, active run, and cooldowns.
        """
        return await self.client.request("GET", "tower")

    async def start_tower(self, mode: str = "normal", stake: int = 1000) -> Dict[str, Any]:
        """
        POST /api/tower with {"op": "start", "mode": mode, "stake": stake}
        Starts a new tower climb.
        """
        return await self.client.request("POST", "tower", body={"op": "start", "mode": mode, "stake": stake})

    async def pick_tower(self, run_id: str, floor: int, slot: int) -> Dict[str, Any]:
        """
        POST /api/tower with {"op": "pick", "id": run_id, "floor": floor, "slot": slot}
        Picks an hourglass slot on the given floor.
        """
        return await self.client.request("POST", "tower", body={"op": "pick", "id": run_id, "floor": floor, "slot": slot})

    async def cash_tower(self, run_id: str) -> Dict[str, Any]:
        """
        POST /api/tower with {"op": "cash", "id": run_id}
        Cashes out winnings from the current climb.
        """
        return await self.client.request("POST", "tower", body={"op": "cash", "id": run_id})


