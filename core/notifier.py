import html
import httpx
from typing import Optional
from core.logger import log


class TelegramNotifier:
    """
    Sends urgent one-off Telegram alerts (e.g. manual auth/re-login failures) via Bot API.
    Routine account summaries and status live inside the single TelegramHub dashboard bubble.
    """
    def __init__(self, bot_token: Optional[str] = None, chat_id: Optional[str] = None):
        self.bot_token = bot_token.strip() if bot_token else None
        self.chat_id = chat_id.strip() if chat_id else None
        self.enabled = bool(self.bot_token and self.chat_id)

    async def send_message(self, text: str, parse_mode: str = "HTML") -> bool:
        if not self.enabled:
            return False

        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    return True
                else:
                    log.warning(f"Telegram notify failed: {resp.status_code} - {resp.text}")
                    return False
        except Exception as e:
            log.warning(f"Error sending Telegram notification: {e}")
            return False

    async def send_daily_summary(
        self,
        account_name: str,
        initial_points: int,
        current_points: int,
        daily_reward: int,
        vault_claimed: int,
        spins_count: int,
        boss_hits: int,
        tasks_done: int,
        codes_redeemed: int
    ):
        diff = current_points - initial_points
        safe_name = html.escape(str(account_name))
        msg = (
            f"🚀 <b>My Age Daily Report — {safe_name}</b>\n\n"
            f"💰 <b>Total Balance:</b> <code>{current_points:,}</code> AGE (+{diff:,})\n"
            f"📅 <b>Daily Check-in:</b> {'+' + str(daily_reward) if daily_reward else 'Already claimed'}\n"
            f"🏦 <b>Vault Drip Claimed:</b> <code>+{vault_claimed:,}</code> AGE\n"
            f"🎰 <b>Spins Completed:</b> <code>{spins_count}</code> spins\n"
            f"⚔️ <b>Boss Attacks:</b> <code>{boss_hits}</code> hits\n"
            f"🎯 <b>Tasks Claimed:</b> <code>{tasks_done}</code> tasks\n"
            f"⏳ <b>Hourglass Codes:</b> <code>{codes_redeemed}</code> redeemed\n\n"
            f"🤖 <i>Status: Running automated cycles smoothly</i>"
        )
        await self.send_message(msg)

