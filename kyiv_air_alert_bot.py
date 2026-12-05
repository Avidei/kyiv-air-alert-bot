#!/usr/bin/env python3
"""
kyiv_air_alert_bot — air-raid alert notifications for a Ukrainian region -> Telegram group.
No API keys, no registration.

Data source: https://siren.pp.ua — a free, keyless public mirror of the official
UkraineAlarm API (the same data as the "Повітряна тривога" app). It is also used by
the Ukraine Alarm integration in Home Assistant.
  GET /api/v3/alerts/status       -> a number that changes on any change across Ukraine
  GET /api/v3/alerts/<regionId>   -> [{regionId, regionName, activeAlerts:[{type:"AIR",..}]}]
  GET /api/v3/regions             -> region tree with ids

A message is sent only when the status changes (alert / all clear).

Requirements: pip install requests

Usage:
  python3 kyiv_air_alert_bot.py              run the monitor (first run starts the setup wizard)
  python3 kyiv_air_alert_bot.py --setup      re-run the setup wizard
  python3 kyiv_air_alert_bot.py --test       send a test message to the group
  python3 kyiv_air_alert_bot.py --probe      print the raw API response for the region
  python3 kyiv_air_alert_bot.py --regions [filter]   list region ids (e.g. --regions Київ)

Background / autostart (Linux and macOS):
  python3 kyiv_air_alert_bot.py --install-cron    add @reboot to crontab and start in background now
  python3 kyiv_air_alert_bot.py --uninstall-cron  remove the crontab entry (the bot keeps running)
  python3 kyiv_air_alert_bot.py --background      start in background now (log: bot.log)
  python3 kyiv_air_alert_bot.py --status          is it running? shows pid and last log lines
  python3 kyiv_air_alert_bot.py --stop            stop the background bot
Only one copy can run at a time (lock file .bot.lock), so extra starts exit harmlessly.

Configuration lives in .env next to the script (created by the wizard, chmod 600).
Environment variables override .env values:
  TG_BOT_TOKEN     bot token from @BotFather
  TG_CHAT_ID       group id (supergroups look like -100xxxxxxxxxx)
  REGION_ID        UkraineAlarm region id (31 = Kyiv city, 14 = Kyiv oblast)
  REGION_NAME      label used in messages (empty = take it from the API)
  ALERT_TYPES      alert types that count as an alert (default AIR; "*" = any)
  POLL_INTERVAL    seconds between polls (default 15, minimum 10)
  NOTIFY_ON_START  1 = send the current status on every start
  STATE_FILE       state file path (default ./alert_state.json)
"""

import getpass
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

try:
    import fcntl  # Unix only; used for the single-instance lock
except ImportError:  # Windows: no lock, background/cron commands are unavailable
    fcntl = None

API_BASE = "https://siren.pp.ua/api/v3"
TG_API = "https://api.telegram.org/bot{token}/{method}"

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
LOCK_FILE = BASE_DIR / ".bot.lock"
LOG_FILE = BASE_DIR / "bot.log"
SCRIPT = Path(__file__).resolve()
CRON_TAG = "# kyiv_air_alert_bot"   # marks our crontab line so it can be updated/removed
REQUIRED_KEYS = ("TG_BOT_TOKEN", "TG_CHAT_ID", "REGION_ID")
DEFAULTS = {
    "REGION_ID": "31",
    "REGION_NAME": "",
    "ALERT_TYPES": "AIR",
    "POLL_INTERVAL": "15",
    "NOTIFY_ON_START": "0",
}
HEARTBEAT_SEC = 600      # log a "still alive" line this often
FORCE_CHECK_SEC = 300    # query the region at least this often, even if the global counter is static

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("air-alert-bot")

session = requests.Session()
session.headers["User-Agent"] = "kyiv-air-alert-bot/3.0 (+telegram notifier)"


# ---------- .env handling ----------

def read_env_file() -> dict:
    """Parse .env into a dict (simple KEY=VALUE format, no external dependencies)."""
    values = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def write_env_file(values: dict) -> None:
    """Write config to .env with owner-only permissions (it contains the bot token)."""
    lines = ["# kyiv_air_alert_bot configuration — DO NOT COMMIT THIS FILE"]
    lines += [f"{k}={v}" for k, v in values.items()]
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        pass


def update_env_value(key: str, value: str) -> None:
    values = read_env_file()
    values[key] = value
    write_env_file(values)


class Config:
    """Effective configuration: defaults < .env < environment variables."""

    def __init__(self):
        merged = dict(DEFAULTS)
        merged.update(read_env_file())
        for key in list(DEFAULTS) + list(REQUIRED_KEYS) + ["STATE_FILE"]:
            if os.getenv(key):
                merged[key] = os.environ[key]
        self.raw = merged
        self.token = merged.get("TG_BOT_TOKEN", "")
        self.chat_id = merged.get("TG_CHAT_ID", "")
        self.region_id = merged.get("REGION_ID", "31")
        self.region_name = merged.get("REGION_NAME", "")
        self.alert_types = {t.strip().upper() for t in merged.get("ALERT_TYPES", "AIR").split(",") if t.strip()}
        self.poll_interval = max(int(merged.get("POLL_INTERVAL", "15") or 15), 10)
        self.notify_on_start = merged.get("NOTIFY_ON_START", "0") == "1"
        self.state_file = Path(merged.get("STATE_FILE") or BASE_DIR / "alert_state.json")

    def is_complete(self) -> bool:
        return all(self.raw.get(k) for k in REQUIRED_KEYS)


# ---------- Alerts API ----------

def api_get(path: str):
    r = session.get(f"{API_BASE}{path}", timeout=15)
    if r.status_code == 429:
        raise RuntimeError("429: rate limited by siren.pp.ua")
    r.raise_for_status()
    return r.json()


def get_region_status(cfg: Config) -> tuple[bool, str, list[str]]:
    """Return (alert_active, region_name, active_alert_types)."""
    data = api_get(f"/alerts/{cfg.region_id}")
    items = data if isinstance(data, list) else [data]
    region = next((x for x in items if str(x.get("regionId")) == str(cfg.region_id)), None)
    if region is None:
        if not items:
            # Some mirrors return an empty list when there are no alerts
            return False, cfg.region_name or f"region {cfg.region_id}", []
        raise RuntimeError(f"regionId {cfg.region_id} not found in response: {str(data)[:300]}")
    types = [str(a.get("type", "")).upper() for a in region.get("activeAlerts") or []]
    alert = any("*" in cfg.alert_types or t in cfg.alert_types for t in types)
    return alert, region.get("regionName") or f"region {cfg.region_id}", types


def get_global_status():
    """Cheap change counter for the whole country; None if unavailable (not critical)."""
    try:
        return api_get("/alerts/status")
    except Exception:
        return None


def flatten_regions() -> list[tuple[str, str, str, int]]:
    """Return [(id, type, name, depth)] for the whole region tree."""
    out = []

    def walk(nodes, depth=0):
        for n in nodes or []:
            out.append((str(n.get("regionId")), n.get("regionType", ""), n.get("regionName", ""), depth))
            walk(n.get("regionChildIds") or n.get("children"), depth + 1)

    data = api_get("/regions")
    walk(data.get("states") if isinstance(data, dict) else data)
    return out


# ---------- Telegram ----------

def tg_call(token: str, method: str, **params) -> dict:
    r = session.post(TG_API.format(token=token, method=method), json=params, timeout=15)
    try:
        return r.json()
    except ValueError:
        return {"ok": False, "description": f"HTTP {r.status_code}"}


def send_telegram(cfg: Config, text: str) -> bool:
    """Send a message; handles rate limits and automatic group->supergroup migration."""
    for attempt in range(1, 4):
        try:
            resp = tg_call(cfg.token, "sendMessage", chat_id=cfg.chat_id, text=text, parse_mode="HTML")
            if resp.get("ok"):
                log.info("Sent to Telegram (chat_id=%s)", cfg.chat_id)
                return True

            params = resp.get("parameters") or {}
            if "migrate_to_chat_id" in params:
                # The group was upgraded to a supergroup: switch to the new id and persist it
                new_id = str(params["migrate_to_chat_id"])
                log.warning("Group was upgraded to a supergroup: chat_id %s -> %s (saved to .env)",
                            cfg.chat_id, new_id)
                cfg.chat_id = new_id
                update_env_value("TG_CHAT_ID", new_id)
                continue
            if "retry_after" in params:
                time.sleep(int(params["retry_after"]))
                continue

            # 400/401/403 are configuration errors — retrying will not help
            log.error("Telegram error: %s", resp.get("description"))
            return False
        except requests.RequestException as e:
            log.warning("Telegram network error (attempt %d): %s", attempt, e)
            time.sleep(3 * attempt)
    log.error("Failed to send message to Telegram")
    return False


def format_message(alert: bool, name: str) -> str:
    # Messages to the group are in Ukrainian on purpose
    now = datetime.now().strftime("%H:%M %d.%m.%Y")
    if alert:
        text = f"🔴 <b>Повітряна тривога — {name}</b>\nПройдіть в укриття!"
    else:
        text = f"🟢 <b>Відбій тривоги — {name}</b>"
    return f"{text}\n<i>{now}</i>"


# ---------- Setup wizard ----------

def ask(prompt: str, default: str = "", secret: bool = False) -> str:
    suffix = f" [{default}]" if default and not secret else (" [keep current]" if default else "")
    while True:
        reader = getpass.getpass if secret else input
        value = reader(f"{prompt}{suffix}: ").strip()
        if value:
            return value
        if default:
            return default
        print("  A value is required.")


def ask_yes_no(prompt: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    value = input(f"{prompt} [{hint}]: ").strip().lower()
    return default if not value else value in ("y", "yes")


def setup_token(current: str) -> str:
    print("\n1) Telegram bot token (from @BotFather). Input is hidden.")
    while True:
        token = ask("   Bot token", current, secret=True)
        me = tg_call(token, "getMe")
        if me.get("ok"):
            print(f"   OK: bot @{me['result'].get('username')}")
            return token
        print(f"   Telegram rejected this token: {me.get('description')}")
        current = ""


def detect_chats(token: str) -> list[tuple[str, str, str]]:
    """Find groups the bot has seen recently via getUpdates: [(id, type, title)]."""
    resp = tg_call(token, "getUpdates", allowed_updates=["message", "my_chat_member"])
    if not resp.get("ok"):
        print(f"   getUpdates failed: {resp.get('description')}")
        return []
    chats = {}
    for upd in resp.get("result", []):
        for key in ("message", "my_chat_member", "edited_message"):
            chat = (upd.get(key) or {}).get("chat")
            if chat and chat.get("type") in ("group", "supergroup"):
                chats[str(chat["id"])] = (str(chat["id"]), chat["type"], chat.get("title", ""))
    return list(chats.values())


def verify_chat(token: str, chat_id: str) -> bool:
    """Check membership and permissions, then do a real test send before accepting the group."""
    me = tg_call(token, "getMe").get("result", {})
    member = tg_call(token, "getChatMember", chat_id=chat_id, user_id=me.get("id"))
    if member.get("ok"):
        m = member["result"]
        status = m.get("status")
        if status in ("left", "kicked"):
            print(f"   The bot is not a member of this group (status: {status}). Add it and try again.")
            return False
        if status == "restricted" and not m.get("can_send_messages", True):
            print("   The bot is restricted and cannot send messages here. Fix its permissions.")
            return False
        print(f"   Bot status in group: {status}")

    if not ask_yes_no("   Send a test message to this group now?", True):
        return True
    resp = tg_call(token, "sendMessage", chat_id=chat_id,
                   text="🔧 kyiv_air_alert_bot: перевірка групи / group check")
    if not resp.get("ok"):
        print(f"   Sending failed: {resp.get('description')}")
        return False
    msg_id = resp["result"]["message_id"]
    arrived = ask_yes_no("   Did the test message appear in the group?", True)
    # Clean up the test message (works if the bot may delete its own messages)
    tg_call(token, "deleteMessage", chat_id=chat_id, message_id=msg_id)
    if not arrived:
        print("   Then this id belongs to a different chat — check the group and try again.")
    return arrived


def setup_chat(token: str, current: str) -> str:
    print("\n2) Telegram group (chat_id).")
    print("   Tip: add the bot to the group, then send /start@<bot_username> in the group.")
    if ask_yes_no("   Try to detect the group automatically?", True):
        chats = detect_chats(token)
        if chats:
            for i, (cid, ctype, title) in enumerate(chats, 1):
                print(f"   {i}) {title}  ({ctype}, id {cid})")
            choice = input("   Pick a number, or press Enter to type the id manually: ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(chats):
                current = chats[int(choice) - 1][0]
        else:
            print("   No groups found in recent updates.")

    while True:
        chat_id = ask("   Chat id", current)
        resp = tg_call(token, "getChat", chat_id=chat_id)
        params = resp.get("parameters") or {}
        if "migrate_to_chat_id" in params:
            chat_id = str(params["migrate_to_chat_id"])
            print(f"   This group was upgraded to a supergroup, using the new id {chat_id}")
            resp = tg_call(token, "getChat", chat_id=chat_id)
        if resp.get("ok"):
            print(f"   Found: {resp['result'].get('title', chat_id)}")
            if verify_chat(token, chat_id):
                return chat_id
            current = ""
            continue
        print(f"   Telegram: {resp.get('description')}")
        if chat_id.lstrip("-").isdigit() and not chat_id.startswith("-100"):
            print("   Hint: supergroup ids start with -100 (e.g. -100" + chat_id.lstrip("-") + ")")
        current = ""


# Ukrainian -> Latin transliteration (official KMU 2010 table, simplified),
# so "Kyiv", "Lviv", "Odesa" find "Київ", "Львів", "Одеса"
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l",
    "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "",
    "ю": "iu", "я": "ia", "'": "", "’": "", "ʼ": "",
}
# Common alternative / Russian-style spellings people actually type
_ALIASES = {"kiev": "kyiv", "kiew": "kyiv", "lvov": "lviv", "odessa": "odesa",
            "kharkov": "kharkiv", "dnepr": "dnipro", "zaporozhye": "zaporizhzhia",
            "nikolaev": "mykolaiv", "киев": "київ", "харьков": "харків", "одесса": "одеса"}


def _norm(text: str) -> str:
    """Lowercase + transliterate to Latin, so Cyrillic and Latin input compare equally."""
    text = text.lower().strip()
    text = _ALIASES.get(text, text)
    return "".join(_TRANSLIT.get(ch, ch) for ch in text)


def search_regions(regions: list, query: str) -> list:
    """Substring match (Cyrillic or Latin); falls back to fuzzy matching for typos."""
    import difflib
    q = _norm(query)
    found = [r for r in regions if q in _norm(r[2])]
    if found:
        return found
    # Typo tolerance: compare against every word of every region name
    words = {}
    for r in regions:
        for w in _norm(r[2]).replace(".", " ").split():
            if len(w) > 2:
                words.setdefault(w, []).append(r)
    close = difflib.get_close_matches(q, list(words), n=5, cutoff=0.7)
    return [r for w in close for r in words[w]]


def setup_region(current_id: str, current_name: str) -> tuple[str, str]:
    print("\n3) Region to monitor (31 = Kyiv city, 14 = Kyiv oblast).")
    try:
        regions = flatten_regions()
    except Exception as e:
        print(f"   Could not load the region list ({e}); enter the id manually.")
        regions = []

    while True:
        query = ask("   Region id, or a name to search (Ukrainian or Latin, e.g. Kyiv / Київ)", current_id)
        if query.isdigit():
            match = next((r for r in regions if r[0] == query), None)
            if match or not regions:
                name = match[2] if match else current_name
                print(f"   OK: {name or 'region ' + query}")
                return query, name
            print("   No region with this id.")
            continue
        if not regions:
            print("   Region list unavailable — enter a numeric id.")
            continue
        exact = [r for r in regions if _norm(query) in _norm(r[2])]
        found = search_regions(regions, query)[:20]
        if not found:
            print("   Nothing found, try another name.")
            continue
        if not exact:
            print("   No exact match. Did you mean:")
        # Oblasts and Kyiv city first, then districts, then communities
        order = {"State": 0, "District": 1, "Community": 2}
        found.sort(key=lambda r: (order.get(r[1], 3), r[2]))
        for i, (rid, rtype, name, _) in enumerate(found, 1):
            print(f"   {i:>2}) {name}  ({rtype}, id {rid})")
        choice = input("   Pick a number: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(found):
            rid, _, name, _ = found[int(choice) - 1]
            print(f"   OK: {name}")
            return rid, name


def run_setup(existing: dict) -> None:
    """Interactive wizard: asks for every setting and writes .env."""
    print("=" * 60)
    print(" kyiv_air_alert_bot setup  (Enter keeps the value in [brackets])")
    print("=" * 60)
    cfg = dict(DEFAULTS)
    cfg.update(existing)

    cfg["TG_BOT_TOKEN"] = setup_token(cfg.get("TG_BOT_TOKEN", ""))
    cfg["TG_CHAT_ID"] = setup_chat(cfg["TG_BOT_TOKEN"], cfg.get("TG_CHAT_ID", ""))
    cfg["REGION_ID"], api_name = setup_region(cfg.get("REGION_ID", "31"), cfg.get("REGION_NAME", ""))

    print("\n4) Message label for the region (Enter = use the official name).")
    cfg["REGION_NAME"] = input(f"   Label [{api_name or 'from API'}]: ").strip() or ""

    print("\n5) Alert types that trigger a message.")
    print("   AIR = air raid, ARTILLERY, URBAN_FIGHTS, CHEMICAL, NUCLEAR; * = any")
    cfg["ALERT_TYPES"] = ask("   Types (comma-separated)", cfg.get("ALERT_TYPES", "AIR")).upper()

    print("\n6) Polling interval in seconds (minimum 10).")
    while True:
        value = ask("   Interval", cfg.get("POLL_INTERVAL", "15"))
        if value.isdigit() and int(value) >= 10:
            cfg["POLL_INTERVAL"] = value
            break
        print("   Enter a whole number >= 10.")

    print()
    cfg["NOTIFY_ON_START"] = "1" if ask_yes_no(
        "7) Send the current status to the group on every start?", cfg.get("NOTIFY_ON_START") == "1") else "0"

    write_env_file(cfg)
    # The group was already verified with a real test message in step 2
    print(f"\nSaved to {ENV_FILE} (permissions 600).\n")


# ---------- State ----------

def load_state(cfg: Config):
    try:
        data = json.loads(cfg.state_file.read_text())
        # Ignore a state saved for a different region
        if str(data.get("region_id", cfg.region_id)) != str(cfg.region_id):
            return None
        return data.get("alert")
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        return None


def save_state(cfg: Config, alert: bool) -> None:
    cfg.state_file.write_text(json.dumps({"alert": alert, "region_id": cfg.region_id, "ts": time.time()}))


# ---------- Main loop ----------

running = True


def stop(*_):
    global running
    running = False
    log.info("Stopping...")


def monitor(cfg: Config) -> None:
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    last = load_state(cfg)
    last_global = None
    last_beat = last_check = 0.0
    errors = 0
    first = True
    log.info("Start: source=siren.pp.ua, regionId=%s, types=%s, interval=%ss, saved status=%s",
             cfg.region_id, ",".join(sorted(cfg.alert_types)), cfg.poll_interval, last)

    while running:
        try:
            g = get_global_status()
            # Query the region when anything changed nationwide (or the counter is
            # unavailable), and at least every FORCE_CHECK_SEC as a safety net
            if first or g is None or g != last_global or time.time() - last_check > FORCE_CHECK_SEC:
                alert, name, types = get_region_status(cfg)
                last_check = time.time()
                name = cfg.region_name or name

                if first:
                    log.info("Region: %s, active types: %s, alert=%s", name, types or "-", alert)

                if last is not None and alert != last:
                    log.info("Status changed: %s -> %s (%s)", last, alert, types or "-")
                    send_telegram(cfg, format_message(alert, name))
                elif first and (cfg.notify_on_start or (last is None and alert)):
                    # Explicitly requested, or a fresh start during an active alert
                    send_telegram(cfg, format_message(alert, name))

                if alert != last:
                    save_state(cfg, alert)
                last = alert
                first = False

                if time.time() - last_beat > HEARTBEAT_SEC:
                    log.info("Alive: alert=%s", last)
                    last_beat = time.time()
            last_global = g
            errors = 0
        except Exception as e:
            errors += 1
            log.warning("Poll error (%d in a row): %s", errors, e)

        # Exponential backoff on errors, capped at 5 minutes
        delay = cfg.poll_interval if errors == 0 else min(cfg.poll_interval * 2 ** min(errors, 4), 300)
        for _ in range(int(delay)):
            if not running:
                break
            time.sleep(1)


# ---------- Single instance, background run, cron ----------

_lock_handle = None  # kept open for the whole lifetime of the monitor process


def acquire_lock() -> bool:
    """Take the single-instance lock; False if another copy already holds it."""
    global _lock_handle
    if fcntl is None:
        return True
    handle = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    _lock_handle = handle
    return True


def running_pid():
    """Return the pid of the running monitor, or None if nothing is running."""
    if fcntl is None or not LOCK_FILE.exists():
        return None
    with open(LOCK_FILE, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
            return None  # we could lock it, so nobody holds it
        except OSError:
            handle.seek(0)
            content = handle.read().strip()
            return int(content) if content.isdigit() else -1


def require_unix(feature: str) -> None:
    if fcntl is None:
        print(f"{feature} is supported on Linux and macOS only.")
        sys.exit(1)


def start_background() -> bool:
    """Start the monitor as a detached process writing to bot.log."""
    require_unix("Background mode")
    pid = running_pid()
    if pid:
        print(f"Already running (pid {pid}). Log: {LOG_FILE}")
        return True
    with open(LOG_FILE, "a") as log_out:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT)],
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=log_out,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # survives closing the terminal
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    # Give it a moment to take the lock or fail on startup
    for _ in range(10):
        time.sleep(0.5)
        if proc.poll() is not None:
            print(f"The bot exited right away (code {proc.returncode}). See {LOG_FILE}")
            return False
        if running_pid():
            break
    print(f"Started in background (pid {proc.pid}). Log: {LOG_FILE}")
    print(f"Stop with: {Path(sys.executable).name} {SCRIPT.name} --stop")
    return True


def stop_background() -> None:
    require_unix("Background mode")
    pid = running_pid()
    if not pid or pid < 0:
        print("Not running." if not pid else "Running, but the pid is unknown. Use: pkill -f " + SCRIPT.name)
        return
    os.kill(pid, signal.SIGTERM)
    # The monitor checks for stop every second, but an HTTP request may take up to 15 s
    for _ in range(40):
        time.sleep(0.5)
        if not running_pid():
            print(f"Stopped (pid {pid}).")
            return
    print(f"Still running after 20 s, forcing (pid {pid}).")
    os.kill(pid, signal.SIGKILL)


def show_status() -> None:
    require_unix("Background mode")
    pid = running_pid()
    print(f"Running (pid {pid})" if pid else "Not running")
    entry = next((l for l in read_crontab().splitlines() if CRON_TAG in l), None)
    print(f"Autostart: {'crontab @reboot' if entry else 'not installed'}")
    if LOG_FILE.exists():
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
        print(f"\nLast lines of {LOG_FILE.name}:")
        print("\n".join("  " + l for l in lines) or "  (empty)")


def read_crontab() -> str:
    try:
        res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    except FileNotFoundError:
        return ""
    return res.stdout if res.returncode == 0 else ""  # non-zero = "no crontab for user"


def write_crontab(content: str) -> bool:
    try:
        res = subprocess.run(["crontab", "-"], input=content, capture_output=True, text=True)
    except FileNotFoundError:
        print("The 'crontab' command was not found. Install cron, or use systemd (see README).")
        return False
    if res.returncode != 0:
        print(f"crontab failed: {res.stderr.strip()}")
        return False
    return True


def cron_line() -> str:
    # sleep 30: let the network come up after boot. '%' is special in crontab, so escape it.
    line = (f'@reboot sleep 30 && cd "{BASE_DIR}" && "{sys.executable}" "{SCRIPT}" '
            f'>> "{LOG_FILE}" 2>&1 {CRON_TAG}')
    return line.replace("%", "\\%")


def install_cron() -> bool:
    """Add (or replace) our @reboot line in the current user's crontab."""
    require_unix("Cron autostart")
    lines = [l for l in read_crontab().splitlines() if CRON_TAG not in l]
    lines.append(cron_line())
    if not write_crontab("\n".join(lines) + "\n"):
        return False
    print("Added to crontab — the bot will start automatically after every boot:")
    print("  " + cron_line())
    return True


def uninstall_cron() -> None:
    require_unix("Cron autostart")
    current = read_crontab().splitlines()
    lines = [l for l in current if CRON_TAG not in l]
    if len(lines) == len(current):
        print("No kyiv_air_alert_bot entry in crontab.")
        return
    if write_crontab("\n".join(lines) + "\n" if lines else ""):
        print("Removed from crontab. A bot that is running now keeps running; use --stop.")


def main() -> None:
    args = sys.argv[1:]

    # Service commands that do not need configuration
    if "--stop" in args:
        return stop_background()
    if "--status" in args:
        return show_status()
    if "--uninstall-cron" in args:
        return uninstall_cron()

    if "--regions" in args:
        i = args.index("--regions")
        filt = args[i + 1] if len(args) > i + 1 else ""
        for rid, rtype, name, depth in flatten_regions():
            if not filt or filt.lower() in name.lower():
                print(f"{'  ' * depth}{rid:>6}  {rtype:<12} {name}")
        return

    cfg = Config()

    if "--probe" in args:
        print(json.dumps(api_get(f"/alerts/{cfg.region_id}"), ensure_ascii=False, indent=2))
        print("global status:", get_global_status())
        return

    if "--setup" in args or not cfg.is_complete():
        if not sys.stdin.isatty():
            log.error("Configuration incomplete and no terminal for the setup wizard. "
                      "Run '%s --setup' interactively once, or set TG_BOT_TOKEN, TG_CHAT_ID, "
                      "REGION_ID via environment.", Path(__file__).name)
            sys.exit(1)
        run_setup(read_env_file())
        cfg = Config()
        if fcntl is not None and "--install-cron" not in args and "--background" not in args:
            print("How should the bot run?")
            print("  1) Autostart on boot (crontab @reboot) and start in background now")
            print("  2) Start in background now, no autostart")
            print("  3) Run here in this terminal (Ctrl+C to stop)")
            print("  4) Don't start now")
            choice = input("Choose [1]: ").strip() or "1"
            if choice == "1":
                if install_cron():
                    start_background()
                return
            if choice == "2":
                start_background()
                return
            if choice == "4":
                return

    if "--test" in args:
        sys.exit(0 if send_telegram(cfg, "✅ Тестове повідомлення від kyiv_air_alert_bot") else 1)

    if "--install-cron" in args:
        if install_cron():
            start_background()
        return
    if "--background" in args:
        start_background()
        return

    if not acquire_lock():
        log.info("Another copy is already running (pid %s) — exiting.", running_pid())
        return
    monitor(cfg)


if __name__ == "__main__":
    main()