import asyncio
import random
from typing import Any, Dict, Optional
from core.client import MyAgeClient, MyAgeAPIError
from core.api import MyAgeAPI
from core.notifier import TelegramNotifier
from core.logger import log
from core.utils import normalize_proxy_url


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
    ):
        self.config = account_config
        self.full_config = full_config
        self.config_file = config_file
        self.name = account_config.get("name", "Account")
        self.notifier = notifier

        # Init settings
        self.settings = account_config.get("settings", {})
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
        self.boss_min_charges = self.settings.get("boss_min_charges", 10)
        self.auto_tower = self.settings.get("auto_tower", False)
        self.tower_stake = self.settings.get("tower_stake", 1000)
        self.tower_target_floor = self.settings.get("tower_target_floor", 1)
        self.tower_mode = self.settings.get("tower_mode", "normal")

        normalized_proxy = normalize_proxy_url(account_config.get("proxy"))
        init_data = account_config.get("init_data", "")
        self.client = MyAgeClient(
            init_data=init_data,
            platform=account_config.get("platform", "tdesktop"),
            proxy=normalized_proxy,
            user_agent=account_config.get("user_agent")
        )
        self.api = MyAgeAPI(self.client)

    @staticmethod
    def _format_wheel_reward(result: Dict[str, Any], fallback_state: Dict[str, Any]) -> str:
        slice_idx = result.get("slice")
        slices = result.get("slices") or fallback_state.get("slices", [])
        if isinstance(slice_idx, int) and 0 <= slice_idx < len(slices):
            sl = slices[slice_idx]
            return f"{sl.get('amount', '')} {sl.get('kind', 'points')}".strip()
        return f"slice #{slice_idx}"

    async def _claim_profile_daily_bonus(
        self,
        label: str,
        state: Optional[Dict[str, Any]],
        claim_fn,
        missing_hint: str,
    ) -> int:
        """Claims daily profile bonuses (Name Tag or Link-in-Bio) if eligible and not paid today."""
        if not state or state.get("daily", 0) <= 0:
            return 0
        if state.get("paidToday"):
            log.info(f"[{self.name}] {label} already paid today (Streak: {state.get('streak', 1)}d).")
            return 0

        try:
            res = await claim_fn()
            reward = res.get("reward", state.get("daily", 0))
            streak = res.get("streak", 1)
            log.info(f"[{self.name}] ✅ {label} claimed! -> +{reward:,} AGE (Streak: {streak}d)")
            return reward
        except MyAgeAPIError as e:
            if e.status_code == 400:
                log.info(f"[{self.name}] {label} skipped: {e} ({missing_hint})")
            else:
                log.warning(f"[{self.name}] {label} check failed: {e}")
            return 0

    async def ensure_valid_auth(self) -> bool:
        """Checks that init_data is present."""
        if not self.client.init_data:
            log.error(f"[{self.name}] No init_data configured. Add/update it via @looch11_bot or config.json.")
            return False
        return True

    @staticmethod
    def _estimate_vault_amount(session_resp: Dict[str, Any]) -> Optional[int]:
        """Estimates current Vault balance from session timing fields (None if unavailable)."""
        v = session_resp.get("vault") or {}
        server_now = session_resp.get("serverNow")
        started_at = v.get("startedAt")
        per_hour = v.get("perHour")
        if server_now is None or started_at is None or per_hour is None:
            return None
        try:
            full_at = v.get("fullAt")
            elapsed = max(0, int(server_now) - int(started_at))
            if full_at is not None:
                cap = max(0, int(full_at) - int(started_at))
                elapsed = min(elapsed, cap)
            return int(float(per_hour) * elapsed / 3_600_000)
        except (TypeError, ValueError):
            return None

    async def _run_daily(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        daily_state = session_resp.get("daily", {})
        if daily_state.get("ready"):
            log.info(f"[{self.name}] Claiming Daily streak reward...")
            try:
                daily_res = await self.api.claim_daily()
                stats["daily_reward"] = daily_res.get("reward", 0)
                stats["daily_claimed"] = True
                stats["streak_day"] = daily_res.get("day", stats["streak_day"])
                stats["streak"] = daily_res.get("streak", stats["streak"])
                log.info(f"[{self.name}] ✅ Daily claimed! Day {stats['streak_day']}/7 (Streak: {stats['streak']} days) -> +{stats['daily_reward']:,} AGE")
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Daily check-in failed: {e}")
        else:
            log.info(f"[{self.name}] Daily check-in already claimed for today.")

    async def _run_vault(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        est_amount = self._estimate_vault_amount(session_resp)
        if est_amount is not None and est_amount < 1:
            log.info(f"[{self.name}] 🏦 Vault empty (0 AGE accumulated yet). Skipping claim.")
            return
        try:
            v_res = await self.api.claim_vault()
            claimed_amt = v_res.get("amount", 0)
            stats["vault_claimed"] = claimed_amt
            log.info(f"[{self.name}] 🏦 Vault claimed! -> +{claimed_amt:,} AGE")
        except MyAgeAPIError as e:
            log.info(f"[{self.name}] Vault note: {e}")

    async def _run_spin_and_mystery(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        if self.auto_spin:
            spin_state = session_resp.get("spin", {})
            can_spin = spin_state.get("ready") or (spin_state.get("bonus", 0) > 0)
            while can_spin:
                log.info(f"[{self.name}] 🎰 Spinning wheel of fortune...")
                try:
                    s_res = await self.api.spin()
                    stats["spins_count"] += 1
                    win_desc = self._format_wheel_reward(s_res, spin_state)
                    log.info(f"[{self.name}] 🎰 Spin result: Won {win_desc}!")
                    bonus_left = s_res.get("bonus", 0)
                    can_spin = bonus_left > 0
                    await asyncio.sleep(random.uniform(2.5, 4.5))
                except MyAgeAPIError as e:
                    log.warning(f"[{self.name}] Spin ended: {e}")
                    break

        if self.auto_mystery:
            mystery_state = session_resp.get("mystery", {})
            if mystery_state.get("ready") or (mystery_state.get("bonus", 0) > 0):
                log.info(f"[{self.name}] 🎁 Opening mystery box...")
                try:
                    m_res = await self.api.mystery()
                    win_desc = self._format_wheel_reward(m_res, mystery_state)
                    log.info(f"[{self.name}] 🎁 Mystery reward: {win_desc}")
                    await asyncio.sleep(random.uniform(2.0, 3.5))
                except MyAgeAPIError as e:
                    log.debug(f"[{self.name}] Mystery box note: {e}")

    async def _run_hunt(self, session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        found = stats["hunt_found"]
        total = stats["hunt_total"]
        spots = session_resp.get("hunt", {}).get("spots", [])
        log.info(f"[{self.name}] ⏳ Hourglass Hunt Progress: {found}/{total} codes found.")
        if spots:
            log.info(f"[{self.name}] ⏳ Found {len(spots)} active hidden hourglasses today: {spots}")
            for spot in spots:
                try:
                    code_res = await self.api.find_hunt_code(spot)
                    code = code_res.get("code")
                    if code:
                        log.info(f"[{self.name}] Found secret code '{code}' at spot '{spot}'. Redeeming...")
                        await asyncio.sleep(random.uniform(1.2, 2.5))
                        await self.api.redeem_code(code)
                        stats["codes_redeemed"] += 1
                        stats["hunt_found"] += 1
                        log.info(f"[{self.name}] 🎉 Code redeemed successfully!")
                except MyAgeAPIError as e:
                    log.debug(f"[{self.name}] Hunt spot '{spot}' error: {e}")
                await asyncio.sleep(random.uniform(1.5, 3.5))
        elif found >= total:
            log.info(f"[{self.name}] 🏆 All {total}/{total} secret codes have been collected! Secret gifts unlocked.")
        else:
            log.info(f"[{self.name}] No new hourglasses hidden right now. Next batch will appear tomorrow.")

    async def _run_boss(self, _session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            boss_data = await self.api.get_boss()
            boss = boss_data.get("boss")
            if not boss or boss.get("status") != "live":
                stats["boss_status"] = "Event Ended"
                title = (boss and boss.get("title")) or "Previous Boss"
                log.info(f"[{self.name}] ⚔️ Boss Status: No live boss fight right now ({title} is defeated / event ended).")
            else:
                stats["boss_status"] = "Live"
                me_boss = boss.get("me", {})
                charges = me_boss.get("charges", 0) + me_boss.get("bonus", 0)
                log.info(f"[{self.name}] ⚔️ Boss Status: {charges} charges available (Threshold: {self.boss_min_charges})")
                if charges >= self.boss_min_charges:
                    while charges > 0:
                        batch = min(10, charges)
                        log.info(f"[{self.name}] Attacking boss with batch of {batch} hits...")
                        await self.api.attack_boss(batch)
                        stats["boss_hits"] += batch
                        charges -= batch
                        await asyncio.sleep(random.uniform(1.5, 2.8))
                    log.info(f"[{self.name}] Completed boss raid attacks! Total hits: {stats['boss_hits']}")
        except MyAgeAPIError as e:
            log.warning(f"[{self.name}] Boss attack note: {e}")

    async def _run_tasks(self, _session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            tasks_data = await self.api.get_tasks()
            tasks_list = tasks_data.get("tasks", [])
            claimable = [t for t in tasks_list if not t.get("claimed") and not t.get("done") and t.get("kind") not in ("upload", "kyc")]
            if claimable:
                log.info(f"[{self.name}] Found {len(claimable)} claimable quests...")
                for task in claimable:
                    t_id = task.get("id")
                    t_title = task.get("title", t_id)
                    t_kind = task.get("kind")
                    req_presses = task.get("pressesRequired", 1) or 1
                    done_presses = task.get("presses", 0) or 0
                    needed_presses = max(1, req_presses - done_presses)

                    try:
                        if t_kind == "channel" and task.get("url"):
                            log.info(f"[{self.name}] Attempting channel task '{t_title}' ({task.get('url')})...")
                        elif t_kind in ("offer", "game"):
                            log.info(f"[{self.name}] Activating game quest: {t_title}...")
                            await self.api.claim_task(t_id, action="play")
                            await asyncio.sleep(random.uniform(2.0, 3.8))
                        elif t_kind == "drama":
                            log.info(f"[{self.name}] Watching drama quest: {t_title}...")
                            await self.api.claim_task(t_id, action="watch")
                            await asyncio.sleep(random.uniform(2.0, 3.8))

                        completed = False
                        for p in range(needed_presses):
                            current_step = done_presses + p + 1
                            if req_presses > 1:
                                log.info(f"[{self.name}] Task '{t_title}': sending click {current_step}/{req_presses}...")
                            else:
                                log.info(f"[{self.name}] Attempting task: {t_title}...")

                            t_res = await self.api.claim_task(t_id)
                            task_obj = t_res.get("task", {})
                            if task_obj.get("done") or t_res.get("reward") or t_res.get("ok"):
                                stats["tasks_done"] += 1
                                completed = True
                                log.info(f"[{self.name}] ✅ Task completed: {t_title}")
                                break
                            await asyncio.sleep(random.uniform(1.5, 3.2))

                        if not completed:
                            log.warning(f"[{self.name}] Task '{t_title}' not yet verified/completed by server.")
                    except MyAgeAPIError as e:
                        log.warning(f"[{self.name}] Task '{t_title}' note: {e}")
                    await asyncio.sleep(random.uniform(2.0, 4.5))
        except MyAgeAPIError as e:
            log.warning(f"[{self.name}] Error loading tasks: {e}")

    async def _run_achievements(self, _session_resp: Dict[str, Any], stats: Dict[str, Any]) -> None:
        try:
            ach_data = await self.api.get_achievements()
            ach_list = ach_data.get("list", [])
            ready_ach = [a for a in ach_list if (a.get("done") or a.get("ready")) and not a.get("claimed")]
            if ready_ach:
                log.info(f"[{self.name}] Found {len(ready_ach)} achievements ready to claim!")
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
            votes_data = await self.api.get_votes()
            open_votes = votes_data.get("votes", [])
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
            tag_state = session_resp.get("tag")
            tag_emoji = (tag_state or {}).get("emoji") or "⏳MY AGE APP"
            await self._claim_profile_daily_bonus(
                label=f"Name Tag ({tag_emoji})",
                state=tag_state,
                claim_fn=self.api.check_tag,
                missing_hint=f"Put '{tag_emoji}' in your Telegram display name",
            )
            await asyncio.sleep(random.uniform(1.2, 2.5))

        if self.auto_bio:
            await self._claim_profile_daily_bonus(
                label="Link in Bio",
                state=session_resp.get("bio"),
                claim_fn=self.api.check_bio,
                missing_hint="Put your My Age referral link in your Telegram bio",
            )
            await asyncio.sleep(random.uniform(1.2, 2.5))

        if self.auto_story:
            story_state = session_resp.get("story") or {}
            if not story_state.get("done") and story_state.get("reward", 0) > 0:
                try:
                    await self.api.claim_story("story")
                    log.info(f"[{self.name}] 📸 Story share reward claimed!")
                except Exception:
                    pass
            x_state = session_resp.get("xShare") or {}
            if x_state and not x_state.get("done"):
                try:
                    x_res = await self.api.claim_story("x")
                    if x_res.get("reward", 0) > 0:
                        log.info(f"[{self.name}] 𝕏 X share reward claimed -> +{x_res.get('reward'):,} AGE!")
                except Exception:
                    pass

    async def run_cycle(self) -> Dict[str, Any]:
        """
        Executes a complete routine cycle for this account with randomized task ordering.
        """
        log.info(f"[{self.name}] Starting routine cycle...")

        if not await self.ensure_valid_auth():
            return {"success": False, "error": "No valid authentication"}

        try:
            session_resp = await self.api.get_session()
        except MyAgeAPIError as e:
            if e.status_code == 401:
                log.error(
                    f"[{self.name}] Session expired (~24h TTL). Paste fresh initData via 'Add / Update Account' in Telegram."
                )
            else:
                log.error(f"[{self.name}] Error loading session: {e}")
            return {"success": False, "error": str(e)}

        user = session_resp.get("user", {})
        initial_points = user.get("points", 0)
        gram_balance = user.get("gram", 0)
        user_id = user.get("id", "Unknown")
        user_name = user.get("name", "Unknown")

        log.info(f"[{self.name}] Logged in as: {user_name} (ID: {user_id}) | Balance: {initial_points:,} AGE | {gram_balance} GRAM")

        daily_state = session_resp.get("daily", {})
        hunt_state = session_resp.get("hunt", {})
        stats = {
            "daily_reward": 0,
            "daily_claimed": not daily_state.get("ready", True),
            "streak_day": daily_state.get("day", 1),
            "streak": daily_state.get("streak", 1),
            "vault_claimed": 0,
            "spins_count": 0,
            "boss_hits": 0,
            "boss_status": "Unknown",
            "hunt_found": hunt_state.get("found", 0),
            "hunt_total": hunt_state.get("total", 10),
            "tasks_done": 0,
            "codes_redeemed": 0,
            "achievements_claimed": 0,
        }

        # 1. Welcome Bonus Check (one-time onboarding)
        welcome = session_resp.get("welcome")
        if welcome and not welcome.get("claimed"):
            try:
                w_resp = await self.api.claim_welcome()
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

        random.shuffle(routine_steps)
        for step in routine_steps:
            await step(session_resp, stats)
            await asyncio.sleep(random.uniform(1.5, 4.0))

        # 3. Time Tower Game (Optional)
        if self.auto_tower:
            try:
                tw = await self.api.get_tower()
                pause = tw.get("pause", {})
                if pause.get("leftMs", 0) > 0:
                    log.info(f"[{self.name}] 🏰 Time Tower in cooldown ({pause.get('leftMs', 0)/1000:.0f}s left). Skipping.")
                else:
                    run = tw.get("run")
                    if not run:
                        if initial_points < self.tower_stake:
                            log.info(f"[{self.name}] 🏰 Skipping Time Tower: balance ({initial_points:,} AGE) below stake ({self.tower_stake:,} AGE).")
                        else:
                            log.info(f"[{self.name}] 🏰 Starting Time Tower (Stake: {self.tower_stake:,} AGE, Mode: {self.tower_mode})...")
                            start_res = await self.api.start_tower(mode=self.tower_mode, stake=self.tower_stake)
                            run = start_res.get("run")

                    max_steps = 25
                    steps = 0
                    while run and run.get("status") == "open" and steps < max_steps:
                        steps += 1
                        current_floor = run.get("floor", 0)
                        if current_floor >= self.tower_target_floor:
                            log.info(f"[{self.name}] 💰 Target floor {current_floor} reached! Cashing out winnings...")
                            cash_res = await self.api.cash_tower(run.get("id"))
                            payout = cash_res.get("run", {}).get("payout", 0)
                            log.info(f"[{self.name}] ✅ Tower climb cashed out! Payout: {payout:,} AGE")
                            break

                        max_slot = 1 if self.tower_mode == "risky" else 2
                        chosen_slot = random.randint(0, max_slot)
                        log.info(f"[{self.name}] Climbing floor {current_floor + 1}: picking glass {chosen_slot}...")
                        await asyncio.sleep(random.uniform(1.5, 3.0))
                        pick_res = await self.api.pick_tower(run.get("id"), current_floor, chosen_slot)
                        run = pick_res.get("run")

                        if run and run.get("status") == "lost":
                            log.warning(f"[{self.name}] ❌ Glass cracked on floor {current_floor + 1}. Stake burned (-{self.tower_stake:,} AGE).")
                            break
                        elif run and run.get("status") == "top":
                            log.info(f"[{self.name}] 🏆 Reached top of the tower! Payout: {run.get('payout', 0):,} AGE")
                            break
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Time Tower error: {e}")

        # Final state refresh
        try:
            final_session = await self.api.get_session()
            final_user = final_session.get("user", {})
            current_points = final_user.get("points", initial_points)
        except Exception:
            current_points = initial_points

        diff = current_points - initial_points
        log.info(f"[{self.name}] Cycle finished! Final points: {current_points:,} AGE (Gained: +{diff:,} AGE)")

        # Send Telegram Summary if notifier is configured
        if self.notifier and self.notifier.enabled:
            await self.notifier.send_daily_summary(
                account_name=self.name,
                initial_points=initial_points,
                current_points=current_points,
                daily_reward=stats["daily_reward"],
                vault_claimed=stats["vault_claimed"],
                spins_count=stats["spins_count"],
                boss_hits=stats["boss_hits"],
                tasks_done=stats["tasks_done"],
                codes_redeemed=stats["codes_redeemed"]
            )

        return {"success": True, "stats": stats, "final_points": current_points}

    async def close(self):
        await self.client.close()

