"""Pair and send messages through a dedicated Telegram bot."""

import contextlib
import getpass
import json
import os
import re
import secrets
import tempfile
import time
import warnings
from http.client import HTTPException
from pathlib import Path
from urllib import error, request

CONFIG_NAME = "telegram.json"
TOKEN_PATTERN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")


class DeliveryError(Exception):
    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _call(token: str, method: str, data: dict, timeout: int = 15):
    req = request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
            result = json.load(response)
    except error.HTTPError as exc:
        status = exc.code
        exc.close()
        if status in (400, 401, 403, 404, 409, 429):
            raise DeliveryError(f"Telegram rejected {method} (HTTP {status}).") from None
        raise DeliveryError(
            f"Telegram returned HTTP {status} for {method}.", uncertain=True
        ) from None
    except error.URLError:
        # urllib wraps connection setup failures before a response is read.
        raise DeliveryError("Could not connect to Telegram.") from None
    except (OSError, ValueError, HTTPException):
        raise DeliveryError(
            f"Telegram did not return a usable response for {method}.", uncertain=True
        ) from None

    if isinstance(result, dict) and result.get("ok") is True and "result" in result:
        return result["result"]
    if isinstance(result, dict) and result.get("ok") is False:
        raise DeliveryError(f"Telegram rejected {method}.")
    raise DeliveryError(f"Telegram returned an unexpected response for {method}.", uncertain=True)


def _load(directory: Path) -> tuple[str, int]:
    try:
        config = json.loads((directory / CONFIG_NAME).read_text(encoding="utf-8"))
        token = config["token"]
        chat_id = config["chat_id"]
        if (isinstance(token, str) and TOKEN_PATTERN.fullmatch(token)
                and type(chat_id) is int and chat_id > 0):
            return token, chat_id
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise DeliveryError("Telegram pairing is missing or invalid.")


def configured(directory: Path) -> bool:
    try:
        _load(directory)
    except DeliveryError:
        return False
    return True


def _save(directory: Path, token: str, chat_id: int) -> None:
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=directory, encoding="utf-8", delete=False
        ) as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            json.dump({"token": token, "chat_id": chat_id}, file)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(directory / CONFIG_NAME)
    except OSError:
        raise DeliveryError("Could not save Telegram pairing.") from None
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def pair(directory: Path) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Dedicated Telegram bot token: ").strip()
    except (getpass.GetPassWarning, EOFError, OSError):
        raise DeliveryError("Run Telegram pairing in an interactive terminal.") from None
    if not TOKEN_PATTERN.fullmatch(token):
        raise DeliveryError("The Telegram bot token format is invalid.")
    bot = _call(token, "getMe", {})
    username = bot.get("username") if isinstance(bot, dict) else None
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]+", username):
        raise DeliveryError("Telegram did not return a valid bot username.")

    nonce = secrets.token_urlsafe(24)
    print(f"Open https://t.me/{username}?start={nonce} and press Start.")
    print(f"You can also send /start {nonce} in a private chat with @{username}.")
    deadline = time.monotonic() + 300
    offset = 0
    while (remaining := deadline - time.monotonic()) > 0:
        timeout = min(20, max(1, int(remaining)))
        updates = _call(
            token,
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message"]},
            timeout=timeout + 5,
        )
        if not isinstance(updates, list):
            raise DeliveryError("Telegram returned an unexpected update response.")
        for update in updates:
            if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                raise DeliveryError("Telegram returned an unexpected update response.")
            offset = max(offset, update["update_id"] + 1)
            message = update.get("message")
            if not isinstance(message, dict):
                continue
            chat = message.get("chat")
            if not isinstance(chat, dict):
                continue
            chat_id = chat.get("id")
            incoming = message.get("text", "")
            if (
                chat.get("type") == "private"
                and type(chat_id) is int
                and chat_id > 0
                and isinstance(incoming, str)
                and secrets.compare_digest(incoming.encode(), f"/start {nonce}".encode())
            ):
                _save(directory, token, chat_id)
                print("Telegram pairing saved.")
                return
    raise DeliveryError("Telegram pairing expired. Run pairing again for a fresh link.")


def send(directory: Path, text: str) -> int:
    token, chat_id = _load(directory)
    result = _call(token, "sendMessage", {"chat_id": chat_id, "text": text,
                                         "link_preview_options": {"is_disabled": True}})
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if type(message_id) is not int:
        raise DeliveryError("Telegram did not return a message ID.", uncertain=True)
    return message_id
