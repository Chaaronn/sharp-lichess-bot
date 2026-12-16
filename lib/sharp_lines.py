"""
Capture and persist SharpRustic engine principal variations for the live site.

The tap records one per-game JSON file per Lichess game. Recording happens on a lazy background
writer thread so the bot's search/move path never performs disk I/O.
"""
from __future__ import annotations

import atexit
import contextlib
import datetime as dt
import functools
import json
import logging
import os
import queue
import re
import tempfile
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
MAX_PV_PLIES = 24
MAX_GAME_FILE_BYTES = 64 * 1024
MAX_GAME_FILES = 60
MAX_DIR_BYTES = 4 * 1024 * 1024
DEFAULT_OUT_DIR = os.path.join("data", "sharp-lines")
ENV_OUT_DIR = "SHARP_LINES_DIR"
ENV_DISABLED = "SHARP_LINES_DISABLED"

JsonDict = dict[str, Any]

GAME_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")
SHARP_LINE_CHOSEN_RE = re.compile(
    r"Sharp line chosen:\s*(?P<move>\S+)\s*\(eval:\s*(?P<eval>-?\d+)\)"
    r"\s*->\s*(?P<continuation>\S+)"
    r"\s*\|\s*Alternatives:\s*(?P<best_move>\S+)\s*\((?P<best_eval>-?\d+)\)"
)
ALTERNATIVES_RE = re.compile(r"Alternatives:\s*(?P<rest>.*)$")
ALTERNATIVE_ENTRY_RE = re.compile(r"([^\s,]+)\s*\((-?\d+)\)")


def utc_now_iso() -> str:
    """Return the current UTC time in the schema's compact ISO-8601 form."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_game_id(game_id: Optional[str]) -> Optional[str]:
    """Return a filesystem-safe game id, or None when there is nothing usable."""
    if not game_id:
        return None
    sanitized = GAME_ID_SAFE_RE.sub("", str(game_id))[:64]
    return sanitized or None


def is_recording_disabled() -> bool:
    """Whether the runner-side tap has been disabled through the environment."""
    return os.environ.get(ENV_DISABLED, "").strip().lower() in ("1", "true", "yes", "on")


def default_output_dir() -> str:
    """Return the tap's output directory, honouring the SHARP_LINES_DIR override."""
    override = os.environ.get(ENV_OUT_DIR, "").strip()
    return override or DEFAULT_OUT_DIR


def is_candidate_info_line(line: str) -> bool:
    """Cheap check for the kind of UCI info line the tap remembers as its final PV."""
    stripped = line.strip()
    if not stripped.startswith("info"):
        return False
    tokens = stripped.split()
    if len(tokens) < 2 or tokens[0] != "info" or tokens[1] == "string":
        return False
    return "score" in tokens and "pv" in tokens and "depth" in tokens


def parse_bestmove_line(line: str) -> Optional[str]:
    """Return the move from a raw UCI `bestmove` line (ignoring any ponder move)."""
    tokens = line.strip().split()
    if len(tokens) >= 2 and tokens[0] == "bestmove":
        move = tokens[1]
        if move and move != "0000":
            return move
    return None


def parse_uci_info_line(raw_line: str) -> JsonDict:  # noqa: C901, PLR0912
    """Parse the fields we publish from a raw UCI `info ...` line."""
    parsed: JsonDict = {}
    tokens = raw_line.strip().split()
    if not tokens or tokens[0] != "info":
        return parsed
    index = 1
    while index < len(tokens):
        part = tokens[index]
        if part == "string":
            break
        if part == "score":
            if index + 2 >= len(tokens):
                break
            kind = tokens[index + 1]
            try:
                value = int(tokens[index + 2])
            except ValueError:
                index += 1
                continue
            if kind in ("cp", "mate"):
                parsed["score"] = {kind: value}
            index += 3
            if index < len(tokens) and tokens[index] in ("lowerbound", "upperbound"):
                index += 1
            continue
        if part in ("depth", "seldepth"):
            if index + 1 < len(tokens):
                try:
                    parsed[part] = int(tokens[index + 1])
                    index += 2
                    continue
                except ValueError:
                    pass
            index += 1
            continue
        if part in ("time", "nodes"):
            key = "timeMs" if part == "time" else "nodes"
            if index + 1 < len(tokens):
                try:
                    parsed[key] = int(tokens[index + 1])
                    index += 2
                    continue
                except ValueError:
                    pass
            index += 1
            continue
        if part == "pv":
            pv = [move for move in tokens[index + 1:] if move]
            parsed["pv"] = pv[:MAX_PV_PLIES]
            break
        index += 1
    return parsed


def parse_sharp_line(line: str) -> Optional[JsonDict]:
    """Parse the Sharp Margin `Sharp line chosen` info string into the record's sharp object."""
    match = SHARP_LINE_CHOSEN_RE.search(line)
    if not match:
        return None
    best_move = match["best_move"]
    best_eval = int(match["best_eval"])
    alternatives: list[JsonDict] = []
    alternatives_match = ALTERNATIVES_RE.search(line)
    if alternatives_match:
        for move, eval_text in ALTERNATIVE_ENTRY_RE.findall(alternatives_match["rest"]):
            alternatives.append({"move": move, "evalCp": int(eval_text)})
    if not alternatives:
        alternatives.append({"move": best_move, "evalCp": best_eval})
    return {
        "move": match["move"],
        "evalCp": int(match["eval"]),
        "continuation": match["continuation"],
        "bestMove": best_move,
        "bestEvalCp": best_eval,
        "alternatives": alternatives,
    }


def sharp_from_choice(choice: JsonDict) -> JsonDict:
    """Build the record's sharp object from the engine wrapper's captured choice fields."""
    best_move = str(choice.get("best_move", ""))
    best_eval_raw = choice.get("best_eval_cp", 0)
    best_eval = best_eval_raw if isinstance(best_eval_raw, int) and not isinstance(best_eval_raw, bool) else 0
    eval_raw = choice.get("eval_cp", 0)
    eval_cp = eval_raw if isinstance(eval_raw, int) and not isinstance(eval_raw, bool) else 0
    return {
        "move": str(choice.get("move", "")),
        "evalCp": eval_cp,
        "continuation": str(choice.get("continuation", "")),
        "bestMove": best_move,
        "bestEvalCp": best_eval,
        "alternatives": [{"move": best_move, "evalCp": best_eval}],
    }


def _score_snapshot(score: Any) -> Optional[JsonDict]:
    if score is None or not hasattr(score, "relative"):
        return None
    with contextlib.suppress(Exception):
        relative = score.relative
        if relative.is_mate():
            mate = relative.mate()
            return {"mate": int(mate)} if mate is not None else None
        cp = relative.score()
        return {"cp": int(cp)} if cp is not None else None
    return None


def snapshot_play_result_info(info: dict[str, Any]) -> JsonDict:
    """
    Turn python-chess `PlayResult.info` into the same plain dict as a parsed info line.

    Used only as a fallback when no raw `info` line was captured; the raw line remains the source of truth.
    """
    snapshot: JsonDict = {}
    score_out = _score_snapshot(info.get("score"))
    if score_out is not None:
        snapshot["score"] = score_out
    for key in ("depth", "seldepth", "nodes"):
        value = info.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            snapshot[key] = value
    time_value = info.get("time")
    if isinstance(time_value, (int, float)) and not isinstance(time_value, bool):
        snapshot["timeMs"] = round(float(time_value) * 1000)
    pv = info.get("pv")
    if isinstance(pv, list):
        moves: list[str] = []
        for item in pv[:MAX_PV_PLIES]:
            uci = item.uci() if hasattr(item, "uci") else str(item)
            moves.append(str(uci))
        if moves:
            snapshot["pv"] = moves
    return snapshot


def make_move_record(*, ply: int, move_number: int, color: str, fen: str, played: str, bestmove: str,
                     info: JsonDict, sharp: Optional[JsonDict]) -> Optional[JsonDict]:
    """Build one schema v1 move record from parsed info fields, or None if the info is unusable."""
    score = info.get("score")
    pv = info.get("pv")
    if not isinstance(score, dict) or not isinstance(pv, list) or not pv:
        return None
    score_out: JsonDict = {}
    for key in ("cp", "mate"):
        value = score.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            score_out[key] = value
    if not score_out:
        return None
    pv_out = [str(move) for move in pv if move][:MAX_PV_PLIES]
    if not pv_out:
        return None
    record: JsonDict = {
        "ply": int(ply),
        "moveNumber": int(move_number),
        "color": color,
        "fen": fen,
        "played": played,
        "bestmove": bestmove,
        "score": score_out,
    }
    for key in ("depth", "seldepth", "timeMs", "nodes"):
        value = info.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            record[key] = value
    record["pv"] = pv_out
    if sharp:
        record["sharp"] = sharp
    return record


def _extract_ply(move: Any) -> Optional[int]:  # noqa: PLR0911
    """Return a move record's integer ply when it has one."""
    if not isinstance(move, dict):
        return None
    ply = move.get("ply")
    if isinstance(ply, bool):
        return None
    if isinstance(ply, int):
        return ply
    if isinstance(ply, float) and ply.is_integer():
        return int(ply)
    if isinstance(ply, str):
        try:
            return int(ply)
        except ValueError:
            return None
    return None


def _string_field(record: Optional[JsonDict], key: str) -> str:
    if not isinstance(record, dict):
        return ""
    value = record.get(key)
    return value if isinstance(value, str) else ""


def merge_game_records(existing: Optional[JsonDict], incoming: JsonDict) -> JsonDict:
    """Merge two per-game records by ply, preferring richer/generated `tap` data on conflicts."""
    existing = existing if isinstance(existing, dict) else None
    existing_source = _string_field(existing, "source")
    incoming_source = _string_field(incoming, "source")
    existing_updated = _string_field(existing, "updatedAt")
    incoming_updated = _string_field(incoming, "updatedAt")

    moves: dict[int, JsonDict] = {}
    if existing and isinstance(existing.get("moves"), list):
        for move in existing["moves"]:
            ply = _extract_ply(move)
            if ply is not None and ply not in moves:
                moves[ply] = move

    prefer_existing = (
        (existing_source == "tap" and incoming_source != "tap")
        or (existing_source == incoming_source and bool(existing_updated) and bool(incoming_updated)
            and incoming_updated < existing_updated)
    )
    if isinstance(incoming.get("moves"), list):
        for move in incoming["moves"]:
            ply = _extract_ply(move)
            if ply is None:
                continue
            if ply not in moves or not prefer_existing:
                moves[ply] = move

    source = "tap" if "tap" in (existing_source, incoming_source) else (incoming_source or existing_source)
    updated_at = max(existing_updated, incoming_updated) if (existing_updated or incoming_updated) else utc_now_iso()
    game_id = _string_field(incoming, "gameId") or _string_field(existing, "gameId")
    return {
        "schema": SCHEMA_VERSION,
        "gameId": game_id,
        "source": source,
        "updatedAt": updated_at,
        "moves": [moves[ply] for ply in sorted(moves)],
    }


def _dumps_game_record(record: JsonDict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _copy_move_with_pv_cap(move: JsonDict, pv_cap: int) -> JsonDict:
    copied = dict(move)
    pv = move.get("pv")
    if isinstance(pv, list):
        copied["pv"] = pv[:pv_cap]
    return copied


def serialize_game_record(record: JsonDict) -> bytes:
    """Serialise a per-game record within the 64 KB cap, keeping the most recent moves that fit."""
    normalized = dict(record)
    normalized["schema"] = SCHEMA_VERSION
    normalized["gameId"] = record.get("gameId", "")
    raw_moves = record.get("moves")
    move_list: list[JsonDict] = []
    if isinstance(raw_moves, list):
        valid_moves = [move for move in raw_moves if isinstance(move, dict) and _extract_ply(move) is not None]
        valid_moves.sort(key=lambda move: _extract_ply(move) or 0)
        move_list = [_copy_move_with_pv_cap(dict(move), MAX_PV_PLIES) for move in valid_moves]
    normalized["moves"] = move_list
    data = _dumps_game_record(normalized)
    if len(data) <= MAX_GAME_FILE_BYTES:
        return data

    while len(move_list) > 1 and len(data) > MAX_GAME_FILE_BYTES:
        move_list = move_list[1:]
        normalized["moves"] = move_list
        data = _dumps_game_record(normalized)
    if len(data) > MAX_GAME_FILE_BYTES and move_list:
        for cap in (16, 12, 8, 6, 4, 3, 2, 1, 0):
            normalized["moves"] = [_copy_move_with_pv_cap(move, cap) for move in move_list]
            data = _dumps_game_record(normalized)
            if len(data) <= MAX_GAME_FILE_BYTES:
                return data
        normalized["moves"] = []
        data = _dumps_game_record(normalized)
    return data


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Write bytes to `path` via a temporary file and os.replace."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as temp_file:
            temp_file.write(data)
        os.replace(temp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise


def load_game_record(path: str) -> Optional[JsonDict]:
    """Read a per-game JSON file, returning None for missing or corrupt files."""
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def prune_game_files(out_dir: str) -> None:
    """Keep at most 60 game files by mtime and best-effort stay under the 4 MB directory cap."""
    try:
        with os.scandir(out_dir) as entries:
            files: list[tuple[int, str]] = []
            for entry in entries:
                if not entry.name.endswith(".json"):
                    continue
                try:
                    if entry.is_file():
                        files.append((entry.stat().st_mtime_ns, entry.path))
                except OSError:
                    continue
    except OSError:
        return
    files.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, path in files[MAX_GAME_FILES:]:
        with contextlib.suppress(OSError):
            os.remove(path)
    kept = files[:MAX_GAME_FILES]
    sizes: list[tuple[int, str, int]] = []
    total = 0
    for mtime, path in kept:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        sizes.append((mtime, path, size))
        total += size
    while len(sizes) > 1 and total > MAX_DIR_BYTES:
        _, path, size = sizes.pop()
        with contextlib.suppress(OSError):
            os.remove(path)
        total -= size


def write_game_record(out_dir: str, record: JsonDict, *, prune: bool = True) -> str:
    """Merge `record` into its game's existing file and write it atomically."""
    game_id = sanitize_game_id(str(record.get("gameId") or ""))
    if not game_id:
        raise ValueError("record has no valid gameId")
    normalized = dict(record)
    normalized["gameId"] = game_id
    normalized["schema"] = SCHEMA_VERSION
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, game_id + ".json")
    existing = load_game_record(path)
    merged = merge_game_records(existing, normalized)
    data = serialize_game_record(merged)
    atomic_write_bytes(path, data)
    if prune:
        prune_game_files(out_dir)
    return path


def _build_tap_move_record(job: JsonDict) -> Optional[JsonDict]:
    raw_info_line = job.get("raw_info_line")
    info: JsonDict
    if isinstance(raw_info_line, str) and raw_info_line:
        info = parse_uci_info_line(raw_info_line)
    else:
        fallback = job.get("fallback_info")
        info = dict(fallback) if isinstance(fallback, dict) else {}
    sharp: Optional[JsonDict] = None
    raw_sharp_line = job.get("raw_sharp_line")
    if isinstance(raw_sharp_line, str) and raw_sharp_line:
        sharp = parse_sharp_line(raw_sharp_line)
    if sharp is None:
        choice = job.get("sharp_choice")
        if isinstance(choice, dict):
            sharp = sharp_from_choice(choice)
    played = job.get("played")
    if not isinstance(played, str) or not played:
        return None
    bestmove: Optional[str] = None
    raw_bestmove_line = job.get("raw_bestmove_line")
    if isinstance(raw_bestmove_line, str) and raw_bestmove_line:
        bestmove = parse_bestmove_line(raw_bestmove_line)
    return make_move_record(
        ply=int(job.get("ply", 0)),
        move_number=int(job.get("move_number", 0)),
        color=str(job.get("color", "")),
        fen=str(job.get("fen", "")),
        played=played,
        bestmove=bestmove or played,
        info=info,
        sharp=sharp,
    )


def _handle_tap_job(out_dir: str, job: JsonDict) -> None:
    game_id = sanitize_game_id(job.get("game_id") if isinstance(job.get("game_id"), str) else None)
    if not game_id:
        return
    move_record = _build_tap_move_record(job)
    if move_record is None:
        return
    record: JsonDict = {
        "schema": SCHEMA_VERSION,
        "gameId": game_id,
        "source": "tap",
        "updatedAt": utc_now_iso(),
        "moves": [move_record],
    }
    write_game_record(out_dir, record, prune=True)
    logger.debug("Recorded sharp-lines tap move for %s ply %s", game_id, move_record["ply"])


class SharpLineWriter:
    """Daemon writer thread that serialises and persists tap jobs in arrival order."""

    def __init__(self) -> None:
        """Start the daemon writer thread and its task queue."""
        self._queue: queue.Queue[Optional[Callable[[], None]]] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="sharp-lines-writer", daemon=True)
        self._thread.start()

    def submit(self, task: Callable[[], None]) -> None:
        """Enqueue a task for the writer thread without blocking."""
        self._queue.put(task)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until all currently queued tasks have been processed (best effort)."""
        if not self._thread.is_alive():
            return False
        done = threading.Event()
        self._queue.put(done.set)
        return done.wait(timeout)

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            try:
                if task is None:
                    return
                task()
            except Exception:
                logger.debug("Sharp-lines writer failed to persist a record", exc_info=True)
            finally:
                self._queue.task_done()


_writer: Optional[SharpLineWriter] = None
_writer_lock = threading.Lock()


def _get_writer() -> SharpLineWriter:
    global _writer
    if _writer is None:
        with _writer_lock:
            if _writer is None:
                _writer = SharpLineWriter()
    return _writer


def flush(timeout: float = 5.0) -> None:
    """Flush pending tap writes (used by tests and best-effort interpreter shutdown)."""
    writer = _writer
    if writer is not None:
        writer.flush(timeout)


@atexit.register
def _flush_at_exit() -> None:
    flush(2.0)


def record_tap_search(*, game_id: Optional[str], fen: str, ply: int, move_number: int, color: str,
                      played: Optional[str], raw_info_line: Optional[str], raw_bestmove_line: Optional[str],
                      raw_sharp_line: Optional[str], sharp_choice: Optional[JsonDict],
                      fallback_info: Optional[JsonDict]) -> None:
    """
    Queue one engine-searched move for the background writer.

    This function only snapshots primitives and enqueues work; it never touches disk and never raises.
    """
    if is_recording_disabled():
        return
    try:
        safe_game_id = sanitize_game_id(game_id)
        if not safe_game_id or not played:
            return
        out_dir = default_output_dir()
        job: JsonDict = {
            "game_id": safe_game_id,
            "fen": fen,
            "ply": ply,
            "move_number": move_number,
            "color": color,
            "played": played,
            "raw_info_line": raw_info_line,
            "raw_bestmove_line": raw_bestmove_line,
            "raw_sharp_line": raw_sharp_line,
            "sharp_choice": sharp_choice,
            "fallback_info": fallback_info,
        }
        _get_writer().submit(functools.partial(_handle_tap_job, out_dir, job))
        with contextlib.suppress(Exception):
            from lib import sharp_lines_publish  # noqa: PLC0415
            if not sharp_lines_publish.is_publish_disabled():
                sharp_lines_publish.ensure_started()
    except Exception:
        logger.debug("Failed to enqueue sharp-lines tap record", exc_info=True)
