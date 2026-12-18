"""Local reminder queue and host monitoring for lenlaptop."""
import argparse
import fcntl
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import telegram_bot
from health import read_health

ZONE = ZoneInfo("Asia/Kolkata")
STATE = Path.home() / ".local/state/lenassistant"


def open_store(directory):
    db = sqlite3.connect(directory / "assistant.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS queue (
            id INTEGER PRIMARY KEY,
            event_key TEXT UNIQUE NOT NULL,
            body TEXT NOT NULL,
            due INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_try INTEGER NOT NULL DEFAULT 0,
            receipt INTEGER
        );
        CREATE INDEX IF NOT EXISTS dispatch ON queue(state, due);
        CREATE TABLE IF NOT EXISTS active_alerts (
            name TEXT PRIMARY KEY, started INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT);
    """)
    return db


def enqueue(db, key, body, due):
    db.execute(
        "INSERT OR IGNORE INTO queue(event_key,body,due) VALUES(?,?,?)",
        (key, body, due),
    )


def monitor(db, now, summary, alerts):
    with db:
        previous = dict(db.execute("SELECT name, started FROM active_alerts"))
        for name, body in alerts.items():
            if name not in previous:
                db.execute("INSERT INTO active_alerts VALUES (?,?)", (name, now))
                enqueue(db, f"health:{name}:{now}", f"Lenovo · {body}", now)
        for name in previous.keys() - alerts.keys():
            key = f"health:{name}:{previous[name]}"
            db.execute("DELETE FROM active_alerts WHERE name=?", (name,))
            # Suppress obsolete alerts when power or connectivity returns.
            updated = db.execute(
                "UPDATE queue SET state='resolved' WHERE event_key=? AND state='pending'",
                (key,),
            )
            if not updated.rowcount:
                enqueue(db, f"resolved:{key}", f"Lenovo · {name} cleared. {summary}", now)


def dispatch(db, directory, now, replies_only=False):
    # Only the timer worker holds the dispatch lock. An interrupted send
    # may have reached Telegram, so leave it for manual review.
    with db:
        db.execute("UPDATE queue SET state='uncertain' WHERE state='sending'")
    if not telegram_bot.configured(directory):
        return
    rows = db.execute("""
        SELECT id,body,attempts FROM queue
        WHERE state='pending' AND due<=? AND next_try<=?
        AND (?=0 OR event_key LIKE 'reply:%')
        ORDER BY due,id LIMIT 5
    """, (now, now, replies_only)).fetchall()
    for row in rows:
        with db:
            if not db.execute("UPDATE queue SET state='sending' WHERE id=? AND state='pending'",
                              (row["id"],)).rowcount:
                continue
        try:
            receipt = telegram_bot.send(directory, row["body"])
        except telegram_bot.DeliveryError as error:
            state = "uncertain" if error.uncertain else "pending"
            delay = min(3600, 60 * 2 ** min(row["attempts"], 6))
            with db:
                db.execute("""
                    UPDATE queue SET state=?, attempts=attempts+1, next_try=? WHERE id=?
                """, (state, now + delay, row["id"]))
            print(f"Delivery {row['id']} {state}: {error}", flush=True)
            break
        with db:
            db.execute("UPDATE queue SET state='sent',receipt=? WHERE id=?",
                       (receipt, row["id"]))


def backup(db, directory, day, force=False):
    last = db.execute("SELECT value FROM metadata WHERE name='backup'").fetchone()
    if last and last[0] == day.isoformat() and not force:
        return
    backups = directory / "backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    temporary = backups / "snapshot.tmp"
    with closing(sqlite3.connect(temporary)) as copy:
        db.backup(copy)
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("Backup failed integrity check")
    temporary.replace(backups / f"weekday-{day.weekday()}.sqlite3")
    with db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES ('backup',?)", (day.isoformat(),))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("tick", "status", "backup", "pair", "test"):
        commands.add_parser(action)
    remind = commands.add_parser("remind")
    remind.add_argument("when", help="Local time YYYY-MM-DDTHH:MM in India")
    remind.add_argument("text")
    args = parser.parse_args()
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == "pair":
        try:
            telegram_bot.pair(STATE)
        except telegram_bot.DeliveryError as error:
            parser.error(str(error))
        return
    with closing(open_store(STATE)) as db:
        now = int(time.time())
        if args.action in {"test", "remind"}:
            due = now
            body = "Lenovo assistant is online. Telegram delivery works."
            if args.action == "remind":
                try:
                    due = int(datetime.strptime(args.when, "%Y-%m-%dT%H:%M").replace(tzinfo=ZONE).timestamp())
                except ValueError:
                    parser.error("Enter YYYY-MM-DDTHH:MM")
                body = args.text.strip()
                if not 1 <= len(body) <= 2000:
                    parser.error("Enter 1 to 2000 characters")
            with db:
                enqueue(db, f"manual:{due}:{body}", body, due)
            print("Queued. Check status for delivery.")
            return
        if args.action == "status":
            print(read_health()[0])
            print("Telegram paired:", telegram_bot.configured(STATE))
            print("Last backup:", db.execute("SELECT max(value) FROM metadata WHERE name='backup'").fetchone()[0])
            for state, count in db.execute("SELECT state,count(*) FROM queue GROUP BY state"):
                print(state, count)
            for row in db.execute("SELECT id,due FROM queue WHERE state='uncertain'"):
                print("Check Telegram for item", row["id"], datetime.fromtimestamp(row["due"], ZONE))
            return
        with (STATE / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.action == "tick":
                monitor(db, now, *read_health())
                import agenda
                agenda.initialize(db)
                with db:
                    agenda.schedule(db, datetime.fromtimestamp(now, ZONE))
                dispatch(db, STATE, now)
            backup(db, STATE, datetime.now(ZONE).date(), force=args.action == "backup")


if __name__ == "__main__":
    main()
