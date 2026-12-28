# Design notes

Why the watcher works the way it does. How to install and use it is in the [README](README.md).

## Public calendar instead of the ticket shop

The first version controlled the ticket shop with Selenium and headless Chrome. The current one reads the public calendar on `www.wiener-staatsoper.at` instead:

- **Permission:** the shop's [robots.txt](https://tickets.wiener-staatsoper.at/robots.txt) disallows all automated access. The [calendar's](https://www.wiener-staatsoper.at/robots.txt) allows it for a tool like this (both checked in December 2026).
- **Simplicity:** the calendar already contains the ticket status, categories and prices as plain HTML. No browser, session or cookie banner is involved.

The trade-off is that the calendar is less detailed than the shop. It shows categories and prices, but not individual seats, and it can differ from what the shop has at that moment. That is why every message links to the shop.

## A small script instead of a service

Earlier versions ran on Azure Functions with a storage emulator, only to start one function on a timer. Now it is a single script that cron or a simple loop starts every minute. It exits immediately if no check is due.

Everything it needs to remember is in one JSON file. That makes restarts harmless: the next allowed check is saved *before* the first request, so restarting cannot cause a burst of requests.

## When it checks

| What | When | Why |
| --- | --- | --- |
| Today | every 5 to 15 minutes, 09:00 to 17:00 | Returned tickets can appear at any time and go quickly |
| Tomorrow, before 10:00 | with every check from 09:00, until an alert has been sent | Sale for the next day opens at 10:00, so the alert has to arrive before that |
| Tomorrow, after 10:00 | until every performance has a clear answer, at most hourly | "Sold out" at 09:00 is not final, tickets may still be added |

The interval is random, so requests don't arrive in a fixed rhythm. The opening time is `SALE_HOUR` in the script. The month page is read at most once per date each day, and after that only the small status page of each performance is requested.

## Being a polite visitor

- The script identifies itself with its own user agent.
- `robots.txt` is read again every day. If it forbids access or sets a crawl delay, the script stops for a day instead of guessing.
- `Retry-After` is honoured. After 401, 403 or a bot challenge it pauses for at least a day, after 429 for at least an hour.
- Other errors pause it for 15 minutes, doubling up to 8 hours.

There is deliberately no code to get around blocks.

## "Unclear" is not "sold out"

Every page has one of three results: tickets, no tickets, or unclear. If something looks unexpected, the script raises an error instead of assuming there are no tickets. Otherwise a website redesign would look like a permanently sold-out opera, and nobody would notice.

An unclear page also leaves the record of sent alerts untouched. If it counted as sold out, the next readable page would trigger the same alert again.

Two special cases:

- **Standing room** is listed without a price even when a performance is sold out. Only categories with a price count.
- **An active ticket button with every category sold out** does happen. The script recognises it (`NoSeats`), sends nothing and checks again later.

## No duplicate alerts

For each performance, the state file records who has already been told. It is saved after every single message, so if one person's message fails, only that one is retried. When a performance sells out, its record is deleted, so returned tickets trigger a new alert.

If the script is killed between sending a message and saving, that message can arrive twice. A rare duplicate is better than a missed ticket.

## Monitoring

A watcher that silently stops looks just like one that finds nothing. The state file therefore has fields that an external check can read:

| Field | Meaning |
| --- | --- |
| `last_ok` | Time of the last completed check |
| `failures` | Failed checks in a row |
| `unclear_since`, `unclear_at` | First and latest time a page could not be understood; `unclear_since` is empty when all is well |

All times are Unix timestamps. A useful rule is to raise an alarm if `last_ok` is more than an hour old during checking hours.

## Limits

- It depends on the calendar's HTML. After a redesign, `calendar_events()` and `inventory()` are the places to update.
- It covers today and tomorrow only.
- It needs Linux or macOS, because the lock uses `fcntl`. Docker works everywhere.
