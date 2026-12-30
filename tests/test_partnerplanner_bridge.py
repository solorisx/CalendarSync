#!/usr/bin/env python3
"""
Tests of the PartnerPlanner bridge: the real module and the real CalendarSync, with
in-memory fakes for Google, iCloud and the app. Every message is checked against the
JSON Schemas in partnerplanner_contract/ (a copy from the PartnerPlanner repository).

Run:  python3 tests/test_partnerplanner_bridge.py   (needs requirements-dev.txt)
"""
import glob
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import httplib2
import requests
from google.auth.exceptions import TransportError
from googleapiclient.discovery import build
from googleapiclient.http import HttpMock
from jsonschema import Draft202012Validator

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import partnerplanner_bridge as pb
import sync_calendars
from test_sync_pingpong import (FakeGoogleEvents, FakeHttpError, FakeICloudCalendar, SandboxSync,
                                _Exec, cycle, icloud_ics, tick_iso)
from test_sync_recurring import _icloud_master_ics

CONTRACT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'partnerplanner_contract')
PP_ID = '01950000-0000-7000-8000-000000000001'
COMMAND_ID = '01950000-0000-7000-8000-0000000000%02d'
TOKEN = 'ppb_' + 'x' * 43
CONFIG = {'base_url': 'https://app.example.com', 'command_poll_seconds': 60}
SOON = (datetime.now(timezone.utc) + timedelta(days=10)).replace(hour=17, minute=0, second=0, microsecond=0)


def schema(name):
    with open(os.path.join(CONTRACT, f'{name}.schema.json')) as f:
        return Draft202012Validator(json.load(f))


# ----------------------------- fakes ---------------------------------------
class Write(_Exec):
    """A write request; refuses with 412 if the event isn't the expected one any more."""
    def __init__(self, action, event):
        self.headers, self._action, self._event = {}, action, event
    def execute(self):
        expected = self.headers.get('If-Match')
        if expected is not None and self._event is not None and expected != self._event.get('etag'):
            raise FakeHttpError(412)
        return self._action()


class GoogleEvents(FakeGoogleEvents):
    def __init__(self, store):
        super().__init__(store)
        self.fail = {}          # {method: exception}
        self.writes = []
    def _raise(self, method):
        if method in self.fail: raise self.fail[method]
    def _touch(self, event):
        event['updated'] = tick_iso()
        event['etag'] = f'"{event["updated"]}"'
        return dict(event)
    def list(self, privateExtendedProperty=None, showDeleted=None, **kwargs):
        self._raise('list')
        items = list(super().list(**kwargs)._v['items'])
        if privateExtendedProperty is not None:
            key, value = privateExtendedProperty.split('=')
            items = [e for e in items
                     if e.get('extendedProperties', {}).get('private', {}).get(key) == value]
        if not showDeleted:
            items = [e for e in items if e.get('status') != 'cancelled']
        return _Exec({'items': items, 'timeZone': 'Europe/Zurich'})
    def get(self, calendarId=None, eventId=None):
        self._raise('get')
        if eventId not in self.store: raise FakeHttpError(404)
        return _Exec(dict(self.store[eventId]))
    def insert(self, calendarId=None, body=None):
        def action():
            self._raise('insert')
            event_id = body.get('id')
            if event_id is None:
                return FakeGoogleEvents.insert(self, calendarId, body).execute()
            if event_id in self.store: raise FakeHttpError(409)
            event = {'status': 'confirmed', 'iCalUID': f'{event_id}@google.com', **body}
            self.store[event_id] = event
            self.writes.append('insert')
            return self._touch(event)
        return Write(action, None)
    def patch(self, calendarId=None, eventId=None, body=None):
        if eventId not in self.store: raise FakeHttpError(404)
        event = self.store[eventId]
        def action():
            self._raise('patch')
            for key, value in body.items():
                if isinstance(value, dict):
                    value = {**event.get(key, {}), **value}
                    value = {k: v for k, v in value.items() if v is not None}
                if value is None: event.pop(key, None)
                else: event[key] = value
            self.writes.append('patch')
            return self._touch(event)
        return Write(action, dict(event))
    def delete(self, calendarId=None, eventId=None):
        event = self.store.get(eventId)
        def action():
            self._raise('delete')
            if event is None: raise FakeHttpError(410)
            self.writes.append('delete')
            event['status'] = 'cancelled'
            self._touch(event)
            return ''
        return Write(action, dict(event) if event else None)
    def instances(self, calendarId=None, eventId=None, showDeleted=None, originalStart=None):
        def same(event):
            start = event.get('originalStartTime', {})
            return (start.get('date') or start.get('dateTime')) == originalStart
        return _Exec({'items': [dict(e) for e in self.store.values()
                                if e.get('recurringEventId') == eventId and same(e)]})


class Reply:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}
    def json(self): return self._body


class App:
    """The app's side of the contract. Validates what it gets."""
    def __init__(self):
        self.headers, self.log, self.commands, self.acks = {}, [], [], {}
        self.replies = []       # answers or exceptions to give first
        self.snapshots, self.sources, self.heartbeats, self.last_hash = [], {}, [], None
        self.held = None
    def request(self, method, url, data=None, timeout=None, allow_redirects=None, headers=None):
        assert timeout and allow_redirects is False
        assert url.startswith('https://app.example.com/api/v1/bridge/'), url
        path = url.split('/api/v1/bridge')[1]
        self.log.append(f'{method} {path}')
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception): raise reply
            if reply is not None: return reply
        body = json.loads(data) if data else None
        if path == '/calendar/snapshot':
            schema('snapshot').validate(body)
            digest = headers['If-None-Match']
            if digest == self.last_hash: return Reply(304)
            if self.held: return Reply(200, {'status': 'held', 'heldDeletions': self.held})
            self.last_hash = digest
            self.snapshots.append(body)
            return Reply(200, {'status': 'applied', 'inserted': 0, 'updated': 0, 'deleted': 0})
        if path == '/heartbeat':
            schema('heartbeat').validate(body); self.heartbeats.append(body); return Reply(204)
        if path.startswith('/sources/'):
            schema('source').validate(body); self.sources[path[9:]] = body; return Reply(204)
        if path == '/commands':
            open_commands = [c for c in self.commands if c['id'] not in self.acks]
            if not open_commands: return Reply(204)
            message = {'schemaVersion': 1, 'commands': open_commands}
            schema('commands').validate(message)
            return Reply(200, message)
        schema('ack').validate(body)
        self.acks[path.split('/')[2]] = body
        self.last_hash = None
        return Reply(204)


class Setup:
    def __init__(self, store=None, icloud=None, **config):
        self.google = {} if store is None else store
        self.icloud = icloud or FakeICloudCalendar()
        self.sync = SandboxSync(self.google, self.icloud)
        self.events = GoogleEvents(self.google)
        self.sync._google._e = self.events
        self.notices = []
        self.sync.send_notification = lambda title, text: self.notices.append(text)
        self.app = App()
        self.now = 0
        self.bridge = pb.Bridge(self.sync, {**CONFIG, **config}, TOKEN, session=self.app,
                                clock=lambda: self.now, sleep=self._sleep)
    def _sleep(self, seconds):
        assert seconds >= 0
        self.now += seconds
    def send(self, op, **fields):
        command = {'id': COMMAND_ID % len(self.app.commands), 'op': op, **fields}
        self.app.commands.append(command)
        applied = self.bridge.poll_and_apply_commands()
        return self.app.acks.get(command['id']), applied


def zurich(at):
    return {'dateTime': at.isoformat().replace('+00:00', 'Z'), 'timeZone': 'Europe/Zurich'}


def google_event(event_id='g1', **fields):
    return {'id': event_id, 'iCalUID': f'{event_id}@google.com', 'status': 'confirmed',
            'summary': 'Dinner', 'start': zurich(SOON), 'end': zurich(SOON + timedelta(hours=1)),
            'updated': '2026-01-01T00:00:00.123Z', 'etag': '"1"', **fields}


BASE = '2026-01-01T00:00:00.123+00:00'   # the same instant, written differently


def create(**fields):
    return {'ppEventId': PP_ID, 'event': {
        'summary': 'Dinner', 'description': None, 'location': 'Luigi', 'start': zurich(SOON),
        'end': zurich(SOON + timedelta(hours=2)), 'recurrence': [], **fields}}


def series(**fields):
    week = timedelta(days=7)
    occurrence = google_event(f'g1_{(SOON + week):%Y%m%dT%H%M%SZ}', recurringEventId='g1',
                              originalStartTime=zurich(SOON + week), start=zurich(SOON + week),
                              end=zurich(SOON + week + timedelta(hours=1)), **fields)
    return {'g1': google_event(recurrence=['RRULE:FREQ=WEEKLY']), occurrence['id']: occurrence}


# ----------------------------- off by default --------------------------------
def with_token(token, config):
    old = os.environ.pop('PARTNERPLANNER_TOKEN', None)
    try:
        if token is not None: os.environ['PARTNERPLANNER_TOKEN'] = token
        sync = SandboxSync({}, FakeICloudCalendar(), config=config)
        return sync_calendars._load_bridge(sync)
    finally:
        os.environ.pop('PARTNERPLANNER_TOKEN', None)
        if old is not None: os.environ['PARTNERPLANNER_TOKEN'] = old


def test_off_unless_configured_and_with_a_token():
    assert with_token(TOKEN, {}) is None
    assert with_token(None, {'partnerplanner': CONFIG}) is None
    assert with_token(' ', {'partnerplanner': CONFIG}) is None
    assert with_token(TOKEN, {'partnerplanner': {**CONFIG, 'enabled': False}}) is None
    assert with_token(TOKEN, {'partnerplanner': CONFIG}) is not None


def test_off_with_a_bad_configuration():
    for config in ({'base_url': 'http://app.example.com'}, {'base_url': ''}, {'enabled': True}, 'x',
                   {**CONFIG, 'command_poll_seconds': 'often'}):
        assert with_token(TOKEN, {'partnerplanner': config}) is None, config


class Stop(Exception):
    pass


def run_main(config, token=None):
    """main() until it sleeps for the first time; returns (seconds, whether the module was loaded)."""
    slept, old = [], (sync_calendars.CalendarSync, sync_calendars.time.sleep)
    def sleep(seconds):
        slept.append(seconds)
        raise Stop()
    def make():
        sync = SandboxSync({}, FakeICloudCalendar(), config=config)
        sync.run_sync = lambda: True
        sync.run_reconcile = lambda: None
        return sync
    sys.modules.pop('partnerplanner_bridge', None)
    try:
        sync_calendars.CalendarSync, sync_calendars.time.sleep = make, sleep
        sync_calendars.main()
    except Stop:
        pass
    finally:
        sync_calendars.CalendarSync, sync_calendars.time.sleep = old
        loaded = 'partnerplanner_bridge' in sys.modules
        sys.modules['partnerplanner_bridge'] = pb
    return slept, loaded


def test_main_loop_is_unchanged_without_a_bridge():
    assert run_main({}) == ([sync_calendars.SYNC_INTERVAL], False)


# ----------------------------- contract --------------------------------------
def test_contract_fixtures():
    files = glob.glob(os.path.join(CONTRACT, 'fixtures', '*', '*.json'))
    assert len(files) > 20
    for path in files:
        name = os.path.basename(os.path.dirname(path))
        with open(path) as f:
            valid = schema(name).is_valid(json.load(f))
        assert valid == os.path.basename(path).startswith('valid'), path


def test_every_command_of_the_contract_is_known():
    with open(os.path.join(CONTRACT, 'fixtures', 'commands', 'valid-all-ops.json')) as f:
        commands = json.load(f)['commands']
    s = Setup()
    for command in commands:
        ack = s.bridge._apply(s.sync._google, command)
        assert ack.get('error') != 'Unknown operation', command['op']


def test_google_calls_exist_in_the_real_client():
    """The fakes accept anything; the client library knows the real parameters."""
    events = build('calendar', 'v3', http=HttpMock(headers={'status': '200'}),
                   static_discovery=True).events()
    common = {'calendarId': 'c'}
    events.list(**common, timeMin='x', timeMax='x', maxResults=2500, pageToken=None,
                singleEvents=False, showDeleted=True)
    events.list(**common, singleEvents=False, privateExtendedProperty='ppEventId=x')
    events.instances(**common, eventId='e', showDeleted=True, originalStart='x')
    events.get(**common, eventId='e')
    events.insert(**common, body={})
    for request in (events.patch(**common, eventId='e', body={}), events.delete(**common, eventId='e')):
        request.headers['If-Match'] = '"1"'


# ----------------------------- snapshot --------------------------------------
def test_snapshot_has_what_the_app_needs_and_nothing_else():
    icloud = FakeICloudCalendar()
    icloud._store(icloud_ics('icloud-uid-1', SOON, summary='Choir'))
    s = Setup({'g1': google_event(description='Bring wine', attendees=[{'email': 'x@example.com'}],
                                  extendedProperties={'private': {'ppEventId': PP_ID, 'other': 'x'}})},
              icloud)
    cycle(s.sync)
    s.bridge.push_snapshot()
    [snapshot] = s.app.snapshots
    assert snapshot['timeZone'] == 'Europe/Zurich'
    by_title = {e['summary']: e for e in snapshot['events']}
    assert by_title['Choir']['origin'] == 'icloud' and by_title['Choir']['iCalUID'] == 'icloud-uid-1'
    dinner = by_title['Dinner']
    assert dinner['origin'] == 'google' and dinner['ppEventId'] == PP_ID
    assert dinner['description'] == 'Bring wine'
    assert 'attendees' not in dinner and 'extendedProperties' not in dinner


def test_snapshot_keeps_series_and_cancelled_occurrences():
    store = series(status='cancelled')
    store['gone'] = {'id': 'gone', 'status': 'cancelled'}
    s = Setup(store)
    s.bridge.push_snapshot()
    items = {e['id']: e for e in s.app.snapshots[0]['events']}
    assert items['g1']['recurrence'] == ['RRULE:FREQ=WEEKLY']
    [cancelled] = [e for e in items.values() if e['status'] == 'cancelled']
    assert cancelled['recurringEventId'] == 'g1' and cancelled['originalStartTime']
    assert 'gone' not in items


def test_unchanged_snapshot_is_recognised():
    s = Setup({'g1': google_event()})
    for _ in range(3): s.bridge.push_snapshot()
    assert len(s.app.snapshots) == 1
    s.google['g1']['summary'] = 'Lunch'
    s.bridge.push_snapshot()
    assert len(s.app.snapshots) == 2


def test_no_snapshot_of_half_a_calendar():
    s = Setup({'g1': google_event()})
    s.events.fail['list'] = FakeHttpError(500)
    s.bridge.after_sync()
    assert s.app.snapshots == [] and len(s.app.heartbeats) == 1


def test_held_snapshot_is_reported_once():
    s = Setup({'g1': google_event()})
    s.app.held = 7
    for _ in range(3): s.bridge.after_sync()
    assert len(s.notices) == 1 and '7 events' in s.notices[0]
    s.app.held = None
    s.bridge.after_sync()
    s.app.held, s.app.last_hash = 7, None
    s.bridge.after_sync()
    assert len(s.notices) == 2


def test_extra_calendar_sends_no_titles_by_default():
    source = {'key': 'work', 'calendar_id': 'work-id', 'name': 'Work'}
    for details in (False, True):
        s = Setup({'g1': google_event(location='Office')}, extra_sources=[{**source, 'details': details}])
        s.bridge.after_sync()
        [event] = s.app.sources['work']['events']
        assert ('Dinner' in json.dumps(event), 'Office' in json.dumps(event)) == (details, details)


# ----------------------------- commands --------------------------------------
def test_create_and_a_retry_does_not_duplicate():
    s = Setup()
    ack, applied = s.send('create', **create())
    assert applied and ack['status'] == 'ok'
    [event] = s.google.values()
    assert ack['googleEventId'] == event['id'] and ack['updated'] == event['updated']
    assert event['location'] == 'Luigi' and 'recurrence' not in event and 'description' not in event
    # The ack got lost, the bridge was restarted: the app sends it again.
    again, _ = s.send('create', **create())
    assert again == ack and len(s.google) == 1


def test_create_is_idempotent_even_if_the_lookup_finds_nothing():
    s = Setup()
    first, _ = s.send('create', **create())
    s.google[first['googleEventId']].pop('extendedProperties')
    again, _ = s.send('create', **create())
    assert again['googleEventId'] == first['googleEventId'] and len(s.google) == 1
    # Deleted in Google meanwhile: not created again, the snapshot reports it as missing.
    s.google[first['googleEventId']]['status'] = 'cancelled'
    again, _ = s.send('create', **create())
    assert again['status'] == 'ok' and s.events.writes == ['insert']


def test_created_event_reaches_icloud_and_its_deletion_too():
    s = Setup()
    ack, _ = s.send('create', **create())
    cycle(s.sync)
    assert [s.icloud.summary_of(uid) for uid in s.icloud.store] == ['Dinner']
    ack, _ = s.send('delete', googleEventId=ack['googleEventId'], baseUpdated=ack['updated'])
    assert ack == {'status': 'ok'}
    cycle(s.sync)
    assert s.icloud.store == {}


def test_created_series_keeps_its_time_zone_in_icloud():
    s = Setup()
    s.send('create', **create(recurrence=['RRULE:FREQ=WEEKLY']))
    cycle(s.sync)
    [ics] = s.icloud.store.values()
    assert b'DTSTART;TZID=Europe/Zurich:' in ics and b'BEGIN:VTIMEZONE' in ics


def test_update_changes_only_what_was_sent():
    s = Setup({'g1': google_event(description='Bring wine', location='Luigi')})
    ack, applied = s.send('update', googleEventId='g1', baseUpdated=BASE,
                          changes={'summary': 'Supper', 'location': None})
    event = s.google['g1']
    assert applied and ack == {'status': 'ok', 'updated': event['updated']}
    assert event['summary'] == 'Supper' and event['description'] == 'Bring wine'
    assert 'location' not in event


def test_update_switches_between_all_day_and_timed():
    s = Setup({'g1': google_event()})
    ack, _ = s.send('update', googleEventId='g1', baseUpdated=BASE,
                    changes={'start': {'date': '2027-01-01'}, 'end': {'date': '2027-01-02'}})
    assert s.google['g1']['start'] == {'date': '2027-01-01'}
    s.send('update', googleEventId='g1', baseUpdated=ack['updated'],
           changes={'start': zurich(SOON), 'end': zurich(SOON + timedelta(hours=1))})
    assert s.google['g1']['start'] == zurich(SOON)


def test_update_ends_a_series():
    s = Setup({'g1': google_event(recurrence=['RRULE:FREQ=WEEKLY'])})
    s.send('update', googleEventId='g1', baseUpdated=BASE, changes={'recurrence': []})
    assert 'recurrence' not in s.google['g1']


def test_conflict_if_the_event_was_changed():
    s = Setup({'g1': google_event(updated='2026-01-01T00:00:00.124Z')})   # a millisecond later
    for op, more in (('update', {'changes': {'summary': 'Supper'}}), ('delete', {})):
        ack, applied = s.send(op, googleEventId='g1', baseUpdated=BASE, **more)
        assert ack == {'status': 'conflict'}
        assert applied, 'the app waits for the version of the calendar'
    assert s.google['g1']['summary'] == 'Dinner' and s.events.writes == []


def test_conflict_if_the_event_changes_at_the_last_moment():
    s = Setup({'g1': google_event()})
    read = s.events.get
    def get(**kwargs):
        result = read(**kwargs)
        s.google['g1']['etag'] = '"2"'
        return result
    s.events.get = get
    ack, _ = s.send('update', googleEventId='g1', baseUpdated=BASE, changes={'summary': 'Supper'})
    assert ack == {'status': 'conflict'} and s.google['g1']['summary'] == 'Dinner'


def test_deleted_event():
    s = Setup({'g1': google_event(status='cancelled')})
    for event_id in ('g1', 'unknown'):
        ack, _ = s.send('update', googleEventId=event_id, baseUpdated=BASE, changes={'summary': 'x'})
        assert ack == {'status': 'conflict'}
        ack, _ = s.send('delete', googleEventId=event_id, baseUpdated=BASE)
        assert ack == {'status': 'ok'}


def test_update_that_was_done_already_is_no_conflict():
    s = Setup({'g1': google_event()})
    update = {'googleEventId': 'g1', 'baseUpdated': BASE,
              'changes': {'summary': 'Supper', 'description': None, 'start': zurich(SOON),
                          'end': zurich(SOON + timedelta(hours=1))}}
    first, _ = s.send('update', **update)
    again, _ = s.send('update', **update)
    assert again == first and s.events.writes == ['patch']


def test_occurrence_is_changed_and_cancelled():
    store = series()
    s = Setup(store)
    [occurrence] = [e for e in store.values() if e.get('recurringEventId')]
    target = {'googleEventId': 'g1', 'baseUpdated': BASE, 'originalStart': occurrence['originalStartTime']}
    ack, _ = s.send('update_occurrence', **target, changes={'summary': 'Picnic'})
    assert ack == {'status': 'ok', 'updated': store['g1']['updated']}, 'updated is that of the series'
    assert occurrence['summary'] == 'Picnic' and store['g1']['summary'] == 'Dinner'
    ack, _ = s.send('cancel_occurrence', **target)
    assert ack['status'] == 'ok' and occurrence['status'] == 'cancelled'
    assert store['g1']['status'] == 'confirmed'
    # Again: fine. But a cancelled one can't be changed.
    assert s.send('cancel_occurrence', **target)[0]['status'] == 'ok'
    assert s.send('update_occurrence', **target, changes={'summary': 'x'})[0] == {'status': 'conflict'}


def test_occurrence_conflicts():
    store = series(updated='2026-02-01T00:00:00Z')
    store['g1']['updated'] = '2026-02-01T00:00:00Z'
    s = Setup(store)
    [occurrence] = [e for e in store.values() if e.get('recurringEventId')]
    ack, _ = s.send('cancel_occurrence', googleEventId='g1', baseUpdated=BASE,
                    originalStart=occurrence['originalStartTime'])
    assert ack == {'status': 'conflict'}
    ack, _ = s.send('cancel_occurrence', googleEventId='g1', baseUpdated='2026-02-01T00:00:00Z',
                    originalStart=zurich(SOON + timedelta(days=3)))
    assert ack == {'status': 'conflict'}, 'there is no such occurrence'
    assert s.events.writes == []


def test_occurrence_is_found_by_its_id_if_the_query_finds_nothing():
    store = series()
    s = Setup(store)
    s.events.instances = lambda **kwargs: _Exec({'items': []})
    [occurrence] = [e for e in store.values() if e.get('recurringEventId')]
    ack, _ = s.send('cancel_occurrence', googleEventId='g1', baseUpdated=BASE,
                    originalStart=occurrence['originalStartTime'])
    assert ack['status'] == 'ok' and occurrence['status'] == 'cancelled'


def test_refused_by_google_is_failed_and_names_no_address():
    s = Setup({'g1': google_event()})
    s.events.fail['patch'] = FakeHttpError(403)
    ack, applied = s.send('update', googleEventId='g1', baseUpdated=BASE, changes={'summary': 'x'})
    assert ack == {'status': 'failed', 'error': 'Google HTTP 403'} and not applied


def test_temporary_problem_is_tried_again_and_holds_up_nothing_else():
    s = Setup({'g1': google_event(), 'g2': google_event('g2')})
    limited = FakeHttpError(403)
    limited.content = b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}'
    for problem in (FakeHttpError(503), FakeHttpError(429), limited, ConnectionError()):
        s.events.fail['patch'] = problem
        ack, _ = s.send('update', googleEventId='g1', baseUpdated=BASE, changes={'summary': 'x'})
        assert ack is None, problem
        s.app.commands.pop()
    s.app.commands.append({'id': COMMAND_ID % 50, 'op': 'update', 'googleEventId': 'g1',
                           'baseUpdated': BASE, 'changes': {'summary': 'x'}})
    ack, applied = s.send('delete', googleEventId='g2', baseUpdated=BASE)
    assert ack == {'status': 'ok'} and applied
    s.events.fail.clear()
    s.bridge.poll_and_apply_commands()
    assert s.app.acks[COMMAND_ID % 50]['status'] == 'ok'


def many_deletions(s, count=20):
    s.google.update({f'g{n}': google_event(f'g{n}') for n in range(count)})
    s.app.commands = [{'id': COMMAND_ID % n, 'op': 'delete', 'googleEventId': f'g{n}',
                       'baseUpdated': BASE} for n in range(count)]


def test_a_batch_stops_when_google_or_the_app_does_not_answer():
    def slow(s, error, seconds=60):
        def answer(*args, **kwargs):
            s.now += seconds
            raise error
        return answer
    for error in (TimeoutError('timed out'), httplib2.ServerNotFoundError(), TransportError(), OSError(113, 'x')):
        s = Setup(); many_deletions(s)
        s.events.get = slow(s, error)
        assert s.bridge.poll_and_apply_commands() is False
        assert s.now == 60 and s.app.acks == {}, error
    # A connection that is dropped at once may be the only one, but not twice.
    s = Setup(); many_deletions(s)
    s.events.get = slow(s, ConnectionResetError(), 0.1)
    s.bridge.poll_and_apply_commands()
    assert round(s.now, 1) == 0.2
    # The app takes the poll, but not the ack.
    s = Setup(); many_deletions(s)
    s.app.replies = [None, requests.ReadTimeout()]
    assert s.bridge.poll_and_apply_commands() is True
    assert s.events.writes == ['delete'] and len(s.bridge.unacked) == 1
    s.bridge.poll_and_apply_commands()
    assert s.events.writes == ['delete'] * 20 and s.bridge.unacked == {} and len(s.app.acks) == 20


def test_a_batch_stops_when_the_next_pass_is_due():
    s = Setup(); many_deletions(s)
    get = s.events.get
    def slow(**kwargs):
        s.now += 55
        return get(**kwargs)
    s.events.get = slow
    s.bridge.wait(900)
    assert 900 <= s.now < 960 and 0 < len(s.app.acks) < 20
    s.bridge.wait(900)
    assert len(s.app.acks) == 20
    # Each poll comes when the pass is due: it still does its work.
    for interval in (20, 60):
        s = Setup(); many_deletions(s)
        s.bridge.wait(interval)
        assert s.now == interval and len(s.app.acks) == 20, interval


def test_unknown_operation():
    s = Setup()
    ack = s.bridge._apply(s.sync._google, {'id': COMMAND_ID % 1, 'op': 'run', 'command': 'x'})
    assert ack == {'status': 'failed', 'error': 'Unknown operation'}


def test_newer_app_changes_nothing():
    s = Setup({'g1': google_event()})
    s.app.replies = [Reply(200, {'schemaVersion': 2, 'commands': [{'op': 'delete'}]})]
    s.bridge._guard('commands', s.bridge.poll_and_apply_commands)
    assert s.events.writes == [] and 'update CalendarSync' in s.notices[0]


def test_lost_ack_is_sent_again_without_doing_the_command_again():
    s = Setup()
    s.app.replies = [None, requests.ConnectionError()]
    ack, applied = s.send('create', **create())
    assert applied and ack is None
    s.now += 10_000
    s.bridge.wait(120)
    assert s.app.acks[COMMAND_ID % 0]['status'] == 'ok' and s.events.writes == ['insert']
    assert s.bridge.unacked == {}


def test_refused_ack_is_dropped():
    s = Setup()
    s.app.replies = [None, Reply(404)]
    s.send('create', **create())
    assert s.bridge.unacked == {}


# ----------------------------- the loop ---------------------------------------
def test_wait_polls_every_minute_and_returns_after_a_change():
    s = Setup({'g1': google_event()})
    s.bridge.wait(900)
    assert s.now == 900 and s.app.log.count('GET /commands') == 15
    s.app.commands = [{'id': COMMAND_ID % 1, 'op': 'delete', 'googleEventId': 'g1', 'baseUpdated': BASE}]
    s.bridge.wait(900)
    assert s.now == 960


def test_short_sync_interval_still_polls():
    s = Setup()
    for _ in range(3): s.bridge.wait(20)
    assert s.app.log.count('GET /commands') == 3


def test_backs_off_while_the_app_is_down_and_tells_once():
    s = Setup({'g1': google_event()})
    class Down(list):
        def __bool__(self): return True
        def pop(self, _): return requests.ConnectionError('https://app.example.com')
    s.app.replies = Down()
    for _ in range(40):
        s.bridge.after_sync()
        s.bridge.wait(900)
    assert s.now == 40 * 900, 'the sync keeps its rhythm'
    assert len(s.app.log) < 60, 'one attempt per pause, not one per minute'
    assert len(s.notices) == 1 and 'example.com' not in s.notices[0]
    s.app.replies = []
    s.now += 900
    s.bridge.after_sync()
    assert len(s.app.snapshots) == 1 and s.bridge.failures == 0


def test_revoked_token_is_reported_at_once_and_a_429_is_respected():
    s = Setup()
    s.app.replies = [Reply(401)]
    s.bridge.after_sync()
    assert len(s.app.log) == 1 and 'token' in s.notices[0]
    s = Setup()
    s.app.replies = [Reply(429, headers={'Retry-After': '1800'})]
    s.bridge.after_sync()
    s.bridge.wait(1740)
    assert len(s.app.log) == 1
    s.bridge.wait(120)
    assert len(s.app.log) > 1


def test_no_problem_of_the_bridge_reaches_the_sync():
    s = Setup({'g1': {'id': 'g1'}, 'g2': google_event('g2')}, extra_sources=[{}, 'x', None])
    s.sync.state['last_sync'] = 'nonsense'
    s.bridge.after_sync()
    s.app.replies = [Reply(200, None), Reply(200, []), Reply(302), Reply(500)]
    s.bridge.wait(3600)
    s.sync.get_google_service = lambda: 1 / 0
    s.bridge.after_sync()


def test_invalid_extra_sources_are_reported_once_and_stop_nothing():
    work = {'key': 'work', 'calendar_id': 'team'}
    for value, usable in ((True, 0), (5, 0), ('work', 0), (work, 0), ([work, 'x', {'key': 'y'}, None], 1),
                          ([work], 1), ([], 0), (None, 0), (False, 0)):
        s = Setup({'g1': google_event()}, extra_sources=value)
        for _ in range(2):
            s.bridge.after_sync()
        assert len(s.app.sources) == usable and len(s.app.heartbeats) == 2, value
        told = [n for n in s.notices if "'extra_sources' in config.json must be a list" in n]
        assert len(s.notices) == len(told) == (0 if value in ([work], [], None, False) else 1), (value, s.notices)


def test_running_icloud_series_is_shown_as_from_icloud():
    s = Setup()
    start = datetime.now(timezone.utc) - timedelta(days=30)
    s.icloud._store(_icloud_master_ics('yoga', 'Yoga', ['RRULE:FREQ=WEEKLY'], start))
    for _ in range(3):
        cycle(s.sync)
        s.sync._cleanup_past_events()
    s.bridge.after_sync()
    assert [e['origin'] for e in s.app.snapshots[-1]['events']] == ['icloud']


def test_heartbeat():
    s = Setup()
    s.sync.state['last_error'] = 'Sync failed: https://caldav.example.com/1 for x@example.com'
    s.sync.state['last_sync'] = '2026-01-01T12:00:00'
    s.bridge.after_sync()
    [beat] = s.app.heartbeats
    assert beat['lastError'] == 'Sync failed: <address> for <address>'
    assert datetime.fromisoformat(beat['lastSyncAt'].replace('Z', '+00:00')) == \
        datetime(2026, 1, 1, 12).astimezone()
    s.bridge.wait(7200)
    assert len(s.app.heartbeats) >= 7


def test_token_is_only_in_the_header():
    s = Setup()
    assert s.app.headers['Authorization'] == f'Bearer {TOKEN}'
    assert TOKEN not in json.dumps(s.app.log)


def _run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t(); print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1; print(f"  FAIL  {t.__name__}: {e}")
        except Exception as e:
            failed += 1; print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    import logging
    logging.getLogger('sync_calendars').setLevel(logging.CRITICAL)
    sys.exit(1 if _run_all() else 0)
