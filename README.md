# Kyiv Air Alert Bot

Telegram alerts for **air-raid alerts in Kyiv** (or any other Ukrainian region). The script watches the official alert status for your region, and sends a message to a Telegram group only when an alert starts or ends.

- Data source: [siren.pp.ua](https://siren.pp.ua), a free public mirror of the official UkraineAlarm API (the same data as the «Повітряна тривога» app)
- No API key, no registration
- Notifications: Telegram bot, messages in Ukrainian (🔴 Повітряна тривога / 🟢 Відбій тривоги)
- Runs as a long-lived service (systemd or Docker), checks every 15 seconds
- Only standard Python plus `requests`

> **Not a life-safety system.** This is an unofficial tool that depends on a third-party mirror, your internet connection and Telegram. Always keep the official «Повітряна тривога» app and city sirens as your primary warning.

## How it works

UkraineAlarm gives every region an ID: oblasts, Kyiv city, districts and communities (hromadas). Kyiv city is `31`, Kyiv oblast is `14`.

The script polls a small country-wide change counter every 15 seconds. When the counter changes (something changed anywhere in Ukraine), and at least every 5 minutes anyway, it asks for your region's status. If the status differs from the last one saved in `alert_state.json`, you get a Telegram message. Otherwise nothing is sent.

## Requirements

- Python 3.9 or newer
- A Telegram bot token and a group the bot is in (see below)
- A computer that is always on (a server, VM, NAS, Raspberry Pi). A laptop that goes to sleep will miss alerts.

## Install

```bash
git clone https://github.com/Avidei/kyiv-air-alert-bot.git
cd kyiv-air-alert-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 1. Create a Telegram bot and add it to a group

1. In Telegram open **@BotFather**, send `/newbot`, choose a display name and a username ending in `bot`. BotFather replies with the **token** (looks like `123456789:AA...`). Keep it secret.
2. Add the bot to your group.
3. Send `/start@your_bot_username` in the group. This lets the setup wizard find the group automatically.

You do not need to look up the chat ID by hand. The setup wizard detects it, checks it, and handles the supergroup case described below.

### About group IDs (`-100...`)

Telegram silently upgrades a normal group to a **supergroup** when you change certain settings: make chat history visible to new members, give an admin granular rights, add a public link, enable topics, or pass 200 members. The group gets a **completely new ID** that starts with `-100`, for example `-4012345678` becomes `-1001234567890`. The old ID stops working for good, and it is not just the old number with `-100` added.

The bot handles this on its own: if Telegram reports that the group was upgraded, the bot switches to the new ID, saves it to `.env`, and resends the message. If you use the same group in other bots, update their chat ID too.

## 2. First run

Run the script once by hand in a terminal. It asks for everything and saves it to `.env`:

```text
$ python kyiv_air_alert_bot.py
============================================================
 kyiv_air_alert_bot setup  (Enter keeps the value in [brackets])
============================================================

1) Telegram bot token (from @BotFather). Input is hidden.
   Bot token:
   OK: bot @my_alert_bot

2) Telegram group (chat_id).
   Tip: add the bot to the group, then send /start@<bot_username> in the group.
   Try to detect the group automatically? [Y/n]:
   1) Home  (supergroup, id -1001234567890)
   Pick a number, or press Enter to type the id manually: 1
   Chat id [-1001234567890]:
   Found: Home
   Bot status in group: member
   Send a test message to this group now? [Y/n]:
   Did the test message appear in the group? [Y/n]:

3) Region to monitor (31 = Kyiv city, 14 = Kyiv oblast).
   Region id, or a name to search (Ukrainian or Latin, e.g. Kyiv / Київ) [31]: kyiv
    1) Київська область  (State, id 14)
    2) м. Київ  (State, id 31)
   Pick a number: 2
   OK: м. Київ

4) Message label for the region (Enter = use the official name).
   Label [м. Київ]:

5) Alert types that trigger a message.
   AIR = air raid, ARTILLERY, URBAN_FIGHTS, CHEMICAL, NUCLEAR; * = any
   Types (comma-separated) [AIR]:

6) Polling interval in seconds (minimum 10).
   Interval [15]:

7) Send the current status to the group on every start? [y/N]:

Saved to /opt/kyiv-air-alert-bot/.env (permissions 600).
```

What the wizard checks before saving anything:

- **Token**: verified with Telegram. A wrong token is rejected and you are asked again.
- **Group**: the bot must be a member and allowed to post. A test message is sent and you confirm that it arrived. The test message is then deleted, if the bot has permission to delete messages. An old group ID is replaced with the new supergroup ID automatically.
- **Region**: picked from the official region list. You can type the ID or search by name in Ukrainian or Latin (`Київ`, `Kyiv`, even `Kiev` or a small typo). A region that does not exist cannot be saved.

After setup the script starts monitoring right away. If an alert is active at that moment, you get a 🔴 message immediately.

### Other commands

| Command | What it does |
| --- | --- |
| `python kyiv_air_alert_bot.py` | Start monitoring (first run: asks for setup) |
| `python kyiv_air_alert_bot.py --setup` | Re-run the setup wizard (current values are offered as defaults) |
| `python kyiv_air_alert_bot.py --test` | Send a test message to the group |
| `python kyiv_air_alert_bot.py --probe` | Print the raw API response for your region |
| `python kyiv_air_alert_bot.py --regions` | List all region IDs |
| `python kyiv_air_alert_bot.py --regions Київ` | List regions whose name contains `Київ` |

To change one setting, run `--setup` and press Enter for everything you want to keep. You can also edit `.env` directly.

## 3. Settings

All settings live in `.env` next to the script. Environment variables with the same name override `.env`, which is handy for Docker.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TG_BOT_TOKEN` | — | Bot token from @BotFather |
| `TG_CHAT_ID` | — | Group ID (supergroups start with `-100`) |
| `REGION_ID` | `31` | UkraineAlarm region ID (`31` Kyiv city, `14` Kyiv oblast) |
| `REGION_NAME` | from API | Label used in messages |
| `ALERT_TYPES` | `AIR` | Alert types that trigger a message, comma-separated. `*` means any type |
| `POLL_INTERVAL` | `15` | Seconds between checks (minimum 10) |
| `NOTIFY_ON_START` | `0` | `1` sends the current status every time the script starts |
| `STATE_FILE` | `./alert_state.json` | Where the last known status is stored |

`.env.example` in the repository shows the format.

## 4. Run it as a service

This script runs continuously. Do not run it from cron on a schedule such as `*/15`: every run would start another copy. Start it once and leave it running, with systemd (recommended), cron `@reboot`, or Docker.

Run the first-time setup by hand first, because a service has no terminal and cannot answer questions. If `.env` is missing, the script stops with an error instead of waiting for input.

### systemd (Linux)

1. Check the paths (use your own):

   ```bash
   cd /opt/kyiv-air-alert-bot
   ls .venv/bin/python kyiv_air_alert_bot.py .env
   ```

2. Create `/etc/systemd/system/kyiv-air-alert-bot.service`:

   ```ini
   [Unit]
   Description=Kyiv air alert -> Telegram
   After=network-online.target
   Wants=network-online.target

   [Service]
   WorkingDirectory=/opt/kyiv-air-alert-bot
   ExecStart=/opt/kyiv-air-alert-bot/.venv/bin/python kyiv_air_alert_bot.py
   Restart=always
   RestartSec=10
   User=youruser

   [Install]
   WantedBy=multi-user.target
   ```

   Set `User=` to the user who owns `.env`, because the file is readable only by its owner.

3. Enable and start it:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now kyiv-air-alert-bot
   ```

4. Watch the log:

   ```bash
   journalctl -u kyiv-air-alert-bot -f
   ```

### cron `@reboot` (start once after boot)

Use this if you prefer cron or have no root access. The script starts once after every boot and keeps running.

1. Check the paths (use your own), and test the exact command by hand. Stop it with Ctrl+C once you see `Start: ...` in the output:

   ```bash
   cd /opt/kyiv-air-alert-bot && .venv/bin/python kyiv_air_alert_bot.py
   ```

2. Open the crontab of the user who owns `.env`:

   ```bash
   crontab -e
   ```

3. Add this line (adjust the folder):

   ```cron
   @reboot sleep 30 && cd /opt/kyiv-air-alert-bot && flock -n /tmp/kyiv-air-alert-bot.lock .venv/bin/python kyiv_air_alert_bot.py >> bot.log 2>&1
   ```

   - `@reboot` runs the command once when the computer starts.
   - `sleep 30` gives the network time to come up. The script retries on its own if the network is still down, so this only keeps errors out of the log.
   - `cd ...` matters: the script keeps `.env` and `alert_state.json` next to itself.
   - `flock -n` makes sure only one copy runs, even if you also start it by hand.
   - `>> bot.log 2>&1` writes the log to `bot.log`.

4. Check that it is installed:

   ```bash
   crontab -l
   ```

5. Start it now without rebooting. This is the same command, sent to the background:

   ```bash
   cd /opt/kyiv-air-alert-bot && nohup flock -n /tmp/kyiv-air-alert-bot.lock .venv/bin/python kyiv_air_alert_bot.py >> bot.log 2>&1 &
   ```

6. Watch the log, stop the bot, or check whether it is running:

   ```bash
   tail -f /opt/kyiv-air-alert-bot/bot.log
   pkill -f kyiv_air_alert_bot.py
   pgrep -af kyiv_air_alert_bot.py
   ```

Things cron does not do for you, compared to systemd:

- **No automatic restart.** Network and API errors are handled inside the script, but if the process itself is killed, it stays down until the next boot or until you start it again. Check `pgrep` now and then, or use systemd.
- **The log keeps growing.** `bot.log` gets an `Alive` line every 10 minutes, about 150 lines a day. Clear it occasionally (`: > bot.log`) or add it to logrotate.
- **`flock` is Linux-only.** On macOS install it with `brew install flock`, or remove the `flock -n /tmp/kyiv-air-alert-bot.lock` part and make sure you never start a second copy. A Mac also stops the script while it sleeps, so a server is a better home for the bot.

### Docker

Run the setup once on the host (step 2) to create `.env`, then:

```yaml
# docker-compose.yml
services:
  kyiv-air-alert-bot:
    image: python:3.13-slim
    working_dir: /app
    command: sh -c "pip install -q requests && python kyiv_air_alert_bot.py"
    volumes:
      - ./:/app
    restart: unless-stopped
```

```bash
docker compose up -d
docker compose logs -f
```

The project folder is mounted into the container, so `.env` and `alert_state.json` survive restarts.

### What a healthy log looks like

```text
INFO Start: source=siren.pp.ua, regionId=31, types=AIR, interval=15s, saved status=False
INFO Region: м. Київ, active types: -, alert=False
INFO Alive: alert=False
INFO Status changed: False -> True (['AIR'])
INFO Sent to Telegram (chat_id=-1001234567890)
```

An `Alive` line appears every 10 minutes, so you can tell a quiet period from a stuck script.

## Files

| File | Purpose |
| --- | --- |
| `kyiv_air_alert_bot.py` | The script |
| `.env` | Your token, chat ID and settings (created on first run, `chmod 600`) |
| `.env.example` | Example of the `.env` format |
| `alert_state.json` | Last known alert status for your region (created automatically) |
| `bot.log` | Log file, only if you run it from cron as shown above |
| `requirements.txt` | Python dependencies |

To force a fresh message for testing, stop the script, delete `alert_state.json` and start it with `NOTIFY_ON_START=1`:

```bash
rm alert_state.json
NOTIFY_ON_START=1 python kyiv_air_alert_bot.py
```

## Security

`.env` contains your bot token. The script saves it readable only by you (`chmod 600`). Never commit it. The repository's `.gitignore` already contains:

```gitignore
.env
alert_state.json
bot.log
__pycache__/
*.pyc
.venv/
venv/
.idea/
```

Run `git status` before your first push and make sure `.env` is not listed.

If the token ever leaks, send `/revoke` to @BotFather, pick the bot, and run `python kyiv_air_alert_bot.py --setup` with the new token.

## Troubleshooting

- **`Telegram error: Bad Request: chat not found`**: wrong chat ID, or the bot is not in the group. Run `--setup` and let it detect the group. Also check that no old `TG_CHAT_ID` is exported in your shell (`echo $TG_CHAT_ID`), because environment variables override `.env`.
- **`group chat was upgraded to a supergroup`**: handled automatically, see [About group IDs](#about-group-ids--100).
- **`No groups found in recent updates`** during setup: send `/start@your_bot_username` in the group and try again. If you still see nothing, the bot may have a webhook set (`curl https://api.telegram.org/bot<TOKEN>/deleteWebhook`), or another running program is using the same token.
- **`Configuration incomplete and no terminal for the setup wizard`**: the service started without `.env`. Run the script once by hand.
- **`Poll error ... 429`**: too many requests to siren.pp.ua. Increase `POLL_INTERVAL`.
- **No message during an alert**: check the log for `Status changed`. Run `--probe` and see whether `activeAlerts` is empty for your region. Make sure the region is right: Kyiv **city** is `31`, Kyiv **oblast** is `14`, and they have separate alerts. Also make sure the computer was not asleep.
- **Python 3.15 and `pip` crashes with `no_type_check_decorator`**: the pip bundled with Python 3.15.2 is incompatible. Run `curl -sS https://bootstrap.pypa.io/get-pip.py | python` inside the venv, or use Python 3.13/3.14.

## Using it for another region

Run `--setup` and search for your oblast, city district or community at step 3. Or list the IDs yourself:

```bash
python kyiv_air_alert_bot.py --regions Львів
```

Then put the ID in `REGION_ID` in `.env`. The rest works the same everywhere in Ukraine.

## Disclaimer

This is an unofficial tool and is not affiliated with UkraineAlarm, Ajax Systems, the Ministry of Digital Transformation or siren.pp.ua. It uses a public API that may change or stop working without notice.