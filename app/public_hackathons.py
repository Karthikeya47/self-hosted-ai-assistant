"""Check public sources for Bengaluru hackathon registrations."""

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, time, timedelta
from urllib.parse import urlsplit

from agenda import IST, fingerprint, initialize
from assistant import STATE, enqueue, open_store
from hackathon_identity import register_opening, title_alias, url_alias

FEED = "https://techsnap.in/hackathons/feed.json"
DEVFOLIO = "https://devfolio.co/hackathons?time_frame=application_open"
UNSTOP = ("https://unstop.com/api/public/opportunity/search-result"
          "?opportunity=hackathons&per_page=50&oppstatus=open")
SOURCE_LINKS = {"Techsnap": "https://techsnap.in/hackathons",
                "Devfolio": DEVFOLIO, "Unstop": "https://unstop.com/hackathons"}
LOCAL_CITY = re.compile(r"\b(?:bengaluru|bangalore)\b", re.IGNORECASE)
NEXT_DATA = re.compile(rb'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL)
VENUE_LINE = re.compile(r"(?im)^.{0,16}\b(?:venue|location)\b[^\n]{0,200}")


def feed_time(value, *, end_of_day=False):
    if value is None:
        return None
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time.max if end_of_day else time.min, IST)
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("Feed timestamp is missing its offset")
    return timestamp.astimezone(IST)


def refresh(db, items, now, source="Techsnap"):
    local_count = queued = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        for item in items:
            if not LOCAL_CITY.search(item.get("city") or "") or item.get("mode") not in {"in_person", "hybrid"}:
                continue
            local_count += 1
            title = " ".join(item["title"].split())
            listing = urlsplit(item["url"])
            if not title or listing.scheme != "https" or not listing.hostname:
                continue
            identity = listing.path.rstrip("/") if source == "Techsnap" else listing.netloc + listing.path
            prefix = f"hackathon-open:public-{fingerprint(identity)}:"
            opens = feed_time(item.get("registration_opens"))
            cutoff = feed_time(item.get("application_deadline"), end_of_day=True)
            start = feed_time(item.get("start_date"))
            event_end = feed_time(item.get("end_date") or item.get("start_date"), end_of_day=True)
            if item["registration_status"] != "open" or (opens and opens > now) or (
                    cutoff and cutoff <= now) or (event_end and event_end <= now):
                db.execute("UPDATE queue SET state='superseded' WHERE state='pending' AND event_key GLOB ?",
                           (prefix + "*",))
                continue
            apply_url = item.get("apply_url") or item["url"]
            target = urlsplit(apply_url)
            if target.scheme != "https" or not target.hostname or target.username or any(c.isspace() for c in apply_url):
                apply_url = item["url"]
            cutoff_day = cutoff.date().isoformat() if cutoff else None
            aliases = (url_alias(item["url"]), url_alias(apply_url), title_alias(title, cutoff_day))
            if not register_opening(db, prefix, aliases, cutoff_day):
                continue
            lines = ["Wrench · Bengaluru hackathon registration open", title[:180]]
            if start:
                lines.append("Event starts " + start.strftime("%d %b %Y"))
            if cutoff:
                fmt = "%d %b %Y" if len(item["application_deadline"]) == 10 else "%d %b %Y, %H:%M IST"
                lines.append("Register by " + cutoff.strftime(fmt))
            lines.extend([apply_url, f"Source: {source} · {SOURCE_LINKS[source]}"])
            expires = min(cutoff, event_end) if cutoff and event_end else cutoff or event_end or now + timedelta(days=1)
            enqueue(db, f"{prefix}{int(expires.timestamp())}", "\n".join(lines), int(now.timestamp()))
            queued += 1
    return local_count, queued


def fetch(url):
    return subprocess.run(
        ["/usr/bin/curl", "-4", "--fail", "--silent", "--show-error", "--max-time", "7",
         "--max-filesize", "2000000", "--user-agent", "WrenchPersonalAssistant/1.0", url],
        check=True, capture_output=True,
    ).stdout


def unstop_items():
    for page in range(1, 7):
        result = json.loads(fetch(f"{UNSTOP}&page={page}"))["data"]
        for item in result["data"]:
            address = item.get("address_with_country_logo") or {}
            city = address.get("city") or address.get("address") or ""
            registration = item.get("regnRequirements") or {}
            if item["regn_open"] != 1 or not LOCAL_CITY.search(city) or item["region"] not in {"offline", "hybrid"}:
                continue
            path = item["public_url"]
            if not re.fullmatch(r"hackathons/[\w-]+", path):
                continue
            yield {"city": city, "mode": "hybrid" if item["region"] == "hybrid" else "in_person",
                   "title": item["title"], "url": "https://unstop.com/" + path,
                   "registration_status": "open", "registration_opens": registration.get("start_regn_dt"),
                   "application_deadline": registration.get("end_regn_dt"), "end_date": item.get("end_date")}
        if page >= result["last_page"]:
            break


def devfolio_page(url):
    match = NEXT_DATA.search(fetch(url))
    if not match:
        raise ValueError("Devfolio page data missing")
    return json.loads(match[1])["props"]["pageProps"]


def devfolio_items():
    queries = devfolio_page(DEVFOLIO)["dehydratedState"]["queries"]
    rows = next(q["state"]["data"]["open_hackathons"] for q in queries
                if "open_hackathons" in (q["state"].get("data") or {}))
    urls = [f"https://{row['slug']}.devfolio.co/" for row in rows
            if row["type"] == "HACKATHON" and row["timezone"] in {"Asia/Kolkata", "Asia/Calcutta"}
            and re.fullmatch(r"[a-z0-9-]+", row["slug"])]
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = [(url, pool.submit(devfolio_page, url)) for url in urls]
        for url, future in pending:
            try:
                item = future.result()["hackathon"]
                settings = item["settings"]
                location = " ".join(filter(None, (item.get("city"), item.get("location"),
                                                   *VENUE_LINE.findall(item.get("desc") or ""))))
                hybrid = settings.get("is_hybrid")
                if (item["is_online"] and not hybrid) or not LOCAL_CITY.search(location):
                    continue
                yield {"city": location, "mode": "hybrid" if hybrid else "in_person",
                       "title": item["name"], "url": url,
                       "registration_status": "open", "registration_opens": settings.get("reg_starts_at"),
                       "application_deadline": settings.get("reg_ends_at"), "start_date": item.get("starts_at"),
                       "end_date": item.get("ends_at")}
            except (subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                print(f"Devfolio listing unavailable: {type(error).__name__}", flush=True)


def main():
    with closing(open_store(STATE)) as db:
        initialize(db)
        now = datetime.now(IST)
        last = db.execute("SELECT value FROM metadata WHERE name='devfolio_scan'").fetchone()
        sources = {"Techsnap": lambda: json.loads(fetch(FEED))["items"], "Unstop": unstop_items}
        if not last or now.timestamp() - int(last[0]) >= 6 * 3600:
            sources["Devfolio"] = devfolio_items
        for source, items in sources.items():
            try:
                listings = list(items())
                local_count, queued = refresh(db, listings, now, source)
                print(f"{source}: {local_count} Bengaluru listings, {queued} new registration alerts", flush=True)
                if source == "Devfolio":
                    with db:
                        db.execute("INSERT OR REPLACE INTO metadata VALUES('devfolio_scan',?)",
                                   (str(int(now.timestamp())),))
            except (subprocess.SubprocessError, ValueError, KeyError, TypeError, StopIteration) as error:
                print(f"{source} scan incomplete: {type(error).__name__}", flush=True)


if __name__ == "__main__":
    main()
