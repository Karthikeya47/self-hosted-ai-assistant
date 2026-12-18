"""Synthetic regression checks for inbox parsing."""
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "app"))
if sys.platform == "win32":
    sys.modules.setdefault("fcntl", types.ModuleType("fcntl"))

from agenda import IST, initialize
from ai_batch import DATE_EXPRESSION, _resolve_date
from assistant import open_store
from inbox import cutoff_date, ingest, local_time
from mail_filter import prepare


class InboxTests(unittest.TestCase):
    def test_numeric_dates_and_privacy(self):
        mail = prepare({"subject": "Exam notice for Alice",
                        "body": "Exam on 18/12/2026 at 3pm. Email alice@example.com"})
        self.assertIn("2026-12-18", mail["text"])
        self.assertNotIn("alice", mail["text"])
        self.assertNotIn("example", mail["text"])
        mail = prepare({"subject": "Exam notice", "body": "Exam on 03/04/2027"})
        self.assertNotIn("2027", mail["text"])

    def test_cutoff_separate_from_event(self):
        text = "hackathon starts 2027-01-20 at 10am\nregistration closes 2027-01-15 at 5pm"
        dated = [(m, _resolve_date(m, datetime(2026, 12, 15).date()))
                 for m in DATE_EXPRESSION.finditer(text)]
        match, day = cutoff_date(text, dated)
        self.assertEqual(day.isoformat(), "2027-01-15")
        self.assertEqual(local_time(text, match, day)[1], "17:00")

    def test_no_clock_from_next_line(self):
        text = "exam 2027-01-15\nmeeting at 3pm"
        match = next(DATE_EXPRESSION.finditer(text))
        self.assertIsNone(local_time(text, match, datetime(2027, 1, 15).date())[1])

    def test_attachment_notice(self):
        mail = prepare({"subject": "College circular", "body": "Please see attachment."})
        self.assertEqual(mail["title"], "Academic notice")

    def test_unrelated_and_sensitive(self):
        self.assertIsNone(prepare({"subject": "Bank verification", "body": "Meeting tomorrow"}))
        self.assertIsNone(prepare({"subject": "Shopping sale", "body": "Discount today"}))

    def test_hackathon_opening_with_newsletter_footer(self):
        now = datetime(2026, 12, 15, 17, tzinfo=IST)
        mail = {"subject": "Codegeist 2026", "received": now, "thread_id": "announcement",
                "body": "Hackathon registration is now open!\nRegister by 22 December 2026 at noon.\nUnsubscribe"}
        with TemporaryDirectory() as path, patch("inbox.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            db = open_store(Path(path))
            try:
                initialize(db)
                with db:
                    ingest(db, "personal", mail)
                    ingest(db, "college", {**mail, "thread_id": "forwarded"})
                alerts = db.execute("SELECT body FROM queue WHERE event_key LIKE 'hackathon-open:%'").fetchall()
                self.assertEqual(len(alerts), 1)
                self.assertIn("22 Dec", alerts[0][0])
                self.assertEqual(db.execute("SELECT kind, day FROM agenda").fetchone()[:],
                                 ("deadline", "2026-12-22"))
            finally:
                db.close()

    def test_future_or_closed_registration_does_not_announce_opening(self):
        for body in ("Registration opens on 22 December 2026",
                     "Registration is open from 22 December 2026",
                     "Registration has closed. Register now"):
            with self.subTest(body=body):
                self.assertFalse(prepare({"subject": "Example hackathon", "body": body})["registration_open"])


if __name__ == "__main__":
    unittest.main()
