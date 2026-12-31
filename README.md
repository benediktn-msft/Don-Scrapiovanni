# Don-Scrapiovanni 🎭

Sends a Telegram message when the public calendar of the [Wiener Staatsoper](https://www.wiener-staatsoper.at) lists tickets for today or tomorrow.

## What it does

- Checks today's performances every minute between 09:00 and 17:00 Vienna time. The website itself updates its pages only about every 5 minutes.
- Checks tomorrow's performances from 09:00, so you know before the sale for the next day opens at 10:00. If nothing is available by then, it looks once more after 10:00.
- Lists the available seat categories with prices and links to the ticket shop.
- Alerts once per performance, and again if it sells out and tickets come back.
- Marks an alert as sold out once the tickets are gone, by silently editing the message.
- Can notify several people, each through their own bot.

A message looks like this:

```
🎫 Onegin · 08.12.2026, 19:00
Öffentlicher Kalender: Kategorie 9 (19 €)
Kalenderstand: 12:05 Uhr
Zum Ticketshop
```

`Kalenderstand` is the time the website last built that page, so you can see how fresh the information is. An alert for tomorrow sent before 10:00 also says `⏰ Verkauf startet erst um 10:00 Uhr`. When the tickets are gone, the first line becomes `❌ Wieder ausverkauft, Stand 12:20`.

Even a fast tap can come too late: tickets may be sold before the calendar shows them, or before it notices they are gone.

It only reads public calendar pages. It doesn't log in, reserve or buy anything, and it doesn't open the ticket shop. It follows `robots.txt`, honours `Retry-After` and slows down after errors.

Standing room is not reported, because the calendar shows it without a price even when a performance is sold out.

## Setup

You need a Telegram bot token from [@BotFather](https://t.me/BotFather) and your chat ID.

```bash
git clone https://github.com/benediktn-msft/Don-Scrapiovanni.git
cd Don-Scrapiovanni
cp .env.example .env   # then fill in the token and chat ID
```

### Docker

```bash
docker compose up -d --build
docker compose logs -f
```

### Cron

Requires Python 3.9 or newer.

```bash
pip install -r requirements.txt
```

Run it every minute. Outside checking hours and during a pause after errors, the script exits immediately:

```
* * * * * /path/to/Don-Scrapiovanni/run.sh >> /path/to/Don-Scrapiovanni/watcher.log 2>&1
```

## Settings

| Variable | Meaning |
| --- | --- |
| `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID` | First recipient (required) |
| `TELEGRAM_TOKEN_2`, `TELEGRAM_CHAT_ID_2`, ... | More recipients |
| `STATE_FILE` | Where sent alerts are remembered (default: `state.json` next to the script) |
| `HTTPS_PROXY` | Optional proxy |

## If something looks wrong

- **`Calendar check complete`**: everything is fine. No message means no tickets. The time after it is when the website last built a page.
- **`Telegram refused editMessageText`**: an old alert could not be marked as sold out. New alerts are not affected.
- **`No confirmed priced inventory`**: the ticket button is active, but no seat with a price is listed.
- **`Unrecognized calendar month or markup`**: the website has changed and `staatsoper_watcher.py` needs an update.

## How it's built

| File | Purpose |
| --- | --- |
| `staatsoper_watcher.py` | The whole watcher |
| `run.sh` | Loads `.env` and starts it, for cron |
| `Dockerfile`, `docker-compose.yml` | The same script in a one-minute loop |
| `tests/` | Offline tests, no requests to the website |

[DESIGN.md](DESIGN.md) explains the decisions behind it, such as why it reads the calendar instead of the ticket shop, how it avoids duplicate alerts, and what it does when a page is unclear.

## Tests

```bash
pip install pytest
python -m pytest
```

## License

[MIT](LICENSE). This is a private project and not affiliated with the Wiener Staatsoper.
