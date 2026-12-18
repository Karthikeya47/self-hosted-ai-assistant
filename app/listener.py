"""Long-poll Telegram. Commit commands, reply and cursor as one transaction."""
import fcntl
import os
import subprocess
import time
from contextlib import closing
from datetime import datetime

import agenda
import assistant
import commands
import telegram_bot as bot

MENU = {
    "checkmail": "Check both inboxes for new mail",
    "brief": "Upcoming events and work to review",
    "today": "Today's schedule",
    "tomorrow": "Tomorrow's schedule",
    "week": "Next seven days",
    "deadlines": "Upcoming deadlines",
    "hackathons": "Hackathons in your saved agenda",
    "ctf": "CTFs in your saved agenda",
    "remind": "Set a reminder, e.g. /remind 30m Read notes",
    "done": "Mark an item complete using its ID",
    "undo": "Reopen a completed item using its ID",
    "snooze": "Delay a reminder, e.g. /snooze abc1234 2h",
    "health": "Check the Lenovo",
    "usage": "Check AI request budget",
    "help": "List commands and examples",
}


def menu():
    token, owner = bot._load(assistant.STATE)
    scope = {"type": "chat", "chat_id": owner}
    entries = [{"command": key, "description": value} for key, value in MENU.items()]
    bot._call(token, "setMyCommands", {"scope": scope, "commands": entries})
    if bot._call(token, "getMyCommands", {"scope": scope}) != entries:
        raise RuntimeError("Could not verify the private chat menu")
    print("Verified private menu:", len(entries))


def process(db, update, owner, now, earliest):
    uid = update["update_id"]
    message = update.get("message") or {}
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    text = message.get("text")
    allowed = (chat.get("type") == "private" and chat.get("id") == owner
               and sender.get("id") == owner and not sender.get("is_bot")
               and message.get("date", 0) >= earliest and isinstance(text, str)
               and not message.get("forward_origin") and not message.get("via_bot"))
    with db:
        db.execute("BEGIN IMMEDIATE")
        result = db.execute("""INSERT INTO metadata(name,value) VALUES('telegram_offset',?)
            ON CONFLICT(name) DO UPDATE SET value=excluded.value
            WHERE CAST(value AS INTEGER) < ?""", (str(uid + 1), uid + 1))
        if not result.rowcount or not allowed:
            return False
        reply = commands.handle(db, text, now, uid)
        assistant.enqueue(db, f"reply:{uid}", reply[:3900], int(now.timestamp()))
    return True


def listen(db):
    agenda.initialize(db)
    token, owner = bot._load(assistant.STATE)
    with db:
        db.execute("INSERT OR IGNORE INTO metadata VALUES('telegram_start',?)", (str(int(time.time())),))
    earliest = int(db.execute("SELECT value FROM metadata WHERE name='telegram_start'").fetchone()[0])
    delay = 2
    while True:
        row = db.execute("SELECT value FROM metadata WHERE name='telegram_offset'").fetchone()
        try:
            updates = bot._call(token, "getUpdates", {
                "offset": int(row[0]) if row else 0, "timeout": 35,
                "limit": 20, "allowed_updates": ["message"]
            }, timeout=50)
        except bot.DeliveryError as exc:
            print("Telegram poll:", exc, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 120)
            continue
        delay = 2
        for update in updates:
            if process(db, update, owner, datetime.now(agenda.IST), earliest):
                if db.execute("SELECT 1 FROM metadata WHERE name='mail_request'").fetchone():
                    subprocess.run(["systemctl", "--user", "start", "--no-block", "lenassistant-mail.service"],
                                   check=False)
                with (assistant.STATE / "worker.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    assistant.dispatch(db, assistant.STATE, int(time.time()), replies_only=True)


if __name__ == "__main__":
    os.umask(0o077)
    with closing(assistant.open_store(assistant.STATE)) as connection:
        listen(connection)
