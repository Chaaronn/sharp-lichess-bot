"""
Runner-side background publisher for the SharpRustic Live sharp-lines payload.

While the live bot runs, a daemon thread periodically loads the local tap records, enriches them
with public Lichess game metadata, and pushes the deterministic schema-v1 payload to
`Chaaronn/sharp-rustic-live` (`main`, `public/data/sharp-lines.json`) via the authenticated `gh` CLI.
It only commits when the meaningful payload content (everything except `generatedAt`) changes.

Behaviour:
- Started lazily from `lib.sharp_lines.record_tap_search` alongside the existing tap writer thread.
- Waits `SHARP_LINES_PUBLISH_STARTUP_DELAY` seconds (default 25) before the first cycle, then runs a
  cycle every `SHARP_LINES_PUBLISH_INTERVAL` seconds (default 1800, i.e. 30 minutes).
- The publish cycle cadence is global across every bot Pool worker process sharing the records
  directory: each worker lazily starts its own publisher thread, but the last-cycle timestamp is
  persisted in `<records_dir>/.publish.last` and checked under the cross-process publish lock. The
  first worker whose cycle runs records the timestamp; other workers waking later (or newly spawned
  workers starting their thread after their first move) see elapsed time below the interval and
  quietly return "throttled", so at most one cycle runs per interval across all processes.
- The first cycle reads the current remote file and skips the PUT when its content already matches,
  so an existing published payload is not rewritten.
- `SHARP_LINES_PUBLISH_DISABLED=1` disables the publisher entirely.
- All disk, network and subprocess work stays in the background thread; exceptions never propagate
  into the bot.
"""
from __future__ import annotations

import atexit
import base64
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Callable, Optional

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from lib import sharp_lines
from scripts import publish_sharp_lines

LOGGER = logging.getLogger(__name__)
JsonDict = dict[str, Any]

DEFAULT_REPO = "Chaaronn/sharp-rustic-live"
DEFAULT_BRANCH = "main"
DEFAULT_REMOTE_PATH = "public/data/sharp-lines.json"
DEFAULT_USERNAME = "SharpRustic"
DEFAULT_MAX_GAMES = 10
DEFAULT_MAX_BYTES = 200 * 1024
DEFAULT_INTERVAL = 1800.0
DEFAULT_STARTUP_DELAY = 25.0
GH_TIMEOUT = 60.0
DEFAULT_LOCK_TIMEOUT = 90.0
LOCK_POLL_INTERVAL = 0.1
LOCK_FILENAME = ".publish.lock"
LAST_CYCLE_FILENAME = ".publish.last"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

ENV_PUBLISH_DISABLED = "SHARP_LINES_PUBLISH_DISABLED"
ENV_PUBLISH_INTERVAL = "SHARP_LINES_PUBLISH_INTERVAL"
ENV_PUBLISH_STARTUP_DELAY = "SHARP_LINES_PUBLISH_STARTUP_DELAY"
_TRUTHY = ("1", "true", "yes", "on")

# Known Windows install locations used when `gh` is not on PATH.
GH_FALLBACK_PATHS = (
    r"C:\Program Files\GitHub CLI\gh.exe",
    r"C:\Users\mattv\scoop\shims\gh.exe",
)


@dataclass(frozen=True)
class GhResult:
    """Outcome of one `gh` subprocess call."""

    returncode: int
    stdout: str
    stderr: str


# runner(args, input_bytes) -> GhResult; input_bytes is None when the command reads no stdin.
GhRunner = Callable[[list[str], Optional[bytes]], GhResult]
# fetcher(username, max_games) -> metadata keyed by game id.
MetadataFetcher = Callable[[str, int], dict[str, JsonDict]]
# clock() -> current epoch seconds.
Clock = Callable[[], float]


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def is_publish_disabled() -> bool:
    """Whether the runner-side auto-publisher has been disabled through the environment."""
    return _env_truthy(ENV_PUBLISH_DISABLED)


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        LOGGER.warning("Ignoring invalid %s value %r; using %s", name, raw, default)
        return default
    if value <= 0:
        LOGGER.warning("Ignoring non-positive %s value %r; using %s", name, raw, default)
        return default
    return value


def publish_interval() -> float:
    """Return the auto-publish cycle interval in seconds (SHARP_LINES_PUBLISH_INTERVAL override)."""
    return _env_positive_float(ENV_PUBLISH_INTERVAL, DEFAULT_INTERVAL)


def publish_startup_delay() -> float:
    """Return the delay before the first auto-publish check (SHARP_LINES_PUBLISH_STARTUP_DELAY override)."""
    return _env_positive_float(ENV_PUBLISH_STARTUP_DELAY, DEFAULT_STARTUP_DELAY)


def find_gh() -> Optional[str]:
    """Locate the `gh` executable on PATH or in the known Windows install directories."""
    found = shutil.which("gh")
    if found:
        return found
    for candidate in GH_FALLBACK_PATHS:
        if os.path.isfile(candidate):
            return candidate
    return None


def _subprocess_creationflags() -> int:
    """Return subprocess creation flags that suppress console windows on Windows; 0 on POSIX."""
    if sys.platform == "win32":
        return CREATE_NO_WINDOW
    return 0


def default_gh_runner(args: list[str], input_bytes: Optional[bytes] = None) -> GhResult:
    """Run `gh` with stored auth, capturing output and enforcing a timeout."""
    gh_path = find_gh()
    if gh_path is None:
        raise FileNotFoundError("gh CLI not found on PATH or in known install locations")
    completed = subprocess.run(  # noqa: S603
        [gh_path, *args],
        input=input_bytes,
        capture_output=True,
        timeout=GH_TIMEOUT,
        check=False,
        creationflags=_subprocess_creationflags(),
    )
    return GhResult(
        returncode=completed.returncode,
        stdout=completed.stdout.decode("utf-8", "replace") if completed.stdout else "",
        stderr=completed.stderr.decode("utf-8", "replace") if completed.stderr else "",
    )


def default_metadata_fetcher(username: str, max_games: int) -> dict[str, JsonDict]:
    """Fetch public Lichess game metadata via the publisher's existing API helper."""
    return publish_sharp_lines.fetch_metadata(username, None, max_games=max_games)


def payload_fingerprint(payload: JsonDict) -> str:
    """Hash the meaningful payload content (all fields except `generatedAt`) canonically."""
    meaningful = {key: value for key, value in payload.items() if key != "generatedAt"}
    canonical = json.dumps(meaningful, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def payload_counts(payload: JsonDict) -> tuple[int, int]:
    """Return (game count, move count) for the payload's games list."""
    raw_games = payload.get("games")
    games: list[Any] = raw_games if isinstance(raw_games, list) else []
    moves = 0
    for game in games:
        if isinstance(game, dict):
            game_moves = game.get("moves")
            if isinstance(game_moves, list):
                moves += len(game_moves)
    return len(games), moves


def build_commit_message(payload: JsonDict) -> str:
    """Return the descriptive auto-update commit message for this payload."""
    games, moves = payload_counts(payload)
    return f"Auto-update sharp lines data from live bot ({games} games, {moves} moves)"


def _remote_get_command(repo: str, branch: str, remote_path: str) -> list[str]:
    return [
        "api",
        "-H",
        "Accept: application/vnd.github+json",
        f"repos/{repo}/contents/{remote_path}?ref={branch}",
    ]


def _remote_put_command(repo: str, remote_path: str) -> list[str]:
    return [
        "api",
        "--method",
        "PUT",
        "-H",
        "Accept: application/vnd.github+json",
        "-H",
        "Content-Type: application/json",
        f"repos/{repo}/contents/{remote_path}",
        "--input",
        "-",
    ]


def _looks_like_not_found(result: GhResult) -> bool:
    text = f"{result.stderr}\n{result.stdout}"
    return re.search(r"\b404\b", text) is not None or "Not Found (HTTP 404)" in text


def _parse_remote_file(result: GhResult) -> Optional[tuple[str, JsonDict]]:
    """Return (sha, decoded JSON payload) from a Contents API GET response, or None if malformed."""
    try:
        envelope = json.loads(result.stdout)
    except ValueError:
        return None
    if not isinstance(envelope, dict):
        return None
    sha = envelope.get("sha")
    content = envelope.get("content")
    if not isinstance(sha, str) or not sha or not isinstance(content, str):
        return None
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
        decoded = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(decoded, dict):
        return None
    return sha, decoded


def _snippet(text: str, limit: int = 200) -> str:
    cleaned = " ".join(text.split())
    return cleaned[:limit]


def _try_lock_fd(fd: int) -> bool:
    """Attempt a non-blocking exclusive OS file lock; return False when another holder owns it."""
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock_fd(fd: int) -> None:
    """Release an OS file lock previously taken by `_try_lock_fd`."""
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class PublishLock:
    """
    Cross-process advisory lock serializing publish cycles in a records directory.

    Uses an OS file lock (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) on
    `<records_dir>/.publish.lock`, so the lock is automatically released by the OS if the
    owning process crashes. `acquire()` retries with a short poll until `timeout` elapses.
    """

    def __init__(
        self,
        records_dir: str,
        *,
        timeout: float = DEFAULT_LOCK_TIMEOUT,
        poll_interval: float = LOCK_POLL_INTERVAL,
    ) -> None:
        """Configure the lock file location, wait timeout and retry poll interval."""
        self.path = os.path.join(records_dir, LOCK_FILENAME)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._fd: Optional[int] = None

    @property
    def locked(self) -> bool:
        """Whether this instance currently holds the lock."""
        return self._fd is not None

    def acquire(self) -> bool:
        """Try to acquire the lock until the timeout expires; return whether it was acquired."""
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR)
        try:
            if os.fstat(fd).st_size == 0:
                # Another process may be writing/locking the byte concurrently; retry locking.
                with contextlib.suppress(OSError):
                    os.write(fd, b"0")
            while True:
                if _try_lock_fd(fd):
                    self._fd = fd
                    return True
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(self.poll_interval)
        except BaseException:
            os.close(fd)
            raise

    def release(self) -> None:
        """Release the lock if held; safe to call multiple times and from `finally`."""
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            _unlock_fd(fd)
        except OSError:
            LOGGER.debug("Sharp-lines auto-publish: explicit unlock of %s failed; closing handle", self.path)
        finally:
            os.close(fd)

    def __enter__(self) -> bool:
        """Acquire the lock and report whether acquisition succeeded."""
        return self.acquire()

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        """Release the lock on leaving the context, including when an exception was raised."""
        self.release()


def _last_cycle_path(records_dir: str) -> str:
    return os.path.join(records_dir, LAST_CYCLE_FILENAME)


def _read_last_cycle(records_dir: str) -> Optional[float]:
    """Read the persisted last-cycle epoch timestamp, or None when missing/corrupt/unreadable."""
    path = _last_cycle_path(records_dir)
    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.read().strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        LOGGER.debug("Sharp-lines auto-publish: ignoring corrupt last-cycle timestamp in %s", path)
        return None
    if not math.isfinite(value):
        LOGGER.debug("Sharp-lines auto-publish: ignoring non-finite last-cycle timestamp in %s", path)
        return None
    return value


def _write_last_cycle(records_dir: str, value: float) -> None:
    """Atomically persist the last-cycle epoch timestamp (caller must hold the publish lock)."""
    path = _last_cycle_path(records_dir)
    tmp_path = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(repr(float(value)))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        LOGGER.debug("Sharp-lines auto-publish: failed to record last-cycle timestamp in %s", path, exc_info=True)
        with contextlib.suppress(OSError):
            os.remove(tmp_path)


def publish_once(
    *,
    records_dir: Optional[str] = None,
    metadata_fetcher: Optional[MetadataFetcher] = None,
    gh_runner: Optional[GhRunner] = None,
    username: str = DEFAULT_USERNAME,
    max_games: int = DEFAULT_MAX_GAMES,
    generated_at: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    repo: str = DEFAULT_REPO,
    branch: str = DEFAULT_BRANCH,
    remote_path: str = DEFAULT_REMOTE_PATH,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    min_interval: float = 0.0,
    clock: Optional[Clock] = None,
) -> str:
    """
    Run one compare-and-publish cycle, returning a short status string.

    Never raises: errors are logged and the next cycle retries. Only `gh` subprocesses and
    metadata HTTP calls touch external state. Concurrent calls across processes are serialized
    with an OS file lock; a caller that cannot acquire it within `lock_timeout` returns "locked".
    When `min_interval` > 0, the last successful cycle timestamp persisted in the records
    directory is checked under the lock; a cycle that is not due returns "throttled" without any
    metadata or `gh` calls. Successful cycles ("published" or "unchanged") record the timestamp.
    """
    try:
        return _publish_once_inner(
            records_dir=records_dir,
            metadata_fetcher=metadata_fetcher,
            gh_runner=gh_runner,
            username=username,
            max_games=max_games,
            generated_at=generated_at,
            max_bytes=max_bytes,
            repo=repo,
            branch=branch,
            remote_path=remote_path,
            lock_timeout=lock_timeout,
            min_interval=min_interval,
            clock=clock,
        )
    except Exception:
        LOGGER.warning("Sharp-lines auto-publish cycle failed; will retry next interval", exc_info=True)
        return "error"


def _publish_once_inner(
    *,
    records_dir: Optional[str],
    metadata_fetcher: Optional[MetadataFetcher],
    gh_runner: Optional[GhRunner],
    username: str,
    max_games: int,
    generated_at: Optional[str],
    max_bytes: int,
    repo: str,
    branch: str,
    remote_path: str,
    lock_timeout: float,
    min_interval: float,
    clock: Optional[Clock],
) -> str:
    resolved_dir = records_dir if records_dir is not None else sharp_lines.default_output_dir()
    records = publish_sharp_lines.load_records(resolved_dir)
    if not records:
        LOGGER.debug("Sharp-lines auto-publish: no tap records in %s; nothing to do", resolved_dir)
        return "no-records"

    lock = PublishLock(resolved_dir, timeout=lock_timeout)
    with lock as acquired:
        if not acquired:
            LOGGER.info(
                "Sharp-lines auto-publish: another process is already publishing (waited %.1fs); skipping this cycle",
                lock.timeout,
            )
            return "locked"
        now = (clock or time.time)()
        if min_interval > 0:
            last = _read_last_cycle(resolved_dir)
            if last is not None and now - last < min_interval:
                remaining = max(0.0, min_interval - (now - last))
                LOGGER.debug("Sharp-lines auto-publish: next cycle not due for %.1fs; skipping", remaining)
                return "throttled"
        status = _publish_cycle_locked(
            records,
            metadata_fetcher=metadata_fetcher,
            gh_runner=gh_runner,
            username=username,
            max_games=max_games,
            generated_at=generated_at,
            max_bytes=max_bytes,
            repo=repo,
            branch=branch,
            remote_path=remote_path,
        )
        if status in ("published", "unchanged"):
            _write_last_cycle(resolved_dir, now)
        return status


def _publish_cycle_locked(  # noqa: C901, PLR0911, PLR0912
    records: dict[str, JsonDict],
    *,
    metadata_fetcher: Optional[MetadataFetcher],
    gh_runner: Optional[GhRunner],
    username: str,
    max_games: int,
    generated_at: Optional[str],
    max_bytes: int,
    repo: str,
    branch: str,
    remote_path: str,
) -> str:
    """Run the metadata fetch, payload build, remote GET/compare and PUT while holding the lock."""
    fetcher = metadata_fetcher or default_metadata_fetcher
    try:
        metadata = fetcher(username, max_games)
    except Exception as error:
        LOGGER.warning("Sharp-lines auto-publish: metadata fetch failed: %s", error)
        return "metadata-error"
    if not isinstance(metadata, dict):
        LOGGER.warning("Sharp-lines auto-publish: metadata fetcher returned non-object data")
        return "metadata-error"

    try:
        payload = publish_sharp_lines.build_payload(
            records,
            metadata,
            username=username,
            max_games=max_games,
            generated_at=generated_at,
            max_bytes=max_bytes,
        )
        local_data = publish_sharp_lines.serialize_payload(payload)
    except Exception:
        LOGGER.warning("Sharp-lines auto-publish: payload build failed", exc_info=True)
        return "build-error"

    local_fingerprint = payload_fingerprint(payload)
    runner = gh_runner or default_gh_runner

    try:
        get_result = runner(_remote_get_command(repo, branch, remote_path), None)
    except FileNotFoundError as error:
        LOGGER.warning("Sharp-lines auto-publish skipped: %s", error)
        return "gh-unavailable"
    except Exception as error:
        LOGGER.warning("Sharp-lines auto-publish skipped: remote GET failed: %s", error)
        return "get-failed"

    remote_sha: Optional[str] = None
    remote_fingerprint: Optional[str] = None
    if get_result.returncode != 0:
        if _looks_like_not_found(get_result):
            LOGGER.info("Sharp-lines auto-publish: remote file does not exist yet; creating it")
        else:
            LOGGER.warning(
                "Sharp-lines auto-publish skipped: remote GET failed (rc=%s): %s",
                get_result.returncode,
                _snippet(get_result.stderr or get_result.stdout),
            )
            return "get-failed"
    else:
        parsed = _parse_remote_file(get_result)
        if parsed is None:
            LOGGER.warning("Sharp-lines auto-publish skipped: remote file response was malformed")
            return "remote-invalid"
        remote_sha, remote_payload = parsed
        remote_fingerprint = payload_fingerprint(remote_payload)

    if remote_fingerprint is not None and remote_fingerprint == local_fingerprint:
        LOGGER.debug("Sharp-lines auto-publish: remote payload is already up to date")
        return "unchanged"

    message = build_commit_message(payload)
    put_body: JsonDict = {
        "message": message,
        "content": base64.b64encode(local_data).decode("ascii"),
        "branch": branch,
    }
    if remote_sha is not None:
        put_body["sha"] = remote_sha
    body_bytes = json.dumps(put_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    try:
        put_result = runner(_remote_put_command(repo, remote_path), body_bytes)
    except Exception as error:
        LOGGER.warning("Sharp-lines auto-publish: remote PUT failed: %s", error)
        return "put-failed"

    if put_result.returncode != 0:
        LOGGER.warning(
            "Sharp-lines auto-publish: remote PUT failed (rc=%s); will retry next cycle: %s",
            put_result.returncode,
            _snippet(put_result.stderr or put_result.stdout),
        )
        return "put-failed"

    games, moves = payload_counts(payload)
    LOGGER.info("Sharp-lines auto-publish: pushed %s games (%s moves, %s bytes) to %s@%s",
                games, moves, len(local_data), repo, branch)
    return "published"


class SharpLinesPublisher:
    """Daemon thread that periodically publishes the sharp-lines payload to the live site repo."""

    def __init__(
        self,
        *,
        interval: float = DEFAULT_INTERVAL,
        startup_delay: float = DEFAULT_STARTUP_DELAY,
        cycle: Optional[Callable[[], str]] = None,
    ) -> None:
        """Configure the publisher loop; `cycle` defaults to one globally throttled publish attempt."""
        self.interval = interval
        self.startup_delay = startup_delay
        self._cycle = cycle or functools.partial(publish_once, min_interval=self.interval)
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sharp-lines-publisher", daemon=True)

    def start(self) -> None:
        """Start the daemon publisher thread (idempotent)."""
        if not self._thread.is_alive():
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal the thread to stop and wait briefly for it to exit."""
        self._stop_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        """Whether the background thread is currently running."""
        return self._thread.is_alive()

    def _run(self) -> None:
        try:
            if self._stop_event.wait(self.startup_delay):
                return
            while not self._stop_event.is_set():
                try:
                    self._cycle()
                except Exception:
                    LOGGER.warning("Sharp-lines auto-publish cycle failed; will retry next interval", exc_info=True)
                if self._stop_event.wait(self.interval):
                    return
        except Exception:
            LOGGER.warning("Sharp-lines auto-publish thread stopped unexpectedly", exc_info=True)


_publisher: Optional[SharpLinesPublisher] = None
_publisher_lock = threading.Lock()


def ensure_started() -> Optional[SharpLinesPublisher]:
    """Start the singleton publisher thread when enabled; returns the active publisher or None."""
    if is_publish_disabled():
        return None
    global _publisher
    if _publisher is None:
        with _publisher_lock:
            if _publisher is None:
                publisher = SharpLinesPublisher(
                    interval=publish_interval(),
                    startup_delay=publish_startup_delay(),
                )
                publisher.start()
                _publisher = publisher
    return _publisher


def get_publisher() -> Optional[SharpLinesPublisher]:
    """Return the singleton publisher thread if it has been started."""
    return _publisher


def shutdown(timeout: float = 2.0) -> None:
    """Stop the singleton publisher thread (used by tests and best-effort interpreter shutdown)."""
    global _publisher
    publisher = _publisher
    _publisher = None
    if publisher is not None:
        publisher.stop(timeout)


@atexit.register
def _shutdown_at_exit() -> None:
    shutdown(1.0)
