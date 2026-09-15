#!/usr/bin/env python3
"""
Regression tests for the silent-hang bug: a stalled HTTP connection must not
block the main loop forever.

In prod a Google SSL timeout made run_sync send an error notification, the
ntfy POST had no timeout, the server never answered, and the service sat
"Up" for 9 days without syncing. These point the real client code at a local
server that accepts connections and never replies, and assert it gives up.

Run:  python3 tests/test_timeouts.py     (plain, no pytest needed)
      python3 -m pytest tests/test_timeouts.py
"""
import os, sys, socket, threading, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync_calendars
from sync_calendars import CalendarSync
import logging
sync_calendars.logger.setLevel(logging.CRITICAL)

# Short enough to keep the suite fast; the assertions only need "returns at all".
sync_calendars.HTTP_TIMEOUT = (1, 1)
DEADLINE = 10


class _SilentServer:
    """Accepts TCP connections and never sends a byte."""
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.conns = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.sock.getsockname()[1]}/"

    def close(self):
        for c in self.conns:
            c.close()
        self.sock.close()


def _bare_sync(config):
    s = CalendarSync.__new__(CalendarSync)  # skip reading data/config.json
    s.config = config
    s.state = {"synced_events": {}, "last_error": None, "last_notification_sent": None}
    return s


def _run_bounded(fn):
    """Run fn in a thread; return (finished, elapsed, exception)."""
    result = {}
    def target():
        try:
            fn()
        except Exception as e:
            result["exc"] = e
    t0 = time.monotonic()
    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(DEADLINE)
    return not t.is_alive(), time.monotonic() - t0, result.get("exc")


def test_notification_does_not_hang_on_silent_server():
    srv = _SilentServer()
    try:
        s = _bare_sync({"notify_url": srv.url})
        finished, elapsed, exc = _run_bounded(lambda: s.send_notification("t", "m"))
        assert finished, f"send_notification still blocked after {DEADLINE}s"
        assert exc is None, f"send_notification must swallow the timeout, raised {exc!r}"
        assert s.state["last_notification_sent"] is None
    finally:
        srv.close()


def test_icloud_connect_does_not_hang_on_silent_server():
    srv = _SilentServer()
    try:
        s = _bare_sync({"icloud": {"url": srv.url, "username": "u", "password": "p",
                                   "calendar_name": "Home"}})
        finished, elapsed, exc = _run_bounded(s.get_icloud_calendar)
        assert finished, f"get_icloud_calendar still blocked after {DEADLINE}s"
        assert exc is not None, "a server that never answers must surface as an error"
    finally:
        srv.close()


def test_reconcile_icloud_connect_does_not_hang_on_silent_server():
    import reconcile
    srv = _SilentServer()
    try:
        cfg = {"icloud": {"url": srv.url, "username": "u", "password": "p",
                          "calendar_name": "Home"}}
        # reconcile imported the constant by value; shorten its copy too
        reconcile.HTTP_TIMEOUT = sync_calendars.HTTP_TIMEOUT
        finished, elapsed, exc = _run_bounded(lambda: reconcile.get_icloud_calendar(cfg))
        assert finished, f"reconcile.get_icloud_calendar still blocked after {DEADLINE}s"
        assert exc is not None, "a server that never answers must surface as an error"
    finally:
        srv.close()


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
