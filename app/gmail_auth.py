"""Authorize or refresh two read-only Gmail accounts."""

import argparse
import base64
import contextlib
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib import parse, request

STATE_DIRECTORY = Path.home() / ".local" / "state" / "lenassistant"
ACCOUNTS = ("personal", "college")
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
HOST = "127.0.0.1"
PORT = 8765
REDIRECT = f"http://{HOST}:{PORT}/"


class GmailAuthError(Exception):
    """A redacted OAuth or credential error suitable for logs."""


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_json(path):
    try:
        with path.open(encoding="utf-8") as file:
            if os.fstat(file.fileno()).st_mode & 0o077:
                raise GmailAuthError(f"Set permissions on {path.name} to 0600.")
            value = json.load(file)
    except FileNotFoundError:
        raise GmailAuthError(f"Missing {path.name}.") from None
    except (OSError, ValueError):
        raise GmailAuthError(f"Could not read {path.name}.") from None
    if not isinstance(value, dict):
        raise GmailAuthError(f"Invalid JSON object in {path.name}.")
    return value


def _write_json(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            json.dump(value, file)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    except OSError:
        raise GmailAuthError("Could not save Gmail credentials.") from None
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def _client():
    client = _read_json(STATE_DIRECTORY / "google.json").get("installed")
    fields = ("client_id", "client_secret")
    if not isinstance(client, dict) or not all(
        isinstance(client.get(field), str) and client[field] for field in fields
    ):
        raise GmailAuthError("google.json must contain Google Desktop app credentials.")
    return {field: client[field] for field in fields}


def _token_path(account):
    if account not in ACCOUNTS:
        raise GmailAuthError("Unknown Gmail account slot.")
    return STATE_DIRECTORY / f"gmail-{account}.json"


def _google_json(req, failure):
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            value = json.load(response)
    except (OSError, ValueError, HTTPException):
        raise GmailAuthError(failure) from None
    if not isinstance(value, dict):
        raise GmailAuthError(failure)
    return value


def _token(client, grant, expected_scope=None):
    data = parse.urlencode({**client, **grant}).encode("ascii")
    token = _google_json(
        request.Request(TOKEN_URL, data=data),
        "Google OAuth token request failed. Check the desktop client or authorize this account again.",
    )
    scope = token.get("scope", expected_scope)
    if not isinstance(scope, str) or set(scope.split()) != {SCOPE}:
        raise GmailAuthError("Google did not grant only Gmail read-only access.")
    access = token.get("access_token")
    if not isinstance(access, str) or not access or not access.isascii() or any(
        ord(character) < 33 or ord(character) > 126 for character in access
    ):
        raise GmailAuthError("Google did not return a usable access token.")
    return token


def _credential(path, client):
    value = _read_json(path)
    if (
        value.get("client_id") != client["client_id"]
        or value.get("scope") != SCOPE
        or not isinstance(value.get("refresh_token"), str)
        or not value["refresh_token"]
        or not isinstance(value.get("mailbox_digest"), str)
        or len(value["mailbox_digest"]) != 64
    ):
        raise GmailAuthError(f"Authorize the Gmail account for {path.name} again.")
    return value


def get_access_token(account: str) -> str:
    path = _token_path(account)
    client = _client()
    value = _credential(path, client)
    token = _token(
        client,
        {"grant_type": "refresh_token", "refresh_token": value["refresh_token"]},
        expected_scope=value["scope"],
    )
    refreshed = token.get("refresh_token")
    if isinstance(refreshed, str) and refreshed and refreshed != value["refresh_token"]:
        _write_json(path, {**value, "refresh_token": refreshed})
    return token["access_token"]


class OAuthServer(HTTPServer):
    # Limit the time a local connection can hold a callback open.
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def handle_error(self, request, client_address):
        pass


def _receive_code(client_id, state, challenge):
    outcome = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            parsed = parse.urlsplit(self.path)
            params = parse.parse_qs(parsed.query)
            states = params.get("state", [])
            codes = params.get("code", [])
            valid_state = (
                parsed.path == "/"
                and self.headers.get("Host") == f"{HOST}:{PORT}"
                and len(states) == 1
                and secrets.compare_digest(states[0].encode(), state.encode())
            )
            status = 400
            message = b"Invalid OAuth callback."
            if valid_state and params.get("error"):
                outcome["denied"] = True
                message = b"Google authorization failed. Return to the terminal."
            elif valid_state and len(codes) == 1:
                outcome["code"] = codes[0]
                status = 200
                message = b"Callback received. Return to the terminal to check the result."
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(message)

    parameters = {
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent select_account",
    }
    try:
        with OAuthServer((HOST, PORT), Callback) as server:
            server.timeout = 1
            print("Open this Google sign-in URL in the browser on the SSH tunnel client.")
            print(f"{AUTH_URL}?{parse.urlencode(parameters)}", flush=True)
            deadline = time.monotonic() + 300
            while not outcome and time.monotonic() < deadline:
                server.handle_request()
    except OSError:
        raise GmailAuthError("Could not run the Gmail loopback callback on port 8765.") from None
    if outcome.get("denied"):
        raise GmailAuthError("Google authorization was denied.")
    if "code" not in outcome:
        raise GmailAuthError("Gmail authorization timed out.")
    return outcome["code"]


def authorize(account: str) -> None:
    path = _token_path(account)
    client = _client()
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    code = _receive_code(client["client_id"], secrets.token_urlsafe(32), challenge)
    token = _token(client, {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT,
        "code_verifier": verifier,
    })
    refresh_token = token.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise GmailAuthError("Google did not grant offline Gmail access.")

    profile = _google_json(
        request.Request(PROFILE_URL, headers={"Authorization": f"Bearer {token['access_token']}"}),
        "Could not verify the Gmail mailbox through the Gmail API.",
    )
    address = profile.get("emailAddress")
    if not isinstance(address, str) or not address.strip():
        raise GmailAuthError("Google did not return a Gmail mailbox identity.")
    mailbox_digest = hashlib.sha256(address.strip().casefold().encode()).hexdigest()
    other = next(name for name in ACCOUNTS if name != account)
    other_path = _token_path(other)
    other_digest = _credential(other_path, client)["mailbox_digest"] if other_path.exists() else None
    if mailbox_digest == other_digest:
        raise GmailAuthError("That mailbox is already authorized in the other account slot.")
    _write_json(path, {
        "client_id": client["client_id"],
        "scope": SCOPE,
        "refresh_token": refresh_token,
        "mailbox_digest": mailbox_digest,
    })
    print(f"Saved read-only Gmail authorization for {account}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account", choices=ACCOUNTS)
    try:
        authorize(parser.parse_args().account)
    except GmailAuthError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Gmail authorization cancelled.", file=sys.stderr)
        sys.exit(130)
