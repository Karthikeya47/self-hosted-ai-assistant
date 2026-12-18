"""Minimize mail content before any external model request."""
import re
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

from ai_batch import DATE_EXPRESSION

_CATEGORIES = (
    ("CTF", r"ctf|capture the flag"),
    ("hackathon", r"hackathons?"),
    ("event", r"codeforces|competition|contest"),
    ("registration", r"registration|register|sign[ -]?up"),
    ("meeting", r"meetings?|interviews?|standup"),
    ("work", r"assignment|deliverable|task|submission|deadline|submit|exam|examination"),
    ("opportunity", r"internship|scholarship|fellowship|opportunity"),
    ("event", r"conference|webinar|workshop|seminar|event"),
)
_SENSITIVE = re.compile(
    r"\b(?:account|password|passcode|otp|security|verification|verify|"
    r"bank|banking|payment|invoice|transaction|credit card|debit card|"
    r"salary|refund|medical|health|prescription|diagnosis|hospital|"
    r"promotion|discount|coupon|sale|offer expires)\b", re.IGNORECASE)
_HACKATHON = re.compile(r"\b(?:hackathons?|codegeist)\b", re.IGNORECASE)
_REGISTRATION_OPEN = re.compile(
    r"\b(?:(?:registrations?|sign[ -]?ups?)\s+(?:(?:is|are|has|have)\s+)?"
    r"(?:(?:now|officially)\s+)?(?:open(?!\s+(?:on|at|from|next|tomorrow|soon|in)\b)|opened)"
    r"|(?:register|sign up)\s+(?:now|today|here|by|before)\b)\b", re.IGNORECASE)
_REGISTRATION_CLOSED = re.compile(
    r"\b(?:registrations?|sign[ -]?ups?)\s+(?:(?:is|are|has|have)\s+)?"
    r"(?:closed|ended|sold out)\b", re.IGNORECASE)
_HACKATHON_CUTOFF = re.compile(
    r"\b(?:register|apply|submit)\s+(?:by|before)\b|"
    r"\b(?:registration|submission|application)\s+(?:deadline|closes?|ends?|cutoff)\b",
    re.IGNORECASE)
_WORDS = {
    "after", "application", "applications", "apply", "assignment", "at", "attend",
    "attendance", "before", "by", "canceled", "cancelled", "capture", "close",
    "closes", "closing", "competition", "complete", "completed", "conference", "confirm",
    "confirmation", "confirmed", "contest", "ctf", "date", "deadline", "deliverable",
    "due", "end", "ends", "est", "event", "exam", "examination",
    "extended", "fellowship", "flag", "for", "friday", "from", "gmt",
    "hackathon", "hackathons", "instead", "internship", "interview", "interviews", "ist",
    "join", "last", "longer", "meeting", "meetings", "monday", "next",
    "no", "not", "now", "on", "open", "opening", "opens",
    "opportunity", "pending", "postponed", "project", "pst", "qualifier", "register",
    "registration", "reminder", "required", "revised", "round", "saturday", "schedule",
    "scheduled", "scholarship", "seminar", "sign", "signup", "standup", "start",
    "starts", "submission", "submit", "successful", "sunday", "task", "the",
    "thursday", "time", "to", "today", "tomorrow", "tuesday", "until",
    "up", "utc", "venue", "webinar", "wednesday", "workshop",
}
_ACTION = re.compile(
    r"\b(?:due|deadline|submit|submission|register|registration|apply|application|"
    r"meeting|interview|standup|hackathon|ctf|workshop|webinar|conference|seminar|"
    r"event|assignment|deliverable|task|internship|scholarship|fellowship|"
    r"scheduled|starts|closes|tomorrow|exam|examination|extended|cancelled|canceled|postponed|circular|notice)\b", re.IGNORECASE)
_MONTH = r"January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec"
_TOKEN = re.compile(
    rf"(?<![\w-])(?:\d{{4}}-\d{{2}}-\d{{2}}|"
    rf"\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTH})(?:\s*,?\s*\d{{4}})?|"
    rf"\d{{1,2}}:\d{{2}}(?:\s*[ap]m)?|\d{{1,2}}\s*[ap]m|[a-z]+)(?![\w-])", re.IGNORECASE)


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head", "template"}:
            self.hidden.append(tag)
        elif not self.hidden and tag in {"br", "p", "div", "li", "blockquote", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif not self.hidden and tag in {"p", "div", "li", "blockquote", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _plain(value):
    parser = _Text()
    try:
        parser.feed(value)
        parser.close()
        return unescape("".join(parser.parts))
    except (ValueError, AssertionError):
        return ""


def _sanitize(line):
    # Strip common identifiers before tokenizing. Only fixed vocabulary and
    # validated date/time forms may reach the output.
    line = re.sub(r"https?://\S+|www\.\S+|\S+@\S+", " ", line, flags=re.IGNORECASE)
    line = re.sub(r"(?<!\w)\+\d[\d\s().-]{7,}\d(?!\w)|\b\d{10,}\b", " ", line)
    def numeric(match):
        day, month, year = map(int, match.groups())
        if day <= 12 or not 1900 <= year <= 2100:
            return " "
        try:
            return " " + datetime(year, month, day).date().isoformat() + " "
        except ValueError:
            return " "
    line = re.sub(r"(?<![\w/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\w/])", numeric, line)
    def normalize(match):
        if match["iso"] or match["relative"]:
            return match[0]
        day = match["day_first"] or match["day_second"]
        month = match["month_first"] or match["month_second"]
        year = match["year_last"] or match["year_second"]
        digits = re.sub(r"\D", "", year or "")
        if len(digits) == 2:
            digits = "20" + digits
        return f" {day} {month} {digits} "

    line = DATE_EXPRESSION.sub(normalize, line)
    out = []
    for match in _TOKEN.finditer(line):
        token = match.group().strip().lower()
        if token in _WORDS:
            out.append(token)
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", token):
            try:
                datetime.strptime(token, "%Y-%m-%d")
                out.append(token)
            except ValueError:
                pass
        elif re.fullmatch(rf"\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTH})(?:\s*,?\s*\d{{4}})?", token, re.IGNORECASE):
            day = int(re.split(r"\D", token, maxsplit=1)[0])
            year = re.search(r"\d{4}$", token)
            if 1 <= day <= 31 and (not year or 1900 <= int(year.group()) <= 2100):
                out.append(token)
        elif re.fullmatch(r"\d{1,2}:\d{2}(?:\s*[ap]m)?|\d{1,2}\s*[ap]m", token):
            hour = int(re.split(r"\D", token, maxsplit=1)[0])
            minute = re.search(r":(\d{2})", token)
            if 0 <= hour <= 23 and (not minute or int(minute.group(1)) < 60):
                out.append(token)
    return " ".join(out)


def prepare(record: dict) -> dict | None:
    subject = _plain(str(record.get("subject", "")))
    body = _plain(str(record.get("body", "")))
    if re.search(r"(?i)reacted to|hiring interns|high-paying roles|earn inr|is hiring|recommended roles|invitation to connect", subject):
        return None
    # Header fields and signature sections can carry names and addresses.
    lines = []
    for line in body.splitlines():
        if re.match(r"^\s*(?:--\s*$|sent from my |best regards|kind regards|sincerely)", line, re.IGNORECASE):
            break
        if re.match(r"^\s*(?:[>]|(?:from|to|cc|bcc|subject|sent|reply-to):|On .+wrote:|[- ]*Original Message)", line, re.IGNORECASE):
            continue
        lines.append(line)
    if _SENSITIVE.search(subject):
        return None
    lines = [line for line in lines if not _SENSITIVE.search(line)]
    readable = " ".join(" ".join([subject, *lines]).split())
    hackathon = bool(_HACKATHON.search(readable))
    registration_open = (hackathon and bool(_REGISTRATION_OPEN.search(readable))
                         and not _REGISTRATION_CLOSED.search(readable))
    event_update = registration_open or (hackathon and bool(_HACKATHON_CUTOFF.search(readable)))
    if re.search(r"(?i)unsubscribe|manage (?:your )?preferences", body) and not event_update and not re.search(
        r"(?i)\b(hackathon|ctf|codeforces|assignment|competition|conference|deadline|exam|interview|registration|meeting)\b", subject
    ):
        return None
    kind = next((name for name, pattern in _CATEGORIES
                 if re.search(rf"\b(?:{pattern})\b", subject, re.IGNORECASE)), None)
    if hackathon:
        kind = "hackathon"
    if kind is None:
        kind = next((name for name, pattern in _CATEGORIES
                     if re.search(rf"\b(?:{pattern})\b", "\n".join(lines), re.IGNORECASE)), None)
    if kind is None:
        if re.search(r"\b(?:college|university|department|academic)\b.*\b(?:circular|notice)\b|\b(?:circular|notice)\b.*\b(?:college|university|department|academic)\b", subject, re.IGNORECASE):
            return {"text": "academic notice review", "title": "Academic notice", "kind": "work"}
        return None
    snippets = []
    for line in [subject, *lines]:
        if _ACTION.search(line) or DATE_EXPRESSION.search(line) or re.search(r"\b\d{1,2}:\d{2}\b", line):
            safe = _sanitize(line)
            if safe and safe not in snippets:
                snippets.append(safe)
    text = "\n".join(snippets)[:750].strip()
    if not text:
        return None
    return {"text": text, "title": kind, "kind": kind, "registration_open": registration_open}
