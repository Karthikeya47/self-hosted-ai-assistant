"""Render a fake daily report through the production scheduler."""

import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from agenda import IST, fingerprint, initialize, save, schedule
from assistant import open_store


def main():
    now = datetime(2030, 1, 14, 7, tzinfo=IST)
    now_epoch = int(now.timestamp())
    entries = [
        ("Submit the sample ML lab notebook", "college", "deadline", "2030-01-14", "17:00", ""),
        ("Register for Riverbend Build Weekend", "personal", "deadline", "2030-01-18", None, ""),
        ("Student developer meetup", "college", "event", "2030-01-19", "10:00", ""),
        ("Project expo circular", "college", "review", None, None, "Check schedule in Gmail"),
    ]
    with TemporaryDirectory() as directory, closing(open_store(Path(directory))) as db:
        initialize(db)
        with db:
            db.executemany("INSERT INTO inbox_health(account,success) VALUES (?,?)",
                           [(account, now_epoch) for account in ("personal", "college")])
            for title, account, kind, day, clock, detail in entries:
                save(db, fingerprint(title), title, account, kind, day, clock, detail, now_epoch)
            schedule(db, now)
        print(db.execute("SELECT body FROM queue WHERE event_key LIKE 'digest:%'").fetchone()[0])


if __name__ == "__main__":
    main()
