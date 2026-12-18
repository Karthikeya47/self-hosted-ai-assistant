"""Incremental Gmail ingestion with SQLite checkpoints and no saved raw mail."""

import json
import logging
import time

from gmail_auth import ACCOUNTS, get_access_token
from gmail_reader import (
    GmailHTTPError,
    GmailMessageError,
    get_message,
    list_message_ids,
)

_BATCH = 12
_BACKFILL_LIMIT = 80
_BACKFILL_SECONDS = 30 * 24 * 60 * 60
_INDEX_DELAY = 600
_RECEIVED = "-in:sent -in:drafts -in:spam -in:trash"
_RELEVANT = (
    "{deadline due assignment submit submission meeting registration register "
    "hackathon CTF workshop internship apply exam seminar event invitation}"
)


def _initialize(db, account, now):
    cutoff = now - _INDEX_DELAY
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS gmail_sync_cursor (
                account TEXT NOT NULL,
                lane TEXT NOT NULL,
                start_time INTEGER NOT NULL,
                end_time INTEGER,
                page_token TEXT,
                pending TEXT,
                next_page_token TEXT,
                scanned INTEGER NOT NULL DEFAULT 0,
                overlap_seconds INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (account, lane)
            )
        """)
        columns = {column["name"] for column in db.execute("PRAGMA table_info(gmail_sync_cursor)")}
        if "overlap_seconds" not in columns:
            db.execute("""
                ALTER TABLE gmail_sync_cursor ADD COLUMN overlap_seconds INTEGER NOT NULL DEFAULT 600
            """)
            db.execute("UPDATE gmail_sync_cursor SET overlap_seconds = 1 WHERE lane = 'backfill'")
        db.execute("""
            CREATE TABLE IF NOT EXISTS gmail_sync_seen (
                account TEXT NOT NULL,
                message_id TEXT NOT NULL,
                PRIMARY KEY (account, message_id)
            )
        """)
        db.execute("""
            INSERT OR IGNORE INTO gmail_sync_cursor(account, lane, start_time, overlap_seconds)
            VALUES (?, 'forward', ?, 1)
        """, (account, now))
        db.execute("""
            INSERT OR IGNORE INTO gmail_sync_cursor(account, lane, start_time, end_time, overlap_seconds)
            VALUES (?, 'backfill', ?, ?, 1)
        """, (account, now - _BACKFILL_SECONDS, now))
        db.execute("""
            INSERT OR IGNORE INTO gmail_sync_cursor(account, lane, start_time, overlap_seconds)
            VALUES (?, 'catchup', ?, 1)
        """, (account, now - _INDEX_DELAY))
        # Legacy idle cursors can rewind immediately. Active cursors must
        # finish with their original query before changing the lower bound.
        db.execute("""
            UPDATE gmail_sync_cursor
            SET start_time = start_time - overlap_seconds + 1, overlap_seconds = 1
            WHERE account = ? AND lane = 'forward' AND end_time IS NULL AND overlap_seconds > 1
        """, (account,))
        db.execute("""
            UPDATE gmail_sync_cursor SET end_time = ?
            WHERE account = ? AND lane = 'forward' AND end_time IS NULL AND start_time < ?
        """, (now, account, now))
        db.execute("""
            UPDATE gmail_sync_cursor SET end_time = ?
            WHERE account = ? AND lane = 'catchup' AND end_time IS NULL AND start_time < ?
        """, (cutoff, account, cutoff))


def _scan_page(db, account, lane, token, budget, consume):
    cursor = db.execute("""
        SELECT * FROM gmail_sync_cursor WHERE account = ? AND lane = ?
    """, (account, lane)).fetchone()
    backfill = lane == "backfill"
    if cursor["end_time"] is None or not budget:
        return 0, 0

    scanned = cursor["scanned"]
    if cursor["pending"] is None:
        overlap = cursor["overlap_seconds"]
        query = (
            f"{_RECEIVED} after:{cursor['start_time'] - overlap} before:{cursor['end_time']}"
        )
        if backfill:
            query += f" {_RELEVANT}"
        try:
            pending, next_token = list_message_ids(token, query, _BATCH, cursor["page_token"])
        except GmailHTTPError as error:
            if error.status == 400 and cursor["page_token"]:
                # Expired page token. Replay the same window and skip known IDs.
                with db:
                    db.execute("""
                        UPDATE gmail_sync_cursor SET page_token = NULL
                        WHERE account = ? AND lane = ?
                    """, (account, lane))
            raise
        with db:
            db.execute("""
                UPDATE gmail_sync_cursor SET pending = ?, next_page_token = ?
                WHERE account = ? AND lane = ?
            """, (json.dumps(pending), next_token, account, lane))
    else:
        pending = json.loads(cursor["pending"])
        next_token = cursor["next_page_token"]

    delivered = attempted = 0
    remaining = pending
    # A page is already bounded to 12 IDs. Previously seen IDs have no
    # message-fetch cost and must not spend a slot in the download budget.
    for index, message_id in enumerate(pending):
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("Invalid message ID in Gmail checkpoint")
        if backfill and scanned == _BACKFILL_LIMIT:
            break
        known = db.execute("""
            SELECT 1 FROM gmail_sync_seen WHERE account = ? AND message_id = ?
        """, (account, message_id)).fetchone()
        record = None
        if not known:
            if attempted == budget:
                break
            attempted += 1
            try:
                record = get_message(token, message_id)
            except GmailHTTPError as error:
                if error.status != 404:
                    raise
            except GmailMessageError:
                logging.getLogger(__name__).warning(
                    "Skipped one unreadable Gmail message for account %s.", account
                )
            if backfill:
                scanned += 1
        remaining = pending[index + 1:]
        with db:
            if not known:
                db.execute("""
                    INSERT INTO gmail_sync_seen(account, message_id) VALUES (?, ?)
                """, (account, message_id))
            if record is not None:
                consume(record)
                delivered += 1
            db.execute("""
                UPDATE gmail_sync_cursor SET pending = ?, scanned = ?
                WHERE account = ? AND lane = ?
            """, (json.dumps(remaining), scanned, account, lane))

    if not remaining or (backfill and scanned == _BACKFILL_LIMIT):
        with db:
            if next_token and (not backfill or scanned < _BACKFILL_LIMIT):
                db.execute("""
                    UPDATE gmail_sync_cursor
                    SET page_token = ?, pending = NULL, next_page_token = NULL
                    WHERE account = ? AND lane = ?
                """, (next_token, account, lane))
            else:
                db.execute("""
                    UPDATE gmail_sync_cursor
                    SET start_time = end_time - overlap_seconds + 1,
                        end_time = NULL, page_token = NULL, overlap_seconds = 1,
                        pending = NULL, next_page_token = NULL
                    WHERE account = ? AND lane = ?
                """, (account, lane))
    return attempted, delivered


def sync(db, account, consume):
    """Deliver up to 12 IDs for one account and return the number consumed.

    The caller serializes sync runs. Consume writes derived records using db,
    without committing the transaction or sending external messages.
    """
    if account not in ACCOUNTS:
        raise ValueError("Unknown Gmail account.")
    _initialize(db, account, int(time.time()))
    token = get_access_token(account)
    backfill_active = db.execute("""
        SELECT end_time IS NOT NULL FROM gmail_sync_cursor WHERE account = ? AND lane = 'backfill'
    """, (account,)).fetchone()[0]
    catchup_active = db.execute("""
        SELECT end_time IS NOT NULL FROM gmail_sync_cursor WHERE account = ? AND lane = 'catchup'
    """, (account,)).fetchone()[0]
    forward_budget = _BATCH - backfill_active - catchup_active
    scanned, delivered = _scan_page(db, account, "forward", token, forward_budget, consume)
    historical_scanned, historical = _scan_page(
        db, account, "backfill", token, _BATCH - scanned - catchup_active, consume
    )
    _, catchup = _scan_page(
        db, account, "catchup", token, _BATCH - scanned - historical_scanned, consume
    )
    return delivered + historical + catchup
