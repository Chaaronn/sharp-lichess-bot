"""Tests for the control-stream reconnect logic in lib/lichess_bot.py."""
import json
import queue
from typing import Iterator
from unittest.mock import Mock
import pytest
from lib.lichess import stop
from lib.lichess_bot import watch_control_stream


class FakeEventStream:
    """Imitate a `requests` streaming response for the control stream."""

    def __init__(self, lines: Iterator[bytes], exception: Exception) -> None:
        """
        Build a fake stream that yields `lines` and then either ends cleanly or raises.

        :param lines: The lines to yield before the stream ends.
        :param exception: If given, raised by `iter_lines()` after `lines` is exhausted. If `None`,
        `iter_lines()` ends cleanly, like a connection that was closed by the remote side without error.
        """
        self.lines = lines
        self.exception = exception

    def iter_lines(self) -> Iterator[bytes]:
        """Yield the fake lines, then end cleanly or raise, matching the behavior of `requests`."""
        yield from self.lines
        if self.exception is not None:
            raise self.exception


@pytest.fixture(autouse=True)
def _reset_stop_state() -> Iterator[None]:
    """Ensure `stop.terminated` doesn't leak between tests."""
    previous = stop.terminated
    stop.terminated = False
    yield
    stop.terminated = previous


def test_watch_control_stream_reconnects_after_clean_stream_end() -> None:
    """A control stream that ends cleanly mid-run (no exception) must be logged and retried, not swallowed."""
    first_event = json.dumps({"type": "challenge"}).encode("utf-8")
    streams = [
        FakeEventStream(lines=[first_event], exception=None),
        FakeEventStream(lines=[], exception=RuntimeError("stop the test")),
    ]
    li = Mock()
    li.get_event_stream.side_effect = streams

    control_queue: queue.Queue = queue.Queue()

    watch_control_stream(control_queue, li)

    # The clean end of the first stream must have triggered a reconnect attempt.
    assert li.get_event_stream.call_count == 2

    events = []
    while not control_queue.empty():
        events.append(control_queue.get_nowait())

    assert {"type": "challenge"} in events
    assert events[-1]["type"] == "terminated"


def test_watch_control_stream_logs_clean_stream_end(caplog: pytest.LogCaptureFixture) -> None:
    """A clean, exception-free end of the control stream must be logged loudly, not silently ignored."""
    streams = [
        FakeEventStream(lines=[], exception=None),
        FakeEventStream(lines=[], exception=RuntimeError("stop the test")),
    ]
    li = Mock()
    li.get_event_stream.side_effect = streams

    control_queue: queue.Queue = queue.Queue()

    with caplog.at_level("WARNING"):
        watch_control_stream(control_queue, li)

    assert any("closed" in record.message.lower() for record in caplog.records)
