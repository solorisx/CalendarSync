#!/usr/bin/env python3
"""
Recurring series whose first occurrence is long over.

Their state entries used to be dropped two days after the first occurrence. From then on an
edit did not reach the other calendar, and a deleted series came back from there.

Unlike the fakes of the other suites, the calendars here answer window queries as real ones
do (a series is returned while an occurrence is inside), and the clock can be moved.

Run:  python3 tests/test_running_series.py     (not with pytest: _run_all replaces the clock)
"""
import copy
import datetime as real
import json
import logging
import os
import re
import sys
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # tests dir (sibling imports)
import sync_calendars
from caldav.lib.error import NotFoundError
from dateutil.rrule import rrulestr
from icalendar import Calendar, Event
from sync_calendars import CalendarSync
from test_sync_pingpong import (FakeGoogleEvents, FakeHttpError, FakeICloudCalendar, FakeICloudEvent,
                                SandboxSync, _Exec, tick, tick_iso)

ZONE = ZoneInfo('Europe/Zurich')
FIRST = real.datetime(2026, 9, 7, 19, tzinfo=ZONE)   # a Monday, seven weeks before DST ends
DAY = timedelta(days=1)
WEEKLY = 'RRULE:FREQ=WEEKLY'


class _AnyDatetime(type(real.datetime)):
    def __instancecheck__(cls, value): return isinstance(value, real.datetime)

class Clock(real.datetime, metaclass=_AnyDatetime):
    at = FIRST
    @classmethod
    def now(cls, tz=None): return cls.at.astimezone(tz or timezone.utc)


# ----------------------------- calendars with a window ------------------------
def _instant(value):
    if not isinstance(value, real.datetime):
        value = real.datetime(value.year, value.month, value.day)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

def _occurrences(start, end, lines):
    """(start, end) of the occurrences of the next years, without the cancelled ones."""
    if not lines: return [(_instant(start), _instant(end))]
    local = _instant(start).replace(tzinfo=None)
    zone = _instant(start).tzinfo
    [rule] = [line[6:] for line in lines if line.startswith('RRULE:')]
    rule = re.sub(r'UNTIL=(\d{8}T\d{6})Z', lambda m: 'UNTIL=' + real.datetime.strptime(
        m[1], '%Y%m%dT%H%M%S').replace(tzinfo=timezone.utc).astimezone(zone).strftime('%Y%m%dT%H%M%S'), rule)
    cancelled = {at for _, at in CalendarSync._exdates(lines)}
    starts = [at.replace(tzinfo=zone) for at in rrulestr(rule, dtstart=local).xafter(local, 100, inc=True)]
    return [(at, at + (_instant(end) - _instant(start))) for at in starts if at not in cancelled]

def _google_moment(value):
    value = value.get('dateTime') or value['date']
    return real.datetime.fromisoformat(value.replace('Z', '+00:00')) if 'T' in value else real.date.fromisoformat(value)

class GoogleEvents(FakeGoogleEvents):
    def __init__(self, store):
        super().__init__(store)
        self.fail, self.hide, self.writes = {}, set(), []
    def _own(self, event):
        """The occurrences of a series that are where its rule puts them, plus the moved ones."""
        lines = event.get('recurrence')
        start = _google_moment(event['start'])
        zone = event['start'].get('timeZone')
        if zone and lines: start = start.astimezone(ZoneInfo(zone))
        found = _occurrences(start, _google_moment(event['end']), lines)
        for other in self.store.values():
            if other.get('recurringEventId') != event['id']: continue
            original = _instant(_google_moment(other['originalStartTime']))
            found = [o for o in found if o[0] != original]
            if other['status'] != 'cancelled':
                found.append((_google_moment(other['start']), _google_moment(other['end'])))
        return found
    def list(self, timeMin=None, timeMax=None, iCalUID=None, **kwargs):
        if 'list' in self.fail and timeMin: raise self.fail['list']
        items = [copy.deepcopy(e) for e in self.store.values() if e['id'] not in self.hide]
        if iCalUID: items = [e for e in items if e.get('iCalUID') == iCalUID]
        if timeMin:
            low, high = (real.datetime.fromisoformat(t.replace('Z', '+00:00')) for t in (timeMin, timeMax))
            def inside(event):
                if event.get('status') == 'cancelled':   # an occurrence; listed only around its day
                    return low < _instant(_google_moment(event['originalStartTime'])) < high
                return any(end > low and start < high for start, end in self._own(event))
            items = [e for e in items if inside(e)]
        return _Exec({'items': items})
    def get(self, calendarId=None, eventId=None):
        if 'get' in self.fail: raise self.fail['get']
        if eventId not in self.store: raise FakeHttpError(404)
        return _Exec(copy.deepcopy(self.store[eventId]))
    def insert(self, **kwargs): self.writes.append('insert'); return super().insert(**kwargs)
    def patch(self, **kwargs):  self.writes.append('patch');  return super().patch(**kwargs)
    def delete(self, **kwargs): self.writes.append('delete'); return super().delete(**kwargs)

class ICloudEvent(FakeICloudEvent):
    @property
    def url(self): return f'https://caldav.example.com/home/{self._uid}.ics'
    def save(self):   self._cal.writes.append('save');   super().save()
    def delete(self): self._cal.writes.append('delete'); super().delete()

class ICloud(FakeICloudCalendar):
    def __init__(self):
        super().__init__()
        self.fail, self.hide, self.writes = {}, set(), []
    def save_event(self, data): self.writes.append('add'); return super().save_event(data)
    def date_search(self, start=None, end=None, expand=True):
        if self.fail.get('search'): raise self.fail['search'].pop()
        def inside(uid):
            ve = self.event(uid)
            found = _occurrences(ve['dtstart'].dt, ve['dtend'].dt, CalendarSync._extract_ical_recurrence(ve))
            return any(e > start and s < end for s, e in found)
        return [ICloudEvent(self, uid, data) for uid, data in list(self.store.items())
                if uid not in self.hide and inside(uid)]
    def event_by_url(self, url):
        if 'load' in self.fail: raise self.fail['load']
        uid = url.rsplit('/', 1)[1][:-4]
        if uid not in self.store: raise NotFoundError(url)
        return ICloudEvent(self, uid, self.store[uid])
    # what a person does, and sees
    def event(self, uid): return Calendar.from_ical(self.store[uid]).walk('VEVENT')[0]
    def add(self, uid, summary='Choir', start=FIRST, end=None, lines=(WEEKLY,)):
        cal, ev = Calendar(), Event()
        for key, value in dict(uid=uid, summary=summary, dtstart=start, dtend=end or start + timedelta(hours=1)).items():
            ev.add(key, value)
        CalendarSync._apply_google_recurrence(ev, list(lines))
        cal.add_component(ev); self._store(cal.to_ical())
    def change(self, uid, summary=None, lines=None):
        cal = Calendar.from_ical(self.store[uid]); [ev] = cal.walk('VEVENT')
        if summary: ev['summary'] = summary
        if lines:
            for key in ('rrule', 'exdate'): ev.pop(key, None)
            CalendarSync._apply_google_recurrence(ev, list(lines))
        self._store(cal.to_ical())


def google_series(gid='choir', start=FIRST, end=None, lines=(WEEKLY,), **fields):
    def moment(value):
        if isinstance(value, real.datetime): return {'dateTime': value.isoformat(), 'timeZone': 'Europe/Zurich'}
        return {'date': value.isoformat()}
    return {'id': gid, 'iCalUID': f'{gid}@google.com', 'status': 'confirmed', 'summary': 'Choir',
            'start': moment(start), 'end': moment(end or start + timedelta(hours=1)),
            'recurrence': list(lines), 'updated': tick_iso(), **fields}


class World:
    """The two calendars, the sync, and days that go by."""
    def __init__(self, origin, **series):
        Clock.at = FIRST - 3 * DAY
        self.g, self.ic = {}, ICloud()
        self.sync = SandboxSync(self.g, self.ic)
        self.api = self.sync._google._e = GoogleEvents(self.g)
        if origin == 'google':
            self.g['choir'] = google_series(**series)
            self.uid = self.gid = 'choir'
        else:
            self.uid, self.gid = 'choir-uid', 'gid_choir-uid'
            self.ic.add(self.uid, **series)
        self.go(days=1)
        self.api.writes.clear(); self.ic.writes.clear()
    def go(self, days=0, passes=2):
        for day in range(days + 1):
            Clock.at += DAY if day else timedelta(0)
            for _ in range(passes):
                Clock.at += timedelta(minutes=15)
                self.once()
    def once(self):
        """What run_sync does, with the state as it comes back from its file."""
        self.sync.state = json.loads(json.dumps(self.sync.state))
        result = [f(self.sync._google, self.ic) for f in (
            self.sync.sync_google_to_icloud, self.sync.sync_google_oneway_to_icloud,
            self.sync.sync_icloud_to_google)]
        self.sync._cleanup_past_events()
        return result
    @property
    def entries(self): return self.sync.state['synced_events']
    @property
    def writes(self): return self.api.writes + self.ic.writes
    def titles(self):
        return ([e.get('summary') for e in self.g.values() if not e.get('recurringEventId')],
                [self.ic.summary_of(uid) for uid in self.ic.store])
    def edit(self, side, summary=None, lines=None):
        if side == 'icloud': return self.ic.change(self.uid, summary, lines)
        changes = {'summary': summary, 'recurrence': lines and list(lines)}
        self.g[self.gid].update({k: v for k, v in changes.items() if v}, updated=tick_iso())
    def remove(self, side):
        if side == 'icloud': del self.ic.store[self.uid]
        else: del self.g[self.gid]
    def rules(self):
        """The recurrence on both sides."""
        return self.g[self.gid]['recurrence'], CalendarSync._extract_ical_recurrence(self.ic.event(self.uid))
    def as_after_an_older_version(self):
        """Older versions drop the entries of running series after every pass."""
        self.entries.clear()


BOTH = ('google', 'icloud')
other = {'google': 'icloud', 'icloud': 'google'}


# ----------------------------- edits and deletions ----------------------------
def test_edits_on_either_side_reach_the_other_weeks_later():
    for origin in BOTH:
        for side in BOTH:
            w = World(origin); w.go(days=24)
            assert w.writes == [], (origin, w.writes)
            w.edit(side, 'Choir (new)'); w.go(passes=4)
            assert w.titles() == (['Choir (new)'], ['Choir (new)']), (origin, side, w.titles())
            assert len(w.writes) == 1, f'{origin} {side}: written once, not back and forth: {w.writes}'


def test_a_deleted_running_series_stays_deleted():
    for origin in BOTH:
        for lines in ([WEEKLY], ['RRULE:FREQ=WEEKLY;COUNT=20'], ['RRULE:FREQ=WEEKLY;UNTIL=20270104T180000Z']):
            w = World(origin, lines=lines); w.go(days=24)
            w.remove(origin); w.go(days=1)
            assert w.titles() == ([], []) and w.entries == {}, (origin, lines, w.titles())


def test_all_day_series():
    for origin in BOTH:
        day = FIRST.date()
        w = World(origin, start=day, end=day + DAY); w.go(days=24)
        assert w.writes == [] and w.titles() == (['Choir'], ['Choir'])
        w.edit(origin, 'Holiday'); w.go()
        assert w.titles() == (['Holiday'], ['Holiday'])
        w.remove(origin); w.go()
        assert w.titles() == ([], [])


def test_a_deleted_copy_does_not_delete_the_original():
    """As for single events: only the calendar that owns the event deletes it."""
    for origin in BOTH:
        w = World(origin); w.go(days=24)
        w.remove(other[origin]); w.go(days=3)
        assert sorted(map(len, w.titles())) == [0, 1] and w.writes == [], (origin, w.titles())


def test_origin_of_a_running_series_is_kept():
    w = World('icloud'); w.go(days=60)
    assert [e['source'] for e in w.entries.values()] == ['icloud']


# ----------------------------- series that end --------------------------------
def test_an_ended_series_is_cleaned_up_and_stays_in_both_calendars():
    day = FIRST.date()
    moved = {'id': 'choir_x', 'status': 'confirmed', 'recurringEventId': 'choir', 'summary': 'Choir',
             'originalStartTime': {'dateTime': (FIRST + 21 * DAY).isoformat()},
             'start': {'dateTime': (FIRST + 15 * DAY).isoformat()},
             'end': {'dateTime': (FIRST + 15 * DAY + timedelta(hours=1)).isoformat()}, 'updated': 'x'}
    later = {**moved, 'start': {'dateTime': (FIRST + 40 * DAY).isoformat()},
             'end': {'dateTime': (FIRST + 40 * DAY + timedelta(hours=1)).isoformat()}}
    cancelled = {**moved, 'status': 'cancelled'}
    count = 'RRULE:FREQ=WEEKLY;COUNT=4'
    cases = {
        'count': (dict(lines=[count]), None),
        'until': (dict(lines=['RRULE:FREQ=WEEKLY;UNTIL=20260928T170000Z']), None),
        'last ones cancelled': (dict(lines=[count, 'EXDATE;TZID=Europe/Zurich:20260921T190000,20260928T190000']), None),
        'all day': (dict(lines=[count], start=day, end=day + DAY), None),
        'last one moved forward': (dict(lines=[count]), moved),
        'last one moved back': (dict(lines=[count]), later),
        'last one cancelled in Google': (dict(lines=[count]), cancelled),
    }
    for name, (series, exception) in cases.items():
        for origin in BOTH:
            if exception and origin == 'icloud': continue
            w = World(origin, **series)
            if exception: w.g['choir_x'] = exception
            w.go(days=16)
            if 'cancelled' not in name: assert len(w.entries) == 1, f'{name} {origin}: dropped too early'
            w.go(days=35)
            assert w.titles() == (['Choir'], ['Choir']), (name, origin, w.titles())
            assert w.entries == {}, f'{name} {origin}: not cleaned up'
            assert not {'delete', 'insert', 'add'} & set(w.writes), (name, origin, w.writes)


def test_ending_a_running_series_reaches_the_other_side():
    """"Delete this and all following": the last occurrence is older than the window, so the
    calendar no longer returns the series, but it isn't deleted. The other side must neither
    lose it nor go on with it."""
    ended = 'RRULE:FREQ=WEEKLY;UNTIL=20260928T170000Z'
    for origin in BOTH:
        for side in BOTH:
            w = World(origin); w.go(days=30)   # 6 October
            w.edit(side, lines=[ended]); w.go(days=5)
            assert w.rules() == ([ended], [ended]), (origin, side, w.rules())
            assert len(w.writes) == 1 and w.entries == {}, (origin, side, w.writes)


def test_an_occurrence_cancelled_long_ago_stays_cancelled():
    w = World('google')
    w.g['x'] = {'id': 'x', 'status': 'cancelled', 'recurringEventId': 'choir',
                'originalStartTime': {'dateTime': (FIRST + 7 * DAY).isoformat()}}
    w.go()
    exdates = lambda: w.ic.event('choir').get('exdate')
    assert exdates() is not None and w.ic.writes == ['save']
    w.go(days=24)
    assert w.ic.writes == ['save'], 'leaving the window is not a change'
    w.edit('google', 'Choir (new)'); w.go()
    assert w.titles()[1] == ['Choir (new)'] and exdates() is not None
    w.edit('google', lines=['RRULE:FREQ=WEEKLY;UNTIL=20260921T170000Z']); w.go()
    assert exdates() is not None and exdates().to_ical() == b'20260914T190000'


def test_a_later_cancellation_reaches_icloud():
    w = World('google'); w.go(days=24)
    w.g['x'] = {'id': 'x', 'status': 'cancelled', 'recurringEventId': 'choir',
                'originalStartTime': {'dateTime': (FIRST + 35 * DAY).isoformat()}}
    w.go()
    assert w.ic.event('choir')['exdate'].to_ical() == b'20261012T190000'
    del w.g['x']; w.go()
    assert 'exdate' not in w.ic.event('choir'), 'and back again'


# ----------------------------- doubt ------------------------------------------
def test_a_series_missing_from_an_answer_is_not_deleted():
    for origin in BOTH:
        w = World(origin); w.go(days=24)
        w.api.hide.add(w.gid); w.ic.hide.add(w.uid)   # e.g. an incomplete answer
        w.go(passes=3)
        assert w.titles() == (['Choir'], ['Choir']) and w.writes == [], (origin, w.writes)
        w.api.fail['get'] = FakeHttpError(503); w.ic.fail['load'] = OSError('timed out')
        w.go(passes=3)
        assert w.writes == [] and len(w.entries) == 1
        w.api.hide.clear(); w.ic.hide.clear(); w.api.fail.clear(); w.ic.fail.clear()
        w.edit(origin, 'Choir (new)'); w.go()
        assert w.titles() == (['Choir (new)'], ['Choir (new)'])


def test_a_series_that_is_looked_up_keeps_its_cancelled_occurrences():
    """Asked for a single series, Google doesn't say which occurrences are cancelled."""
    w = World('google'); w.go(days=24)
    w.g['x'] = {'id': 'x', 'status': 'cancelled', 'recurringEventId': 'choir',
                'originalStartTime': {'dateTime': (FIRST + 35 * DAY).isoformat()}}
    w.go(); w.ic.writes.clear()
    w.api.hide.update(('choir', 'x')); w.go()
    assert w.ic.writes == []
    w.edit('google', 'Choir (new)'); w.go()
    assert w.titles()[1] == ['Choir (new)'] and 'exdate' in w.ic.event('choir')


def test_an_unexpected_answer_is_no_deletion():
    w = World('icloud'); w.go(days=24)
    w.ic.hide.add(w.uid)
    page = ICloudEvent(w.ic, w.uid, b'<html>Service unavailable</html>')
    w.ic.event_by_url = lambda url: page
    w.go()
    page.data = Calendar().to_ical()
    w.go()
    assert w.titles() == (['Choir'], ['Choir']) and w.writes == []


def test_only_a_404_of_the_real_caldav_client_means_deleted():
    import caldav
    import http.server
    import threading
    answers = {'/ok.ics': (200, Calendar.from_ical(b'BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:choir\r\n'
                                                   b'END:VEVENT\r\nEND:VCALENDAR\r\n').to_ical()),
               '/503.ics': (503, b'<html/>'), '/empty.ics': (200, b''), '/moved.ics': (410, b'')}
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = answers.get(self.path, (404, b''))
            self.send_response(status); self.send_header('Content-Length', str(len(body)))
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *args): pass
    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f'http://127.0.0.1:{server.server_port}'
        calendar = caldav.Calendar(caldav.DAVClient(url=base, timeout=5), url=base + '/home/')
        find = lambda path: CalendarSync._find_icloud_series(calendar, 'choir', {'icloud_url': base + path})
        assert find('/gone.ics') is None
        assert b'UID:choir' in Calendar.from_ical(find('/ok.ics').data).to_ical()
        for doubtful in ('/503.ics', '/empty.ics', '/moved.ics'):
            try: found = find(doubtful)
            except Exception: continue
            raise AssertionError(f'{doubtful}: {found}')
    finally:
        server.shutdown()


def test_nothing_is_added_or_deleted_when_the_other_side_is_unknown():
    for origin in BOTH:
        w = World(origin); w.go(days=24)
        w.as_after_an_older_version()
        w.ic.fail['search'] = [OSError('timed out')]   # only the first query of the pass
        w.once()
        assert w.writes == [], (origin, w.writes)
        w.go(); assert w.writes == []
    # The second query to Google fails after the first has worked.
    w = World('icloud'); w.go(days=24)
    w.remove('icloud')
    w.api.fail['list'] = OSError('timed out')
    w.sync.sync_icloud_to_google(w.sync._google, w.ic)
    assert len(w.entries) == 1, 'still known, so that the deletion is carried out later'
    w.api.fail.clear(); w.go()
    assert w.titles() == ([], [])


def test_a_failed_series_is_tried_again_as_before():
    w = World('google'); w.go(days=10)
    w.sync._record_synced_event('choir', 'Choir', 'google', FIRST.isoformat(), failed=True, error='x',
                                end=(FIRST + timedelta(hours=1)).isoformat())
    w.sync._mark_series('choir')
    w.sync._cleanup_past_events()
    assert w.entries == {}


def test_mirrored_calendars_are_left_alone():
    w = World('google')
    w.sync.config['oneway_google_calendars'] = [{'calendar_id': 'team', 'prefix': '[T] '}]
    team = GoogleEvents({})
    listing = w.api.list
    w.api.list = lambda calendarId=None, **k: (team if calendarId == 'team' else w.api).__class__.list(
        team if calendarId == 'team' else w.api, **k)
    for week in range(5):
        at = FIRST + 7 * week * DAY
        team.store[f'm_{week}'] = {**google_series(f'm_{week}', start=at), 'recurrence': None,
                                   'iCalUID': 'm@google.com', 'recurringEventId': 'm'}
        w.go(days=7)
        assert w.titles()[0] == ['Choir'], 'never into the primary calendar'
        assert not any(e.get('series_seen') for e in w.entries.values() if e['source'] == 'google_oneway')
    w.api.list = listing


# ----------------------------- state files of older versions ------------------
def test_first_pass_with_an_old_state_file_changes_nothing():
    for origin in BOTH:
        w = World(origin); w.go(days=24)
        w.as_after_an_older_version()
        w.go(days=2)
        assert w.writes == [] and w.titles() == (['Choir'], ['Choir']), (origin, w.writes)
        w.edit('google', 'Choir (Google)'); w.go()
        assert w.titles() == (['Choir (Google)'], ['Choir (Google)']), origin
        w.edit('icloud', 'Choir (iCloud)'); w.go()
        assert w.titles() == (['Choir (iCloud)'], ['Choir (iCloud)']), origin
        w.remove('google'); w.go(days=1)
        assert w.titles() == ([], []), origin


def test_entries_without_the_new_fields_are_completed():
    for origin in BOTH:
        w = World(origin)   # the day before the first occurrence
        for entry in w.entries.values():
            entry.pop('series_seen'); entry.pop('icloud_url', None)
        w.go(days=24)
        assert w.writes == [] and [e['source'] for e in w.entries.values()] == [origin]
        w.remove(origin); w.go()
        assert w.titles() == ([], [])


def test_sides_that_already_differ_stay_until_the_next_edit():
    """The older version did not carry over edits. Which side is right is not known."""
    for origin in BOTH:
        for side in BOTH:
            w = World(origin); w.go(days=24)
            w.edit('google', 'Google title')
            w.as_after_an_older_version()
            w.go(days=2)
            assert w.writes == [] and w.titles() == (['Google title'], ['Choir']), w.titles()
            w.edit(side, 'Newest title'); w.go()
            assert w.titles() == (['Newest title'], ['Newest title']), (origin, side)


def _run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    logging.getLogger('sync_calendars').setLevel(logging.CRITICAL)
    sync_calendars.datetime = Clock
    try:
        for t in tests:
            try:
                t(); print(f"  PASS  {t.__name__}")
            except AssertionError as e:
                failed += 1; print(f"  FAIL  {t.__name__}: {e}")
            except Exception as e:
                failed += 1; print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    finally:
        sync_calendars.datetime = real.datetime
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
