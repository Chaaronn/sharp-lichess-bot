#!/usr/bin/env python3
"""
Build the static sharp-lines JSON payload for the SharpRustic Live website.

Reads per-game records produced by the runner-side tap or log backfill, enriches them with Lichess
game metadata, converts UCI moves/PVs to SAN with python-chess, and enforces the 200 KB payload cap.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional, Sequence, TypedDict

import chess

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import sharp_lines  # noqa: E402

LOGGER = logging.getLogger("publish_sharp_lines")
JsonDict = dict[str, Any]

PAYLOAD_SCHEMA_VERSION = 1
PAYLOAD_SOURCE = "SharpRustic engine UCI info lines"
MAX_PAYLOAD_BYTES = 200 * 1024
PV_CAP = sharp_lines.MAX_PV_PLIES
UNFINISHED_STATUSES = {"created", "started", "aborted"}
TIME_CONTROL_RE = re.compile(r'\[TimeControl\s+"([^"]+)"\]')


class PublishSummary(TypedDict):
    """Short summary printed by the publisher CLI."""

    games: int
    moves: int
    bytes: int
    skipped_ids: list[str]
    trimmed: bool


def _as_dict(value: Any) -> Optional[JsonDict]:
    return value if isinstance(value, dict) else None


def load_records(records_dir: str) -> dict[str, JsonDict]:
    """Load valid `*.json` per-game records from a directory, keyed by game id."""
    records: dict[str, JsonDict] = {}
    directory = Path(records_dir)
    if not directory.is_dir():
        LOGGER.warning("Records directory does not exist: %s", records_dir)
        return records
    for path in sorted(directory.glob("*.json"), key=lambda item: item.name):
        try:
            with path.open(encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, ValueError) as error:
            LOGGER.warning("Skipping unreadable record %s: %s", path.name, error)
            continue
        record = _as_dict(data)
        if record is None:
            LOGGER.warning("Skipping non-object record %s", path.name)
            continue
        game_id = sharp_lines.sanitize_game_id(record.get("gameId") if isinstance(record.get("gameId"), str) else path.stem)
        if not game_id:
            LOGGER.warning("Skipping record without a valid game id: %s", path.name)
            continue
        record["gameId"] = game_id
        moves = record.get("moves")
        if not isinstance(moves, list) or not moves:
            continue
        records[game_id] = record
    return records


def _parse_metadata_object(data: Any, metadata: dict[str, JsonDict], fallback_id: Optional[str] = None) -> None:  # noqa: C901
    if isinstance(data, list):
        for item in data:
            _parse_metadata_object(item, metadata)
        return
    if not isinstance(data, dict):
        return
    games = data.get("games")
    if isinstance(games, list):
        for item in games:
            _parse_metadata_object(item, metadata)
        return
    game_id = data.get("id")
    if isinstance(game_id, str) and game_id:
        metadata[game_id] = data
        return
    if fallback_id:
        item = dict(data)
        item["id"] = fallback_id
        metadata[fallback_id] = item
        return
    # A mapping of game id -> metadata object.
    for key, value in data.items():
        if isinstance(value, dict):
            item = dict(value)
            item.setdefault("id", str(key))
            if isinstance(item.get("id"), str):
                metadata[str(item["id"])] = item


def parse_metadata_ndjson(text: str) -> dict[str, JsonDict]:
    """Parse Lichess NDJSON game metadata (one game object per line)."""
    metadata: dict[str, JsonDict] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
        except ValueError:
            continue
        _parse_metadata_object(data, metadata)
    return metadata


def load_metadata_file(path: str) -> dict[str, JsonDict]:
    """Load metadata from a JSON/NDJSON fixture file."""
    with open(path, encoding="utf-8") as file:
        text = file.read()
    metadata: dict[str, JsonDict] = {}
    try:
        data = json.loads(text)
    except ValueError:
        return parse_metadata_ndjson(text)
    _parse_metadata_object(data, metadata)
    return metadata


def fetch_metadata(username: str, token: Optional[str] = None, max_games: int = 40,
                   timeout: float = 20.0) -> dict[str, JsonDict]:
    """Fetch public game metadata for `username` from the Lichess API as NDJSON."""
    request_max = min(100, max(40, max_games * 2))
    query = urllib.parse.urlencode({
        "max": str(request_max),
        "pgnInJson": "true",
        "opening": "true",
        "clocks": "false",
        "evals": "false",
    })
    url = f"https://lichess.org/api/games/user/{urllib.parse.quote(username, safe='')}?{query}"
    headers = {
        "Accept": "application/x-ndjson",
        "User-Agent": "sharp-lichess-bot-publisher",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Lichess metadata request failed with HTTP {error.code}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"Lichess metadata request failed: {error.reason}") from error
    return parse_metadata_ndjson(body)


def _format_seconds(value: Any) -> Optional[str]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number.is_integer():
        return str(int(number))
    return f"{number:g}"


def extract_clock_time_control(game: JsonDict) -> str:
    """Return Lichess-style `3+2` clock text from metadata clock or PGN TimeControl, or `""`."""
    clock = _as_dict(game.get("clock"))
    if clock is not None and clock.get("initial") is not None:
        initial = _format_seconds(clock.get("initial"))
        increment = _format_seconds(clock.get("increment", 0))
        if initial is not None and increment is not None:
            try:
                initial_seconds = float(str(initial))
                minutes = initial_seconds / 60.0
                minutes_text = str(int(minutes)) if minutes.is_integer() else f"{minutes:g}"
                return f"{minutes_text}+{increment}"
            except ValueError:
                return f"{initial}+{increment}"
    pgn = game.get("pgn")
    if isinstance(pgn, str):
        match = TIME_CONTROL_RE.search(pgn)
        if match:
            text = match.group(1).strip()
            if text and text != "-":
                parts = text.split("+")
                if len(parts) == 2:
                    try:
                        initial_seconds = float(parts[0])
                        minutes = initial_seconds / 60.0
                        minutes_text = str(int(minutes)) if minutes.is_integer() else f"{minutes:g}"
                        return f"{minutes_text}+{parts[1]}"
                    except ValueError:
                        return text
                return text
    return ""


def _player_parts(players: JsonDict, color: str) -> tuple[JsonDict, JsonDict]:
    player = _as_dict(players.get(color)) or {}
    user = _as_dict(player.get("user")) or {}
    return player, user


def _player_identity(players: JsonDict, color: str) -> tuple[Optional[str], Optional[str]]:
    player, user = _player_parts(players, color)
    name = user.get("name") or user.get("id") or player.get("name")
    user_id = user.get("id") or player.get("id")
    return (str(name) if isinstance(name, (str, int)) and str(name) else None,
            str(user_id) if isinstance(user_id, (str, int)) and str(user_id) else None)


def _matches_username(identity: tuple[Optional[str], Optional[str]], username: str) -> bool:
    target = username.casefold()
    return any(part is not None and part.casefold() == target for part in identity)


def detect_bot_color(metadata: JsonDict, username: str, record: JsonDict) -> str:
    """Determine whether the bot was white or black in a game."""
    players = _as_dict(metadata.get("players")) or {}
    if _matches_username(_player_identity(players, "white"), username):
        return "white"
    if _matches_username(_player_identity(players, "black"), username):
        return "black"
    moves = record.get("moves")
    if isinstance(moves, list):
        sorted_moves = sorted((move for move in moves if isinstance(move, dict)),
                              key=lambda move: int(move.get("ply", 0)) if isinstance(move.get("ply"), int) else 0)
        for move in sorted_moves:
            color = move.get("color")
            if color == "w":
                return "white"
            if color == "b":
                return "black"
    return "white"


def _player_payload(players: JsonDict, color: str) -> JsonDict:
    player, user = _player_parts(players, color)
    name = user.get("name") or user.get("id") or player.get("name") or "Unknown"
    payload: JsonDict = {"name": str(name)}
    rating = player.get("rating", user.get("rating"))
    if isinstance(rating, bool):
        rating = None
    if isinstance(rating, (int, float)):
        payload["rating"] = round(rating)
    elif isinstance(rating, str):
        with contextlib.suppress(ValueError):
            payload["rating"] = int(rating)
    title = user.get("title") or player.get("title")
    if isinstance(title, str) and title:
        payload["title"] = title
    return payload


def is_finished_game(metadata: JsonDict) -> bool:
    """Whether Lichess metadata describes a finished (not created/started/aborted) game."""
    status = metadata.get("status")
    return not (isinstance(status, str) and status in UNFINISHED_STATUSES)


def _try_san(board: chess.Board, uci: Any) -> Optional[str]:
    if not isinstance(uci, str) or not uci:
        return None
    try:
        move = chess.Move.from_uci(uci)
        if move not in board.legal_moves:
            return None
        return board.san(move)
    except (ValueError, chess.IllegalMoveError, chess.InvalidMoveError):
        return None


def _uci_to_san_or_uci(board: chess.Board, uci: str) -> str:
    san = _try_san(board, uci)
    return san if san is not None else uci


def _board_from_fen(fen: Any) -> Optional[chess.Board]:
    if not isinstance(fen, str) or not fen.strip():
        return None
    try:
        board = chess.Board(fen)
    except ValueError:
        return None
    if not board.is_valid():
        return None
    return board


def _pv_to_san(board: chess.Board, pv: list[str]) -> list[str]:
    board_copy = board.copy(stack=False)
    result: list[str] = []
    for index, uci in enumerate(pv):
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            result.extend(pv[index:])
            break
        if move not in board_copy.legal_moves:
            result.extend(pv[index:])
            break
        result.append(board_copy.san(move))
        board_copy.push(move)
    return result


def _continuation_to_san(board: chess.Board, sharp_move_uci: Any, continuation_uci: Any) -> Optional[str]:
    if not isinstance(continuation_uci, str) or not continuation_uci:
        return None
    board_after: Optional[chess.Board] = None
    if isinstance(sharp_move_uci, str):
        try:
            sharp_move = chess.Move.from_uci(sharp_move_uci)
            if sharp_move in board.legal_moves:
                board_after = board.copy(stack=False)
                board_after.push(sharp_move)
        except (ValueError, chess.IllegalMoveError, chess.InvalidMoveError):
            board_after = None
    if board_after is not None:
        san = _try_san(board_after, continuation_uci)
        if san is not None:
            return san
    return _try_san(board, continuation_uci)


def _convert_sharp(sharp: JsonDict, board: Optional[chess.Board]) -> JsonDict:  # noqa: C901, PLR0912
    result: JsonDict = {}
    if "move" in sharp:
        result["move"] = sharp["move"]
    if "evalCp" in sharp:
        result["evalCp"] = sharp["evalCp"]
    sharp_move = sharp.get("move")
    if "continuation" in sharp:
        result["continuation"] = sharp["continuation"]
        if board is not None:
            continuation_san = _continuation_to_san(board, sharp_move, sharp.get("continuation"))
            if continuation_san is not None:
                result["continuationSan"] = continuation_san
    if "bestMove" in sharp:
        result["bestMove"] = sharp["bestMove"]
        if board is not None:
            best_san = _try_san(board, sharp.get("bestMove"))
            if best_san is not None:
                result["bestMoveSan"] = best_san
    if "bestEvalCp" in sharp:
        result["bestEvalCp"] = sharp["bestEvalCp"]
    raw_alternatives = sharp.get("alternatives")
    if isinstance(raw_alternatives, list):
        alternatives: list[JsonDict] = []
        for item in raw_alternatives:
            alternative = _as_dict(item)
            if alternative is None:
                continue
            converted: JsonDict = {}
            if "move" in alternative:
                converted["move"] = alternative["move"]
            if "evalCp" in alternative:
                converted["evalCp"] = alternative["evalCp"]
            if board is not None:
                san = _try_san(board, alternative.get("move"))
                if san is not None:
                    converted["san"] = san
            alternatives.append(converted)
        result["alternatives"] = alternatives
    return result


def _convert_move(move: JsonDict) -> Optional[JsonDict]:
    played_raw = move.get("played")
    if not isinstance(played_raw, str) or not played_raw:
        return None
    board = _board_from_fen(move.get("fen"))
    played = played_raw
    out: JsonDict = {
        "ply": int(move.get("ply", 0)) if isinstance(move.get("ply"), int) else 0,
        "moveNumber": int(move.get("moveNumber", 0)) if isinstance(move.get("moveNumber"), int) else 0,
        "color": str(move.get("color", "")),
        "played": played,
        "playedSan": _uci_to_san_or_uci(board, played) if board is not None else played,
    }
    score = _as_dict(move.get("score"))
    if score is not None:
        score_out: JsonDict = {}
        for key in ("cp", "mate"):
            value = score.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                score_out[key] = value
        if score_out:
            out["score"] = score_out
    for key in ("depth", "seldepth", "timeMs", "nodes"):
        value = move.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            out[key] = value
    raw_pv = move.get("pv")
    pv = [str(item) for item in raw_pv[:PV_CAP]] if isinstance(raw_pv, list) else []
    out["pv"] = pv
    if board is not None:
        out["pvSan"] = _pv_to_san(board, pv)
    sharp = _as_dict(move.get("sharp"))
    if sharp is not None:
        out["sharp"] = _convert_sharp(sharp, board)
    return out


def _convert_moves(record: JsonDict) -> list[JsonDict]:
    raw_moves = record.get("moves")
    if not isinstance(raw_moves, list):
        return []
    moves: list[JsonDict] = []
    for raw_move in raw_moves:
        move = _as_dict(raw_move)
        if move is None:
            continue
        converted = _convert_move(move)
        if converted is not None:
            moves.append(converted)
    moves.sort(key=lambda item: int(item["ply"]))
    return moves


def build_game_payload(record: JsonDict, metadata: JsonDict, username: str) -> Optional[JsonDict]:  # noqa: C901, PLR0912
    """Convert one game record + metadata into the site's game payload object."""
    game_id = sharp_lines.sanitize_game_id(record.get("gameId") if isinstance(record.get("gameId"), str) else None)
    if not game_id:
        return None
    if not is_finished_game(metadata):
        return None
    moves = _convert_moves(record)
    if not moves:
        return None
    players = _as_dict(metadata.get("players")) or {}
    bot_color = detect_bot_color(metadata, username, record)
    winner = metadata.get("winner")
    if winner == "white":
        result = "1-0"
    elif winner == "black":
        result = "0-1"
    else:
        result = "1/2-1/2"
    if result == "1/2-1/2":
        outcome = "draw"
    elif (result == "1-0" and bot_color == "white") or (result == "0-1" and bot_color == "black"):
        outcome = "win"
    else:
        outcome = "loss"
    created_at = metadata.get("createdAt")
    played_at = created_at if isinstance(created_at, int) and not isinstance(created_at, bool) else 0
    speed = metadata.get("speed")
    opening = _as_dict(metadata.get("opening"))
    game_payload: JsonDict = {
        "id": game_id,
        "url": f"https://lichess.org/{game_id}",
        "white": _player_payload(players, "white"),
        "black": _player_payload(players, "black"),
        "botColor": bot_color,
        "result": result,
        "outcome": outcome,
        "speed": str(speed) if isinstance(speed, str) else "",
        "clock": extract_clock_time_control(metadata),
        "rated": bool(metadata.get("rated", False)),
        "playedAt": played_at,
    }
    if opening is not None:
        opening_out: JsonDict = {}
        if isinstance(opening.get("eco"), str):
            opening_out["eco"] = opening["eco"]
        if isinstance(opening.get("name"), str):
            opening_out["name"] = opening["name"]
        if opening_out:
            game_payload["opening"] = opening_out
    game_payload["moves"] = moves
    return game_payload


def collect_games(records: dict[str, JsonDict], metadata_by_id: dict[str, JsonDict],
                  username: str, max_games: int) -> tuple[list[JsonDict], list[str]]:
    """Build game payloads sorted newest first and list record ids missing metadata."""
    games_with_sort: list[tuple[int, str, JsonDict]] = []
    skipped_ids: list[str] = []
    for game_id in sorted(records):
        record = records[game_id]
        metadata = metadata_by_id.get(game_id)
        if metadata is None:
            skipped_ids.append(game_id)
            continue
        game_payload = build_game_payload(record, metadata, username)
        if game_payload is None:
            continue
        played_at = game_payload.get("playedAt")
        sort_time = played_at if isinstance(played_at, int) else 0
        games_with_sort.append((sort_time, game_id, game_payload))
    games_with_sort.sort(key=lambda item: (-item[0], item[1]))
    games = [item[2] for item in games_with_sort]
    if max_games >= 0:
        games = games[:max_games]
    return games, skipped_ids


def serialize_payload(payload: JsonDict) -> bytes:
    """Serialise the site payload deterministically and compactly (stable key order, no whitespace bloat)."""
    return (json.dumps(payload, ensure_ascii=False, sort_keys=False, separators=(",", ":")) + "\n").encode("utf-8")


def _apply_pv_cap(game: JsonDict, cap: int) -> JsonDict:
    new_game = dict(game)
    moves = game.get("moves")
    if isinstance(moves, list):
        new_moves: list[JsonDict] = []
        for move in moves:
            if not isinstance(move, dict):
                continue
            new_move = dict(move)
            pv = move.get("pv")
            if isinstance(pv, list):
                new_move["pv"] = pv[:cap]
            pv_san = move.get("pvSan")
            if isinstance(pv_san, list):
                new_move["pvSan"] = pv_san[:cap]
            new_moves.append(new_move)
        new_game["moves"] = new_moves
    return new_game


PV_CAP_STEPS = (24, 20, 16, 12, 10, 8, 6, 4, 2, 1)


def limit_payload_size(payload: JsonDict, max_bytes: int = MAX_PAYLOAD_BYTES) -> tuple[JsonDict, bool]:
    """
    Fit the payload under `max_bytes`, preferring game count over long PVs.

    First shorten PVs (pv and pvSan together) for every game in steps from 24 down to 1, keeping all
    newest games. Only if the payload is still too large at PV length 1 are oldest games dropped.
    """
    trimmed = False
    data = serialize_payload(payload)
    if len(data) <= max_bytes:
        return payload, trimmed
    games = payload.get("games")
    if not isinstance(games, list):
        return payload, trimmed

    for cap in PV_CAP_STEPS:
        if len(data) <= max_bytes:
            break
        trial = dict(payload)
        trial["games"] = [_apply_pv_cap(game, cap) for game in games]
        payload = trial
        games = payload["games"]
        trimmed = True
        data = serialize_payload(payload)

    while len(data) > max_bytes and len(games) > 1:
        games.pop()
        trimmed = True
        data = serialize_payload(payload)

    while len(data) > max_bytes and games:
        last_game = games[-1]
        moves = last_game.get("moves") if isinstance(last_game, dict) else None
        if isinstance(moves, list) and moves:
            moves.pop(0)
            if not moves:
                games.pop()
        else:
            games.pop()
        trimmed = True
        data = serialize_payload(payload)
    return payload, trimmed


def build_payload(records: dict[str, JsonDict], metadata_by_id: dict[str, JsonDict], *, username: str = "SharpRustic",
                  max_games: int = 20, generated_at: Optional[str] = None,
                  max_bytes: int = MAX_PAYLOAD_BYTES) -> JsonDict:
    """Build the complete, size-capped schema v1 payload dictionary."""
    games, skipped_ids = collect_games(records, metadata_by_id, username, max_games)
    if skipped_ids:
        LOGGER.warning("Skipping games with no metadata: %s", ", ".join(skipped_ids))
    payload: JsonDict = {
        "schema": PAYLOAD_SCHEMA_VERSION,
        "generatedAt": generated_at or sharp_lines.utc_now_iso(),
        "source": PAYLOAD_SOURCE,
        "games": games,
    }
    payload, _ = limit_payload_size(payload, max_bytes)
    return payload


def publish(records: dict[str, JsonDict], metadata_by_id: dict[str, JsonDict], out_path: str, *,
            username: str = "SharpRustic", max_games: int = 20,
            generated_at: Optional[str] = None) -> PublishSummary:
    """Build the payload, write it atomically, and return a summary."""
    games, skipped_ids = collect_games(records, metadata_by_id, username, max_games)
    if skipped_ids:
        LOGGER.warning("Skipping games with no metadata: %s", ", ".join(skipped_ids))
    payload: JsonDict = {
        "schema": PAYLOAD_SCHEMA_VERSION,
        "generatedAt": generated_at or sharp_lines.utc_now_iso(),
        "source": PAYLOAD_SOURCE,
        "games": games,
    }
    payload, trimmed = limit_payload_size(payload, MAX_PAYLOAD_BYTES)
    data = serialize_payload(payload)
    sharp_lines.atomic_write_bytes(out_path, data)
    raw_final_games = payload.get("games")
    final_games: list[Any] = raw_final_games if isinstance(raw_final_games, list) else []
    moves = 0
    for game in final_games:
        if isinstance(game, dict):
            game_moves = game.get("moves")
            if isinstance(game_moves, list):
                moves += len(game_moves)
    return {
        "games": len(final_games),
        "moves": moves,
        "bytes": len(data),
        "skipped_ids": skipped_ids,
        "trimmed": trimmed,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Publish sharp-lines payload for SharpRustic Live.")
    parser.add_argument("--records-dir", default=sharp_lines.DEFAULT_OUT_DIR, help="Directory of per-game JSON records")
    parser.add_argument("--out", required=True, help="Output path for the static sharp-lines JSON payload")
    parser.add_argument("--max-games", type=int, default=20, help="Maximum number of newest games to publish")
    parser.add_argument("--username", default="SharpRustic", help="Lichess username whose games are published")
    parser.add_argument("--token", default=None, help="Optional Lichess API token (or set LICHESS_TOKEN)")
    parser.add_argument("--metadata-file", default=None, help="Use a local JSON/NDJSON metadata fixture instead of the API")
    parser.add_argument("--offline-metadata", action="store_true",
                        help="Do not call the Lichess API; use --metadata-file if provided, otherwise skip all games")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    records = load_records(args.records_dir)
    metadata: dict[str, JsonDict]
    if args.metadata_file:
        try:
            metadata = load_metadata_file(args.metadata_file)
        except (OSError, ValueError) as error:
            print(f"Error: could not read metadata file: {error}", file=sys.stderr)  # noqa: T201
            return 1
    elif args.offline_metadata:
        LOGGER.warning("Offline metadata requested without --metadata-file; skipping all recorded games.")
        metadata = {}
    else:
        token = args.token or os.environ.get("LICHESS_TOKEN")
        try:
            metadata = fetch_metadata(args.username, token, max_games=args.max_games)
        except Exception as error:
            LOGGER.warning("Could not fetch Lichess metadata: %s", error)
            metadata = {}
    summary = publish(records, metadata, args.out, username=args.username, max_games=args.max_games)
    trimmed_text = "; trimmed to fit 200 KB cap" if summary["trimmed"] else ""
    skipped_text = (f"; skipped {len(summary['skipped_ids'])} without metadata: {', '.join(summary['skipped_ids'])}"
                    if summary["skipped_ids"] else "")
    print(f"Published {summary['games']} games ({summary['moves']} engine moves) to {args.out} "  # noqa: T201
          f"({summary['bytes']} bytes){trimmed_text}{skipped_text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
