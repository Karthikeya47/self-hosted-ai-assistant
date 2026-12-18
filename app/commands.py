"""Read the saved Wrench agenda and handle explicit reminder commands."""

import re
import shutil
from datetime import date, datetime, time, timedelta
from pathlib import Path

from agenda import IST, label
from assistant import enqueue
from health import read_health

HELP = """Wrench · Telegram commands
/checkmail · Check personal and college Gmail now
/today · /tomorrow · /week · /deadlines
/hackathons · /ctf · /brief · /health · /usage
/done ID · /undo ID · /snooze ID 2h
/remind 30m text · /remind YYYY-MM-DD HH:MM text
Dates and times use IST. Use the seven-character ID shown beside an item."""
READS = {"today", "tomorrow", "week", "deadlines", "hackathons", "ctf", "brief", "health", "usage"}
NATURAL_REMINDER = re.compile(
    r"remind me in ([0-9]{1,5}) (minutes?|hours?|days?) to (.+)", re.IGNORECASE | re.DOTALL
)


def _duration(value):
    match = re.fullmatch(r"([0-9]{1,5})([mhd])", value, re.IGNORECASE)
    if not match or not int(match[1]):
        return None
    return timedelta(seconds=int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2].lower()])


def _end(row):
    if not row["day"]:
        return None
    cutoff = time.fromisoformat(row["clock"]) if row["clock"] else time.max
    return datetime.combine(date.fromisoformat(row["day"]), cutoff, IST)


def _stamp(when):
    return when.strftime("%d %b %Y, %H:%M IST")


def _suppress(db, topic, state):
    db.execute("""UPDATE queue SET state=? WHERE state='pending'
        AND (event_key GLOB ? OR event_key GLOB ?)""",
        (state, f"alert:{topic}:*", f"snooze:{topic}:*"))


def _change(db, command, args, now, update_id):
    fields = args.lower().split()
    expected = 2 if command == "snooze" else 1
    if fields:
        fields[0] = fields[0].removeprefix("#")
    if len(fields) != expected or not re.fullmatch(r"[0-9a-f]{7}", fields[0]):
        return "Usage /snooze ID 2h" if command == "snooze" else f"Usage /{command} ID"
    short = fields[0]
    rows = db.execute("SELECT * FROM agenda WHERE topic GLOB ? LIMIT 2", (short + "*",)).fetchall()
    if len(rows) > 1:
        return "That ID matches multiple items. No changes made."
    if not rows or not rows[0]["active"]:
        return "No active item matches that ID."
    row = rows[0]
    topic = row["topic"]
    if command == "done":
        db.execute("INSERT OR IGNORE INTO completed(topic) VALUES (?)", (topic,))
        db.execute("DELETE FROM snoozes WHERE topic=?", (topic,))
        _suppress(db, topic, "completed")
        return f"Marked {short} done. Use /undo {short} to restore it."
    if command == "undo":
        changed = db.execute("DELETE FROM completed WHERE topic=?", (topic,)).rowcount
        if not changed:
            return f"{short} was already open."
        db.execute("DELETE FROM queue WHERE state='completed' AND event_key GLOB ?",
                   (f"alert:{topic}:*",))
        return f"Restored {short} to the agenda."
    if db.execute("SELECT 1 FROM completed WHERE topic=?", (topic,)).fetchone():
        return f"{short} is done. Use /undo {short} before snoozing it."
    duration = _duration(fields[1])
    if duration is None:
        return "Use a positive duration such as 30m, 2h, or 1d."
    end = _end(row)
    when = now + duration
    if end is None or when >= end:
        return "The snooze must end before a confirmed cutoff."
    due = int(when.timestamp())
    db.execute("""INSERT INTO snoozes(topic,until_epoch) VALUES (?,?)
        ON CONFLICT(topic) DO UPDATE SET until_epoch=excluded.until_epoch""", (topic, due))
    _suppress(db, topic, "superseded")
    cutoff = _stamp(end) if row["clock"] else end.strftime("%d %b %Y · check cutoff time")
    enqueue(db, f"snooze:{topic}:{update_id}:{int(end.timestamp())}",
            f"Wrench · Snoozed reminder\n{label(row)}\n{cutoff}", due)
    return f"Snoozed {short} until {_stamp(when)}."


def _remind(db, args, now, update_id):
    parts = args.split(maxsplit=2)
    duration = _duration(parts[0]) if parts else None
    if duration and len(parts) >= 2:
        when = now + duration
        body = args.split(maxsplit=1)[1]
    elif len(parts) == 3 and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", " ".join(parts[:2])):
        try:
            when = datetime.strptime(" ".join(parts[:2]), "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        except ValueError:
            return "Choose a valid date and time in IST."
        body = parts[2]
    else:
        return "Usage /remind 30m text or /remind YYYY-MM-DD HH:MM text"
    if when <= now:
        return "Choose a future time."
    if len(body) > 500:
        return "Keep reminder text within 500 characters."
    enqueue(db, f"telegram-reminder:{update_id}", f"Wrench · Your reminder\n{body}", int(when.timestamp()))
    return f"Reminder set for {_stamp(when)}."


def _agenda(db, command, now):
    today = now.date()
    rows = db.execute("""SELECT a.*, s.until_epoch FROM agenda a
        LEFT JOIN snoozes s ON s.topic=a.topic
        WHERE a.active=1 AND NOT EXISTS (SELECT 1 FROM completed c WHERE c.topic=a.topic)
        AND (a.day>=? OR a.day IS NULL)
        ORDER BY a.day IS NULL,a.day,coalesce(a.clock,'23:59'),a.title""",
        (today.isoformat(),))
    titles = []
    for row in rows:
        end = _end(row)
        if end and end <= now:
            continue
        day = end.date() if end else None
        if command == "today" and day != today:
            continue
        if command == "tomorrow" and day != today + timedelta(days=1):
            continue
        if command in {"week", "brief"} and day and day >= today + timedelta(days=7):
            continue
        if command in {"week", "deadlines"} and day is None:
            continue
        if command == "deadlines" and row["kind"] != "deadline":
            continue
        keywords = {"hackathons": r"\bhackathons?\b", "ctf": r"\b(?:ctfs?|capture the flag)\b"}
        if command in keywords and not re.search(keywords[command], label(row), re.IGNORECASE):
            continue
        when = (_stamp(end) if row["clock"] else end.strftime("%d %b")) if end else "Check Gmail"
        until = row["until_epoch"]
        snoozed = ""
        if until and until > now.timestamp():
            snoozed = f" · snoozed until {_stamp(datetime.fromtimestamp(until, IST))}"
        titles.append(f"{when}{snoozed}\n{label(row)[:240]}")
    if not titles:
        return "No matching open items in the saved agenda."
    count = len(titles)
    if count > 12:
        titles = titles[:12] + [f"+ {count - 12} more items"]
    return f"Wrench · {command.title()} · IST\n\n" + "\n\n".join(titles)


def health_summary(db):
    summary, alerts = read_health()
    lines = ["Wrench · Lenovo", *summary.split(" | "), *alerts.values()]
    mem = Path("/proc/meminfo")
    if mem.exists():
        available = re.search(r"MemAvailable:\s*(\d+)", mem.read_text())
        if available:
            lines.append(f"RAM available {int(available[1]) // 1024} MiB")
    lines.append(f"Disk free {shutil.disk_usage('/').free // 2**30} GiB")
    for row in db.execute("SELECT * FROM inbox_health ORDER BY account"):
        last = _stamp(datetime.fromtimestamp(row["success"], IST)) if row["success"] else "never"
        warning = " · retrying" if row["failed_since"] else ""
        lines.append(f"{row['account'].title()} Gmail · {last}{warning}")
    backup = db.execute("SELECT value FROM metadata WHERE name='backup'").fetchone()
    if backup:
        lines.append(f"Local backup · {backup[0]}")
    return "\n".join(lines)


def handle(db, text, now, update_id) -> str:
    """Handle one private Telegram message inside the caller's transaction."""
    text = text.strip()
    command, _, args = text.partition(" ")
    command = command.lower().split("@", 1)[0]
    if command.startswith("/"):
        command = command[1:]
    else:
        match = NATURAL_REMINDER.fullmatch(text)
        if match:
            return _remind(db, f"{match[1]}{match[2][0].lower()} {match[3]}", now, update_id)
        command = {
            "this week": "week", "what's today": "today", "what's tomorrow": "tomorrow",
            "what's this week": "week", "system health": "health", "brief me": "brief",
            "upcoming deadlines": "deadlines", "upcoming hackathons": "hackathons",
            "what's due today": "today", "what's due this week": "week",
            "what do i have tomorrow": "tomorrow", "how is the laptop": "health",
            "what are my deadlines": "deadlines", "what's on today": "today",
        }.get(text.lower().rstrip("?"), text.lower().rstrip("?"))
        if command not in READS:
            return HELP
    if command in {"done", "undo", "snooze"}:
        return _change(db, command, args, now, update_id)
    if command == "remind":
        return _remind(db, args, now, update_id)
    if command == "checkmail" or (command == "check" and args.strip().lower() == "mail"):
        db.execute("INSERT OR IGNORE INTO metadata VALUES('mail_request',?)", (str(update_id),))
        return "Checking personal and college Gmail. I’ll send the result here."
    if command == "health":
        return health_summary(db)
    if command == "usage":
        row = db.execute("SELECT requests FROM ai_budget WHERE day=?", (now.date().isoformat(),)).fetchone()
        return f"AI usage today (IST): {row[0] if row else 0} request slots reserved."
    return _agenda(db, command, now) if command in READS else HELP
