"""Read messages from the authenticated mailbox with the gmail.readonly scope."""

import base64
import json
from datetime import UTC, datetime, timedelta
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from urllib.parse import quote, urlencode

_HOST = "gmail.googleapis.com"
_MESSAGES = "/gmail/v1/users/me/messages"
_PAGE_LIMIT = 1024 * 1024
_RAW_RESPONSE_LIMIT = 8 * 1024 * 1024
_BODY_LIMIT = 32_000
_SUBJECT_LIMIT = 1_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class GmailError(RuntimeError):
    """A Gmail failure with no credentials or message content in its text."""


class GmailHTTPError(GmailError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Gmail API returned HTTP {status}.")


class GmailMessageError(GmailError):
    """An individual Gmail message could not be decoded."""


class _ResponseTooLarge(GmailError):
    pass


def _get(connection, token, path, parameters, max_bytes):
    try:
        connection.request(
            "GET",
            f"{path}?{urlencode(parameters)}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with connection.getresponse() as response:
            if response.status == 204 and path == _MESSAGES:
                return {}
            if response.status != 200:
                raise GmailHTTPError(response.status)
            if response.length is not None and response.length > max_bytes:
                raise _ResponseTooLarge("Gmail response exceeded the size limit.")
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise _ResponseTooLarge("Gmail response exceeded the size limit.")
    except GmailError:
        connection.close()
        raise
    except (OSError, HTTPException, ValueError):
        connection.close()
        raise GmailError("Could not complete the Gmail API request.") from None

    try:
        result = json.loads(data)
    except (ValueError, RecursionError):
        raise GmailError("Gmail returned unreadable JSON.") from None
    if not isinstance(result, dict):
        raise GmailError("Gmail returned an invalid response.")
    return result


class _HTMLText(HTMLParser):
    _HIDDEN = frozenset({"script", "style", "head", "title", "template"})
    _BREAK = frozenset({"br", "div", "p", "li", "tr", "blockquote", "section",
                        "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self):
        super().__init__()
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self.hidden.append(tag)
        elif not self.hidden and tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if not self.hidden and tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)

    def text(self):
        lines = (" ".join(line.split()) for line in "".join(self.parts).splitlines())
        return "\n".join(filter(None, lines))


def _body(message):
    pending = [message]
    html = ""
    while pending:
        part = pending.pop()
        if part.get_content_disposition() == "attachment" or part.get_filename() is not None:
            continue
        media_type = part.get_content_type()
        if part.get_content_maintype() == "multipart" and part.is_multipart():
            children = list(part.iter_parts())
            if media_type == "multipart/related":
                root_id = part.get_param("start")
                root = next((child for child in children if child["Content-ID"] == root_id), None)
                if children:
                    pending.append(root if root_id and root is not None else children[0])
            else:
                pending.extend(reversed(children))
            continue
        if media_type != "text/plain" and (media_type != "text/html" or html):
            continue
        payload = part.get_payload(decode=True) or b""
        encoding = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(encoding, errors="replace")
        except (LookupError, UnicodeError):
            text = payload.decode("utf-8", errors="replace")
        if media_type == "text/plain" and text.strip():
            return text.strip()[:_BODY_LIMIT]
        if media_type == "text/html":
            parser = _HTMLText()
            parser.feed(text)
            parser.close()
            html = parser.text()[:_BODY_LIMIT]
    return html


def _message(connection, token, message_id):
    path = f"{_MESSAGES}/{quote(message_id, safe='')}"
    try:
        response = _get(connection, token, path, {
            "format": "raw", "fields": "id,threadId,internalDate,raw",
        }, _RAW_RESPONSE_LIMIT)
    except _ResponseTooLarge:
        # Keep the message and its timestamp when the raw format carries a large attachment.
        response = _get(connection, token, path, {
            "format": "metadata", "metadataHeaders": "Subject",
            "fields": "id,threadId,internalDate,snippet,payload(headers)",
        }, _PAGE_LIMIT)

    try:
        thread_id = response["threadId"]
        if response["id"] != message_id or not isinstance(thread_id, str):
            raise ValueError
        received = _EPOCH + timedelta(milliseconds=int(response["internalDate"]))
        if "raw" in response:
            encoded = response["raw"].encode("ascii")
            raw = base64.b64decode(encoded + b"=" * (-len(encoded) % 4), b"-_", validate=True)
            email = BytesParser(policy=policy.default).parsebytes(raw)
            subject = str(email.get("Subject", ""))
            body = _body(email)
        else:
            headers = response.get("payload", {}).get("headers", [])
            subject = next((header["value"] for header in headers
                            if header["name"].lower() == "subject"), "")
            body = response.get("snippet", "")
        return {
            "id": message_id,
            "thread_id": thread_id,
            "subject": subject[:_SUBJECT_LIMIT],
            "body": body[:_BODY_LIMIT],
            "received": received,
        }
    except (AttributeError, KeyError, LookupError, MessageError, OverflowError,
            RecursionError, TypeError, ValueError):
        raise GmailMessageError("Gmail returned an unreadable message.") from None


def list_message_ids(token: str, query: str, limit: int, page_token=None):
    """Return one page of Gmail message IDs and the next page token."""
    if not token:
        raise GmailError("A Gmail access token is required.")
    parameters = {
        "q": query, "maxResults": min(500, limit), "fields": "messages(id),nextPageToken",
    }
    if page_token:
        parameters["pageToken"] = page_token
    connection = HTTPSConnection(_HOST, timeout=15)
    try:
        page = _get(connection, token, _MESSAGES, parameters, _PAGE_LIMIT)
    finally:
        connection.close()
    entries = page.get("messages", [])
    if not isinstance(entries, list) or len(entries) > limit:
        raise GmailError("Gmail returned an invalid message list.")
    ids = [entry.get("id") if isinstance(entry, dict) else None for entry in entries]
    if any(not isinstance(message_id, str) or not message_id for message_id in ids):
        raise GmailError("Gmail returned an invalid message ID.")
    next_token = page.get("nextPageToken")
    if next_token is not None and (not isinstance(next_token, str) or next_token == page_token):
        raise GmailError("Gmail returned an invalid pagination token.")
    return ids, next_token or None


def get_message(token: str, message_id: str):
    """Read and decode one message."""
    if not token:
        raise GmailError("A Gmail access token is required.")
    connection = HTTPSConnection(_HOST, timeout=15)
    try:
        return _message(connection, token, message_id)
    finally:
        connection.close()


def messages(token: str, query: str, limit: int):
    """Yield up to limit results from Gmail's search, newest first."""
    if limit <= 0:
        return
    if not token:
        raise GmailError("A Gmail access token is required.")

    connection = HTTPSConnection(_HOST, timeout=15)
    selected = {}
    page_tokens = set()
    parameters: dict[str, str | int] = {"q": query, "fields": "messages(id),nextPageToken"}
    try:
        while len(selected) < limit:
            parameters["maxResults"] = min(500, limit - len(selected))
            page = _get(connection, token, _MESSAGES, parameters, _PAGE_LIMIT)
            entries = page.get("messages", [])
            if not isinstance(entries, list):
                raise GmailError("Gmail returned an invalid message list.")
            for entry in entries:
                message_id = entry.get("id") if isinstance(entry, dict) else None
                if not isinstance(message_id, str) or not message_id:
                    raise GmailError("Gmail returned an invalid message ID.")
                if message_id not in selected:
                    selected[message_id] = _message(connection, token, message_id)
                if len(selected) == limit:
                    break
            page_token = page.get("nextPageToken")
            if not page_token:
                break
            if not isinstance(page_token, str) or page_token in page_tokens:
                raise GmailError("Gmail returned an invalid pagination token.")
            page_tokens.add(page_token)
            parameters["pageToken"] = page_token
    finally:
        connection.close()
    yield from sorted(selected.values(), key=lambda message: message["received"], reverse=True)
