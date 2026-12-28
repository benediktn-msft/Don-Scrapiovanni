"""Telegram alerts for tickets listed in the public Wiener Staatsoper calendar.

Run once per minute; the script itself decides when a check is due (every 5-15 minutes,
09:00-16:59 Vienna time). It reads public calendar pages only and never automates the ticket shop.

Flow: main() takes a lock, tick() decides whether a check is due, poll() reads the calendar,
inventory() interprets one performance, update_alert() sends what is new.
The reasons behind the design are in DESIGN.md.
"""
import fcntl
import html
import json
import logging
import os
import random
import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

TZ = ZoneInfo("Europe/Vienna")
SITE = "https://www.wiener-staatsoper.at"
SHOP = "tickets.wiener-staatsoper.at"  # only linked to, never requested
AGENT = "StaatsoperTicketWatcher"
MONTHS = "januar februar maerz april mai juni juli august september oktober november dezember".split()
SALE_HOUR = 10  # sale for the next day's performance opens; people should know before that
STATE = Path(os.environ.get("STATE_FILE") or Path(__file__).with_name("state.json"))


def recipients():
    """TELEGRAM_TOKEN/TELEGRAM_CHAT_ID, then optionally ..._2, ..._3 for more people."""
    found = {}
    while True:
        number = len(found) + 1
        suffix = "" if number == 1 else f"_{number}"
        token, chat = (os.environ.get(key + suffix) for key in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID"))
        if not token or not chat:
            return found
        found[str(number)] = (token, chat)


TARGETS = recipients()


def calendar_url(day):
    """The calendar has one public page per month."""
    return f"{SITE}/kalender/{day.year}/{MONTHS[day.month - 1]}/"


def text(tag):
    """Visible text on one line, without the soft hyphens used in long titles."""
    return " ".join(tag.stripped_strings).replace("\xad", "").strip() if tag else ""


class SourceError(Exception):
    """The site did not give a usable answer. minimum = shortest pause in seconds before the next try."""

    def __init__(self, message, minimum=0):
        super().__init__(message)
        self.minimum = minimum


class NoSeats(SourceError):
    """Understood page: ticket button active, but every listed seat category is sold out."""


def calendar_events(body, day):
    """Performances on one day. Anything unexpected raises, so a redesign is not mistaken for "no shows"."""
    soup = BeautifulSoup(body, "html.parser")
    canonical = soup.select_one('link[rel="canonical"]')
    dates = soup.select(".event-group .sticky-date[data-event]")
    if not canonical or canonical.get("href") != calendar_url(day) or not dates:
        raise SourceError("Unrecognized calendar month or markup")
    events = []
    for stamp in dates:
        number = text(stamp.select_one(".production-date-day"))
        if not number.isdecimal():
            raise SourceError("Unrecognized calendar date")
        if int(number) != day.day:
            continue
        row = soup.find(id=stamp["data-event"])
        title = text(row.select_one("h2.event-title")) if row else ""
        if title.casefold() in {"keine vorstellung", "geschlossen", "spielfrei"}:
            continue
        clock = re.match(r"(\d{1,2}:\d{2})\b", text(stamp.select_one(".production-time")))
        part = row.select_one('[hx-get^="/_ticket-infos/"]') if row else None
        if not title or not clock or not part:
            raise SourceError(f"Incomplete calendar entry {stamp['data-event']}")
        start = datetime.combine(day, datetime.strptime(clock[1], "%H:%M").time(), TZ)
        # The path comes from the page, so only accept the expected shape before requesting it.
        path = part["hx-get"]
        if not re.fullmatch(r"/_ticket-infos/[\w./-]+\.html", path) or ".." in path:
            raise SourceError("Unexpected calendar status URL")
        events.append(dict(id=stamp["data-event"].removeprefix("eventItem"), title=title,
                           start=start.isoformat(), path=path))
    return events


def inventory(body, event_id):
    """Return (shop link, categories with prices), or None if the page clearly says "no tickets".

    Unclear pages raise instead. Treating them as sold out would clear the record of sent
    alerts, and the next readable page would then trigger a duplicate alert.
    """
    soup = BeautifulSoup(body, "html.parser")
    button = soup.select_one(".btn-row a.btn-primary")
    if not button:
        raise SourceError(f"No inventory control for {event_id}")
    label = text(button).casefold()
    if label in {"ausverkauft", "derzeit keine karten", "verkauf beendet"}:
        return None
    href = button.get("href", "")
    url = urlsplit(href)
    if (label not in {"tickets", "karten", "restkarten"} or "disabled" in button.get("class", [])
            or button.get("aria-disabled") == "true" or url.scheme != "https"
            or url.netloc != SHOP or not url.path.startswith("/webshop/")):
        raise SourceError(f"No recognized active sales control for {event_id}")
    panel = soup.find(id=f"offcanvasPrices__{event_id}")
    summary = soup.find(attrs={"data-bs-target": f"#offcanvasPrices__{event_id}"})
    categories = []
    for cat in panel.select(".category:not(.sold-out)") if panel else []:
        price = text(cat.select_one(".category-price"))
        name = cat.find(string=lambda s: s and s.strip(), recursive=False)
        if not name:
            name = text(cat.select_one("[data-price-category]"))
        if name and re.search(r"\d", price):
            categories.append(f"{name.strip()} ({price})")
    # The unpriced standing-room legend is present even on sold-out performances.
    if not categories or not summary or not text(summary).startswith("Verfügbare Kategorien:"):
        sold = panel.select(".category.sold-out") if panel else []
        kind = NoSeats if sold and not categories else SourceError
        raise kind(f"No confirmed priced inventory for {event_id}")
    return href, categories


def retry_after(value, now):
    """Retry-After in seconds; the header may hold a number or a date."""
    if not value:
        return 0
    if value.strip().isdecimal():
        return int(value)
    try:
        return max(0, (parsedate_to_datetime(value) - now).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


def get(session, url, now):
    """Fetch one page. A refusal is respected with a long pause, never worked around."""
    r = session.get(url, timeout=(5, 20), allow_redirects=False)
    if r.status_code != 200 or r.headers.get("cf-mitigated") == "challenge":
        floor = {401: 86400, 403: 86400, 429: 3600}.get(r.status_code, 0)
        if r.headers.get("cf-mitigated") == "challenge":
            floor = 86400
        raise SourceError(f"Public source returned HTTP {r.status_code} or a challenge",
                          max(floor, retry_after(r.headers.get("Retry-After"), now)))
    return r


def save(state, path):
    """Write to a temporary file first, so a crash cannot leave a half-written state."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def notify(name, message):
    """True only if Telegram confirms the message. Errors are logged without the token."""
    token, chat = TARGETS[name]
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": message, "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=(5, 10))
        if r.ok and r.json().get("ok") is True:
            return True
        logging.error("Telegram rejected message for recipient %s (HTTP %d)", name, r.status_code)
    except (requests.RequestException, ValueError) as exc:
        logging.error("Telegram error for recipient %s: %s", name, type(exc).__name__)
    return False


def update_alert(event, result, state, persist, send):
    """Alert each recipient once per performance; a sell-out resets this, so returned tickets alert again."""
    key = event["start"][:10] + ":" + event["id"]
    receipts = state["receipts"]
    if result is None:
        if receipts.pop(key, None) is not None:
            persist()
        return True
    url, categories = result
    start = datetime.fromisoformat(event["start"])
    message = (f"🎫 <b>{html.escape(event['title'])}</b> · {start:%d.%m.%Y, %H:%M}\n"
               f"Öffentlicher Kalender: {html.escape(', '.join(categories))}\n"
               f'<a href="{html.escape(url, quote=True)}">Zum Ticketshop</a>')
    delivered = receipts.setdefault(key, [])
    for name in TARGETS:
        if name not in delivered and send(name, message):
            delivered.append(name)
            persist()  # right after each message, so a failure for one person repeats nothing for the others
            logging.info("Availability sent to recipient %s for %s", name, key)
    return all(name in delivered for name in TARGETS)


def poll(now, state, persist, session, send):
    """One check: today every time, tomorrow until it is settled.

    Before SALE_HOUR tomorrow is part of every check, so the alert arrives ahead of the sale.
    "Sold out" is only final after SALE_HOUR, because tickets may still be added until then.
    """
    today = now.date()
    daykey = today.isoformat()
    if state.get("day") != daykey:
        state.update(day=daykey, catalog={}, tomorrow_done=False, tomorrow_retry=0, robots=None)
        state["receipts"] = {k: v for k, v in state.get("receipts", {}).items() if k[:10] >= daykey}
    if state["robots"] is None:
        r = get(session, SITE + "/robots.txt", now)
        if "user-agent:" not in r.text.lower():
            raise SourceError("Unexpected robots.txt", 86400)
        state["robots"] = r.text
    policy = RobotFileParser()
    policy.parse(state["robots"].splitlines())

    def public(url):
        # A crawl delay or request rate would need a new schedule, so stop and let a human look.
        if not policy.can_fetch(AGENT, url) or policy.crawl_delay(AGENT) or policy.request_rate(AGENT):
            state["robots"] = None
            raise SourceError("Site rules require review before further polling", 86400)
        return get(session, url, now).content

    tomorrow = today + timedelta(days=1)
    days = [today]
    if not state["tomorrow_done"] and now.timestamp() >= state["tomorrow_retry"]:
        days.append(tomorrow)
    pages = {}
    for day in days:
        key = day.isoformat()
        if key not in state["catalog"]:
            url = calendar_url(day)
            if url not in pages:
                pages[url] = public(url)
            state["catalog"][key] = calendar_events(pages[url], day)
        complete = True
        for event in state["catalog"][key]:
            if datetime.fromisoformat(event["start"]) <= now:
                continue
            try:
                body = public(SITE + event["path"])
            except SourceError:
                # The published fragment URL can change. Rediscover it after the cooldown.
                state["catalog"].pop(key)
                raise
            try:
                result = inventory(body, event["id"])
                state["unclear_since"] = None
            except SourceError as exc:
                logging.warning("%s; leaving prior availability unchanged", exc)
                if isinstance(exc, NoSeats):
                    state["unclear_since"] = None
                else:  # the page no longer looks as expected
                    state["unclear_since"] = state.get("unclear_since") or now.timestamp()
                    state["unclear_at"] = now.timestamp()
                # Retry the day-ahead pass later rather than classifying unknown as empty.
                complete = False
                continue
            complete = update_alert(event, result, state, persist, send) and complete
        if day == tomorrow:
            sale_open = now.hour >= SALE_HOUR
            alerted = all(f"{key}:{event['id']}" in state["receipts"] for event in state["catalog"][key])
            state["tomorrow_done"] = complete and (sale_open or alerted)
            state["tomorrow_retry"] = now.timestamp() + 3600 if sale_open else 0


def tick(now, path=STATE, send=notify):
    """Run a check if one is due and record when the next one may start."""
    if not 9 <= now.hour < 17:
        return
    state = json.loads(path.read_text()) if path.exists() else {}
    if now.timestamp() < state.get("next", 0):
        return
    persist = lambda: save(state, path)
    # Reserve the slot before any I/O, so a worker restart does not burst requests.
    interval = random.randint(5, 15)
    # The host fires on minute boundaries, but its subsecond offset can vary.
    slot = now.replace(second=0, microsecond=0).timestamp()
    state["next"] = slot + interval * 60
    persist()
    try:
        with requests.Session() as session:
            session.headers["User-Agent"] = AGENT + "/1.0 (personal availability alerts)"
            poll(now, state, persist, session, send)
    except (requests.RequestException, SourceError) as exc:
        failures = min(6, state.get("failures", 0) + 1)
        state["failures"] = failures
        # 15 minutes, doubling up to 8 hours, or longer if the site asked for it.
        delay = max(900 * 2 ** (failures - 1), getattr(exc, "minimum", 0))
        state["next"] = now.timestamp() + delay
        logging.warning("Calendar check paused for %s seconds: %s", delay,
                        str(exc) if isinstance(exc, SourceError) else type(exc).__name__)
    else:
        state["failures"] = 0
        state["last_ok"] = now.timestamp()  # for external monitoring, see DESIGN.md
        logging.info("Calendar check complete; next eligible slot in %d minutes", interval)
    finally:
        persist()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not TARGETS:
        raise SystemExit("Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID first (see README).")
    with open(STATE.with_name("run.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # the previous minute is still running
        tick(datetime.now(TZ))


if __name__ == "__main__":
    main()
