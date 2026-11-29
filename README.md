# 🚀 My Age Telegram Mini App Automation Tool

A lightweight, high-performance, asynchronous automation bot designed for 24/7 hosting on a Linux VPS, Docker container, or local machine to automate all daily tasks and rewards for **My Age** (`myageapp.xyz`).

---

## ✨ Features & Automated Routines

The bot automates every daily interaction available in the My Age Telegram Mini App:

1. 📅 **Daily Streak Check-in:** Automatically claims Day 1–7 streak rewards every 24 hours.
2. 🏦 **Vault Passive Drip:** Claims accumulated passive AGE tokens strictly once the Vault cycle reaches 100% completion (`serverNow >= fullAt`), skipping incomplete vaults cleanly.
3. 🎰 **Wheel of Fortune (Spins):** Automatically spins free and bonus spins (for AGE, $GRAM, or Whitelist Pass).
4. 🎁 **Mystery Box:** Automatically opens available mystery boxes and prize wheels.
5. ⏳ **Secret Hourglass Hunt Auto-Collector:** Inspects hidden hourglass locations (`S.hunt.spots`), fetches secret drop codes directly from the server, and redeems them instantly.
6. ⚔️ **Boss Raid Auto-Battle:** Monitors energy charges (which refill every 5 minutes) and launches batch attacks (10 hits per call) to farm boss damage without wasting energy.
7. 🎯 **Tasks & Quests:** Automatically identifies claimable partner channels, website visits, and click quests, claiming points with human-like delays.
8. 🏆 **Achievements Auto-Claim:** Detects completed milestones and claims the rewards.
9. 🗳️ **DAO Community Polls:** Automatically casts votes on active community ballots.
10. 📱 **Single Living Bubble Hub:** Updates one interactive Telegram dashboard in-place with an All-Accounts overview and live Vault/streak status (zero spam bubbles; only urgent auth/re-login failures send a one-off alert).
11. 🛡️ **Anti-Ban Protections:** Concurrent staggered cross-account execution (shuffled action ordering + randomized startup/step jitter + per-proxy spacing locks), realistic TLS/Client-Hint fingerprints, HTTP/2 support, and HTTP/SOCKS5 proxy support.

---

## 📁 Project Structure

```text
My_Age/
├── core/
│   ├── api.py           # Typed wrapper for all My Age API endpoints
│   ├── auth.py          # Telethon QR-code onboarding & auto initData refresh
│   ├── client.py        # HTTP/2 client with stable fingerprints, retries & idempotency
│   ├── logger.py        # Rich terminal & rotating file logging
│   ├── notifier.py      # Optional Telegram Bot notifications
│   ├── telegram_hub.py  # Single-message "Living Bubble" Telegram dashboard
│   ├── utils.py         # Atomic JSON, proxy pool & initData helpers
│   └── wallet.py        # TON WalletV4R2 generation, seed vault & ton_proof signing
├── bot.py               # Account worker & task orchestrator
├── main.py              # CLI entry point (single-run & 24/7 daemon)
├── .env                 # Secrets: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (gitignored)
├── .env.example         # Environment template
├── proxies.txt          # Proxy pool (IP:PORT:USER:PASS or socks5://, gitignored)
├── proxies.example.txt  # Proxy pool template
├── config.json          # Accounts, proxies & per-account settings (gitignored)
├── config.example.json  # Accounts config template
├── Dockerfile           # Docker container build definition
├── docker-compose.yml   # 1-click Docker orchestration
├── myage.service        # Systemd service unit file for Linux VPS
└── requirements.txt     # Python dependencies
```

---

## ⚡ Quickstart

### 1. Install Requirements
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Configure `.env` and `config.json`
Secrets (`bot_token`, `chat_id`) live in `.env`, while `config.json` stores only your accounts:
```bash
cp .env.example .env
cp config.example.json config.json
nano .env
```

---

## 🔑 How to Get Your `init_data` (30 Seconds)

1. Open [Telegram Web](https://web.telegram.org/) (either WebK or WebA) in your browser (Chrome, Brave, Edge, Firefox).
2. Open the **@MyAgeApp** bot and launch the Mini App.
3. Press **F12** on your keyboard (or right-click anywhere and select **Inspect**) to open Developer Tools.
4. Go to the **Network** tab and type `api` in the filter box.
5. In the Mini App, tap any button (like Home, Vault, or Tasks).
6. Click on any network request (e.g., `session`, `daily`, or `vault`).
7. In the **Headers** tab, scroll to **Request Headers** and locate `authorization`.
8. Copy the query string after `tma ` starting with `query_id=...` or `user=...` (or copy the `#tgWebAppData=...` URL).
9. Tap **➕ Add / Update Account** in your Telegram Hub bot and paste it!

---

## 📱 Telegram "Living Bubble" Interactive Hub

Instead of cluttering your chat with constant new messages, the entire automation suite is controlled through **one single interactive message bubble** in your private Telegram chat.

```text
⚡ MY AGE AUTOMATION HUB
🟢 24/7 Active · 1 Account

👤 Kadiri Emmanuel
├ 💰 Balance: 6,050 AGE
├ 📅 Daily Streak: Day 1/7 (Claimed ✅)
├ 🏦 Vault Drip: Accumulating...
├ ⏳ Hourglass Codes: 4/10 Redeemed
├ 🎰 Spins: 1 completed
├ ⚔️ Boss Status: Event Ended
└ 🌐 Network: 🌐 192.168.1.10:8080

⏱ Next auto run: 03h 48m
🔄 Last synced: 04:55:12 UTC

[ 🔄 Run Now ]
[ ⚙️ Settings ]
[ ➕ Add / Update Account ]     [ 📜 Live Logs ]
[ ⏸️ Pause Daemon ]             [ 🔄 Refresh ]
```

### Interactive Buttons (All update in-place):
* **`[ 🔄 Run Now ]`**: Immediately triggers a routine cycle for the selected account and updates balances live.
* **`[ ➕ Add / Update Account ]`**: Paste your `initData` or WebApp URL in chat; the bot verifies it, auto-assigns an unused proxy from `proxies.txt` for new accounts, updates existing accounts in-place when refreshing expired `initData`, and deletes your message to keep chat clean.
* **`[ ⚙️ Settings ]`**: Per-account feature toggles, **`🌐 Proxy`** management (`Auto-Pick From Pool`, `Add Pool Proxies`, `Set Custom Proxy`, `Remove Proxy` — supporting `IP:PORT:USER:PASS` & `socks5://`/`http://`), and **`🗑️ Remove Account`**.
* **`[ 📜 Live Logs ]`**: Displays the last 8 clean activity lines directly inside the bubble.
* **`[ ⏸️ Pause / ▶️ Resume ]`**: Instantly pauses or resumes the 24/7 background scheduler.

---

### Minimal Hosting Flow:
1. Open Telegram and message **[@BotFather](https://t.me/BotFather)** (`/newbot`) to get your **`bot_token`**.
2. Message **[@userinfobot](https://t.me/userinfobot)** to get your **`chat_id`**.
3. Put those in **`.env`** (`config.json` only holds accounts and can start empty):
   ```dotenv
   TELEGRAM_BOT_TOKEN=789123456:AAF...
   TELEGRAM_CHAT_ID=8855578561
   ```
4. (Optional) Put proxies one per line in **`proxies.txt`** (`IP:PORT:USER:PASS` or `socks5://...`).
5. Start the daemon (`.venv/bin/python main.py --daemon` or `docker compose up -d --build`).
6. Open your bot in Telegram, send `/start`, tap **➕ Add / Update Account**, and paste your `initData`!

---

## 🏃 Running the Bot

### One-Command Launch (Recommended)
Run a single command to view compact status, optionally add/link Telegram accounts via QR (`y`/`N`), automatically bind TON wallets only for unconnected accounts (skipping already-connected ones cleanly), and enter 24/7 Telegram Hub monitoring:
```bash
.venv/bin/python main.py
```

### Advanced / Headless Flags
- **Docker / Systemd / Non-interactive:** `.venv/bin/python main.py --daemon`
- **Single round only:** `.venv/bin/python main.py --once`
- **Verbose terminal debug output:** `.venv/bin/python main.py --verbose` (full debug logs are always written to `logs/myage.log`)
- **Direct QR / Wallet helpers:** `.venv/bin/python main.py --login` or `.venv/bin/python main.py --connect-wallets`

---

## 🌐 Hosting 24/7 on a VPS

### Option A: Using Docker & Docker Compose (Recommended)
1. Ensure Docker is installed on your server:
   ```bash
   docker --version
   ```
2. Create `config.json` first (`cp config.example.json config.json`) so Docker does not mount an empty directory.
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
1. Copy the project folder to `/opt/myage` and install dependencies into `/opt/myage/.venv`.
2. Update `ExecStart` in `myage.service` if using `.venv/bin/python`, then copy the unit file:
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
