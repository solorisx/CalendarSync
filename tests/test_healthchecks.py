#!/usr/bin/env python3
"""
Tests for the healthchecks.io dead man's switch.

What they lock in:
  * a successful run pings /start then the plain URL, so a run that begins and
    never ends is distinguishable from one that never began;
  * a failed run pings /fail — on EVERY failure, not just the first, or
    healthchecks.io would believe the last run succeeded while the same error
    repeats;
  * no healthchecks_url configured means no pings and no errors;
  * a ping that hangs or fails never breaks the sync it is watching.

Run:  python3 tests/test_healthchecks.py     (plain, no pytest needed)
      python3 -m pytest tests/test_healthchecks.py
"""
import os, sys, itertools
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync_calendars
from sync_calendars import CalendarSync
import logging
from test_sync_pingpong import SandboxSync, FakeICloudCalendar, gevent, START
sync_calendars.logger.setLevel(logging.CRITICAL)  # after the import above, which lowers it

HC = "https://hc-ping.com/test-uuid"


class _Resp:
    def __init__(self, status_code=200): self.status_code = status_code


class FakePost:
    """Stands in for requests.post, recording every ping."""
    def __init__(self, raises=None, status_code=200):
        self.calls = []
        self._raises = raises
        self._status = status_code

    def __call__(self, url, data=None, timeout=None):
        self.calls.append({"url": url, "data": data, "timeout": timeout})
        if self._raises:
            raise self._raises
        return _Resp(self._status)

    @property
    def urls(self):
        return [c["url"] for c in self.calls]


def _sync(config=None, google_events=None):
    cfg = {"healthchecks_url": HC, "notify_url": None}
    if config: cfg.update(config)
    s = SandboxSync(google_events or {}, FakeICloudCalendar(), config=cfg)
    return s


def _patched(fake, fn):
    real = sync_calendars.requests.post
    sync_calendars.requests.post = fake
    try:
        return fn()
    finally:
        sync_calendars.requests.post = real


def test_successful_sync_pings_start_then_success():
    s = _sync(google_events={"gid_evt1abc": gevent(START + timedelta(days=2))})
    fake = FakePost()
    ok = _patched(fake, s.run_sync)
    assert ok is True, "sync should have succeeded"
    assert fake.urls == [HC + "/start", HC], f"expected start then success ping, got {fake.urls}"
    assert "Sync complete" in fake.calls[-1]["data"].decode(), "success ping should carry the run summary"


def test_failed_sync_pings_fail_with_error_body():
    s = _sync()
    s.get_icloud_calendar = lambda: (_ for _ in ()).throw(RuntimeError("caldav exploded"))
    fake = FakePost()
    ok = _patched(fake, s.run_sync)
    assert ok is False, "sync should have failed"
    assert fake.urls == [HC + "/start", HC + "/fail"], f"expected start then fail ping, got {fake.urls}"
    assert b"caldav exploded" in fake.calls[-1]["data"], "fail ping should carry the error"


def test_events_that_could_not_be_synced_ping_fail_and_are_reported_once():
    """The pass goes on, but the calendars stay different: that isn't a success."""
    s = _sync(google_events={"gid_evt1abc": gevent(START + timedelta(days=2))})
    told = []
    s.send_notification = lambda title, text: told.append(text)
    s._icloud.save_event = lambda data: (_ for _ in ()).throw(ValueError("refused"))
    fake, sleep = FakePost(), sync_calendars.time.sleep
    sync_calendars.time.sleep = lambda seconds: None
    try:
        for _ in range(3):
            assert _patched(fake, s.run_sync) is True
        assert fake.urls == [HC + "/start", HC + "/fail"] * 3, fake.urls
        assert b"1 errors" in fake.calls[-1]["data"] and len(told) == 1, told
        del s._icloud.save_event
        _patched(fake, s.run_sync)
        assert fake.urls[-1] == HC
    finally:
        sync_calendars.time.sleep = sleep


def test_repeated_identical_failure_still_pings_fail_every_time():
    """The ntfy notification de-duplicates identical errors; the ping must not,
    or the check goes on looking healthy while every run fails."""
    s = _sync()
    s.get_icloud_calendar = lambda: (_ for _ in ()).throw(RuntimeError("same error"))
    fake = FakePost()
    _patched(fake, s.run_sync)
    _patched(fake, s.run_sync)
    fails = [u for u in fake.urls if u.endswith("/fail")]
    assert len(fails) == 2, f"every failed run must ping /fail, got {fake.urls}"


def test_no_url_configured_means_no_pings():
    s = _sync(config={"healthchecks_url": None},
              google_events={"gid_evt1abc": gevent(START + timedelta(days=2))})
    fake = FakePost()
    ok = _patched(fake, s.run_sync)
    assert ok is True
    assert fake.calls == [], f"unconfigured healthchecks must stay silent, got {fake.urls}"


def test_ping_failure_does_not_break_sync():
    s = _sync(google_events={"gid_evt1abc": gevent(START + timedelta(days=2))})
    fake = FakePost(raises=OSError("network unreachable"))
    ok = _patched(fake, s.run_sync)
    assert ok is True, "a failing ping must not fail the sync"


def test_ping_passes_a_timeout():
    """The hang this whole feature guards against must not be reintroduced by
    the guard itself."""
    s = _sync()
    fake = FakePost()
    _patched(fake, lambda: s.ping_healthchecks("/start"))
    assert fake.calls[0]["timeout"] == sync_calendars.HTTP_TIMEOUT, "ping must use HTTP_TIMEOUT"


def test_trailing_slash_in_url_does_not_double_up():
    s = _sync(config={"healthchecks_url": HC + "/"})
    fake = FakePost()
    _patched(fake, lambda: s.ping_healthchecks("/start"))
    assert fake.urls == [HC + "/start"], f"got {fake.urls}"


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
