"""Test OpenRouter free routing with synthetic mail only."""

import argparse
import contextlib
import getpass
import json
import os
import re
import sys
import tempfile
import time
import warnings
from pathlib import Path

import requests

KEY_PATH = Path.home() / ".local" / "state" / "lenassistant" / "openrouter.key"
ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "openrouter/free"
KEY_FORMAT = re.compile(r"sk-or-[A-Za-z0-9_-]+")

MAIL = [
    {
        "id": "extension",
        "subject": "Updated application deadline",
        "body": "The old 2027-02-05 application deadline has been extended to 2027-02-12.",
    },
    {
        "id": "hackathon",
        "subject": "Campus hackathon registration",
        "body": "Register by 2027-03-03. The hackathon takes place on 2027-03-17.",
    },
    {
        "id": "undated",
        "subject": "Project showcase sign-up",
        "body": "Please sign up using the form. We will announce the deadline soon.",
    },
]
EXPECTED = {
    "extension": {"deadline": "2027-02-12", "event_date": None},
    "hackathon": {"deadline": "2027-03-03", "event_date": "2027-03-17"},
    "undated": {"deadline": None, "event_date": None},
}
INSTRUCTIONS = (
    'Return one JSON object with the single key "items" whose value is a list. '
    'Each item must have exactly "id", "deadline", and "event_date". '
    "Keep the supplied IDs and include all items once. Dates must be YYYY-MM-DD or null. "
    "Use the updated date when a deadline is extended. Keep a registration deadline "
    "separate from an event date. Use null whenever the date is unspecified."
)


class TrialError(Exception):
    """A safe error with no key or raw provider response."""


def setup() -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("OpenRouter API key: ").strip()
    except (getpass.GetPassWarning, EOFError, OSError):
        raise TrialError("Run key setup in an interactive terminal.") from None
    if not KEY_FORMAT.fullmatch(key):
        raise TrialError("Invalid OpenRouter key format.")
    temporary = None
    try:
        KEY_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=KEY_PATH.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            os.chmod(temporary, 0o600)
            file.write(key + "\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(KEY_PATH)
    except OSError:
        raise TrialError("Could not write the OpenRouter key file.") from None
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
    print("OpenRouter key saved.")


def _load_key() -> str:
    try:
        with KEY_PATH.open(encoding="utf-8") as file:
            if os.fstat(file.fileno()).st_mode & 0o077:
                raise TrialError("Set permissions on openrouter.key to 0600.")
            key = file.read().strip()
    except (OSError, UnicodeError):
        raise TrialError("Could not read the OpenRouter key. Run setup first.") from None
    if not KEY_FORMAT.fullmatch(key):
        raise TrialError("Invalid OpenRouter key format. Run setup again.")
    return key


def _validate(content: str) -> dict[str, bool]:
    try:
        payload = json.loads(content)
        if not isinstance(payload, dict) or set(payload) != {"items"}:
            raise ValueError
        items = payload["items"]
        if not isinstance(items, list) or len(items) != len(EXPECTED):
            raise ValueError
        dates = {}
        for item in items:
            if not isinstance(item, dict) or set(item) != {"id", "deadline", "event_date"}:
                raise ValueError
            mail_id = item["id"]
            if not isinstance(mail_id, str) or mail_id not in EXPECTED or mail_id in dates:
                raise ValueError
            dates[mail_id] = {key: item[key] for key in ("deadline", "event_date")}
    except (TypeError, ValueError):
        raise TrialError("Model output did not match the required JSON structure.") from None
    return {mail_id: dates[mail_id] == expected for mail_id, expected in EXPECTED.items()}


def test() -> bool:
    key = _load_key()
    body = {
        "model": MODEL,
        "provider": {
            "data_collection": "deny",
            "zdr": True,
            "max_price": {"prompt": 0, "completion": 0, "request": 0},
        },
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "messages": [
            {"role": "system", "content": INSTRUCTIONS},
            {"role": "user", "content": json.dumps(MAIL)},
        ],
    }
    start = time.monotonic()
    try:
        response = requests.post(
            ENDPOINT,
            headers={"Authorization": f"Bearer {key}"},
            json=body,
            timeout=(10, 45),
            allow_redirects=False,
        )
    except requests.RequestException:
        raise TrialError(f"OpenRouter request failed after {time.monotonic() - start:.2f} s.") from None
    elapsed = time.monotonic() - start
    if response.status_code != 200:
        raise TrialError(f"OpenRouter returned HTTP {response.status_code} after {elapsed:.2f} s.")
    try:
        payload = response.json()
        model = payload["model"]
        if (
            not isinstance(model, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.:-]+", model)
            or key in model
        ):
            raise ValueError
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError):
        raise TrialError(f"Invalid OpenRouter response after {elapsed:.2f} s.") from None
    print(f"Model {model} | latency {elapsed:.2f} s")
    results = _validate(content)
    for mail_id, passed in results.items():
        print(f"{mail_id} {'PASS' if passed else 'FAIL'}")
    passed = all(results.values())
    print(f"Trial {'PASS' if passed else 'FAIL'}")
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("setup", "test"))
    args = parser.parse_args()
    try:
        if args.command == "setup":
            setup()
        elif not test():
            sys.exit(1)
    except TrialError as exc:
        print(f"FAIL. {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("OpenRouter trial cancelled.", file=sys.stderr)
        sys.exit(130)
