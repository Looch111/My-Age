import asyncio
import json
import os
import random
from typing import Any, Dict, Optional
from core.client import MyAgeClient, MyAgeAPIError
from core.api import MyAgeAPI
from core.auth import TelethonAuth, resolve_telethon_app_creds
from core.notifier import TelegramNotifier
from core.logger import log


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
        self.boss_min_charges = self.settings.get("boss_min_charges", 10)
        self.auto_tower = self.settings.get("auto_tower", False)
        self.tower_stake = self.settings.get("tower_stake", 1000)
        self.tower_target_floor = self.settings.get("tower_target_floor", 1)
        self.tower_mode = self.settings.get("tower_mode", "normal")

        # Telethon setup: account overrides global config["telethon"]
        cfg_for_lookup = full_config
        if cfg_for_lookup is None and os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    cfg_for_lookup = json.load(f)
            except Exception:
                cfg_for_lookup = {}

        telethon_cfg = account_config.get("telethon") or {}
        api_id, api_hash = resolve_telethon_app_creds(cfg_for_lookup or {}, account_config)
        self.telethon = TelethonAuth(
            api_id=api_id,
            api_hash=api_hash,
            session_str=telethon_cfg.get("session_str"),
            session_file=telethon_cfg.get("session_file"),
            phone=telethon_cfg.get("phone"),
            proxy=account_config.get("proxy"),
        )

        init_data = account_config.get("init_data", "")
        self.client = MyAgeClient(
            init_data=init_data,
            platform=account_config.get("platform", "tdesktop"),
            proxy=account_config.get("proxy"),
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

    def _persist_refreshed_init_data(self, fresh_data: str):
        """Saves refreshed init_data back to config.json so it persists across restarts."""
        self.config["init_data"] = fresh_data
        if not os.path.exists(self.config_file):
            return
        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            acc_session = (self.config.get("telethon") or {}).get("session_str")
            updated = False
            for acc in cfg.get("accounts", []):
                same_session = acc_session and (acc.get("telethon") or {}).get("session_str") == acc_session
                if same_session or acc.get("name") == self.name:
                    acc["init_data"] = fresh_data
                    updated = True
                    break
            if updated:
                with open(self.config_file, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2)
        except Exception as e:
            log.debug(f"[{self.name}] Could not persist refreshed init_data: {e}")

    async def ensure_valid_auth(self) -> bool:
        """
        Refreshes initData via Telethon if expired or missing, or validates existing initData.
        """
        if not self.client.init_data and self.telethon.is_configured:
            fresh_data = await self.telethon.get_fresh_init_data()
            if fresh_data:
                self.client.update_init_data(fresh_data)
                self._persist_refreshed_init_data(fresh_data)
                return True
            else:
                log.error(f"[{self.name}] Failed to obtain fresh initData via Telethon.")
                return False

        if not self.client.init_data:
            log.error(f"[{self.name}] No init_data provided and Telethon not configured. Please add init_data or link Telethon.")
            return False

        return True

    async def run_cycle(self) -> Dict[str, Any]:
        """
        Executes a complete routine cycle for this account.
        """
        log.info(f"[{self.name}] Starting routine cycle...")

        if not await self.ensure_valid_auth():
            return {"success": False, "error": "No valid authentication"}

        # Attempt session retrieval, auto-refresh with Telethon if 401
        try:
            session_resp = await self.api.get_session()
        except MyAgeAPIError as e:
            if e.status_code == 401 and self.telethon.is_configured:
                log.warning(f"[{self.name}] Session expired. Attempting automatic Telethon refresh...")
                fresh_data = await self.telethon.get_fresh_init_data()
                if fresh_data:
                    self.client.update_init_data(fresh_data)
                    self._persist_refreshed_init_data(fresh_data)
                    session_resp = await self.api.get_session()
                else:
                    log.error(f"[{self.name}] Telethon token refresh failed.")
                    return {"success": False, "error": "Session expired"}
            else:
                log.error(f"[{self.name}] Error loading session: {e}")
                return {"success": False, "error": str(e)}

        user = session_resp.get("user", {})
        initial_points = user.get("points", 0)
        gram_balance = user.get("gram", 0)
        user_id = user.get("id", "Unknown")
        user_name = user.get("name", "Unknown")

        log.info(f"[{self.name}] Logged in as: {user_name} (ID: {user_id}) | Balance: {initial_points:,} AGE | {gram_balance} GRAM")

        # Stats tracking
        stats = {
            "daily_reward": 0,
            "daily_claimed": False,
            "streak_day": 1,
            "streak": 1,
            "vault_claimed": 0,
            "spins_count": 0,
            "boss_hits": 0,
            "boss_status": "Unknown",
            "hunt_found": 0,
            "hunt_total": 10,
            "tasks_done": 0,
            "codes_redeemed": 0,
            "achievements_claimed": 0,
        }

        # 1. Welcome Bonus Check
        welcome = session_resp.get("welcome")
        if welcome and not welcome.get("claimed"):
            try:
                w_resp = await self.api.claim_welcome()
                if w_resp.get("welcome"):
                    log.info(f"[{self.name}] 🎉 Welcome bonus claimed!")
            except Exception as e:
                log.debug(f"[{self.name}] Welcome claim note: {e}")

        # 2. Daily Streak Check-in
        daily_state = session_resp.get("daily", {})
        stats["streak_day"] = daily_state.get("day", 1)
        stats["streak"] = daily_state.get("streak", 1)
        stats["daily_claimed"] = not daily_state.get("ready", True)
        if self.auto_daily:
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
                await asyncio.sleep(random.uniform(1.0, 2.0))
            else:
                log.info(f"[{self.name}] Daily check-in already claimed for today.")

        # 3. Vault (Passive Drip)
        if self.auto_vault:
            try:
                v_res = await self.api.claim_vault()
                claimed_amt = v_res.get("amount", 0)
                stats["vault_claimed"] = claimed_amt
                log.info(f"[{self.name}] 🏦 Vault claimed! -> +{claimed_amt:,} AGE")
            except MyAgeAPIError as e:
                log.info(f"[{self.name}] Vault note: {e}")
            await asyncio.sleep(random.uniform(1.0, 2.0))

        # 4. Spins (Wheel of Fortune)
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
                    
                    # Check if more bonus spins remain
                    bonus_left = s_res.get("bonus", 0)
                    can_spin = bonus_left > 0
                    await asyncio.sleep(random.uniform(2.5, 4.0))
                except MyAgeAPIError as e:
                    log.warning(f"[{self.name}] Spin ended: {e}")
                    break

        # 5. Mystery Box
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

        # 6. Hourglass Hunt Auto-Collector
        hunt_state = session_resp.get("hunt", {})
        stats["hunt_found"] = hunt_state.get("found", 0)
        stats["hunt_total"] = hunt_state.get("total", 10)
        if self.auto_hunt:
            found = stats["hunt_found"]
            total = stats["hunt_total"]
            spots = hunt_state.get("spots", [])
            log.info(f"[{self.name}] ⏳ Hourglass Hunt Progress: {found}/{total} codes found.")

            if spots:
                log.info(f"[{self.name}] ⏳ Found {len(spots)} active hidden hourglasses today: {spots}")
                for spot in spots:
                    try:
                        code_res = await self.api.find_hunt_code(spot)
                        code = code_res.get("code")
                        if code:
                            log.info(f"[{self.name}] Found secret code '{code}' at spot '{spot}'. Redeeming...")
                            await asyncio.sleep(random.uniform(1.0, 2.0))
                            await self.api.redeem_code(code)
                            stats["codes_redeemed"] += 1
                            stats["hunt_found"] += 1
                            log.info(f"[{self.name}] 🎉 Code redeemed successfully!")
                    except MyAgeAPIError as e:
                        log.debug(f"[{self.name}] Hunt spot '{spot}' error: {e}")
                    await asyncio.sleep(random.uniform(1.5, 3.0))
            elif found >= total:
                log.info(f"[{self.name}] 🏆 All {total}/{total} secret codes have been collected! Secret gifts unlocked.")
            else:
                log.info(f"[{self.name}] No new hourglasses hidden right now. Next batch will appear tomorrow.")

        # 7. Boss Raid Attack
        if self.auto_boss:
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
                            await asyncio.sleep(random.uniform(1.5, 2.5))
                        log.info(f"[{self.name}] Completed boss raid attacks! Total hits: {stats['boss_hits']}")
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Boss attack note: {e}")

        # 8. Tasks & Quests Auto-Claim
        if self.auto_tasks:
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
                            # 0. Auto-join Telegram channel if Telethon is configured
                            if t_kind == "channel" and task.get("url") and self.telethon.is_configured:
                                await self.telethon.join_channel(task.get("url"))
                                await asyncio.sleep(random.uniform(2.5, 4.0))

                            # 1. Partner game or offer task
                            elif t_kind in ("offer", "game"):
                                log.info(f"[{self.name}] Activating game quest: {t_title}...")
                                await self.api.claim_task(t_id, action="play")
                                await asyncio.sleep(random.uniform(2.0, 3.5))

                            # 2. Drama watch task
                            elif t_kind == "drama":
                                log.info(f"[{self.name}] Watching drama quest: {t_title}...")
                                await self.api.claim_task(t_id, action="watch")
                                await asyncio.sleep(random.uniform(2.0, 3.5))

                            # 3. Handle required claim clicks / presses
                            for p in range(needed_presses):
                                current_step = done_presses + p + 1
                                if req_presses > 1:
                                    log.info(f"[{self.name}] Task '{t_title}': sending click {current_step}/{req_presses}...")
                                else:
                                    log.info(f"[{self.name}] Attempting task: {t_title}...")

                                t_res = await self.api.claim_task(t_id)
                                task_obj = t_res.get("task", {})
                                if task_obj.get("done") or t_res.get("reward") or p == needed_presses - 1:
                                    stats["tasks_done"] += 1
                                    log.info(f"[{self.name}] ✅ Task completed: {t_title}")
                                    break
                                await asyncio.sleep(random.uniform(1.5, 3.0))

                        except MyAgeAPIError as e:
                            log.debug(f"[{self.name}] Task '{t_title}' note: {e}")
                        await asyncio.sleep(random.uniform(2.0, 4.0))
            except MyAgeAPIError as e:
                log.warning(f"[{self.name}] Error loading tasks: {e}")

        # 9. Achievements
        if self.auto_achievements:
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
                        await asyncio.sleep(random.uniform(1.2, 2.5))
            except MyAgeAPIError as e:
                log.debug(f"[{self.name}] Achievements note: {e}")

        # 10. Community DAO Votes
        if self.auto_votes:
            try:
                votes_data = await self.api.get_votes()
                open_votes = votes_data.get("votes", [])
                for v in open_votes:
                    if not v.get("voted") and v.get("status") == "open":
                        v_id = v.get("id")
                        try:
                            await self.api.cast_vote(v_id, option=0)
                            log.info(f"[{self.name}] 🗳️ Voted on ballot: {v_id}")
                        except MyAgeAPIError as e:
                            log.debug(f"[{self.name}] Vote '{v_id}' note: {e}")
                        await asyncio.sleep(random.uniform(1.0, 2.0))
            except MyAgeAPIError as e:
                log.debug(f"[{self.name}] Votes note: {e}")

        # 11. Social / Story Bonus
        if self.auto_story:
            try:
                await self.api.claim_story("story")
            except Exception:
                pass

        # 12. Time Tower Game (Optional)
        if self.auto_tower:
            try:
                tw = await self.api.get_tower()
                pause = tw.get("pause", {})
                if pause.get("leftMs", 0) > 0:
                    log.info(f"[{self.name}] 🏰 Time Tower in cooldown ({pause.get('leftMs', 0)/1000:.0f}s left). Skipping.")
                else:
                    run = tw.get("run")
                    if not run:
                        log.info(f"[{self.name}] 🏰 Starting Time Tower (Stake: {self.tower_stake:,} AGE, Mode: {self.tower_mode})...")
                        start_res = await self.api.start_tower(mode=self.tower_mode, stake=self.tower_stake)
                        run = start_res.get("run")

                    while run and run.get("status") == "open":
                        current_floor = run.get("floor", 0)
                        if current_floor >= self.tower_target_floor:
                            log.info(f"[{self.name}] 💰 Target floor {current_floor} reached! Cashed out winnings...")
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

