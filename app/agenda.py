"""Durable agenda and notification policy. All wall-clock times are in India."""
import hashlib
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from assistant import STATE, enqueue

IST = ZoneInfo("Asia/Kolkata")
ACCOUNTS = ("personal", "college")


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agenda_alias (thread TEXT PRIMARY KEY, topic TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS completed (topic TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS snoozes (topic TEXT PRIMARY KEY, until_epoch INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS agenda (
            topic TEXT PRIMARY KEY, title TEXT NOT NULL, account TEXT NOT NULL,
            kind TEXT NOT NULL, day TEXT, clock TEXT, detail TEXT NOT NULL,
            received INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS inbox_health (
            account TEXT PRIMARY KEY, success INTEGER, failed_since INTEGER
        );
        CREATE TABLE IF NOT EXISTS analysis (
            id INTEGER PRIMARY KEY, topic TEXT NOT NULL UNIQUE, snippet TEXT NOT NULL,
            received INTEGER NOT NULL, attempts INTEGER DEFAULT 0, retry INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS ai_budget (day TEXT PRIMARY KEY, requests INTEGER);
    """)


def fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def save(db, topic, title, account, kind, day, clock, detail, received):
    old = db.execute("SELECT * FROM agenda WHERE topic=?", (topic,)).fetchone()
    if old:
        if received < old["received"]:
            return
        if kind == "review" and old["day"]:
            return
        if old["day"] == day and not clock:
            clock = old["clock"]
        if (old["day"], old["clock"], old["kind"]) != (day, clock, kind):
            db.execute("""UPDATE queue SET state='superseded'
                WHERE state='pending' AND (event_key GLOB ? OR event_key GLOB ?)""",
                (f"alert:{topic}:*", f"snooze:{topic}:*"))
            db.execute("DELETE FROM snoozes WHERE topic=?", (topic,))
    if kind == "cancelled":
        db.execute("UPDATE queue SET state='superseded' WHERE state='pending' AND event_key GLOB ?",
                   (f"hackathon-open:{topic}:*",))
    db.execute("""INSERT OR REPLACE INTO agenda VALUES (?,?,?,?,?,?,?,?,?)""",
               (topic, title, account, kind, day, clock, detail, received, kind != "cancelled"))


def label(row):
    suffix = f" · {row['detail']}" if row["detail"] else ""
    return f"{row['title']}{suffix} ({row['account']}) · #{row['topic'][:7]}"


def renewal_notice(db, now):
    # The two Gmail grants were issued under Google's External Testing mode.
    if not db.execute("SELECT 1 FROM metadata WHERE name='oauth_testing' AND value='yes'").fetchone():
        return
    due = []
    for account in ACCOUNTS:
        path = STATE / f"gmail-{account}.json"
        if path.exists():
            issued = datetime.fromtimestamp(path.stat().st_mtime, IST)
            if timedelta(days=6) <= now - issued < timedelta(days=7):
                due.append((account, int(issued.timestamp())))
    if due:
        names = " and ".join(item[0] for item in due)
        enqueue(db, "oauth:" + fingerprint(str(due)),
                f"Wrench · {names.title()} Gmail access may expire within 24 hours while Google OAuth is in Testing. "
                "Plan to renew read-only access. Saved reminders will continue.", int(now.timestamp()))


def schedule(db, now):
    today = now.date().isoformat()
    epoch = int(now.timestamp())
    renewal_notice(db, now)
    db.execute("""UPDATE queue SET state='expired' WHERE state='pending'
        AND event_key LIKE 'digest:%' AND event_key < ?""", ("digest:" + today,))
    db.execute("""UPDATE queue SET state='expired' WHERE state='pending'
        AND (event_key LIKE 'alert:%' OR event_key LIKE 'snooze:%' OR event_key LIKE 'hackathon-open:%')
        AND CAST(substr(event_key,-10) AS INTEGER)<=?""", (epoch,))
    rows = db.execute("""SELECT * FROM agenda WHERE active=1 AND day>=?
        AND topic NOT IN (SELECT topic FROM completed)
        ORDER BY day, coalesce(clock,'23:59'), title""", (today,)).fetchall()
    upcoming = []
    for row in rows:
        day = date.fromisoformat(row["day"])
        timed = bool(row["clock"])
        at = time.fromisoformat(row["clock"]) if timed else time.max
        end = datetime.combine(day, at, IST)
        if end <= now:
            continue
        when = end.strftime("%d %b, %I:%M %p IST" if timed else "%d %b · check cutoff time")
        category = "Deadline" if row["kind"] == "deadline" else "Event"
        if not timed and category == "Event":
            when = end.strftime("%d %b")
        upcoming.append(f"{category} · {when}\n{label(row)}")
        snooze = db.execute("SELECT until_epoch FROM snoozes WHERE topic=?", (row["topic"],)).fetchone()
        briefing = now.replace(hour=7, minute=0, second=0, microsecond=0)
        if briefing > now:
            briefing -= timedelta(days=1)
        if (category != "Deadline" or row["received"] < briefing.timestamp()
                or end >= briefing + timedelta(days=1)
                or (snooze and snooze[0] >= epoch)):
            continue
        prefix = f"alert:{row['topic']}:"
        cutoff = int(end.timestamp())
        if db.execute("SELECT 1 FROM queue WHERE event_key GLOB ? AND state IN ('sent','uncertain','pending','sending')",
                      (f"{prefix}*:{cutoff}",)).fetchone():
            continue
        enqueue(db, f"{prefix}urgent:{cutoff}",
                f"Wrench · Due before your next briefing\n{when}\n{label(row)}", epoch)

    for account in ACCOUNTS:
        health = db.execute("SELECT * FROM inbox_health WHERE account=?", (account,)).fetchone()
        if health and health["failed_since"] and epoch - health["failed_since"] >= 1800:
            enqueue(db, f"sync:{account}:{health['failed_since']}",
                    f"Wrench · {account} Gmail sync has failed for 30+ minutes. Check connectivity and Google authorization. Saved reminders are still running.", epoch)
    key = "digest:" + today
    if now.hour < 7 or db.execute("SELECT 1 FROM queue WHERE event_key=?", (key,)).fetchone():
        return
    review = db.execute("""SELECT * FROM agenda WHERE kind='review' AND active=1
        AND topic NOT IN (SELECT topic FROM completed)
        AND received>=? ORDER BY received DESC LIMIT 5""", (epoch - 7 * 86400,)).fetchall()
    lines = [now.strftime("Wrench · %a %d %b · IST")]
    for account in ACCOUNTS:
        last = db.execute("SELECT success FROM inbox_health WHERE account=?", (account,)).fetchone()
        if not last or not last[0] or epoch - last[0] > 1800:
            lines.append(f"{account.title()} Gmail may be out of date.")
    lines.extend(upcoming[:12] or ["No confirmed upcoming dates in saved mail."])
    if len(upcoming) > 12:
        lines.append(f"+ {len(upcoming)-12} later items")
    if review:
        lines.append("Check in Gmail\n" + "\n".join("• " + label(r) for r in review))
    enqueue(db, key, "\n\n".join(lines)[:3900], epoch)
