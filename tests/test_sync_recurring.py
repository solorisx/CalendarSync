#!/usr/bin/env python3
"""
Recurring-event tests.

Layer 1 here: RRULE/RDATE/EXDATE mapping fidelity against the REAL icalendar library
(no network, no fakes). Proves the Google<->iCal recurrence round-trip that Phase 4b's
sync directions depend on. Behavior tests (extended fakes) live alongside the ping-pong
suite as the recurring sync is wired in.

Run:  python3 tests/test_sync_recurring.py
"""
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # tests dir (sibling imports)
from sync_calendars import CalendarSync
from icalendar import Event, Calendar


def _vevent():
    ev = Event()
    ev.add('summary', 'Standup')
    ev.add('dtstart', datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc))
    ev.add('dtend', datetime(2026, 3, 1, 10, 30, tzinfo=timezone.utc))
    return ev


def _roundtrip(recurrence_list):
    ev = _vevent()
    CalendarSync._apply_google_recurrence(ev, recurrence_list)
    return CalendarSync._extract_ical_recurrence(ev)


def test_rrule_roundtrip_basic():
    assert _roundtrip(["RRULE:FREQ=WEEKLY;BYDAY=MO,WE"]) == ["RRULE:FREQ=WEEKLY;BYDAY=MO,WE"]


def test_rrule_with_exdate_roundtrip():
    src = ["RRULE:FREQ=DAILY;COUNT=3", "EXDATE:20260302T100000Z"]
    assert _roundtrip(src) == src


def test_exdate_with_tzid_param_preserved():
    src = ["RRULE:FREQ=WEEKLY;BYDAY=TU", "EXDATE;TZID=America/New_York:20260303T090000"]
    assert _roundtrip(src) == src, "TZID param on EXDATE must survive the round-trip"


def test_rdate_roundtrip():
    src = ["RRULE:FREQ=MONTHLY;BYMONTHDAY=15", "RDATE:20260401T120000Z"]
    assert _roundtrip(src) == src


def test_all_day_exdate_roundtrip():
    src = ["RRULE:FREQ=YEARLY", "EXDATE:20270101"]
    assert _roundtrip(src) == src


def test_apply_produces_real_rrule_property():
    ev = _vevent()
    CalendarSync._apply_google_recurrence(ev, ["RRULE:FREQ=WEEKLY;BYDAY=FR"])
    # The VEVENT must carry a real RRULE property that serializes into the ICS.
    ics = ev.to_ical().decode()
    assert "RRULE:FREQ=WEEKLY;BYDAY=FR" in ics
    assert ev.get('rrule') is not None


def test_empty_recurrence_is_noop():
    ev = _vevent()
    CalendarSync._apply_google_recurrence(ev, [])
    assert CalendarSync._extract_ical_recurrence(ev) == []


from datetime import timedelta
from test_sync_pingpong import FakeICloudCalendar, SandboxSync, cycle


def _icloud_master_ics(uid, summary, recurrence_lines, start):
    cal = Calendar(); ev = Event()
    ev.add('summary', summary); ev.add('uid', uid)
    ev.add('dtstart', start); ev.add('dtend', start + timedelta(hours=1))
    CalendarSync._apply_google_recurrence(ev, recurrence_lines)
    cal.add_component(ev)
    return cal.to_ical()


def _one_icloud_vevent(ic):
    cal = Calendar.from_ical(next(iter(ic.store.values())))
    return next(c for c in cal.walk() if c.name == "VEVENT")


def test_icloud_recurring_series_creates_ONE_google_master():
    """The headline fix: a weekly iCloud series must become ONE recurring Google event
    (carrying recurrence[]), not ~52 fanned-out singles."""
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = {}
    ic = FakeICloudCalendar()
    ic._store(_icloud_master_ics("icloud-weekly-1", "Standup",
                                 ["RRULE:FREQ=WEEKLY;BYDAY=MO"], start))
    s = SandboxSync(g, ic)
    cycle(s)
    assert len(g) == 1, f"expected ONE Google master, got {len(g)}: {list(g)}"
    ev = next(iter(g.values()))
    assert any("RRULE" in r for r in ev.get("recurrence", [])), ev.get("recurrence")


def test_google_recurring_master_creates_ONE_icloud_vevent():
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = {"gid_daily": {"id": "gid_daily", "iCalUID": "gid_daily@google.com",
                       "summary": "Daily", "recurrence": ["RRULE:FREQ=DAILY;COUNT=5"],
                       "start": {"dateTime": start.isoformat().replace("+00:00", "Z")},
                       "end": {"dateTime": (start + timedelta(hours=1)).isoformat().replace("+00:00", "Z")},
                       "updated": "2026-01-01T00:00:00Z"}}
    ic = FakeICloudCalendar()
    s = SandboxSync(g, ic)
    cycle(s)
    assert len(ic.store) == 1, f"expected ONE iCloud VEVENT, got {len(ic.store)}"
    ve = _one_icloud_vevent(ic)
    assert ve.get("rrule") is not None, "iCloud VEVENT must carry RRULE"


def test_recurring_no_pingpong_icloud_origin():
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = {}
    ic = FakeICloudCalendar(bump_on_update=True, emit_last_modified=True)
    ic._store(_icloud_master_ics("icloud-weekly-2", "Standup",
                                 ["RRULE:FREQ=WEEKLY"], start))
    s = SandboxSync(g, ic)
    cycle(s)  # initial mirror
    for _ in range(4):
        gr, ir = cycle(s)
        assert gr["updated"] == 0 and ir["updated"] == 0, f"recurring ping-pong: {gr} {ir}"
    assert len(g) == 1


def test_icloud_exdate_propagates_to_google():
    """An occurrence cancelled in iCloud (EXDATE on the master) must reach Google's
    recurrence[] — the user's real cancellation path."""
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = {}
    ic = FakeICloudCalendar()
    ic._store(_icloud_master_ics("icloud-weekly-3", "Standup",
                                 ["RRULE:FREQ=WEEKLY", "EXDATE:20260309T090000Z"], start))
    s = SandboxSync(g, ic)
    cycle(s)
    ev = next(iter(g.values()))
    rec = ev.get("recurrence", [])
    assert any("RRULE" in r for r in rec) and any("EXDATE" in r for r in rec), rec


def _gmaster(gid, start, recurrence, updated="2026-01-01T00:00:00Z"):
    return {gid: {"id": gid, "iCalUID": gid + "@google.com", "summary": "Standup",
                  "recurrence": recurrence,
                  "start": {"dateTime": start.isoformat().replace("+00:00", "Z")},
                  "end": {"dateTime": (start + timedelta(hours=1)).isoformat().replace("+00:00", "Z")},
                  "updated": updated}}


def _cancelled_exception(ex_id, parent, raw):
    return {ex_id: {"id": ex_id, "status": "cancelled", "recurringEventId": parent,
                    "originalStartTime": {"dateTime": raw}}}


def test_google_cancelled_occurrence_becomes_exdate_in_icloud():
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = {}
    g.update(_gmaster("gid_weekly", start, ["RRULE:FREQ=WEEKLY"]))
    g.update(_cancelled_exception("gid_weekly_ex1", "gid_weekly", "2026-03-09T09:00:00Z"))
    ic = FakeICloudCalendar()
    s = SandboxSync(g, ic)
    cycle(s)
    ve = _one_icloud_vevent(ic)
    assert ve.get("rrule") is not None
    assert ve.get("exdate") is not None, "cancelled Google occurrence must become an EXDATE"


def test_google_later_cancellation_propagates_via_recurrence_sig():
    """Cancelling an occurrence may not bump the master's `updated`; the recurrence
    signature must still catch it and propagate the new EXDATE."""
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = _gmaster("gid_weekly2", start, ["RRULE:FREQ=WEEKLY"])
    ic = FakeICloudCalendar()
    s = SandboxSync(g, ic)
    cycle(s)
    assert _one_icloud_vevent(ic).get("exdate") is None
    # user cancels one occurrence in Google (master.updated unchanged)
    g.update(_cancelled_exception("gid_weekly2_ex1", "gid_weekly2", "2026-03-09T09:00:00Z"))
    gr, ir = cycle(s)
    assert gr["updated"] == 1, "recurrence change should trigger an iCloud update"
    assert _one_icloud_vevent(ic).get("exdate") is not None


def test_migration_flags_legacy_fanout_only():
    loaded = {"synced_events": {
        "uid_2026-03-02T09:00:00+00:00": {"title": "Standup (recurring)", "source": "icloud"},
        "normal-1": {"title": "Lunch", "source": "icloud"},
    }}
    CalendarSync._migrate_fanout(loaded)
    assert loaded["synced_events"]["uid_2026-03-02T09:00:00+00:00"].get("legacy_fanout") is True
    assert "legacy_fanout" not in loaded["synced_events"]["normal-1"]


def test_legacy_fanout_single_not_auto_deleted_or_repushed():
    """A leftover fan-out single in Google must be neither auto-deleted (manual cleanup)
    nor re-pushed to iCloud."""
    key = "uid_2026-03-02T09:00:00+00:00"
    g = {"gid_x": {"id": "gid_x", "iCalUID": key, "summary": "Standup (recurring)",
                   "start": {"dateTime": "2026-03-02T09:00:00Z"},
                   "end": {"dateTime": "2026-03-02T09:30:00Z"}, "updated": "2026-01-01T00:00:00Z"}}
    ic = FakeICloudCalendar()
    s = SandboxSync(g, ic)
    s.state["synced_events"][key] = {"title": "Standup (recurring)", "source": "icloud",
                                     "start": "2026-03-02T09:00:00+00:00",
                                     "icloud_uid": key, "legacy_fanout": True}
    cycle(s)
    assert "gid_x" in g, "legacy fan-out single must NOT be auto-deleted from Google"
    assert len(ic.store) == 0, "legacy fan-out single must NOT be re-pushed to iCloud"


def test_writeback_of_recurring_google_event_keeps_signature_in_step():
    """An RRULE edit made on the iCloud copy is written back to Google, and the stored
    recurrence signature moves with it — otherwise the forward pass sees a phantom
    recurrence change and bounces a spurious update straight back."""
    start = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)
    g = {"gid_weekly": {"id": "gid_weekly", "iCalUID": "gid_weekly@google.com",
                        "summary": "Standup", "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"],
                        "start": {"dateTime": start.isoformat().replace("+00:00", "Z")},
                        "end": {"dateTime": (start + timedelta(hours=1)).isoformat().replace("+00:00", "Z")},
                        "updated": "2026-01-01T00:00:00Z"}}
    ic = FakeICloudCalendar(bump_on_update=False, emit_last_modified=True)
    s = SandboxSync(g, ic)
    cycle(s); cycle(s)
    uid = next(iter(ic.store))

    # User drops one occurrence in iCloud (adds an EXDATE) and renames the series.
    cal = Calendar.from_ical(ic.store[uid])
    ve = next(c for c in cal.walk() if c.name == "VEVENT")
    ve.add('exdate', datetime(2026, 3, 9, 9, tzinfo=timezone.utc))
    ve.pop('summary', None); ve.add('summary', "Standup (renamed in iCloud)")
    ve.pop('last-modified', None); ve.add('last-modified', datetime(2026, 6, 1, tzinfo=timezone.utc))
    ic.store[uid] = cal.to_ical()

    gr, ir = cycle(s)
    assert ir["writeback"] == 1, f"recurring edit should be written back: {ir}"
    assert g["gid_weekly"]["summary"] == "Standup (renamed in iCloud)"
    assert any("EXDATE" in r for r in g["gid_weekly"].get("recurrence", [])), \
        f"EXDATE should have reached Google: {g['gid_weekly'].get('recurrence')}"
    for _ in range(4):
        gr, ir = cycle(s)
        assert gr["updated"] == 0 and ir.get("writeback", 0) == 0, \
            f"phantom recurrence change bounced back: {gr} {ir}"


# ----------------------------- series and daylight saving time --------------
def _zurich_series(gid="gid_choir", recurrence=("RRULE:FREQ=WEEKLY",)):
    return {gid: {"id": gid, "iCalUID": gid + "@google.com", "summary": "Choir",
                  "recurrence": list(recurrence),
                  "start": {"dateTime": "2026-03-02T19:00:00+01:00", "timeZone": "Europe/Zurich"},
                  "end": {"dateTime": "2026-03-02T20:00:00+01:00", "timeZone": "Europe/Zurich"},
                  "updated": "2026-01-01T00:00:00Z"}}


def _wall_clock(ve, n):
    """The local time of the nth occurrence, as a calendar shows it."""
    from dateutil.rrule import rrulestr
    start = ve.get("dtstart").dt
    rule = rrulestr(ve.get("rrule").to_ical().decode(), dtstart=start.replace(tzinfo=None))
    zone = ZoneInfo(ve.get("dtstart").params.get("TZID", "UTC"))
    return rule[n].replace(tzinfo=zone).astimezone(ZoneInfo("Europe/Zurich")).hour


def test_google_series_keeps_its_wall_clock_in_icloud():
    """In UTC, a 19:00 series would be shown at 20:00 from the end of March on."""
    ic = FakeICloudCalendar()
    cycle(SandboxSync(_zurich_series(), ic))
    ve = _one_icloud_vevent(ic)
    assert [_wall_clock(ve, n) for n in (0, 8, 40)] == [19, 19, 19]
    ics = next(iter(ic.store.values())).decode()
    assert "DTSTART;TZID=Europe/Zurich:20260302T190000" in ics
    assert ics.count("BEGIN:VTIMEZONE") == 1 and "TZID:Europe/Zurich" in ics


def test_single_google_event_stays_in_utc():
    g = _zurich_series(); del g["gid_choir"]["recurrence"]
    ic = FakeICloudCalendar()
    cycle(SandboxSync(g, ic))
    ics = next(iter(ic.store.values())).decode()
    assert "DTSTART:20260302T180000Z" in ics and "VTIMEZONE" not in ics


def test_cancelled_occurrence_matches_the_series_time_zone():
    g = _zurich_series()
    g.update(_cancelled_exception("ex1", "gid_choir", "2026-04-06T17:00:00Z"))
    ic = FakeICloudCalendar()
    s = SandboxSync(g, ic)
    cycle(s)
    assert "EXDATE;TZID=Europe/Zurich:20260406T190000" in next(iter(ic.store.values())).decode()
    for _ in range(3):
        gr, ir = cycle(s)
        assert gr["updated"] == 0 and ir.get("writeback", 0) == 0, f"ping-pong: {gr} {ir}"


def test_icloud_series_keeps_its_time_zone_in_google():
    ic = FakeICloudCalendar()
    ic._store(_icloud_master_ics("icloud-choir", "Choir", ["RRULE:FREQ=WEEKLY"],
                                 datetime(2026, 3, 2, 19, tzinfo=ZoneInfo("Europe/Zurich"))))
    g = {}
    s = SandboxSync(g, ic)
    cycle(s)
    expected = {"dateTime": "2026-03-02T19:00:00+01:00", "timeZone": "Europe/Zurich"}
    assert next(iter(g.values()))["start"] == expected
    ic.user_edit("icloud-choir", "Choir (new)")
    cycle(s)
    event = next(iter(g.values()))
    assert event["summary"] == "Choir (new)" and event["start"] == expected


def test_writeback_of_an_old_utc_series_keeps_the_zone_in_google():
    """Copies written before the fix are in UTC. Editing one must not move the original."""
    g = _zurich_series()
    ic = FakeICloudCalendar(bump_on_update=False)
    s = SandboxSync(g, ic)
    cycle(s); cycle(s)
    [uid] = ic.store
    cal = Calendar.from_ical(_icloud_master_ics(uid, "Choir (new)", ["RRULE:FREQ=WEEKLY"],
                                                datetime(2026, 3, 2, 18, tzinfo=timezone.utc)))
    cal.walk("VEVENT")[0].add("last-modified", datetime(2026, 6, 1, tzinfo=timezone.utc))
    ic.store[uid] = cal.to_ical()
    _, ir = cycle(s)
    assert ir["writeback"] == 1
    assert g["gid_choir"]["summary"] == "Choir (new)"
    assert g["gid_choir"]["start"] == {"dateTime": "2026-03-02T19:00:00+01:00", "timeZone": "Europe/Zurich"}


def test_google_edit_of_an_old_utc_copy_keeps_the_zone_in_icloud():
    """The same the other way round: the original is in iCloud, its old copy in Google in UTC."""
    ic = FakeICloudCalendar()
    ic._store(_icloud_master_ics("icloud-choir", "Choir", ["RRULE:FREQ=WEEKLY"],
                                 datetime(2026, 3, 2, 19, tzinfo=ZoneInfo("Europe/Zurich"))))
    g = {}
    s = SandboxSync(g, ic)
    cycle(s); cycle(s)
    [event] = g.values()
    event.update(summary="Choir (new)", updated="2026-06-01T00:00:00Z",
                 start={"dateTime": "2026-03-02T18:00:00Z", "timeZone": "UTC"},
                 end={"dateTime": "2026-03-02T19:00:00Z", "timeZone": "UTC"})
    cycle(s)
    assert ic.summary_of("icloud-choir") == "Choir (new)"
    assert "DTSTART;TZID=Europe/Zurich:20260302T190000" in ic.store["icloud-choir"].decode()


def test_vtimezone_matches_the_zone():
    from sync_calendars import _vtimezone
    for name in ("Europe/Zurich", "America/New_York", "Australia/Sydney", "Asia/Tokyo"):
        cal = Calendar(); cal.add_component(_vtimezone(name, 2025))
        from dateutil.tz import tzical
        import io
        parsed = tzical(io.StringIO(cal.to_ical().decode())).get(name)
        for day in range(0, 2000, 5):
            at = datetime(2026, 1, 1, 12) + timedelta(days=day)
            assert at.replace(tzinfo=parsed).utcoffset() == at.replace(tzinfo=ZoneInfo(name)).utcoffset(), \
                f"{name} {at}"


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
    sys.exit(1 if _run_all() else 0)
