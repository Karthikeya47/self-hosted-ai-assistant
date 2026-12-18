"""Fetch mail in bounded batches. Keep the minute timer independent of network calls."""
import fcntl
import os
import re
import time
from contextlib import closing
from datetime import datetime, timedelta
from datetime import time as wall_time

import ai_batch
from agenda import ACCOUNTS, IST, fingerprint, initialize, save
from assistant import STATE, enqueue, open_store
from hackathon_identity import email_alias, register_opening, title_alias
from mail_filter import prepare
from mail_sync import sync

CUTOFF = re.compile(r"\b(?:due(?! to)|deadline|last date|closes|extended to|(?:register|apply|submit|complete|registration|submission|confirm) (?:by|before|until))\b", re.IGNORECASE)
CLOCK = re.compile(r"\b([01]?\d|2[0-3])(?::([0-5]\d))?\s*(am|pm)?\s*(ist|utc|gmt)?\b", re.IGNORECASE)


def local_time(text, match, day):
    tail = text[match.end():][:42].split("\n", 1)[0]
    tail = ai_batch.DATE_EXPRESSION.split(tail, maxsplit=1)[0]
    clock = CLOCK.search(tail)
    if not clock or not (clock[2] or clock[3]) or re.search(r"\b(?:pst|est|pdt|edt|cet|bst)\b", tail):
        return day, None
    hour = int(clock[1])
    if clock[3]:
        if not 1 <= hour <= 12:
            return day, None
        hour = hour % 12 + 12 * (clock[3].lower() == "pm")
    when = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=int(clock[2] or 0))
    if (clock[4] or "").lower() in ("utc", "gmt"):
        when += timedelta(hours=5, minutes=30)
    return when.date(), when.strftime("%H:%M")


def cutoff_date(text, dated):
    """Select a date on the same line as an explicit cutoff, if unique."""
    candidates = []
    for match, day in dated:
        start = text.rfind("\n", 0, match.start()) + 1
        end = text.find("\n", match.end())
        line = text[start:end if end >= 0 else len(text)]
        if CUTOFF.search(line):
            candidates.append((match, day))
    return candidates[0] if len({day for _, day in candidates}) == 1 else None


def title_for(record, fallback):
    # A compact subject stays on the host and the owner's private Telegram chat.
    value = re.sub(r"(?i)^(?:(?:re|fwd?|reminder|updated|extended):\s*)+", "", record["subject"])
    value = re.sub(r"(?i)\S*(?:@|https?://|www\.|\.com\b|\.in\b)\S*|\b\w*\d{5,}\w*\b", "", value)
    value = " ".join(c for c in value.split() if c.isprintable())
    return value[:78] if len(value) >= 5 else fallback.title()


def queue_hackathon_open(db, topic, title, account, received, cutoff, link_alias):
    now = datetime.now(IST)
    expires = received + timedelta(days=7)
    deadline = "Check the original email for the cutoff."
    if cutoff:
        day, clock = cutoff
        at = wall_time.fromisoformat(clock) if clock else wall_time.max
        expires = min(expires, datetime.combine(day, at, IST))
        deadline = day.strftime("Register by %d %b")
        deadline += f", {clock} IST" if clock else " · check cutoff time"
    if expires <= now:
        return
    prefix = f"hackathon-open:{topic}:"
    cutoff_day = cutoff[0].isoformat() if cutoff else None
    if not register_opening(db, prefix, (link_alias, title_alias(title, cutoff_day)), cutoff_day):
        return
    enqueue(db, f"{prefix}{int(expires.timestamp())}",
            f"Wrench · Hackathon registration open\n{title} ({account} Gmail)\n{deadline}",
            int(now.timestamp()))


def ingest(db, account, record):
    received = record["received"].astimezone(IST)
    stamp = int(received.timestamp())
    topic = fingerprint(account + ":" + record["thread_id"])
    # Link later replies and repeated announcements to a reviewed agenda item.
    alias = db.execute("SELECT topic FROM agenda_alias WHERE thread=?", (topic,)).fetchone()
    if alias:
        topic = alias[0]
    if db.execute("SELECT 1 FROM completed WHERE topic=?", (topic,)).fetchone():
        return
    old = db.execute("SELECT * FROM agenda WHERE topic=?", (topic,)).fetchone()
    if old and old["received"] >= stamp:
        return
    if old and re.search(r"(?i)\b(cancelled|canceled|withdrawn|postponed)\b", record["subject"]):
        save(db, topic, old["title"], account, "cancelled", None, None, "", stamp)
        db.execute("DELETE FROM analysis WHERE topic=?", (topic,))
        return
    mail = prepare(record)
    if not mail:
        return
    title = title_for(record, mail["kind"])
    normalized = re.sub(r"\W+", " ", title.casefold()).strip()
    if not old and len(normalized) >= 14:
        previous = db.execute("SELECT topic FROM agenda WHERE title=? COLLATE NOCASE AND active=1",
                              (title,)).fetchone()
        if previous:
            db.execute("INSERT OR IGNORE INTO agenda_alias VALUES(?,?)", (topic, previous[0]))
            topic = previous[0]
            if db.execute("SELECT 1 FROM completed WHERE topic=?", (topic,)).fetchone():
                return
    text = mail["text"]
    if re.search(r"(?i)\b(cancelled|canceled|withdrawn|postponed)\b", record["subject"]):
        return
    if re.search(r"\b(cancelled|canceled|postponed|no longer)\b", text):
        save(db, topic, title, account, "cancelled", None, None, "", stamp)
        db.execute("DELETE FROM analysis WHERE topic=?", (topic,))
        save(db, topic, title, account, "review", None, None, "Check schedule change", stamp)
        return
    matches = list(ai_batch.DATE_EXPRESSION.finditer(text))
    resolved = [(m, ai_batch._resolve_date(m, received.date())) for m in matches]
    resolved = [(m, day) for m, day in resolved if day]
    dated = [(m, day) for m, day in resolved if day >= received.date()]
    if not dated and (matches or stamp < time.time() - 7 * 86400):
        return
    if not dated and not mail.get("registration_open") and not re.search(r"\b(assignment|deadline|submission|exam|examination|hackathon|ctf|meeting|interview|notice|circular)\b", text):
        return
    db.execute("DELETE FROM analysis WHERE topic=?", (topic,))
    dates = {day for _, day in dated}
    cutoff = cutoff_date(text, dated)
    deadline = local_time(text, *cutoff) if cutoff else None
    if mail.get("registration_open"):
        opening_cutoff = cutoff_date(text, resolved)
        queue_hackathon_open(db, topic, title, account, received,
                             local_time(text, *opening_cutoff) if opening_cutoff else deadline,
                             email_alias(record["body"]))
    if deadline:
        day, clock = deadline
        save(db, topic, title, account, "deadline", day.isoformat(), clock, "", stamp)
        return
    event_signal = re.compile(r"\b(?:starts?|scheduled|meeting|interview|exam|event|hackathon|ctf|contest|conference|webinar|workshop|seminar)\b", re.IGNORECASE)
    event_grounded = any(event_signal.search(text[text.rfind("\n", 0, m.start()) + 1:
        text.find("\n", m.end()) if "\n" in text[m.end():] else len(text)])
        for m, _ in dated)
    if len(dates) == 1 and event_grounded and mail["kind"] in ("event", "meeting", "CTF", "hackathon"):
        match, day = dated[-1]
        day, clock = local_time(text, match, day)
        save(db, topic, title, account, "event", day.isoformat(), clock, "", stamp)
        return
    else:
        save(db, topic, title, account, "review", None, None, "", stamp)
    if dated or len(text.split()) >= 4:
        db.execute("INSERT INTO analysis(topic,snippet,received) VALUES(?,?,?)", (topic, text, stamp))


def enrich(db, now):
    db.execute("DELETE FROM analysis WHERE topic IN (SELECT topic FROM completed)")
    rows = db.execute("""SELECT a.*,g.account,g.title FROM analysis a JOIN agenda g USING(topic)
        WHERE retry<=? AND attempts<3 AND g.active=1 ORDER BY a.received DESC LIMIT 6""",
        (int(now.timestamp()),)).fetchall()
    if not rows:
        return
    day = now.date().isoformat()
    with db:
        db.execute("INSERT OR IGNORE INTO ai_budget VALUES(?,0)", (day,))
        # Reserve for all three possible attempts, even when the first succeeds.
        if not db.execute("UPDATE ai_budget SET requests=requests+3 WHERE day=? AND requests<45", (day,)).rowcount:
            return
    inputs = [{"id": i, "text": row["snippet"], "received": datetime.fromtimestamp(row["received"], IST).date()}
              for i, row in enumerate(rows)]
    try:
        results = ai_batch.analyze(inputs)
    except ai_batch.BatchError as error:
        print("Analysis deferred:", error)
        with db:
            db.executemany("UPDATE analysis SET attempts=attempts+1,retry=? WHERE id=?",
                           [(int(now.timestamp()) + 1800, r["id"]) for r in rows])
        return
    with db:
        for result in results:
            row = rows[result["id"]]
            kind = result["type"]
            if kind in ("deadline", "event"):
                text = row["snippet"]
                match = next(m for m in ai_batch.DATE_EXPRESSION.finditer(text)
                             if m[0] in result["evidence"])
                day = datetime.fromisoformat(result["date"]).date()
                day, clock = local_time(text, match, day)
                if kind == "deadline" and not CUTOFF.search(text):
                    kind = "review"
                    day, clock = None, None
                save(db, row["topic"], row["title"], row["account"], kind,
                     day.isoformat() if day else None, clock, result["brief"], row["received"])
            elif kind == "skip":
                db.execute("UPDATE agenda SET active=0 WHERE topic=? AND kind='review'", (row["topic"],))
            elif kind == "review":
                db.execute("UPDATE agenda SET detail=? WHERE topic=? AND kind='review'",
                           (result["brief"], row["topic"]))
            db.execute("DELETE FROM analysis WHERE id=?", (row["id"],))
    print("Validated model results:", len(results))


def run(db):
    initialize(db)
    request = db.execute("SELECT value FROM metadata WHERE name='mail_request'").fetchone()
    statuses = []
    before = dict(db.execute("SELECT topic,received FROM agenda")) if request else {}
    for account in ACCOUNTS:
        try:
            count = sync(db, account, lambda record, source=account: ingest(db, source, record))
            statuses.append(f"{account.title()} · {count} previously unprocessed messages read")
            print(account, "messages processed:", count, flush=True)
        except Exception as error:  # noqa: BLE001 - keep the other inbox live and redact API errors
            statuses.append(f"{account.title()} · check incomplete, will retry automatically")
            print(account, "sync error:", type(error).__name__, flush=True)
            with db:
                db.execute("""INSERT INTO inbox_health(account,failed_since) VALUES(?,?)
                    ON CONFLICT(account) DO UPDATE SET failed_since=coalesce(failed_since,excluded.failed_since)""",
                    (account, int(time.time())))
        else:
            with db:
                db.execute("INSERT OR REPLACE INTO inbox_health VALUES(?,?,NULL)", (account, int(time.time())))
                db.execute("UPDATE queue SET state='resolved' WHERE state='pending' AND event_key GLOB ?",
                           (f"sync:{account}:*",))
    enrich(db, datetime.now(IST))
    if request:
        today = datetime.now(IST).date().isoformat()
        rows = db.execute("""SELECT * FROM agenda WHERE active=1 AND (day IS NULL OR day>=?)
            ORDER BY day IS NULL,day,clock,title""", (today,))
        items = [f"{row['day'] or 'Check date'} {row['clock'] or ''} · {row['title']}"
                 for row in rows if before.get(row["topic"]) != row["received"]]
        lines = ["Inbox check", *statuses, "", *(items[:10] or ["No new actionable items found in this pass."])]
        if len(items) > 10:
            lines.append(f"+ {len(items)-10} more")
        with db:
            enqueue(db, f"reply:mail:{request[0]}", "\n".join(lines)[:3900], int(time.time()))
            db.execute("DELETE FROM metadata WHERE name='mail_request' AND value=?", (request[0],))


if __name__ == "__main__":
    os.umask(0o077)
    with (STATE / "inbox.lock").open("a") as lock, closing(open_store(STATE)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(db)
