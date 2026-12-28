import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import staatsoper_watcher as w


def clock(hour, minute=0, day=8, month=12):
    return datetime(2026, month, day, hour, minute, tzinfo=w.TZ)


def test_calendar_discovers_published_urls_by_date():
    day = clock(9).date()
    body = f'''
    <link rel="canonical" href="{w.calendar_url(day)}"><div class="event-group">
    <div class="sticky-date" data-event="eventItem42"><b class="production-date-day">08</b>
    <span class="production-time">19:00—21:30</span></div>
    <div class="sticky-date" data-event="eventItem43"><b class="production-date-day">09</b></div>
    <div id="eventItem42"><h2 class="event-title">Onegin</h2>
    <div hx-get="/_ticket-infos/published/default.42.de.html"></div></div></div>'''
    assert w.calendar_events(body, day) == [dict(id="42", title="Onegin", start=clock(19).isoformat(),
                                                 path="/_ticket-infos/published/default.42.de.html")]
    with pytest.raises(w.SourceError):
        w.calendar_events(body.replace("hx-get", "missing"), day)


def test_confirmed_inventory_and_restock(monkeypatch):
    monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat"), "2": ("token", "chat")})
    event = {"id": "123", "start": clock(19).isoformat(), "title": "A & B"}
    sold = '<div class="btn-row"><a class="btn-primary disabled">Ausverkauft</a></div>'
    available = '''
    <div class="btn-row"><a class="btn-primary" href="https://tickets.wiener-staatsoper.at/webshop/webticket/shop?event=99">Tickets</a></div>
    <button data-bs-target="#offcanvasPrices__123">Verfügbare Kategorien: 19 €</button>
    <div id="offcanvasPrices__123">
    <div class="category sold-out">Kategorie 1 <span class="category-price">99 €</span></div>
    <div class="category">Kategorie 9 <span class="category-price">19 €</span></div>
    <div class="category">Stehplatz <span class="category-price"></span></div></div>'''
    state = {"receipts": {}}
    send = Mock(side_effect=[True, False, True, True, True])

    def check(body):
        return w.update_alert(event, w.inventory(body, "123"), state, lambda: None, send)

    check(sold)
    send.assert_not_called()
    assert not check(available)
    assert check(available)
    assert check(available)
    with pytest.raises(w.SourceError):
        check(available.replace("category-price", "price-list"))
    with pytest.raises(w.SourceError):
        check(available.replace("btn-primary\"", "btn-primary disabled\""))
    check(available)
    assert [call.args[0] for call in send.call_args_list] == ["1", "2", "2"]
    msg = send.call_args.args[1]
    assert "Kategorie 9 (19 €)" in msg and "A &amp; B" in msg
    assert "99 €" not in msg and "Stehplatz" not in msg
    check(sold)
    check(available)
    assert [call.args[0] for call in send.call_args_list[-2:]] == ["1", "2"]


@pytest.mark.parametrize("month", [1, 7])
def test_cadence_and_window(tmp_path, monkeypatch, month):
    path = tmp_path / "state.json"
    times = []
    monkeypatch.setattr(w, "poll", lambda now, *args: times.append(now))
    for minute in range(24 * 60):
        w.tick(clock(0, month=month) + timedelta(minutes=minute), path)
    assert times[0].hour == 9 and times[-1].hour == 16 and times[-1].minute >= 45
    assert all(300 <= (b-a).total_seconds() <= 900 for a,b in zip(times, times[1:]))


def test_rate_limit_survives_restart(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    session = Mock()
    session.get.return_value.status_code = 429
    session.get.return_value.headers = {"Retry-After": "7200"}
    session.get.return_value.url = w.SITE
    def limited(now, *args):
        w.get(session, w.SITE + "/robots.txt", now)
    monkeypatch.setattr(w, "poll", limited)
    send = Mock()
    w.tick(clock(9), path, send)
    assert json.loads(path.read_text())["next"] == clock(11).timestamp()
    w.tick(clock(10, 59), path, send)
    session.get.assert_called_once()
    send.assert_not_called()
    assert w.retry_after("Tue, 08 Dec 2026 10:00:00 GMT", clock(9)) == 7200


def test_date_scope_and_calendar_reuse(monkeypatch):
    now = clock(9, day=31)
    today = now.date()
    tomorrow = today + timedelta(days=1)
    state = {}
    session = Mock()
    def response(url, **kwargs):
        r = Mock(status_code=200, headers={})
        r.text = "User-agent: *\nAllow: /\n"
        r.content = url.encode()
        return r
    session.get.side_effect = response
    def events(body, day):
        assert body.decode() == w.calendar_url(day)
        return [dict(id=str(day), start=datetime.combine(day, clock(11).time(), w.TZ).isoformat(),
                     path=f"/_ticket-infos/{day}.html")]
    monkeypatch.setattr(w, "calendar_events", events)
    monkeypatch.setattr(w, "inventory", lambda *args: None)
    send = Mock()
    for minutes in (0, 59, 60, 240):
        w.poll(now + timedelta(minutes=minutes), state, lambda: None, session, send)
        assert state["tomorrow_done"] == (minutes >= 60)
    urls = [call.args[0] for call in session.get.call_args_list]
    assert urls.count(w.calendar_url(today)) == urls.count(w.calendar_url(tomorrow)) == 1
    assert urls.count(w.SITE + f"/_ticket-infos/{today}.html") == 3
    assert urls.count(w.SITE + f"/_ticket-infos/{tomorrow}.html") == 3  # 09:00, 09:59, final at 10:00
    assert urls.count(w.SITE + "/robots.txt") == 1
    send.assert_not_called()


def test_tomorrow_is_announced_before_the_sale_opens(monkeypatch):
    today, tomorrow = clock(9).date(), clock(9, day=9).date()
    answers = {"value": None}
    monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat")})
    monkeypatch.setattr(w, "get", lambda session, url, now: Mock(text="User-agent: *\nAllow: /\n", content=url))
    monkeypatch.setattr(w, "calendar_events", lambda body, day: [] if day == today else [
        dict(id="7", title="Onegin", start=clock(19, day=9).isoformat(), path="/_ticket-infos/7.html")])
    monkeypatch.setattr(w, "inventory", lambda body, event_id: answers["value"])
    send, state = Mock(return_value=True), {}

    def check(hour, minute=0):
        w.poll(clock(hour, minute), state, lambda: None, Mock(), send)

    check(9)
    assert not state["tomorrow_done"]  # sold out at 09:00 is not final yet
    answers["value"] = ("https://tickets.wiener-staatsoper.at/webshop/x", ["Kategorie 9 (19 €)"])
    check(9, 20)
    assert send.call_count == 1 and state["tomorrow_done"]  # known 40 minutes before the sale
    check(10, 5)
    assert send.call_count == 1  # and not announced twice


def test_unclear_tomorrow_page_is_retried_hourly_after_the_sale_opens(monkeypatch):
    calls = []
    monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat")})
    monkeypatch.setattr(w, "get", lambda session, url, now: Mock(text="User-agent: *\nAllow: /\n", content=url))
    monkeypatch.setattr(w, "calendar_events", lambda body, day: [] if day.day == 8 else [
        dict(id="7", title="Onegin", start=clock(19, day=9).isoformat(), path="/_ticket-infos/7.html")])

    def unclear(body, event_id):
        calls.append(event_id)
        raise w.NoSeats("no seats")
    monkeypatch.setattr(w, "inventory", unclear)
    state = {}
    for hour, minute in ((9, 0), (9, 15), (10, 5), (10, 20), (11, 4), (11, 5)):
        w.poll(clock(hour, minute), state, lambda: None, Mock(), Mock())
    assert len(calls) == 4 and not state["tomorrow_done"]  # 09:00, 09:15, 10:05, 11:05


def test_active_button_without_seats_is_understood():
    body = '''
    <div class="btn-row"><a class="btn-primary" href="https://tickets.wiener-staatsoper.at/webshop/webticket/shop?event=99">Tickets</a></div>
    <div id="offcanvasPrices__123">
    <div class="category sold-out">Kategorie 1 <span class="category-price">99 €</span></div>
    <div class="category">Stehplatz <span class="category-price"></span></div></div>'''
    with pytest.raises(w.NoSeats):
        w.inventory(body, "123")


def test_recipients(monkeypatch):
    for key in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_TOKEN_2", "TELEGRAM_CHAT_ID_2"):
        monkeypatch.delenv(key, raising=False)
    assert w.recipients() == {}
    monkeypatch.setenv("TELEGRAM_TOKEN", "a")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "b")
    assert w.recipients() == {"1": ("a", "b")}
    monkeypatch.setenv("TELEGRAM_TOKEN_2", "c")
    monkeypatch.setenv("TELEGRAM_CHAT_ID_2", "d")
    assert list(w.recipients()) == ["1", "2"]
