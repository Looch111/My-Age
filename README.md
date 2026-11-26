# 🚀 My Age Telegram Mini App Automation Tool

A lightweight, high-performance, asynchronous automation bot designed for 24/7 hosting on a Linux VPS, Docker container, or local machine to automate all daily tasks and rewards for **My Age** (`myageapp.xyz`).

---

## ✨ Features & Automated Routines

The bot automates every daily interaction available in the My Age Telegram Mini App:

1. 📅 **Daily Streak Check-in:** Automatically claims Day 1–7 streak rewards every 24 hours.
2. 🏦 **Vault Passive Drip:** Periodically claims accumulated passive AGE tokens so your vault never caps out.
3. 🎰 **Wheel of Fortune (Spins):** Automatically spins free and bonus spins (for AGE, $GRAM, or Whitelist Pass).
4. 🎁 **Mystery Box:** Automatically opens available mystery boxes and prize wheels.
5. ⏳ **Secret Hourglass Hunt Auto-Collector:** Inspects hidden hourglass locations (`S.hunt.spots`), fetches secret drop codes directly from the server, and redeems them instantly.
6. ⚔️ **Boss Raid Auto-Battle:** Monitors energy charges (which refill every 5 minutes) and launches batch attacks (10 hits per call) to farm boss damage without wasting energy.
7. 🎯 **Tasks & Quests:** Automatically identifies claimable partner channels, website visits, and click quests, claiming points with human-like delays.
8. 🏆 **Achievements Auto-Claim:** Detects completed milestones and claims the rewards.
9. 🗳️ **DAO Community Polls:** Automatically casts votes on active community ballots.
10. 📱 **Telegram Notifications:** Sends rich daily reports directly to your personal Telegram with points earned, balance, and activity summary.
11. 🛡️ **Anti-Ban Protections:** Randomized jitter delays, realistic headers, HTTP/2 support, and HTTP/SOCKS5 proxy support.

---

## 📁 Project Structure

```text
My_Age/
├── core/
│   ├── api.py           # Typed wrapper for all My Age API endpoints
│   ├── auth.py          # Telethon auto-login & initData extractor
│   ├── client.py        # HTTP client with retries, jitter, and idempotency
│   ├── logger.py        # Rich terminal & file logging
│   └── notifier.py      # Telegram Bot notifications
├── bot.py               # Account worker & task orchestrator
├── main.py              # CLI entry point (single-run & 24/7 daemon)
├── config.json          # Main configuration file
├── config.example.json  # Configuration template
├── Dockerfile           # Docker container build definition
├── docker-compose.yml   # 1-click Docker orchestration
├── myage.service        # Systemd service unit file for Linux VPS
└── requirements.txt     # Python dependencies
```

---

## ⚡ Quickstart

### 1. Install Requirements
```bash
python3 -m pip install -r requirements.txt
```

### 2. Configure `config.json`
Copy `config.example.json` to `config.json` (if not already done) and open it:
```bash
cp config.example.json config.json
nano config.json
```

---

## 🔑 How to Get Your `init_data` (30 Seconds)

### Method 1: Web Browser / Telegram Web (Easiest)
1. Open [Telegram Web](https://web.telegram.org/) (either WebK or WebA) in your browser (Chrome, Brave, Edge, Firefox).
2. Open the **@MyAgeApp** bot and launch the Mini App.
3. Press **F12** on your keyboard (or right-click anywhere and select **Inspect**) to open Developer Tools.
4. Go to the **Network** tab and type `api` in the filter box.
5. In the Mini App, tap any button (like Home, Vault, or Tasks).
6. Click on any network request (e.g., `session`, `daily`, or `vault`).
7. In the **Headers** tab, scroll to **Request Headers** and locate `authorization`.
8. Copy the query string starting with `query_id=...` (or `user=...`).
9. Paste it into `config.json` under `"init_data"`.

### Method 2: Fully Automated Hands-Free Refresh (Telethon)
If you don't want to extract `init_data` manually:
1. Get your Telegram `api_id` and `api_hash` from [my.telegram.org](https://my.telegram.org).
2. In `config.json`, fill in the `telethon` section:
   ```json
   "telethon": {
     "api_id": 12345678,
     "api_hash": "abcdef0123456789...",
     "phone": "+1234567890",
     "session_file": "sessions/myage"
   }
   ```
3. The bot will automatically request fresh `init_data` directly from Telegram whenever needed!

---

## 📱 Telegram "Living Bubble" Interactive Hub

Instead of cluttering your chat with constant new messages, the entire automation suite is controlled through **one single pinned interactive message bubble** in your private Telegram chat.

```text
╭────────────────────────────────────────╮
│        ⚡ MY AGE AUTOMATION HUB         │
│  🟢 24/7 Active (1 Account)            │
╰────────────────────────────────────────╯

👤 Kadiri Emmanuel (Main)
├ 💰 Balance: 6,050 AGE (+4,050 today)
├ 📅 Daily Streak: Day 1/7 (Claimed ✅)
├ 🏦 Vault Drip: Accumulating...
├ ⏳ Hourglass Codes: 4/10 Redeemed
├ 🎰 Spins: 1 completed
└ ⚔️ Boss Status: Event Ended

⏱ Next auto run: 03h 48m
🔄 Last synced: 04:55:12 UTC

[ 🔄 Run Now ]         [ ⚙️ Settings ]
[ ➕ Add Account ]     [ 📜 Live Logs ]
[ ⏸️ Pause Daemon ]    [ 🔄 Refresh ]
```

### Interactive Buttons (All update in-place):
* **`[ 🔄 Run Now ]`**: Immediately triggers a routine cycle for the selected account and updates balances live.
* **`[ 🔑 Setup Telethon API ]`**: Appears only if Telethon `api_id` / `api_hash` are not configured yet — once set (via bot or `config.json`), this button **auto-hides**.
* **`[ ➕ Add Account ]`**: Opens onboarding in chat — choose **📱 Login via Phone (Telethon)** (OTP + 2FA inside chat for auto-refresh & auto-join channels) or **📋 Paste `initData`**.
* **`[ ⚙️ Settings ]`**: Per-account feature toggles, **`🌐 Proxy`** management (`socks5://` / `http://`), **`🔗 Link Telethon`** (auto-hides once linked), and **`🗑️ Remove Account`**.
* **`[ 📜 Live Logs ]`**: Displays the last 8 clean activity lines directly inside the bubble.
* **`[ ⏸️ Pause / ▶️ Resume ]`**: Instantly pauses or resumes the 24/7 background scheduler.

---

### Minimal Zero-Touch Hosting Flow:
1. Open Telegram and message **[@BotFather](https://t.me/BotFather)** (`/newbot`) to get your **`bot_token`**.
2. Message **[@userinfobot](https://t.me/userinfobot)** to get your **`chat_id`**.
3. Put just those two values in [`config.json`](file:///home/kadiri-emmanuel/My_Age/config.json) (accounts can start empty `[]`):
   ```json
   {
     "telethon": {
       "api_id": null,
       "api_hash": null
     },
     "accounts": [],
     "intervals": {
       "routine_check_interval_seconds": 14400,
       "vault_boss_check_interval_seconds": 1800
     },
     "telegram_notifications": {
       "bot_token": "789123456:AAF...",
       "chat_id": "8855578561"
     }
   }
   ```
4. Host and start the daemon (`python3 main.py --daemon` or `docker compose up -d --build`).
5. Open your bot in Telegram, send `/start`, and set up Telethon API keys, add accounts via phone login or `initData`, set proxies, and control everything from chat!

> **Note on Telegram OTP codes inside chat:** When logging in via phone inside the bot, always send the login code **with spaces or dashes** (e.g. `1 2 3 4 5`). Telegram immediately revokes login codes pasted verbatim as plain digits in chat.

---


```json
{
  "accounts": [
    {
      "name": "Main Account",
      "enabled": true,
      "init_data": "query_id=AAH...&user=%7B%22id%22%3A...%7D&auth_date=...&hash=...",
      "platform": "tdesktop",
      "proxy": null,
      "settings": {
        "auto_daily": true,
        "auto_vault": true,
        "auto_spin": true,
        "auto_mystery": true,
        "auto_hunt_codes": true,
        "auto_boss": true,
        "auto_tasks": true,
        "auto_achievements": true,
        "auto_votes": true,
        "auto_story": true,
        "boss_min_charges": 10
      }
    }
  ],
  "intervals": {
    "routine_check_interval_seconds": 14400,
    "vault_boss_check_interval_seconds": 1800
  },
  "telegram_notifications": {
    "bot_token": "123456789:ABCdef...",
    "chat_id": "987654321"
  }
}
```

* **`proxy`**: If using a proxy, format as: `"http://user:pass@host:port"` or `"socks5://host:port"`.
* **`routine_check_interval_seconds`**: Time between full routine rounds (default: `14400` = 4 hours).
* **`telegram_notifications`**: Optional Telegram Bot token and your Chat ID to receive daily status cards.

---

## 🏃 Running the Bot

### Run Once (Test Mode)
To run a single round right now and see the output:
```bash
python3 main.py --once
```

### Run 24/7 in Background
```bash
python3 main.py --daemon
```

---

## 🌐 Hosting 24/7 on a VPS

### Option A: Using Docker & Docker Compose (Recommended)
1. Ensure Docker is installed on your server:
   ```bash
   docker --version
   ```
2. Put your `config.json` in place.
3. Launch the container in detached mode:
   ```bash
   docker compose up -d --build
   ```
4. View live logs anytime:
   ```bash
   docker compose logs -f
   ```
5. Stop the container:
   ```bash
   docker compose down
   ```

### Option B: Using Systemd (Linux Service)
1. Copy the project folder to `/opt/myage`:
   ```bash
   sudo cp -r /home/kadiri-emmanuel/My_Age /opt/myage
   ```
2. Copy the service unit file:
   ```bash
   sudo cp /opt/myage/myage.service /etc/systemd/system/
   ```
3. Reload systemd, enable, and start:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable myage
   sudo systemctl start myage
   ```
4. Check service status:
   ```bash
   sudo systemctl status myage
   journalctl -u myage -f
   ```

# My-Age
