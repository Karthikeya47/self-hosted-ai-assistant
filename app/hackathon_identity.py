"""Match hackathon opening alerts across inboxes and public sources."""

import re
from urllib.parse import urlsplit

from agenda import fingerprint

_PLATFORM_LINK = re.compile(
    r"https?://(?:[\w-]+\.devfolio\.co|(?:www\.|api\.)?unstop\.com|"
    r"(?:[\w-]+\.)?devpost\.com)/?[^\s<>\"')]*", re.IGNORECASE)


def url_alias(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    if host in {"unstop.com", "api.unstop.com"}:
        match = re.fullmatch(r"/(?:hackathons|competitions)/(?:[^/]+-)?(\d+)", path)
        if match:
            return "unstop:" + match[1]
    if re.fullmatch(r"[\w-]+\.devfolio\.co", host) and host not in {"guide.devfolio.co", "api.devfolio.co"}:
        return "devfolio:" + host
    if re.fullmatch(r"(?:[\w-]+\.)?devpost\.com", host) and host not in {"devpost.com", "help.devpost.com"}:
        return "devpost:" + host
    return None


def email_alias(text):
    aliases = {alias for match in _PLATFORM_LINK.finditer(text)
               if (alias := url_alias(match[0].rstrip(".,;")))}
    return next(iter(aliases)) if len(aliases) == 1 else None


def title_alias(title, cutoff_day):
    title = re.sub(r"[\W_]+", " ", title.casefold()).strip()
    title = re.sub(r"^(?:(?:registration(?:s)? (?:is |are )?open|register now) )+|"
                   r" (?:registration(?:s)? (?:is |are )?open|register now)$", "", title)
    return "title:" + fingerprint(title + ":" + cutoff_day) if cutoff_day and len(title) >= 8 else None


def register_opening(db, prefix, aliases, cutoff_day):
    """Attach aliases to a prior opening, or claim a slot in the caller's write transaction."""
    db.execute("""CREATE TABLE IF NOT EXISTS hackathon_open_alias (
        alias TEXT PRIMARY KEY, prefix TEXT NOT NULL
    )""")
    aliases = {alias for alias in aliases if alias}
    prefixes = {prefix}
    for alias in aliases:
        match = db.execute("SELECT prefix FROM hackathon_open_alias WHERE alias=?", (alias,)).fetchone()
        if match:
            prefixes.add(match[0])
    # Match alerts already sent by the original mail worker before aliases existed.
    if cutoff_day:
        for row in db.execute("SELECT topic,title FROM agenda WHERE kind='deadline' AND day=?", (cutoff_day,)):
            if title_alias(row["title"], cutoff_day) in aliases:
                prefixes.add(f"hackathon-open:{row['topic']}:")
    for candidate in sorted(prefixes):
        if db.execute("SELECT 1 FROM queue WHERE event_key GLOB ? AND state!='superseded'",
                      (candidate + "*",)).fetchone():
            prefix = candidate
            already_queued = True
            break
    else:
        already_queued = False
    db.executemany("""INSERT INTO hackathon_open_alias VALUES (?,?)
        ON CONFLICT(alias) DO UPDATE SET prefix=excluded.prefix""",
        [(alias, prefix) for alias in aliases])
    return not already_queued
