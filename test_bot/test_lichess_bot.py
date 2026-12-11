"""Tests for the control-stream reconnect logic in lib/lichess_bot.py."""
import faulthandler
import json
import queue
import sys
from pathlib import Path
from typing import Iterator
from unittest.mock import Mock
import pytest
from lib.lichess import stop
from lib.lichess_bot import (auto_log_directory, enable_faulthandler, register_console_ctrl_handler,
                             watch_control_stream, _console_ctrl_handler)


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


@pytest.fixture(autouse=True)
def _reset_faulthandler() -> Iterator[None]:
    """Ensure enabling faulthandler in one test doesn't leak into the next."""
    was_enabled = faulthandler.is_enabled()
    yield
    if not was_enabled:
        faulthandler.disable()


def test_enable_faulthandler_turns_on_faulthandler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Enabling faulthandler must succeed and create the auto log directory it writes crashes to."""
    monkeypatch.chdir(tmp_path)

    enable_faulthandler()

    assert faulthandler.is_enabled()
    assert (tmp_path / auto_log_directory).is_dir()


def test_console_ctrl_handler_records_close_event_without_raising(monkeypatch: pytest.MonkeyPatch,
                                                                   tmp_path: Path) -> None:
    """A console close/logoff/shutdown event must be written to disk, since the process may die seconds later."""
    monkeypatch.chdir(tmp_path)

    result = _console_ctrl_handler(2)  # CTRL_CLOSE_EVENT

    assert result is False
    log_contents = (tmp_path / auto_log_directory / "console_ctrl_events.log").read_text(encoding="utf-8")
    assert "CTRL_CLOSE_EVENT" in log_contents


def test_console_ctrl_handler_never_raises_on_unwritable_log_dir(monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    """The handler runs inside a Windows callback, so it must swallow its own errors instead of raising."""
    monkeypatch.chdir(tmp_path)
    # auto_log_directory is a file, not a directory, so os.makedirs/open inside the handler must fail.
    (tmp_path / auto_log_directory).write_text("not a directory")

    result = _console_ctrl_handler(6)  # CTRL_SHUTDOWN_EVENT

    assert result is False


def test_register_console_ctrl_handler_is_noop_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registering the handler on a non-Windows platform must do nothing and must not raise."""
    monkeypatch.setattr(sys, "platform", "linux")

    register_console_ctrl_handler()
