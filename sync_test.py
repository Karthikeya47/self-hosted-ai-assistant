import re
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).with_name("app")))
import mail_sync
from gmail_reader import GmailHTTPError, GmailMessageError


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.now = 2_000_000_000
        self.mail = {}
        self.fetched = []
        self.delivered = []
        self.startPatch(patch.object(mail_sync.time, "time", side_effect=lambda: self.now))
        self.startPatch(patch.object(mail_sync, "get_access_token", return_value="fake"))
        self.startPatch(patch.object(mail_sync, "list_message_ids", side_effect=self.list_ids))
        self.startPatch(patch.object(mail_sync, "get_message", side_effect=self.get_message))

    def startPatch(self, override):
        self.addCleanup(override.stop)
        override.start()

    def list_ids(self, token, query, limit, page_token):
        if "{deadline" in query:
            return [], None
        lower = int(re.search(r"after:(\d+)", query)[1])
        upper = int(re.search(r"before:(\d+)", query)[1])
        ids = sorted(self.mail, key=self.mail.get, reverse=True)
        ids = [message_id for message_id in ids if lower < self.mail[message_id] < upper]
        offset = int(page_token or 0)
        return ids[offset:offset + limit], str(offset + limit) if len(ids) > offset + limit else None

    def get_message(self, token, message_id):
        self.fetched.append(message_id)
        if message_id == "malformed":
            raise GmailMessageError("Unreadable message")
        if message_id == "deleted":
            raise GmailHTTPError(404)
        if message_id == "transient":
            raise GmailHTTPError(503)
        return {"id": message_id}

    def sync(self):
        return mail_sync.sync(self.db, "personal", lambda record: self.delivered.append(record["id"]))

    def test_busy_catchup_does_not_starve_forward(self):
        self.sync()
        for run in range(4):
            for ordinal in range(10):
                self.mail[f"{run}-{ordinal}"] = self.now + ordinal + 1
            self.now += 60
            self.assertEqual(self.sync(), 10)
        # Discover one message after its forward window. Catchup paginates
        # over more than 12 other IDs while current messages keep flowing.
        self.mail["late"] = self.now - 210
        for run in range(4, 15):
            self.mail[f"{run}-new"] = self.now + 1
            self.now += 60
            self.sync()
            self.assertIn(f"{run}-new", self.delivered)
        self.assertIn("late", self.delivered)
        self.assertEqual(len(self.fetched), len(set(self.fetched)))

    def test_malformed_and_deleted_skip_but_transient_retries(self):
        self.sync()
        self.mail.update(malformed=self.now + 4, deleted=self.now + 3,
                         transient=self.now + 2, good=self.now + 1)
        self.now += 60
        with self.assertLogs("mail_sync", level="WARNING"), self.assertRaises(GmailHTTPError):
            self.sync()
        self.assertEqual(self.fetched, ["malformed", "deleted", "transient"])
        fetch = self.get_message
        with patch.object(mail_sync, "get_message",
                          side_effect=lambda token, ident: {"id": ident} if ident == "transient"
                          else fetch(token, ident)):
            self.assertEqual(self.sync(), 2)
        self.assertEqual(self.delivered, ["transient", "good"])
        self.assertEqual(self.fetched, ["malformed", "deleted", "transient", "good"])


if __name__ == "__main__":
    unittest.main()
