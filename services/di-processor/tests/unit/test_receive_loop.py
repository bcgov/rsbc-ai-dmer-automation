"""Unit tests for the di-processor receive loop (``main.run``).

- Lock renewal: each ``dmer-raw`` message is registered with a lock renewer of
  its own before the consumer handles it, so a DMER that takes longer than the
  5-minute lock is not redelivered to another worker mid-extraction.
- Graceful shutdown: on SIGTERM the loop stops taking messages, finishes the
  one in hand, gives back one received after the request, and returns.

No Service Bus is contacted: the receiver, consumer and renewer are fakes, and
the health server is stubbed. Written as GIVEN/WHEN/THEN behaviour specs.
"""

from __future__ import annotations

import signal
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from azure.servicebus import AutoLockRenewer
from azure.servicebus.exceptions import AutoLockRenewFailed, AutoLockRenewTimeout
from di_processor import main
from di_processor.config import Settings

_SETTINGS = Settings(
    app_configuration_endpoint=None,
    service_bus_namespace_fqdn="sb.example.servicebus.windows.net",
    dmer_raw_queue="dmer-raw",
    dmer_extracted_queue="dmer-extracted",
    postgres_host="pg.example",
    postgres_user="id-rsbc-dmer-di-processor-dev-001",
    blob_account_url="https://acct.blob.core.windows.net",
    doc_intelligence_endpoint="https://di.example",
    custom_model_id="rsbc-ocr-dmer-v9",
    prompt_version=None,
    health_port=0,
)


class _RecordingLog:
    """Stands in for ``main._log`` (project loggers don't propagate to caplog)."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []

    def _record(self, level: str, msg: str, *args, extra=None, **kwargs) -> None:
        self.records.append((level, msg, extra or {}))

    def info(self, msg, *args, **kwargs):
        self._record("info", msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        self._record("warning", msg, *args, **kwargs)

    def debug(self, msg, *args, **kwargs):
        self._record("debug", msg, *args, **kwargs)


class _Renewer:
    """One per message, as ``run`` makes them; records into a shared list."""

    def __init__(self, events: list, fail_on: frozenset[str]) -> None:
        self.events = events
        self.fail_on = fail_on

    def register(self, receiver, message) -> None:
        if message.message_id in self.fail_on:
            raise RuntimeError("cannot renew")
        self.events.append(("register", receiver, message.message_id))
        self.message_id = message.message_id

    def close(self, wait: bool = True) -> None:
        self.events.append(("close", getattr(self, "message_id", None), wait))


def _factory(events: list, fail_on: frozenset[str] = frozenset()):
    return lambda: _Renewer(events, fail_on)


class _Consumer:
    def __init__(self, events: list, raise_on: set[str] = frozenset()) -> None:
        self.events = events
        self.raise_on = raise_on

    def handle(self, message, handler) -> bool:
        self.events.append(("handle", message.message_id))
        if message.message_id in self.raise_on:
            raise RuntimeError("handler failed")
        return True


def _message(message_id: str) -> SimpleNamespace:
    return SimpleNamespace(message_id=message_id)


class _Receiver:
    """Hands out its messages one per ``receive_messages`` call; once they are
    gone it calls ``on_empty`` (the test's stand-in for SIGTERM) and returns
    nothing, as an idle queue does."""

    def __init__(self, messages, *, abandon_raises: bool = False) -> None:
        self.messages = list(messages)
        self.receive_calls: list[dict] = []
        self.abandoned: list[str] = []
        self.abandon_raises = abandon_raises
        self.on_empty = lambda: None
        self.before_return = lambda message: None

    def receive_messages(self, **kwargs):
        self.receive_calls.append(kwargs)
        if not self.messages:
            self.on_empty()
            return []
        message = self.messages.pop(0)
        self.before_return(message)
        return [message]

    def abandon_message(self, message) -> None:
        if self.abandon_raises:
            raise RuntimeError("link closed")
        self.abandoned.append(message.message_id)


def _app(messages, consumer, new_lock_renewer, **receiver_kwargs) -> main.Application:
    receiver = _Receiver(messages, **receiver_kwargs)
    app = main.Application(
        settings=_SETTINGS,
        pipeline=None,  # type: ignore[arg-type] - run() never touches it
        consumer=consumer,
        receiver=receiver,
        handler=object(),
        new_lock_renewer=new_lock_renewer,
    )
    receiver.on_empty = app.stop_requested.set
    return app


@pytest.fixture
def health(monkeypatch) -> dict:
    """Stubs the health server; captures its readiness callback."""
    seen: dict = {}

    @contextmanager
    def _server(port, *, is_ready):
        seen["is_ready"] = is_ready
        yield

    monkeypatch.setattr(main, "HealthServer", _server)
    return seen


@pytest.fixture
def log(monkeypatch, health) -> _RecordingLog:
    recording = _RecordingLog()
    monkeypatch.setattr(main, "_log", recording)
    return recording


def test_each_message_gets_its_own_renewer_for_exactly_its_handling(log):
    """GIVEN two messages WHEN run THEN each is registered with a new renewer
    (on the receiver it came from) before the consumer handles it, and that
    renewer is closed, without waiting, as soon as handling ends."""
    events: list = []
    app = _app([_message("m1"), _message("m2")], _Consumer(events), _factory(events))
    receiver = app.receiver

    main.run(app)

    assert events == [
        ("register", receiver, "m1"),
        ("handle", "m1"),
        ("close", "m1", False),
        ("register", receiver, "m2"),
        ("handle", "m2"),
        ("close", "m2", False),
    ]


def test_renewal_stops_when_handling_raises(log):
    """GIVEN the consumer raises (e.g. the idempotency store is down, leaving
    the message unsettled) WHEN run THEN that message's renewal is still
    stopped, so its lock lapses and it is redelivered as without renewal, and
    the loop goes on to the next message."""
    events: list = []

    main.run(
        _app(
            [_message("m1"), _message("m2")],
            _Consumer(events, raise_on={"m1"}),
            _factory(events),
        )
    )

    assert events[:3] == [
        ("register", events[0][1], "m1"),
        ("handle", "m1"),
        ("close", "m1", False),
    ]
    assert ("handle", "m2") in events


def test_registration_failure_still_handles_the_message(log):
    """GIVEN the renewer refuses one message WHEN run THEN that message is still
    handled (without renewal), its renewer is closed, a warning names it, and
    the next message renews."""
    events: list = []

    main.run(
        _app(
            [_message("m1"), _message("m2")],
            _Consumer(events),
            _factory(events, fail_on=frozenset({"m1"})),
        )
    )

    assert events[:2] == [("close", None, False), ("handle", "m1")]
    assert ("register", events[2][1], "m2") == events[2]
    warnings = [r for r in log.records if r[0] == "warning"]
    assert warnings == [
        (
            "warning",
            "could not start message lock renewal; processing without it",
            {"message_id": "m1", "error": "RuntimeError"},
        )
    ]


def test_renewer_that_cannot_be_made_still_handles_the_message(log):
    """GIVEN building a renewer raises WHEN run THEN the message is handled."""
    events: list = []

    def broken():
        raise RuntimeError("no renewer")

    main.run(_app([_message("m1")], _Consumer(events), broken))

    assert events == [("handle", "m1")]
    assert [r[1] for r in log.records if r[0] == "warning"] == [
        "could not start message lock renewal; processing without it"
    ]


def test_close_failure_does_not_stop_the_loop(log):
    """GIVEN a renewer whose close raises WHEN run THEN the next message is
    still handled and the failure is logged."""
    events: list = []

    class _BadClose(_Renewer):
        def close(self, wait: bool = True) -> None:
            raise RuntimeError("close failed")

    main.run(
        _app(
            [_message("m1"), _message("m2")],
            _Consumer(events),
            lambda: _BadClose(events, frozenset()),
        )
    )

    assert ("handle", "m2") in events
    assert "could not stop message lock renewal" in [r[1] for r in log.records]


def test_handling_past_the_renewal_cap_is_logged(log, monkeypatch):
    """GIVEN handling takes longer than max_lock_renewal_seconds WHEN run THEN a
    warning says the message may have been redelivered (the SDK is silent)."""
    events: list = []
    clock = iter([100.0, 100.0 + 1801])
    monkeypatch.setattr(main.time, "monotonic", lambda: next(clock))

    main.run(_app([_message("m1")], _Consumer(events), _factory(events)))

    assert (
        "warning",
        "message handling outlasted the lock renewal cap; it may have been redelivered",
        {"message_id": "m1", "elapsed_seconds": 1801, "max_lock_renewal_seconds": 1800},
    ) in log.records


def test_handling_within_the_cap_logs_no_warning(log):
    """GIVEN quick handling WHEN run THEN no warning."""
    events: list = []

    main.run(_app([_message("m1")], _Consumer(events), _factory(events)))

    assert [r for r in log.records if r[0] == "warning"] == []


def test_runs_without_a_renewer(log):
    """GIVEN no renewer (tests, local runs) WHEN run THEN messages are handled."""
    events: list = []

    main.run(_app([_message("m1")], _Consumer(events), None))

    assert events == [("handle", "m1")]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            AutoLockRenewTimeout("Auto-renew period (1800 seconds) elapsed."),
            "AutoLockRenewTimeout",
        ),
        (AutoLockRenewFailed("Failed to auto-renew lock"), "AutoLockRenewFailed"),
        (None, None),
    ],
)
def test_renewal_failure_logs_message_id_and_error_type_only(log, error, expected):
    """GIVEN renewal stops before settlement WHEN the callback runs THEN it logs
    a warning with the message id and the error type, never the error text."""
    main._on_lock_renew_failure(_message("m1"), error)

    assert log.records == [
        (
            "warning",
            "message lock renewal stopped; the message will be redelivered",
            {"message_id": "m1", "error": expected},
        )
    ]


def test_renewal_racing_settlement_is_not_reported(log):
    """GIVEN the message was already settled when a renewal failed (the two
    raced) WHEN the callback runs THEN nothing is logged: no lock was lost."""
    settled = SimpleNamespace(message_id="m1", _settled=True)

    main._on_lock_renew_failure(
        settled, AutoLockRenewFailed("Failed to auto-renew lock")
    )

    assert log.records == []


# --- graceful shutdown ---------------------------------------------------------


def test_receives_one_message_at_a_time_with_a_short_wait(log):
    """GIVEN the loop WHEN it receives THEN one message per call, waiting at
    most RECEIVE_WAIT_SECONDS, so an idle replica notices SIGTERM quickly."""
    app = _app([_message("m1")], _Consumer([]), None)

    main.run(app)

    assert app.receiver.receive_calls[0] == {
        "max_message_count": 1,
        "max_wait_time": main.RECEIVE_WAIT_SECONDS,
    }
    assert main.RECEIVE_WAIT_SECONDS <= 10


def test_stop_before_start_receives_nothing(log):
    """GIVEN shutdown was requested before the loop started WHEN run THEN it
    receives nothing and returns, logging that it stopped taking messages."""
    events: list = []
    app = _app([_message("m1")], _Consumer(events), _factory(events))
    app.stop_requested.set()

    main.run(app)

    assert app.receiver.receive_calls == []
    assert events == []
    assert ("info", "shutdown requested; stopped taking messages") in [
        r[:2] for r in log.records
    ]


def test_sigterm_during_a_dmer_finishes_it_then_stops(log):
    """GIVEN SIGTERM arrives while m1 is being handled WHEN run THEN m1 is
    finished (handled, its lock renewal stopped only afterwards), m2 is never
    received, and the loop returns."""
    events: list = []

    class _SigtermMidway(_Consumer):
        def handle(self, message, handler) -> bool:
            app.stop_requested.set()  # SIGTERM lands mid-extraction
            return super().handle(message, handler)

    app = _app(
        [_message("m1"), _message("m2")], _SigtermMidway(events), _factory(events)
    )

    main.run(app)

    assert events == [
        ("register", app.receiver, "m1"),
        ("handle", "m1"),
        ("close", "m1", False),
    ]
    assert len(app.receiver.receive_calls) == 1
    assert [m.message_id for m in app.receiver.messages] == ["m2"]  # left queued


def test_message_received_after_sigterm_is_given_back_untouched(log):
    """GIVEN SIGTERM arrives while a receive call is waiting and that call then
    returns m1 WHEN run THEN m1 is abandoned at once (redelivered to another
    replica, not after its 5-minute lock), never renewed or handled."""
    events: list = []
    app = _app([_message("m1"), _message("m2")], _Consumer(events), _factory(events))
    app.receiver.before_return = lambda message: app.stop_requested.set()

    main.run(app)

    assert app.receiver.abandoned == ["m1"]
    assert events == []
    assert (
        "info",
        "shutting down; message given back for redelivery",
        {"message_id": "m1"},
    ) in log.records


def test_give_back_failure_is_logged_and_still_stops(log):
    """GIVEN abandoning fails WHEN run THEN a warning says the message comes
    back when its lock lapses, and the loop still returns."""
    app = _app([_message("m1")], _Consumer([]), None, abandon_raises=True)
    app.receiver.before_return = lambda message: app.stop_requested.set()

    main.run(app)

    expected = (
        "shutting down; could not give the message back, "
        "it is redelivered when its lock lapses"
    )
    assert (
        "warning",
        expected,
        {"message_id": "m1", "error": "RuntimeError"},
    ) in log.records


def test_not_ready_once_shutdown_is_requested(log, health):
    """GIVEN the loop is running WHEN SIGTERM is requested THEN /readyz reports
    not-ready from then on."""
    readiness: list = []

    class _Probe(_Consumer):
        def handle(self, message, handler) -> bool:
            readiness.append(health["is_ready"]())
            app.stop_requested.set()
            readiness.append(health["is_ready"]())
            return True

    app = _app([_message("m1")], _Probe([]), None)

    main.run(app)

    assert readiness == [True, False]
    assert health["is_ready"]() is False


def test_shutdown_handler_only_sets_the_flag():
    """GIVEN the SIGTERM handler WHEN called as the signal module would THEN it
    sets the stop flag (and nothing else is needed from it)."""
    app = _app([], _Consumer([]), None)
    handler = main.shutdown_handler(app.stop_requested)

    handler(signal.SIGTERM, None)

    assert app.stop_requested.is_set()


def test_build_lock_renewer_uses_the_configured_cap():
    """GIVEN max_lock_renewal_seconds WHEN build_lock_renewer THEN an
    AutoLockRenewer capped at that duration, reporting failures to our callback."""
    renewer = main.build_lock_renewer(replace(_SETTINGS, max_lock_renewal_seconds=900))
    try:
        assert isinstance(renewer, AutoLockRenewer)
        assert renewer._max_lock_renewal_duration == 900
        assert renewer._on_lock_renew_failure is main._on_lock_renew_failure
    finally:
        renewer.close()
