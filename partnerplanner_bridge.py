"""
Optional bridge to PartnerPlanner, a planner app that shows the paired calendar.

The app never talks to Google or iCloud. This module sends it what is in the paired Google
calendar (a "snapshot"), and applies the changes that members made in the app to that
calendar. The ordinary sync then carries them over to iCloud.

It is off unless config.json has a "partnerplanner" block and PARTNERPLANNER_TOKEN is set.
Nothing in here may stop the Google <-> iCloud sync: every public method of Bridge catches
its errors.

The messages are described by the JSON Schemas in tests/partnerplanner_contract/, a copy of
packages/shared/bridge/ in the PartnerPlanner repository.
"""

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httplib2
import requests
from google.auth.exceptions import TransportError

VERSION = '1.0.0'
SCHEMA_VERSION = 1
API = '/api/v1/bridge'

# (connect, read) in seconds, like HTTP_TIMEOUT of the sync
TIMEOUT = (10, int(os.getenv('HTTP_TIMEOUT', '60')))
# Pause between two polls while the app can't be reached: doubles up to this.
MAX_PAUSE = 900
# The app calls the bridge offline after an hour.
HEARTBEAT_EVERY = 900
# A short outage (a deployment of the app) isn't worth a notification.
FAILURES_BEFORE_NOTICE = 5

logger = logging.getLogger('sync_calendars')


class AppError(Exception):
    """The app can't be reached or refused a request. `code` is short and stable."""

    def __init__(self, code, status=None, retry_after=None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.retry_after = retry_after


class Conflict(Exception):
    """The event isn't what the change was based on. The calendar wins."""


def create_bridge(sync):
    """The bridge for the "partnerplanner" block of config.json, or None if it is off."""
    config = sync.config.get('partnerplanner') or {}
    if not isinstance(config, dict) or config.get('enabled', True) is not True:
        return None
    token = os.getenv('PARTNERPLANNER_TOKEN', '').strip()
    if not token:
        logger.warning("PartnerPlanner bridge is configured, but PARTNERPLANNER_TOKEN is not set: off")
        return None
    url = urlsplit(str(config.get('base_url') or ''))
    local = url.hostname in ('localhost', '127.0.0.1')
    if not url.hostname or not (url.scheme == 'https' or (url.scheme == 'http' and local)):
        logger.error("PartnerPlanner bridge: 'base_url' must be an https address: off")
        return None
    logger.info("PartnerPlanner bridge is on")
    return Bridge(sync, config, token)


# ---------------------------------------------------------------- helpers

def _instant(value):
    """An RFC 3339 timestamp as an aware datetime, or None."""
    try:
        at = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


def _same(a, b):
    """Exactly the same instant. Google counts milliseconds, and two edits can be close."""
    first, second = _instant(a), _instant(b)
    return first is not None and first == second


def _same_moment(a, b):
    """Two of Google's {date} / {dateTime} values."""
    a, b = a or {}, b or {}
    if a.get('date') or b.get('date'):
        return a.get('date') == b.get('date')
    return _same(a.get('dateTime'), b.get('dateTime'))


def _rfc3339(at):
    return at.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _http_status(exc):
    return getattr(getattr(exc, 'resp', None), 'status', None)


def _is_permanent(exc):
    """Whether Google will refuse the same request again. Rate limits come as 403, too."""
    status = _http_status(exc)
    if status == 403:
        return not re.search(r'rateLimitExceeded|quotaExceeded', _error_reasons(exc))
    return status in (400, 404, 409, 410)


def _is_unreachable(exc):
    """Whether there was no answer at all, so that the next request would only wait as well."""
    if isinstance(exc, AppError):
        return exc.status is None
    return isinstance(exc, (OSError, httplib2.HttpLib2Error, TransportError))


def _error_reasons(exc):
    content = getattr(exc, 'content', b'')
    return content.decode('utf-8', 'replace') if isinstance(content, bytes) else str(content)


def _describe(exc):
    """An error for the app, without addresses, which contain calendar IDs."""
    if isinstance(exc, AppError):
        return exc.code
    status = _http_status(exc)
    return f"Google HTTP {status}" if status is not None else type(exc).__name__


def _redact(text):
    text = re.sub(r'https?://\S+', '<address>', str(text))
    return re.sub(r'[^\s@<>]+@[^\s@<>]+', '<address>', text)[:500]


# ---------------------------------------------------------------- Google <-> messages

def _moment(value):
    """Google's start, end or originalStartTime, reduced to what the app needs."""
    value = value or {}
    if value.get('date'):
        return {'date': value['date']}
    return {k: value[k] for k in ('dateTime', 'timeZone') if value.get(k)}


def snapshot_event(event, origin):
    """A Google event as an item of the snapshot, or None if the app has no use for it."""
    occurrence = {}
    if event.get('recurringEventId'):
        occurrence = {'recurringEventId': event['recurringEventId'],
                      'originalStartTime': _moment(event.get('originalStartTime'))}
    if event.get('status') == 'cancelled':
        # Only cancelled occurrences matter. A deleted event is simply missing.
        return {'id': event['id'], 'status': 'cancelled', **occurrence} if occurrence else None
    if not event.get('start') or not event.get('end') or not event.get('updated'):
        return None
    item = {
        'id': event['id'],
        'status': 'tentative' if event.get('status') == 'tentative' else 'confirmed',
        'start': _moment(event['start']),
        'end': _moment(event['end']),
        'updated': event['updated'],
        'origin': origin,
        **occurrence,
    }
    for key, limit in (('iCalUID', 2048), ('summary', 10_000), ('description', 100_000),
                       ('location', 10_000)):
        if event.get(key):
            item[key] = str(event[key])[:limit]
    if event.get('recurrence'):
        item['recurrence'] = list(event['recurrence'])
    pp_event_id = ((event.get('extendedProperties') or {}).get('private') or {}).get('ppEventId')
    if pp_event_id:
        item['ppEventId'] = str(pp_event_id)[:100]
    return item


def _patch_moment(value):
    """start or end for a patch. The other form is cleared, or Google would mix the two."""
    if 'date' in value:
        return {'date': value['date'], 'dateTime': None, 'timeZone': None}
    return {'date': None, 'dateTime': value['dateTime'], 'timeZone': value['timeZone']}


def patch_body(changes):
    """The body of events.patch. Only the known fields; null clears one."""
    body = {key: changes[key] for key in ('summary', 'description', 'location') if key in changes}
    for key in ('start', 'end'):
        if key in changes:
            body[key] = _patch_moment(changes[key])
    if 'recurrence' in changes:
        body['recurrence'] = changes['recurrence'] or None
    return body


def _has(event, changes):
    """Whether the event already is as the change wants it (the answer to it got lost)."""
    for key, value in changes.items():
        if key in ('start', 'end'):
            if not _same_moment(event.get(key), value):
                return False
        elif key == 'recurrence':
            if sorted(event.get(key) or []) != sorted(value):
                return False
        elif (event.get(key) or None) != (value or None):
            return False
    return True


def google_event_id(pp_event_id):
    """The ID an event of the app gets in Google, so that it can't be created twice.
    Google allows a-v and 0-9."""
    return 'pp' + pp_event_id.replace('-', '').lower()


# ---------------------------------------------------------------- the bridge

class Bridge:
    def __init__(self, sync, config, token, session=None, clock=time.monotonic, sleep=time.sleep):
        self.sync = sync
        self.config = config
        self.base = str(config['base_url']).rstrip('/') + API
        self.poll_seconds = max(30, int(config.get('command_poll_seconds', 60)))
        self.past = timedelta(days=int(config.get('window_past_days', 90)))
        self.future = timedelta(days=int(config.get('window_future_days', 730)))
        self.session = session or requests.Session()
        self.session.headers.update({'Authorization': f'Bearer {token}',
                                     'User-Agent': f'CalendarSync-bridge/{VERSION}'})
        self.clock = clock
        self.sleep = sleep
        self.failures = 0
        self.pause_until = 0
        # What the owner was told: {topic: text}. Each problem is reported once.
        self.notified = {}
        # A problem that didn't stop the action it happened in
        self.deferred = None
        self.last_heartbeat = None
        # Commands that are done, but whose ack didn't get through: {command id: ack}
        self.unacked = {}

    # ---- called by the main loop; none of these raises

    def after_sync(self):
        """After each pass, also a failed one: Google may be fine while iCloud isn't."""
        self._guard('snapshot', self.push_snapshot)
        for source in self._extra_sources():
            self._guard('extra calendar', lambda source=source: self.push_source(source))
        self._guard('heartbeat', self.heartbeat)

    def _extra_sources(self):
        """The usable entries of "extra_sources". The owner is told once about the others."""
        sources = self.config.get('extra_sources') or []
        listed = sources if isinstance(sources, list) else []
        valid = [s for s in listed if isinstance(s, dict) and s.get('key') and s.get('calendar_id')]
        if len(valid) < len(listed) or listed is not sources:
            text = ("'extra_sources' in config.json must be a list of "
                    '{"key": "...", "calendar_id": "..."}; what is not like that is ignored')
            if self.notified.get('extra_sources') != text:
                logger.error(f"PartnerPlanner bridge: {text}")
            self._notify_once('extra_sources', text)
        return valid

    def wait(self, seconds):
        """Waits for the next pass and polls for commands. Returns early if one was applied."""
        end = self.clock() + seconds
        while True:
            left = end - self.clock()
            if left <= 0:
                return
            pause = max(self.poll_seconds, self.pause_until - self.clock())
            self.sleep(min(left, pause))
            if self.clock() < self.pause_until:
                continue
            # The last poll starts when the pass is due (with a short interval, every one does).
            deadline = max(end, self.clock() + self.poll_seconds)
            if self._guard('commands', lambda: self.poll_and_apply_commands(deadline)):
                return
            if self.last_heartbeat is None or self.clock() - self.last_heartbeat >= HEARTBEAT_EVERY:
                self._guard('heartbeat', self.heartbeat)

    def _guard(self, what, action):
        """Runs `action`; False if it failed. A bridge problem is never the sync's problem."""
        if self.clock() < self.pause_until:
            return False
        self.deferred = None
        try:
            result = action()
        except Exception as e:
            self._failed(what, e)
            return False
        if self.deferred is not None:
            self._failed(what, self.deferred)
        else:
            self.failures = 0
            self.pause_until = 0
            self.notified.pop(what, None)
            self.notified.pop('app', None)
        return result

    def _failed(self, what, error):
        text = _describe(error)
        logger.warning(f"PartnerPlanner bridge: {what} failed: {text}")
        logger.debug("Full traceback:", exc_info=error)
        if not isinstance(error, AppError):
            return  # Google or a bug: the app is fine, so keep polling
        if error.status is not None and 400 <= error.status < 500 and error.status not in (401, 429):
            # This request is wrong, others may work.
            self._notify_once(what, f"{what}: {text}")
            return
        self.failures += 1
        pause = min(MAX_PAUSE, self.poll_seconds * 2 ** min(self.failures, 10))
        self.pause_until = self.clock() + max(pause, min(error.retry_after or 0, 3600))
        if error.status == 401 or self.failures >= FAILURES_BEFORE_NOTICE:
            self._notify_once('app', text)

    def _notify_once(self, topic, text):
        if self.notified.get(topic) == text:
            return
        self.notified[topic] = text
        self.sync.send_notification(
            "PartnerPlanner", f"PartnerPlanner bridge: {text}. The calendar sync itself goes on.")

    # ---- HTTP

    def _request(self, method, path, body=None, headers=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8', 'replace')
        try:
            # A redirect could take the token somewhere else.
            response = self.session.request(
                method, self.base + path, data=data, timeout=TIMEOUT, allow_redirects=False,
                headers={'Content-Type': 'application/json', **(headers or {})} if data else headers)
        except requests.RequestException as e:
            raise AppError(f'the app is not reachable ({type(e).__name__})') from None
        status = response.status_code
        if status in (200, 204, 304):
            return response
        if status == 401:
            raise AppError('the app does not accept the token (revoked?)', status)
        retry_after = response.headers.get('Retry-After', '')
        raise AppError(f'the app answered HTTP {status}', status,
                       int(retry_after) if retry_after.isdigit() else None)

    # ---- (1) the calendar as it is

    def _list(self, service, calendar_id, start, end, **options):
        """All pages. An error leaves no half calendar: missing events count as deleted."""
        events, page_token, zone = [], None, 'UTC'
        while True:
            page = service.events().list(
                calendarId=calendar_id, timeMin=_rfc3339(start), timeMax=_rfc3339(end),
                maxResults=2500, pageToken=page_token, **options).execute()
            events.extend(page.get('items', []))
            zone = page.get('timeZone') or zone
            page_token = page.get('nextPageToken')
            if not page_token:
                return events, zone

    def _origin(self, event):
        entry = self.sync.state['synced_events'].get(event.get('iCalUID') or '')
        return 'icloud' if (entry or {}).get('source') == 'icloud' else 'google'

    def push_snapshot(self):
        now = datetime.now(timezone.utc)
        start, end = now - self.past, now + self.future
        events, zone = self._list(self.sync.get_google_service(),
                                  self.sync.config['google_calendar_id'],
                                  start, end, singleEvents=False, showDeleted=True)
        items = [snapshot_event(event, self._origin(event)) for event in events]
        content = {'timeZone': zone,
                   'events': sorted((i for i in items if i is not None), key=lambda i: i['id'])}
        digest = hashlib.sha256(
            json.dumps(content, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
        body = {'schemaVersion': SCHEMA_VERSION, 'generatedAt': _rfc3339(now),
                'window': {'from': _rfc3339(start), 'to': _rfc3339(end)}, **content}
        response = self._request('PUT', '/calendar/snapshot', body, {'If-None-Match': f'"{digest}"'})
        if response.status_code != 200:
            logger.debug("PartnerPlanner bridge: snapshot unchanged")
            return
        result = response.json()
        if result.get('status') == 'held':
            count = result.get('heldDeletions')
            logger.warning(f"PartnerPlanner bridge: the app holds back {count} deletions")
            self._notify_once('held', f"{count} events are gone from the calendar. "
                              "Please confirm that in the app")
        else:
            self.notified.pop('held', None)
            logger.info(f"PartnerPlanner bridge: snapshot sent ({result.get('inserted')} new, "
                        f"{result.get('updated')} changed, {result.get('deleted')} deleted)")

    def push_source(self, source):
        """An extra Google calendar that the app only shows. Titles stay here unless wanted."""
        now = datetime.now(timezone.utc)
        events, zone = self._list(self.sync.get_google_service(), source['calendar_id'],
                                  now - self.past, now + self.future, singleEvents=True)
        details = source.get('details') is True
        items = []
        for event in events:
            if event.get('status') == 'cancelled' or not event.get('start') or not event.get('end'):
                continue
            item = {'id': event['id'], 'start': _moment(event['start']), 'end': _moment(event['end'])}
            if event.get('transparency') in ('opaque', 'transparent'):
                item['transparency'] = event['transparency']
            if details:
                item.update({k: str(event[k])[:10_000] for k in ('summary', 'location') if event.get(k)})
            items.append(item)
        self._request('PUT', '/sources/' + quote(str(source['key']), safe=''), {
            'schemaVersion': SCHEMA_VERSION, 'name': str(source.get('name') or source['key']),
            'timeZone': zone, 'events': items})

    # ---- (2) changes made in the app

    def poll_and_apply_commands(self, deadline=None):
        """Applies what is waiting. True if the calendar has changed.

        Stops at `deadline`, so that the next pass isn't held up, and as soon as Google or the app
        doesn't answer: each further command would wait for its own timeout. What is left
        comes with the next poll."""
        for command_id, ack in list(self.unacked.items()):
            self._ack(command_id, ack)
        response = self._request('GET', '/commands')
        if response.status_code != 200:
            return False
        message = response.json()
        if message.get('schemaVersion') != SCHEMA_VERSION:
            raise AppError('the app is newer than this bridge, please update CalendarSync', 400)
        service = self.sync.get_google_service()
        applied = conflicts = 0
        error = None
        dropped = False
        for command in message.get('commands', []):
            if deadline is not None and self.clock() >= deadline:
                break
            try:
                ack = self._apply(service, command)
            except Exception as e:
                # Not acknowledged: the app sends it again. The others may still work.
                error = e
                logger.warning(f"PartnerPlanner bridge: {command.get('op')} postponed: {_describe(e)}")
                if isinstance(e, ConnectionError) and not dropped:
                    dropped = True  # one connection was dropped at once; a new one may do
                elif _is_unreachable(e):
                    break
                continue
            applied += ack['status'] == 'ok'
            conflicts += ack['status'] == 'conflict'
            self.unacked[command['id']] = ack
            try:
                self._ack(command['id'], ack)
            except AppError as e:
                error = e
                if _is_unreachable(e):
                    break
        if applied or conflicts:
            logger.info(f"PartnerPlanner bridge: {applied} change(s) applied, {conflicts} conflict(s)")
        self.deferred = error
        # After a conflict the app waits for the version of the calendar; the pass sends it, too.
        return bool(applied or conflicts)

    def _ack(self, command_id, ack):
        try:
            self._request('POST', f'/commands/{quote(command_id, safe="")}/ack', ack)
        except AppError as e:
            if e.status in (400, 404, 409, 422):
                # The app doesn't want it (any more). Sending it again wouldn't change that.
                logger.warning(f"PartnerPlanner bridge: ack refused: {e.code}")
            else:
                raise
        self.unacked.pop(command_id, None)

    def _apply(self, service, command):
        """Does one command and returns its ack. Raises if it is worth another try."""
        if command['id'] in self.unacked:
            return self.unacked[command['id']]
        actions = {'create': self._create, 'update': self._update, 'delete': self._delete,
                   'update_occurrence': self._update_occurrence,
                   'cancel_occurrence': self._cancel_occurrence}
        action = actions.get(command.get('op'))
        if action is None:
            return {'status': 'failed', 'error': 'Unknown operation'}
        try:
            return {'status': 'ok', **action(service, command)}
        except Conflict:
            return {'status': 'conflict'}
        except Exception as e:
            if _http_status(e) == 412:
                return {'status': 'conflict'}  # changed since we looked
            if _is_permanent(e):
                return {'status': 'failed', 'error': _describe(e)}
            raise

    # Everything below works on the paired calendar only.

    @property
    def calendar_id(self):
        return self.sync.config['google_calendar_id']

    def _get(self, service, event_id):
        """The event, or None if it is deleted."""
        try:
            event = service.events().get(calendarId=self.calendar_id, eventId=event_id).execute()
        except Exception as e:
            if _http_status(e) in (404, 410):
                return None
            raise
        return None if event.get('status') == 'cancelled' else event

    @staticmethod
    def _execute(request, event):
        """Sends a write that Google refuses (412) if the event has changed since it was read."""
        if event.get('etag') and hasattr(request, 'headers'):
            request.headers['If-Match'] = event['etag']
        return request.execute()

    def _create(self, service, command):
        pp_event_id, wanted = command['ppEventId'], command['event']
        found = service.events().list(
            calendarId=self.calendar_id, singleEvents=False,
            privateExtendedProperty=f'ppEventId={pp_event_id}').execute().get('items', [])
        event_id = google_event_id(pp_event_id)
        # A copy made in Google has the same tag. The original has the ID from below.
        found.sort(key=lambda event: event['id'] != event_id)
        if found:
            return {'googleEventId': found[0]['id'], 'updated': found[0]['updated']}
        body = {key: wanted[key] for key in ('summary', 'description', 'location') if wanted.get(key)}
        body.update({key: dict(wanted[key]) for key in ('start', 'end')})
        if wanted.get('recurrence'):
            body['recurrence'] = list(wanted['recurrence'])
        body['id'] = event_id
        body['extendedProperties'] = {'private': {'ppEventId': pp_event_id}}
        try:
            event = service.events().insert(calendarId=self.calendar_id, body=body).execute()
        except Exception as e:
            if _http_status(e) != 409:
                raise
            # It was there before. If it has been deleted since, the next snapshot says so.
            event = service.events().get(calendarId=self.calendar_id, eventId=event_id).execute()
        return {'googleEventId': event['id'], 'updated': event['updated']}

    def _update(self, service, command):
        event = self._get(service, command['googleEventId'])
        if event is None:
            raise Conflict()
        changes = command['changes']
        if not _has(event, changes):
            if not _same(event.get('updated'), command['baseUpdated']):
                raise Conflict()
            event = self._execute(service.events().patch(
                calendarId=self.calendar_id, eventId=event['id'], body=patch_body(changes)), event)
        return {'updated': event['updated']}

    def _delete(self, service, command):
        event = self._get(service, command['googleEventId'])
        if event is None:
            return {}
        if not _same(event.get('updated'), command['baseUpdated']):
            raise Conflict()
        self._execute(service.events().delete(
            calendarId=self.calendar_id, eventId=event['id']), event)
        return {}

    def _occurrence(self, service, command):
        """(series, occurrence); the occurrence may be a cancelled one."""
        series = self._get(service, command['googleEventId'])
        if series is None:
            raise Conflict()
        original = command['originalStart']
        starts = original.get('date') or original['dateTime']
        page = service.events().instances(
            calendarId=self.calendar_id, eventId=series['id'], showDeleted=True,
            originalStart=starts).execute()
        found = list(page.get('items', []))
        if not found:
            # Google names occurrences after their original start.
            suffix = re.sub(r'[-:]|\.\d+', '', starts if 'date' in original else _rfc3339(_instant(starts)))
            try:
                found = [service.events().get(
                    calendarId=self.calendar_id, eventId=f"{series['id']}_{suffix}").execute()]
            except Exception as e:
                if _http_status(e) not in (400, 404, 410):
                    raise
        for event in found:
            if _same_moment(event.get('originalStartTime'), original):
                return series, event
        raise Conflict()  # the series has been moved or shortened

    @staticmethod
    def _check_base(command, *events):
        """The change was made on the series as it was, or on the occurrence as it was."""
        if not any(_same(event.get('updated'), command['baseUpdated']) for event in events):
            raise Conflict()

    def _series_updated(self, service, series):
        current = self._get(service, series['id'])
        return {'updated': (current or series)['updated']}

    def _update_occurrence(self, service, command):
        series, event = self._occurrence(service, command)
        if event.get('status') == 'cancelled':
            raise Conflict()
        changes = command['changes']
        if not _has(event, changes):
            self._check_base(command, series, event)
            self._execute(service.events().patch(
                calendarId=self.calendar_id, eventId=event['id'], body=patch_body(changes)), event)
        return self._series_updated(service, series)

    def _cancel_occurrence(self, service, command):
        series, event = self._occurrence(service, command)
        if event.get('status') != 'cancelled':
            self._check_base(command, series, event)
            self._execute(service.events().delete(
                calendarId=self.calendar_id, eventId=event['id']), event)
        return self._series_updated(service, series)

    # ---- (3) sign of life

    def heartbeat(self):
        state = self.sync.state
        last_sync = None
        if state.get('last_sync'):
            # Stored as local time without an offset.
            last_sync = _rfc3339(datetime.fromisoformat(state['last_sync']).astimezone())
        error = state.get('last_error')
        self._request('POST', '/heartbeat', {
            'version': VERSION, 'lastSyncAt': last_sync,
            'lastError': _redact(error) if error else None,
            'pendingCommands': len(self.unacked)})
        self.last_heartbeat = self.clock()
