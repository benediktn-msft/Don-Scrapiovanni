"""Telegram alerts for tickets listed in the public Wiener Staatsoper calendar.

Run once per minute; the script itself decides when a check is due (every 5 minutes, shortly
after the site rebuilds its pages, 09:00-16:59 Vienna time, less often after errors).
It reads public calendar pages only and never automates the ticket shop.

Flow: main() takes a lock, tick() decides whether a check is due, poll() reads the calendar,
inventory() interprets one performance, update_alert() sends or corrects the message.
The reasons behind the design are in DESIGN.md.
"""
import fcntl
import html
import json
import logging
import os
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
INTERVAL = 300  # seconds between checks; the site rebuilds its pages about every 5 minutes, see DESIGN.md
OFFSET = 120  # check at :02, :07, :12, ..., when a rebuild at :00, :05, :10 has passed the CDN cache
RECENT = timedelta(minutes=15)  # how long a page's Last-Modified is trusted for comparisons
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


def modified(value):
    """Last-Modified in Vienna time, or None if the header is missing or unreadable."""
    try:
        return parsedate_to_datetime(value).astimezone(TZ)
    except (ValueError, TypeError, OverflowError):
        return None


def get(session, url, now, since=None):
    """Fetch one page; with since, an unchanged page comes back as an empty 304.

    A refusal is respected with a long pause, never worked around.
    """
    headers = {"If-Modified-Since": since} if since else {}
    r = session.get(url, headers=headers, timeout=(5, 20), allow_redirects=False)
    if r.status_code not in ((200, 304) if since else (200,)) or r.headers.get("cf-mitigated") == "challenge":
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


def telegram(name, method, payload):
    """(HTTP status, result) of one Bot API call; result is None unless Telegram confirms it."""
    token, chat = TARGETS[name]
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                          json={"chat_id": chat, "parse_mode": "HTML", "disable_web_page_preview": True,
                                **payload}, timeout=(5, 10))
        body = r.json()
        if r.ok and body.get("ok") is True:
            return r.status_code, body.get("result") or {}
        logging.error("Telegram refused %s for recipient %s (HTTP %d)", method, name, r.status_code)
        return r.status_code, None
    except (requests.RequestException, ValueError, AttributeError) as exc:
        # Only the type, because the text can contain the token.
        logging.error("Telegram error for recipient %s: %s", name, type(exc).__name__)
        return 0, None


def notify(name, message):
    """Send an alert. Returns the message ID (True if Telegram gave none), or None if not confirmed."""
    result = telegram(name, "sendMessage", {"text": message})[1]
    return None if result is None else result.get("message_id") or True


def amend(name, message_id, message):
    """Replace the text of an earlier alert, which causes no notification. False = worth another try."""
    status, result = telegram(name, "editMessageText", {"message_id": message_id, "text": message})
    return result is not None or status in {400, 403}  # refused for good, e.g. message deleted


def clock(stamp, now):
    return f"{stamp:%H:%M}" if stamp.date() == now.date() else f"{stamp:%d.%m., %H:%M}"


def alert_text(event, result, stamp, now):
    url, categories = result
    start = datetime.fromisoformat(event["start"])
    lines = [f"🎫 <b>{html.escape(event['title'])}</b> · {start:%d.%m.%Y, %H:%M}",
             f"Öffentlicher Kalender: {html.escape(', '.join(categories))}"]
    if stamp:
        lines.append(f"Kalenderstand: {clock(stamp, now)} Uhr")
    if start.date() > now.date() and now.hour < SALE_HOUR:
        lines.append(f"⏰ Verkauf startet erst um {SALE_HOUR}:00 Uhr")
    lines.append(f'<a href="{html.escape(url, quote=True)}">Zum Ticketshop</a>')
    return "\n".join(lines)


def correct(key, state, persist, edit, sold, change, names=None):
    """Edit the alerts for one performance whose text no longer matches. True if none is left to retry."""
    clean = True
    for name, sent in state["messages"].get(key, {}).items():
        if name not in TARGETS or sent["sold"] == sold or (names is not None and name not in names):
            continue
        message = change(sent["text"])
        if edit(name, sent["id"], message):
            sent["sold"] = sold
            if not sold:
                sent["text"] = message  # the version a later "sold out" line is put in front of
            persist()
            logging.info("Alert of recipient %s for %s now says %s", name, key, "sold out" if sold else "available")
        else:
            clean = False
    return clean


def update_alert(event, result, stamp, now, state, persist, send, edit, may_send=True):
    """Bring the messages for one performance in line with its page. True if nothing is left to do.

    result is None for "sold out", NoSeats for "button active but nothing left", otherwise the
    inventory. Each recipient is alerted once; only a clear "sold out" resets that, so returned
    tickets alert again. Everything else is a silent edit of the message already sent.
    """
    key = event["start"][:10] + ":" + event["id"]
    receipts = state["receipts"]
    if result is None or result is NoSeats:
        if result is None and receipts.pop(key, None) is not None:
            persist()
            logging.info("Sold out again: %s", key)
        note = f"❌ Wieder ausverkauft, Stand {clock(stamp or now, now)}\n"
        return correct(key, state, persist, edit, True, lambda text: note + text)
    message = alert_text(event, result, stamp, now)
    clean = True
    if receipts.get(key):  # "nothing left" was followed by seats again, without a clear "sold out"
        clean = correct(key, state, persist, edit, False, lambda text: message, receipts[key])
    if not may_send:
        return clean
    delivered = receipts.setdefault(key, [])
    for name in TARGETS:
        if name in delivered:
            continue
        receipt = send(name, message)
        if receipt:
            delivered.append(name)
            messages = state["messages"].setdefault(key, {})
            messages.pop(name, None)
            if receipt is not True:
                messages[name] = {"id": receipt, "text": message, "sold": False}
            persist()  # right after each message, so a failure for one person repeats nothing for the others
            logging.info("Availability sent to recipient %s for %s", name, key)
    return clean and all(name in delivered for name in TARGETS)


def poll(now, state, persist, session, send, edit):
    """One check: today every time, tomorrow until it is settled.

    Before SALE_HOUR tomorrow is part of every check, so the alert arrives ahead of the sale.
    "Sold out" is only final on a page built after SALE_HOUR, because tickets may still be added
    until then. Once tomorrow is settled, it is only read to keep the alert already sent correct.
    """
    today = now.date()
    daykey = today.isoformat()
    if state.get("day") != daykey:
        state.update(day=daykey, catalog={}, tomorrow_done=False, tomorrow_retry=0, robots=None, pages={})
        for field in ("receipts", "messages"):
            state[field] = {k: v for k, v in state.get(field, {}).items() if k[:10] >= daykey}
    state.setdefault("pages", {})  # state files from older versions lack these two
    state.setdefault("messages", {})
    if state["robots"] is None:
        r = get(session, SITE + "/robots.txt", now)
        if "user-agent:" not in r.text.lower():
            raise SourceError("Unexpected robots.txt", 86400)
        state["robots"] = r.text
    policy = RobotFileParser()
    policy.parse(state["robots"].splitlines())

    def public(url, since=None):
        # A crawl delay or request rate would need a new schedule, so stop and let a human look.
        if not policy.can_fetch(AGENT, url) or policy.crawl_delay(AGENT) or policy.request_rate(AGENT):
            state["robots"] = None
            raise SourceError("Site rules require review before further polling", 86400)
        return get(session, url, now, since)

    tomorrow = today + timedelta(days=1)
    due = not state["tomorrow_done"] and now.timestamp() >= state["tomorrow_retry"]
    follow = {k for k, sent in state["messages"].items() if k.startswith(tomorrow.isoformat())
              and (k in state["receipts"] or any(name in TARGETS and not m["sold"] for name, m in sent.items()))}
    days = [today, tomorrow] if due or follow else [today]
    pages = {}
    for day in days:
        key = day.isoformat()
        if key not in state["catalog"]:
            url = calendar_url(day)
            if url not in pages:
                pages[url] = public(url).content
            state["catalog"][key] = calendar_events(pages[url], day)
        complete, oldest = True, now
        for event in state["catalog"][key]:
            page = f"{key}:{event['id']}"
            if datetime.fromisoformat(event["start"]) <= now or (day == tomorrow and not due and page not in follow):
                continue
            # What the last readable version said: its Last-Modified, and whether it settled the matter.
            # settled is None if that version has to be read again, e.g. because a message failed.
            known, settled = state["pages"].get(page, (None, None))
            before = modified(known)
            if not before or now - before > RECENT:
                known = before = None
            try:
                response = public(SITE + event["path"], known if settled is not None else None)
            except SourceError:
                # The published fragment URL can change. Rediscover it after the cooldown.
                state["catalog"].pop(key)
                raise
            header = response.headers.get("Last-Modified")
            stamp = modified(header)
            # The CDN's servers can briefly hold different versions; going back in time would look like a change.
            if response.status_code == 304 or (before and stamp and stamp < before):
                oldest = min(oldest, before)
                complete = complete and settled is True
                if settled is not None:
                    state["unclear_since"] = None
                continue
            oldest = min(oldest, stamp or now)
            try:
                result = inventory(response.content, event["id"])
            except NoSeats as exc:
                logging.warning("%s; leaving prior availability unchanged", exc)
                result = NoSeats
            except SourceError as exc:  # the page no longer looks as expected
                logging.warning("%s; leaving prior availability unchanged", exc)
                state["unclear_since"] = state.get("unclear_since") or now.timestamp()
                state["unclear_at"] = now.timestamp()
                # Retry the day-ahead pass later rather than classifying unknown as empty.
                state["pages"][page] = (header, None)
                complete = False
                continue
            state["unclear_since"] = None
            clean = update_alert(event, result, stamp, now, state, persist, send, edit, day == today or due)
            settled = result is not NoSeats if clean else None
            state["pages"][page] = (header, settled)
            complete = complete and settled is True
        if day == tomorrow:
            sale_open = oldest >= now.replace(hour=SALE_HOUR, minute=0, second=0, microsecond=0)
            alerted = all(f"{key}:{event['id']}" in state["receipts"] for event in state["catalog"][key])
            if due:
                state["tomorrow_done"] = complete and (sale_open or alerted)
                state["tomorrow_retry"] = now.timestamp() + 3600 if sale_open else 0
            elif not sale_open and not alerted:
                state["tomorrow_done"] = False  # sold out again before the sale even opened: not final


def tick(now, path=STATE, send=notify, edit=amend):
    """Run a check if one is due and record when the next one may start."""
    if not 9 <= now.hour < 17:
        return
    state = json.loads(path.read_text()) if path.exists() else {}
    if now.timestamp() < state.get("next", 0):
        return
    persist = lambda: save(state, path)
    # Reserve the slot before any I/O, so a worker restart does not burst requests.
    # Counting from the clock and not from this run keeps the rhythm after a pause or a late start.
    state["next"] = ((now.timestamp() - OFFSET) // INTERVAL + 1) * INTERVAL + OFFSET
    persist()
    try:
        with requests.Session() as session:
            session.headers["User-Agent"] = AGENT + "/1.0 (personal availability alerts)"
            poll(now, state, persist, session, send, edit)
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
        built = [stamp for stamp in (modified(known) for known, _ in state.get("pages", {}).values()) if stamp]
        logging.info("Calendar check complete; newest page from %s", f"{max(built):%H:%M:%S}" if built else "unknown")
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
