import json
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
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
    state = {"receipts": {}, "messages": {}}
    send = Mock(side_effect=[True, False, True, True, True])

    def check(body):
        return w.update_alert(event, w.inventory(body, "123"), None, clock(12), state, lambda: None,
                              send, Mock(return_value=True))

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
    assert times[0] == clock(9, month=month) and times[-1] == clock(16, 57, month=month)
    assert all(time.minute % 5 == 2 for time in times[1:])  # shortly after each rebuild of the site
    assert len(times) == 1 + 8 * 12  # every 5 minutes, no gaps


def test_late_start_keeps_the_rhythm(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    times = []
    monkeypatch.setattr(w, "poll", lambda now, *args: times.append(now))
    for minute in (0, 4, 6, 7, 8, 11, 12):  # the run at 12:02 never happened
        w.tick(clock(12, minute), path)
    assert [time.minute for time in times] == [0, 4, 7, 12]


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
        w.poll(now + timedelta(minutes=minutes), state, lambda: None, session, send, Mock())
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
    monkeypatch.setattr(w, "get", lambda session, url, now, since=None: Mock(
        text="User-agent: *\nAllow: /\n", content=url, headers={}, status_code=200))
    monkeypatch.setattr(w, "calendar_events", lambda body, day: [] if day == today else [
        dict(id="7", title="Onegin", start=clock(19, day=9).isoformat(), path="/_ticket-infos/7.html")])
    monkeypatch.setattr(w, "inventory", lambda body, event_id: answers["value"])
    send, state = Mock(return_value=True), {}

    def check(hour, minute=0):
        w.poll(clock(hour, minute), state, lambda: None, Mock(), send, Mock(return_value=True))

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
    monkeypatch.setattr(w, "get", lambda session, url, now, since=None: Mock(
        text="User-agent: *\nAllow: /\n", content=url, headers={}, status_code=200))
    monkeypatch.setattr(w, "calendar_events", lambda body, day: [] if day.day == 8 else [
        dict(id="7", title="Onegin", start=clock(19, day=9).isoformat(), path="/_ticket-infos/7.html")])

    def unclear(body, event_id):
        calls.append(event_id)
        raise w.NoSeats("no seats")
    monkeypatch.setattr(w, "inventory", unclear)
    state = {}
    for hour, minute in ((9, 0), (9, 15), (10, 5), (10, 20), (11, 4), (11, 5)):
        w.poll(clock(hour, minute), state, lambda: None, Mock(), Mock(), Mock())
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


SEATS = ("https://tickets.wiener-staatsoper.at/webshop/x", ["Kategorie 9 (19 €)"])


class Site:
    """Fake calendar with one performance per day and a fake Telegram, driven through poll()."""

    def __init__(self, monkeypatch, start, today=None, tomorrow=None):
        monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat")})
        monkeypatch.setattr(w, "get", self.get)
        monkeypatch.setattr(w, "calendar_events", lambda body, day: [
            dict(id="7", title="Onegin", start=datetime.combine(day, clock(19).time(), w.TZ).isoformat(),
                 path=f"/_ticket-infos/{day}.html")])
        monkeypatch.setattr(w, "inventory", self.inventory)
        self.day, self.next_day = start.date().isoformat(), (start + timedelta(days=1)).date().isoformat()
        self.pages = {self.day: (today, start), self.next_day: (tomorrow, start)}
        self.state, self.requests = {}, []
        self.send, self.edit = Mock(side_effect=range(100, 200)), Mock(return_value=True)

    def get(self, session, url, now, since=None):
        if "_ticket-infos" not in url:
            return Mock(text="User-agent: *\nAllow: /\n", content=b"", headers={}, status_code=200)
        day = url.rsplit("/", 1)[1][:10]
        answer, built = self.pages[day]
        header = format_datetime(built.astimezone(timezone.utc), usegmt=True)
        self.requests.append((day, since))
        return Mock(content=answer, headers={"Last-Modified": header}, status_code=304 if since == header else 200)

    def inventory(self, answer, event_id):
        if isinstance(answer, type):
            raise answer("test")
        return answer

    def check(self, now, **pages):
        for name, answer in pages.items():
            self.pages[self.day if name == "today" else self.next_day] = (answer, now)
        w.poll(now, self.state, lambda: json.dumps(self.state), Mock(), self.send, self.edit)


def test_message_shows_page_time_and_sale_start(monkeypatch):
    site = Site(monkeypatch, clock(9), today=SEATS, tomorrow=SEATS)
    site.check(clock(9, 2))
    today, tomorrow = (call.args[1] for call in site.send.call_args_list)
    assert "Kalenderstand: 09:00 Uhr" in today and "Verkauf startet" not in today
    assert "Kalenderstand: 09:00 Uhr" in tomorrow and "Verkauf startet erst um 10:00 Uhr" in tomorrow


def test_next_day_alert_after_ten_does_not_announce_the_sale(monkeypatch):
    site = Site(monkeypatch, clock(10, 3), tomorrow=SEATS)
    site.check(clock(10, 4))
    assert "Verkauf startet" not in site.send.call_args.args[1]


def test_missing_last_modified_leaves_the_time_out():
    event = dict(id="7", title="Onegin", start=clock(19).isoformat())
    assert w.modified(None) is None and w.modified("nonsense") is None
    assert "Kalenderstand" not in w.alert_text(event, SEATS, None, clock(12))


def test_unchanged_page_is_requested_conditionally(monkeypatch):
    site = Site(monkeypatch, clock(12))
    site.state["tomorrow_done"] = True
    for minute in range(3):
        site.check(clock(12, minute))
    sinces = [since for day, since in site.requests if day == site.day]
    assert sinces[0] is None and all(sinces[1:])
    site.check(clock(12, 5), today=SEATS)
    assert site.send.call_count == 1


def test_older_copy_from_another_cdn_server_is_ignored(monkeypatch):
    site = Site(monkeypatch, clock(12))
    site.check(clock(12))
    site.check(clock(12, 5), today=SEATS)
    site.pages[site.day] = (None, clock(12))  # stale "sold out" from before the alert
    site.check(clock(12, 6))
    site.check(clock(12, 7), today=SEATS)
    assert site.send.call_count == 1 and not site.edit.called


def test_sold_out_again_edits_silently_and_restock_alerts_again(monkeypatch):
    site = Site(monkeypatch, clock(12), today=SEATS)
    site.check(clock(12))
    site.check(clock(12, 5), today=None)
    name, message_id, message = site.edit.call_args.args
    assert (name, message_id) == ("1", 100)
    assert message.startswith("❌ Wieder ausverkauft, Stand 12:05\n🎫 <b>Onegin</b>")
    site.check(clock(12, 10), today=None)
    assert site.edit.call_count == 1 and site.send.call_count == 1
    site.check(clock(12, 15), today=SEATS)
    assert site.send.call_count == 2 and site.edit.call_count == 1


def test_no_seats_edits_but_keeps_the_receipt(monkeypatch):
    site = Site(monkeypatch, clock(12), today=SEATS)
    site.check(clock(12))
    site.check(clock(12, 5), today=w.NoSeats)
    assert "Wieder ausverkauft" in site.edit.call_args.args[2]
    site.check(clock(12, 10), today=SEATS)
    assert "ausverkauft" not in site.edit.call_args.args[2] and site.send.call_count == 1
    site.check(clock(12, 15), today=w.SourceError)  # unclear: no edit, no reset
    site.check(clock(12, 20), today=SEATS)
    assert site.edit.call_count == 2 and site.send.call_count == 1


def test_failed_edit_is_retried_without_blocking_or_repeating_alerts(monkeypatch):
    site = Site(monkeypatch, clock(12), today=SEATS)
    site.check(clock(12))
    site.edit.return_value = False
    site.check(clock(12, 5), today=None)
    site.edit.return_value = True
    site.check(clock(12, 6))  # same page, still retried
    site.check(clock(12, 7))
    assert site.edit.call_count == 2 and site.send.call_count == 1
    site.check(clock(12, 10), today=SEATS)
    site.edit.return_value = False
    site.check(clock(12, 15), today=None)
    site.check(clock(12, 20), today=SEATS)  # a failing edit does not hold back the next alert
    assert site.send.call_count == 3


def test_tomorrow_alert_is_followed_until_sold_out(monkeypatch):
    site = Site(monkeypatch, clock(9), tomorrow=SEATS)
    site.check(clock(9))
    assert site.state["tomorrow_done"]
    site.check(clock(10, 5), tomorrow=None)
    assert "Wieder ausverkauft, Stand 10:05" in site.edit.call_args.args[2]
    before = len(site.requests)
    site.check(clock(10, 6))
    assert [day for day, _ in site.requests[before:]] == [site.day]  # nothing left to follow


def test_final_look_needs_a_page_built_after_ten(monkeypatch):
    site = Site(monkeypatch, clock(9, 58))
    site.check(clock(9, 59))
    site.check(clock(10, 1))
    assert not site.state["tomorrow_done"]  # still the page from 09:58
    site.check(clock(10, 3), tomorrow=None)
    assert site.state["tomorrow_done"]


def test_state_file_from_an_older_version(tmp_path, monkeypatch):
    site = Site(monkeypatch, clock(12), today=SEATS)
    path = tmp_path / "state.json"
    path.write_text(json.dumps(dict(
        next=0, day=site.day, catalog={}, tomorrow_done=True, tomorrow_retry=0, robots="User-agent: *\nAllow: /\n",
        receipts={site.day + ":7": ["1"]}, failures=0, last_ok=1, unclear_since=None)))
    w.tick(clock(12), path, site.send, site.edit)
    site.pages[site.day] = (w.NoSeats, clock(12, 5))
    w.tick(clock(12, 5), path, site.send, site.edit)
    state = json.loads(path.read_text())
    assert not site.send.called and not site.edit.called  # known alert, but no message ID to edit
    assert state["receipts"] == {site.day + ":7": ["1"]} and state["last_ok"] == clock(12, 5).timestamp()


@pytest.mark.parametrize("status, body, done", [
    (200, {"ok": True, "result": {}}, True), (400, {"ok": False}, True), (500, {"ok": False}, False)])
def test_edit_results(monkeypatch, status, body, done):
    monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat")})
    post = Mock(return_value=Mock(ok=status == 200, status_code=status, json=lambda: body))
    monkeypatch.setattr(w.requests, "post", post)
    assert w.amend("1", 5, "text") is done
    assert post.call_args.args[0].endswith("/editMessageText") and post.call_args.kwargs["json"]["message_id"] == 5
    post.side_effect = w.requests.ConnectionError
    assert w.amend("1", 5, "text") is False and w.notify("1", "text") is None


def test_sent_message_id_is_returned(monkeypatch):
    monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat")})
    reply = {"ok": True, "result": {"message_id": 42}}
    monkeypatch.setattr(w.requests, "post", Mock(return_value=Mock(ok=True, status_code=200, json=lambda: reply)))
    assert w.notify("1", "text") == 42


def test_partly_failed_restock_alert_does_not_rewrite_the_old_message(monkeypatch):
    site = Site(monkeypatch, clock(12), today=SEATS)
    monkeypatch.setattr(w, "TARGETS", {"1": ("token", "chat"), "2": ("token", "chat")})
    site.check(clock(12))
    site.check(clock(12, 5), today=None)
    site.send.side_effect = [200, None, 201]  # the restock alert reaches only the first person at once
    site.check(clock(12, 10), today=SEATS)
    site.check(clock(12, 11))
    assert [call.args[0] for call in site.send.call_args_list] == ["1", "2", "1", "2", "2"]
    assert site.edit.call_count == 2  # only the two "sold out" edits
