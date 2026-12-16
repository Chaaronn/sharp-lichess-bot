"""Tests for the runner-side background sharp-lines payload auto-publisher."""
from __future__ import annotations

import base64
import json
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

import chess
import pytest

from lib import sharp_lines, sharp_lines_publish
from scripts import publish_sharp_lines

JsonDict = dict[str, Any]
FIXED_TIME = "2026-12-16T09:00:00Z"


@pytest.fixture(autouse=True)
def _reset_publisher(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Shut down any singleton publisher thread and reset it around each test."""
    sharp_lines_publish.shutdown(0.5)
    monkeypatch.setattr(sharp_lines_publish, "_publisher", None)
    yield
    sharp_lines_publish.shutdown(0.5)
    monkeypatch.setattr(sharp_lines_publish, "_publisher", None)


def _move(ply: int = 1, *, pv: Optional[list[str]] = None) -> JsonDict:
    return {
        "ply": ply,
        "moveNumber": (ply + 1) // 2,
        "color": "w" if ply % 2 else "b",
        "fen": chess.STARTING_FEN,
        "played": "e2e4",
        "bestmove": "e2e4",
        "score": {"cp": 37 + ply},
        "depth": 12,
        "seldepth": 20,
        "timeMs": 10,
        "nodes": 100,
        "pv": pv if pv is not None else ["e2e4", "e7e5"],
    }


def _record(game_id: str, moves: Optional[list[JsonDict]] = None) -> JsonDict:
    return {
        "schema": 1,
        "gameId": game_id,
        "source": "tap",
        "updatedAt": "2026-12-16T09:00:00Z",
        "moves": moves if moves is not None else [_move()],
    }


def _metadata(game_id: str, played_at: int = 1790939985642) -> JsonDict:
    return {
        "id": game_id,
        "rated": True,
        "speed": "blitz",
        "createdAt": played_at,
        "status": "resign",
        "winner": "white",
        "players": {
            "white": {"user": {"name": "SharpRustic", "title": "BOT"}, "rating": 2891},
            "black": {"user": {"name": "Opponent", "title": "BOT"}, "rating": 2870},
        },
        "opening": {"eco": "C50", "name": "Italian Game"},
        "clock": {"initial": 180, "increment": 2},
    }


def _write_record(records_dir: Path, record: JsonDict) -> None:
    path = records_dir / f"{record['gameId']}.json"
    path.write_text(json.dumps(record), encoding="utf-8")


def _local_payload(records: dict[str, JsonDict], metadata: dict[str, JsonDict], *,
                   generated_at: str = FIXED_TIME) -> JsonDict:
    return publish_sharp_lines.build_payload(
        records,
        metadata,
        username=sharp_lines_publish.DEFAULT_USERNAME,
        max_games=sharp_lines_publish.DEFAULT_MAX_GAMES,
        generated_at=generated_at,
    )


def _remote_get_payload(payload: JsonDict, *, sha: str = "remote-sha") -> sharp_lines_publish.GhResult:
    data = publish_sharp_lines.serialize_payload(payload)
    envelope = {"sha": sha, "content": base64.b64encode(data).decode("ascii")}
    return sharp_lines_publish.GhResult(0, json.dumps(envelope), "")


class FakeGh:
    """Records gh invocations and replays canned GET/PUT responses."""

    def __init__(self, get_result: Optional[sharp_lines_publish.GhResult] = None,
                 put_result: Optional[sharp_lines_publish.GhResult] = None,
                 *, get_error: Optional[Exception] = None,
                 put_error: Optional[Exception] = None) -> None:
        """Store canned results/errors for subsequent GET and PUT calls."""
        self.get_result = get_result or sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)")
        self.put_result = put_result or sharp_lines_publish.GhResult(0, "{}", "")
        self.get_error = get_error
        self.put_error = put_error
        self.calls: list[tuple[list[str], Optional[bytes]]] = []

    def __call__(self, args: list[str], input_bytes: Optional[bytes] = None) -> sharp_lines_publish.GhResult:
        """Record one gh invocation and return (or raise) its canned outcome."""
        self.calls.append((list(args), input_bytes))
        is_put = "--method" in args and "PUT" in args
        if is_put:
            if self.put_error is not None:
                raise self.put_error
            return self.put_result
        if self.get_error is not None:
            raise self.get_error
        return self.get_result

    @property
    def put_calls(self) -> list[tuple[list[str], bytes]]:
        """Return recorded (args, stdin) pairs for calls that passed a JSON body."""
        return [(args, body) for args, body in self.calls if body is not None]

    def put_body(self, index: int = 0) -> JsonDict:
        """Decode the JSON request body from the given PUT call."""
        raw = self.put_calls[index][1].decode("utf-8")
        body = json.loads(raw)
        assert isinstance(body, dict)
        return body


def test_env_overrides_and_disable_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Environment overrides control disable, interval and startup delay; invalid values fall back."""
    monkeypatch.delenv(sharp_lines_publish.ENV_PUBLISH_DISABLED, raising=False)
    monkeypatch.delenv(sharp_lines_publish.ENV_PUBLISH_INTERVAL, raising=False)
    monkeypatch.delenv(sharp_lines_publish.ENV_PUBLISH_STARTUP_DELAY, raising=False)
    assert not sharp_lines_publish.is_publish_disabled()
    assert sharp_lines_publish.publish_interval() == 1800.0
    assert sharp_lines_publish.publish_startup_delay() == 25.0

    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_DISABLED, "1")
    assert sharp_lines_publish.is_publish_disabled()
    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_DISABLED, "true")
    assert sharp_lines_publish.is_publish_disabled()
    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_DISABLED, "0")
    assert not sharp_lines_publish.is_publish_disabled()

    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_INTERVAL, "60")
    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_STARTUP_DELAY, "7.5")
    assert sharp_lines_publish.publish_interval() == 60.0
    assert sharp_lines_publish.publish_startup_delay() == 7.5

    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_INTERVAL, "bogus")
    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_STARTUP_DELAY, "-3")
    assert sharp_lines_publish.publish_interval() == 1800.0
    assert sharp_lines_publish.publish_startup_delay() == 25.0


def test_publish_interval_defaults_to_30_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default auto-publish interval is 30 minutes unless overridden by the environment."""
    monkeypatch.delenv(sharp_lines_publish.ENV_PUBLISH_INTERVAL, raising=False)
    assert sharp_lines_publish.publish_interval() == 1800.0

    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_INTERVAL, "60")
    assert sharp_lines_publish.publish_interval() == 60.0


def test_find_gh_prefers_path_and_falls_back_to_known_locations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gh discovery uses PATH first and then the known Windows install paths."""
    monkeypatch.setattr("shutil.which", lambda _name: "gh-from-path")
    assert sharp_lines_publish.find_gh() == "gh-from-path"

    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr("os.path.isfile", lambda path: path.endswith("scoop\\shims\\gh.exe"))
    assert sharp_lines_publish.find_gh() == r"C:\Users\mattv\scoop\shims\gh.exe"

    monkeypatch.setattr("os.path.isfile", lambda _path: False)
    assert sharp_lines_publish.find_gh() is None


def test_gh_subprocess_suppresses_console_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """default_gh_runner passes CREATE_NO_WINDOW on Windows and 0 creation flags on POSIX."""
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(sharp_lines_publish, "find_gh", lambda: r"C:\fake\gh.exe")
    monkeypatch.setattr("subprocess.run", fake_run)

    monkeypatch.setattr("sys.platform", "win32")
    assert sharp_lines_publish._subprocess_creationflags() == sharp_lines_publish.CREATE_NO_WINDOW  # noqa: SLF001
    assert sharp_lines_publish.CREATE_NO_WINDOW == 0x08000000
    result = sharp_lines_publish.default_gh_runner(["version"], b"input")
    assert result == sharp_lines_publish.GhResult(0, "{}", "")
    assert captured["cmd"] == [r"C:\fake\gh.exe", "version"]
    assert captured["kwargs"]["creationflags"] == sharp_lines_publish.CREATE_NO_WINDOW
    assert captured["kwargs"]["input"] == b"input"
    assert captured["kwargs"]["capture_output"] is True
    assert captured["kwargs"]["timeout"] == sharp_lines_publish.GH_TIMEOUT
    assert captured["kwargs"]["check"] is False

    captured.clear()
    monkeypatch.setattr("sys.platform", "linux")
    assert sharp_lines_publish._subprocess_creationflags() == 0  # noqa: SLF001
    sharp_lines_publish.default_gh_runner(["version"])
    assert captured["kwargs"]["creationflags"] == 0
    assert captured["kwargs"]["input"] is None


def test_disabled_env_does_not_start_publisher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """SHARP_LINES_PUBLISH_DISABLED=1 prevents starting the thread and never runs a cycle."""
    monkeypatch.setenv("SHARP_LINES_DIR", str(tmp_path))
    monkeypatch.setenv(sharp_lines_publish.ENV_PUBLISH_DISABLED, "1")
    created: list[dict[str, Any]] = []

    class ExplodingPublisher:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)
            raise AssertionError("publisher must not be constructed when disabled")

    monkeypatch.setattr(sharp_lines_publish, "SharpLinesPublisher", ExplodingPublisher)
    assert sharp_lines_publish.ensure_started() is None
    sharp_lines.record_tap_search(**_tap_job())
    sharp_lines.flush(5.0)
    assert sharp_lines_publish.get_publisher() is None
    assert created == []


def test_record_tap_search_starts_publisher_lazily(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Enqueuing the first tap record starts the publisher singleton alongside the tap writer."""
    monkeypatch.setenv("SHARP_LINES_DIR", str(tmp_path))
    monkeypatch.delenv(sharp_lines_publish.ENV_PUBLISH_DISABLED, raising=False)

    class FakePublisher:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.started = False
            self.stopped = False

        def start(self) -> None:
            self.started = True

        def stop(self, timeout: float = 2.0) -> None:
            _ = timeout
            self.stopped = True

    monkeypatch.setattr(sharp_lines_publish, "SharpLinesPublisher", FakePublisher)
    sharp_lines.record_tap_search(**_tap_job())
    sharp_lines.flush(5.0)
    publisher = sharp_lines_publish.get_publisher()
    assert isinstance(publisher, FakePublisher)
    assert publisher.started
    assert publisher.kwargs == {"interval": 1800.0, "startup_delay": 25.0}


def test_no_records_is_noop(tmp_path: Path) -> None:
    """With no local tap records no metadata fetch or gh call happens."""
    metadata_calls: list[tuple[str, int]] = []
    gh = FakeGh()

    def fetcher(username: str, max_games: int) -> dict[str, JsonDict]:
        metadata_calls.append((username, max_games))
        return {}

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=fetcher,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    )
    assert status == "no-records"
    assert metadata_calls == []
    assert gh.calls == []


def test_identical_remote_content_skips_put(tmp_path: Path) -> None:
    """Matching remote content (ignoring generatedAt) performs only the GET and no PUT."""
    records = {"gameA": _record("gameA")}
    metadata = {"gameA": _metadata("gameA")}
    _write_record(tmp_path, records["gameA"])
    local = _local_payload(records, metadata, generated_at="2026-12-16T10:00:00Z")
    remote = _local_payload(records, metadata, generated_at="2020-01-01T00:00:00Z")
    gh = FakeGh(get_result=_remote_get_payload(remote, sha="same-sha"))

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at="2026-12-16T10:00:00Z",
    )
    assert status == "unchanged"
    assert len(gh.calls) == 1
    assert gh.put_calls == []
    assert sharp_lines_publish.payload_fingerprint(local) == sharp_lines_publish.payload_fingerprint(remote)


def test_changed_content_puts_expected_body(tmp_path: Path) -> None:
    """Changed content pushes base64 local payload to the fixed repo/path/branch with remote sha."""
    records = {"gameA": _record("gameA")}
    metadata = {"gameA": _metadata("gameA")}
    _write_record(tmp_path, records["gameA"])
    remote = _local_payload({"gameA": _record("gameA", [_move(3)])}, metadata)
    gh = FakeGh(get_result=_remote_get_payload(remote, sha="old-sha"))

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _max: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    )
    assert status == "published"
    assert len(gh.calls) == 2
    get_args = gh.calls[0][0]
    assert "repos/Chaaronn/sharp-rustic-live/contents/public/data/sharp-lines.json?ref=main" in get_args
    put_args = gh.put_calls[0][0]
    assert "--method" in put_args and "PUT" in put_args
    assert "--input" in put_args and put_args[-1] == "-"
    assert "repos/Chaaronn/sharp-rustic-live/contents/public/data/sharp-lines.json" in put_args
    assert "repos/Chaaronn/sharp-rustic-live/contents/public/data/sharp-lines.json?ref=main" not in put_args

    body = gh.put_body()
    expected = _local_payload(records, metadata, generated_at=FIXED_TIME)
    expected_games, expected_moves = sharp_lines_publish.payload_counts(expected)
    assert body["branch"] == "main"
    assert body["sha"] == "old-sha"
    assert body["message"] == (
        f"Auto-update sharp lines data from live bot ({expected_games} games, {expected_moves} moves)"
    )
    decoded = json.loads(base64.b64decode(body["content"]).decode("utf-8"))
    assert decoded == expected
    decoded["generatedAt"] = "different"
    assert sharp_lines_publish.payload_fingerprint(decoded) == sharp_lines_publish.payload_fingerprint(expected)


def test_first_time_404_puts_without_sha(tmp_path: Path) -> None:
    """A 404 GET means the remote file is new, so the PUT omits sha."""
    record = _record("gameA")
    _write_record(tmp_path, record)
    metadata = {"gameA": _metadata("gameA")}
    gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)"))

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    )
    assert status == "published"
    assert len(gh.put_calls) == 1
    body = gh.put_body()
    assert "sha" not in body
    assert body["branch"] == "main"
    decoded = json.loads(base64.b64decode(body["content"]).decode("utf-8"))
    assert decoded["games"][0]["id"] == "gameA"


def test_non_404_get_failure_skips_put(tmp_path: Path) -> None:
    """Auth/network GET failures are logged and skip the cycle without overwriting remote."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "gh: Bad credentials (HTTP 401)"))

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    )
    assert status == "get-failed"
    assert len(gh.calls) == 1
    assert gh.put_calls == []


def test_put_conflict_failure_does_not_raise(tmp_path: Path) -> None:
    """A failed PUT (e.g. 409 conflict) returns a status and retries next cycle."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    gh = FakeGh(
        get_result=sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)"),
        put_result=sharp_lines_publish.GhResult(1, "", "gh: Conflict (HTTP 409)"),
    )

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    )
    assert status == "put-failed"
    assert len(gh.put_calls) == 1


def test_cycle_errors_do_not_raise(tmp_path: Path) -> None:
    """Metadata, GET, PUT and malformed remote errors are swallowed into statuses."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}

    def bad_fetcher(_username: str, _max_games: int) -> dict[str, JsonDict]:
        raise RuntimeError("network down")

    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path), metadata_fetcher=bad_fetcher,
        gh_runner=FakeGh(), generated_at=FIXED_TIME,
    ) == "metadata-error"
    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path), metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=FakeGh(get_error=TimeoutError("timed out")), generated_at=FIXED_TIME,
    ) == "get-failed"
    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path), metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=FakeGh(get_result=sharp_lines_publish.GhResult(0, "not json", "")),
        generated_at=FIXED_TIME,
    ) == "remote-invalid"
    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path), metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=FakeGh(
            get_result=sharp_lines_publish.GhResult(1, "", "HTTP 404"),
            put_error=OSError("gh vanished"),
        ),
        generated_at=FIXED_TIME,
    ) == "put-failed"


def test_publisher_thread_swallows_cycle_exceptions() -> None:
    """The daemon thread keeps looping after a raising cycle instead of propagating errors."""
    calls = 0
    two_calls = threading.Event()
    lock = threading.Lock()

    def cycle() -> str:
        nonlocal calls
        with lock:
            calls += 1
            if calls >= 2:
                two_calls.set()
        raise RuntimeError("boom")

    publisher = sharp_lines_publish.SharpLinesPublisher(interval=0.01, startup_delay=0.0, cycle=cycle)
    publisher.start()
    try:
        assert two_calls.wait(3.0)
    finally:
        publisher.stop(1.0)
    assert calls >= 2


def test_payload_respects_max_games_and_200kb_cap(tmp_path: Path) -> None:
    """Auto-publish keeps only the 10 newest games and caps the encoded payload at 200 KB."""
    records: dict[str, JsonDict] = {}
    metadata: dict[str, JsonDict] = {}
    long_pv = ["e2e4", "e7e5", "g1f3", "b8c6"] * 6
    for index in range(12):
        game_id = f"game{index:02d}"
        record = _record(game_id, [_move(ply, pv=long_pv) for ply in range(1, 121)])
        records[game_id] = record
        metadata[game_id] = _metadata(game_id, played_at=1000 + index)
        _write_record(tmp_path, record)
    gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "HTTP 404"))

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    )
    assert status == "published"
    body = gh.put_body()
    raw = base64.b64decode(body["content"])
    assert len(raw) <= sharp_lines_publish.DEFAULT_MAX_BYTES
    assert len(raw) == len(publish_sharp_lines.serialize_payload(json.loads(raw)))
    decoded = json.loads(raw.decode("utf-8"))
    assert len(decoded["games"]) <= 10
    assert decoded["games"][0]["id"] == "game11"
    assert all(game["id"] != "game00" for game in decoded["games"])
    assert body["message"].startswith("Auto-update sharp lines data from live bot (")


class SharedStateGh:
    """Fake gh whose GET reflects prior PUT content and which detects overlapping calls."""

    def __init__(self, *, get_delay: float = 0.2, put_delay: float = 0.2) -> None:
        """Configure simulated GET/PUT latency and empty initial remote state."""
        self.get_delay = get_delay
        self.put_delay = put_delay
        self._lock = threading.Lock()
        self._content: Optional[str] = None
        self._sha = "remote-sha"
        self.get_calls = 0
        self.put_calls = 0
        self.active = 0
        self.max_active = 0

    def __call__(self, args: list[str], input_bytes: Optional[bytes] = None) -> sharp_lines_publish.GhResult:
        """Serve the evolving remote file and count overlapping invocations."""
        is_put = "--method" in args and "PUT" in args
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if is_put:
                assert input_bytes is not None
                with self._lock:
                    self.put_calls += 1
                time.sleep(self.put_delay)
                body = json.loads(input_bytes.decode("utf-8"))
                with self._lock:
                    self._content = body["content"]
                    self._sha = "updated-sha"
                return sharp_lines_publish.GhResult(0, "{}", "")
            with self._lock:
                self.get_calls += 1
                content = self._content
                sha = self._sha
            time.sleep(self.get_delay)
            if content is None:
                return sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)")
            return sharp_lines_publish.GhResult(0, json.dumps({"sha": sha, "content": content}), "")
        finally:
            with self._lock:
                self.active -= 1


def test_concurrent_publish_once_serializes_to_single_put(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Two concurrent publish cycles take the OS lock in turn: one PUT, no 409 warning."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    gh = SharedStateGh(get_delay=0.15, put_delay=0.15)
    results: list[str] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait(timeout=5.0)
        status = sharp_lines_publish.publish_once(
            records_dir=str(tmp_path),
            metadata_fetcher=lambda _u, _m: metadata,
            gh_runner=gh,
            generated_at=FIXED_TIME,
        )
        with results_lock:
            results.append(status)

    caplog.set_level(logging.WARNING, logger=sharp_lines_publish.LOGGER.name)
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
        assert not thread.is_alive()
    assert sorted(results) == ["published", "unchanged"]
    assert gh.put_calls == 1
    assert gh.max_active == 1
    assert "remote PUT failed" not in caplog.text


def test_lock_released_after_error_and_after_raising_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both returned-error cycles and raising cycles release the lock for later cycles."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}

    def bad_fetcher(_username: str, _max_games: int) -> dict[str, JsonDict]:
        raise RuntimeError("network down")

    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=bad_fetcher,
        gh_runner=FakeGh(),
        generated_at=FIXED_TIME,
    ) == "metadata-error"
    probe = sharp_lines_publish.PublishLock(str(tmp_path), timeout=0.0)
    assert probe.acquire()
    assert probe.locked
    probe.release()
    assert not probe.locked

    original_build_message = sharp_lines_publish.build_commit_message

    def exploding_build_message(_payload: JsonDict) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(sharp_lines_publish, "build_commit_message", exploding_build_message)
    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "HTTP 404")),
        generated_at=FIXED_TIME,
    ) == "error"
    monkeypatch.setattr(sharp_lines_publish, "build_commit_message", original_build_message)

    gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "HTTP 404"))
    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
    ) == "published"
    assert len(gh.put_calls) == 1


def test_publish_lock_released_when_context_raises(tmp_path: Path) -> None:
    """Leaving a lock context with an exception releases the OS lock for the next acquirer."""
    lock = sharp_lines_publish.PublishLock(str(tmp_path), timeout=0.0)

    def raise_inside_context() -> None:
        with lock as acquired:
            assert acquired
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        raise_inside_context()
    with sharp_lines_publish.PublishLock(str(tmp_path), timeout=0.0) as acquired:
        assert acquired


def test_locked_timeout_skips_metadata_and_gh(tmp_path: Path) -> None:
    """A held lock makes a waiting cycle time out as locked without metadata or gh calls."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    holder = sharp_lines_publish.PublishLock(str(tmp_path), timeout=1.0)
    assert holder.acquire()
    try:
        gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "HTTP 404"))
        metadata_calls: list[tuple[str, int]] = []

        def fetcher(username: str, max_games: int) -> dict[str, JsonDict]:
            metadata_calls.append((username, max_games))
            return metadata

        status = sharp_lines_publish.publish_once(
            records_dir=str(tmp_path),
            metadata_fetcher=fetcher,
            gh_runner=gh,
            generated_at=FIXED_TIME,
            lock_timeout=0.05,
        )
        assert status == "locked"
        assert metadata_calls == []
        assert gh.calls == []
    finally:
        holder.release()

    gh_after = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "HTTP 404"))
    assert sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh_after,
        generated_at=FIXED_TIME,
    ) == "published"


class CountingFetcher:
    """Metadata fetcher that counts invocations and returns fixed metadata."""

    def __init__(self, metadata: dict[str, JsonDict]) -> None:
        """Store metadata to return for any game id lookup."""
        self.metadata = metadata
        self.calls: list[tuple[str, int]] = []

    def __call__(self, username: str, max_games: int) -> dict[str, JsonDict]:
        """Record one call and return the canned metadata."""
        self.calls.append((username, max_games))
        return self.metadata


def test_min_interval_throttles_second_cycle_without_metadata_or_gh(tmp_path: Path) -> None:
    """With min_interval set, an immediate second cycle returns throttled with zero metadata/gh calls."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    first_fetcher = CountingFetcher(metadata)
    first_gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)"))

    first = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=first_fetcher,
        gh_runner=first_gh,
        generated_at=FIXED_TIME,
        min_interval=1800.0,
        clock=lambda: 100000.0,
    )
    assert first == "published"
    assert len(first_fetcher.calls) == 1
    assert len(first_gh.put_calls) == 1
    assert (tmp_path / sharp_lines_publish.LAST_CYCLE_FILENAME).read_text(encoding="utf-8") == "100000.0"

    second_fetcher = CountingFetcher(metadata)
    second_gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)"))
    second = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=second_fetcher,
        gh_runner=second_gh,
        generated_at=FIXED_TIME,
        min_interval=1800.0,
        clock=lambda: 100030.0,
    )
    assert second == "throttled"
    assert second_fetcher.calls == []
    assert second_gh.calls == []


def test_min_interval_runs_again_after_interval_elapsed_and_updates_timestamp(tmp_path: Path) -> None:
    """A cycle becomes due once elapsed >= min_interval (strict < throttles) and records the new time."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    now = [1000.0]

    def clock() -> float:
        return now[0]

    def run() -> str:
        fetcher = CountingFetcher(metadata)
        gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)"))
        return sharp_lines_publish.publish_once(
            records_dir=str(tmp_path),
            metadata_fetcher=fetcher,
            gh_runner=gh,
            generated_at=FIXED_TIME,
            min_interval=1800.0,
            clock=clock,
        )

    assert run() == "published"
    last_path = tmp_path / sharp_lines_publish.LAST_CYCLE_FILENAME
    assert float(last_path.read_text(encoding="utf-8")) == 1000.0

    now[0] += 1799.0
    assert run() == "throttled"
    assert float(last_path.read_text(encoding="utf-8")) == 1000.0

    now[0] += 1.0
    assert run() == "published"
    assert float(last_path.read_text(encoding="utf-8")) == 2800.0

    now[0] += 100000.0
    assert run() == "published"
    assert float(last_path.read_text(encoding="utf-8")) == 102800.0


def test_min_interval_unchanged_cycle_records_timestamp(tmp_path: Path) -> None:
    """An unchanged cycle is a terminal success and updates the last-cycle timestamp."""
    records = {"gameA": _record("gameA")}
    metadata = {"gameA": _metadata("gameA")}
    _write_record(tmp_path, records["gameA"])
    remote = _local_payload(records, metadata, generated_at="2020-01-01T00:00:00Z")
    gh = FakeGh(get_result=_remote_get_payload(remote, sha="same-sha"))

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=lambda _u, _m: metadata,
        gh_runner=gh,
        generated_at=FIXED_TIME,
        min_interval=1800.0,
        clock=lambda: 5555.0,
    )
    assert status == "unchanged"
    last_path = tmp_path / sharp_lines_publish.LAST_CYCLE_FILENAME
    assert float(last_path.read_text(encoding="utf-8")) == 5555.0


def test_min_interval_missing_or_corrupt_timestamp_runs_cycle(tmp_path: Path) -> None:
    """Missing, empty, corrupt or non-finite timestamps are treated as due."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    last_path = tmp_path / sharp_lines_publish.LAST_CYCLE_FILENAME

    for variant in (None, "", "garbage", "nan", "inf"):
        if variant is None:
            if last_path.exists():
                last_path.unlink()
        else:
            last_path.write_text(variant, encoding="utf-8")
        fetcher = CountingFetcher(metadata)
        gh = FakeGh(get_result=sharp_lines_publish.GhResult(1, "", "gh: Not Found (HTTP 404)"))
        status = sharp_lines_publish.publish_once(
            records_dir=str(tmp_path),
            metadata_fetcher=fetcher,
            gh_runner=gh,
            generated_at=FIXED_TIME,
            min_interval=1800.0,
            clock=lambda: 9000.0,
        )
        assert status == "published", f"variant {variant!r}"
        assert len(fetcher.calls) == 1
        assert len(gh.put_calls) == 1
        assert float(last_path.read_text(encoding="utf-8")) == 9000.0


def test_min_interval_error_cycle_leaves_old_timestamp_for_retry(tmp_path: Path) -> None:
    """Transient error statuses do not advance the last-cycle timestamp, allowing a retry."""
    _write_record(tmp_path, _record("gameA"))
    last_path = tmp_path / sharp_lines_publish.LAST_CYCLE_FILENAME
    last_path.write_text("500.0", encoding="utf-8")

    def bad_fetcher(_username: str, _max_games: int) -> dict[str, JsonDict]:
        raise RuntimeError("network down")

    status = sharp_lines_publish.publish_once(
        records_dir=str(tmp_path),
        metadata_fetcher=bad_fetcher,
        gh_runner=FakeGh(),
        generated_at=FIXED_TIME,
        min_interval=1800.0,
        clock=lambda: 10000.0,
    )
    assert status == "metadata-error"
    assert last_path.read_text(encoding="utf-8") == "500.0"


def test_publisher_default_cycle_passes_interval_as_min_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """SharpLinesPublisher wires its interval into publish_once via min_interval."""
    calls: list[dict[str, Any]] = []

    def fake_publish_once(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "unchanged"

    monkeypatch.setattr(sharp_lines_publish, "publish_once", fake_publish_once)
    publisher = sharp_lines_publish.SharpLinesPublisher(interval=1234.5, startup_delay=0.0)
    assert publisher._cycle() == "unchanged"  # noqa: SLF001
    assert calls == [{"min_interval": 1234.5}]


def test_concurrent_min_interval_calls_execute_only_one_cycle(tmp_path: Path) -> None:
    """Two threads racing with min_interval set run one cycle and throttle the other."""
    _write_record(tmp_path, _record("gameA"))
    metadata = {"gameA": _metadata("gameA")}
    fetcher = CountingFetcher(metadata)
    gh = SharedStateGh(get_delay=0.1, put_delay=0.1)
    results: list[str] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait(timeout=5.0)
        status = sharp_lines_publish.publish_once(
            records_dir=str(tmp_path),
            metadata_fetcher=fetcher,
            gh_runner=gh,
            generated_at=FIXED_TIME,
            min_interval=1800.0,
            clock=lambda: 50000.0,
        )
        with results_lock:
            results.append(status)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
        assert not thread.is_alive()
    assert sorted(results) == ["published", "throttled"]
    assert len(fetcher.calls) == 1
    assert gh.get_calls == 1
    assert gh.put_calls == 1
    assert gh.max_active == 1


def _tap_job() -> dict[str, Any]:
    return {
        "game_id": "QGvQo3E3",
        "fen": chess.STARTING_FEN,
        "ply": 1,
        "move_number": 1,
        "color": "w",
        "played": "e2e4",
        "raw_info_line": "info depth 15 seldepth 32 score cp 914 time 4246 nodes 4426050 pv f1g1 d8e8 g1f1",
        "raw_bestmove_line": "bestmove e2e4 ponder d8e8",
        "raw_sharp_line": None,
        "sharp_choice": None,
        "fallback_info": None,
    }
