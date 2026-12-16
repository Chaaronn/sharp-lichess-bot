#!/usr/bin/env python3
"""
Backfill sharp-lines per-game records from lichess-bot logs.

Reads raw `_LoggingUCIProtocol` log lines, pairs engine searches with the moves the bot actually posted,
and writes schema v1 per-game JSON files compatible with the live runner-side tap.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import logging
import re
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence, TypedDict

import chess

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import sharp_lines  # noqa: E402

LOGGER = logging.getLogger("backfill_sharp_lines")
JsonDict = dict[str, Any]

LOG_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?)\s")
PROTOCOL_RE = re.compile(r"<_?[A-Za-z0-9_]*UCIProtocol \(pid=([^)]+)\)>: (<<|>>) (.*)$")
SEARCHING_RE = re.compile(r"Searching for .* for game ([A-Za-z0-9_-]+)")
ENGINE_GAME_PID_RE = re.compile(r"The engine for game ([A-Za-z0-9_-]+) has pid=([^)\s]+)")
POST_MOVE_RE = re.compile(r"POST /api/bot/game/([A-Za-z0-9_-]+)/move/([a-h][1-8][a-h][1-8][qrbn]?)")
GAME_STATE_RE = re.compile(r"Game state: (\{.*\})\s*$")


class BackfillSummary(TypedDict):
    """Result returned by `backfill_logs`."""

    games_written: int
    moves: int
    skipped: int
    logs_read: int
    written: list[str]


@dataclass
class _Block:
    """One engine search block observed for an engine pid."""

    pid: str
    position_line_no: int
    game_id: Optional[str]
    board: Optional[chess.Board] = None
    position_moves: list[str] = field(default_factory=list)
    fen: str = ""
    ply: int = 0
    move_number: int = 0
    color: str = "w"
    valid_position: bool = False
    pondering: bool = False
    go_seen: bool = False
    raw_info_line: Optional[str] = None
    raw_sharp_line: Optional[str] = None
    raw_bestmove_line: Optional[str] = None
    bestmove_line_no: int = 0
    start_ts: Optional[dt.datetime] = None
    end_ts: Optional[dt.datetime] = None


@dataclass
class _PostEvent:
    line_no: int
    index: int
    game_id: str
    move: str


@dataclass
class _StateEvent:
    line_no: int
    moves: list[str]


def parse_log_timestamp(line: str) -> Optional[dt.datetime]:
    """Parse the leading `YYYY-MM-DD HH:MM:SS,mmm` timestamp of a log line."""
    match = LOG_TIMESTAMP_RE.match(line)
    if not match:
        return None
    raw = match.group(1).replace(",", ".").replace("T", " ")
    try:
        return dt.datetime.fromisoformat(raw)
    except ValueError:
        return None


def parse_since(value: str) -> dt.datetime:
    """Parse `--since` as an ISO date/timestamp; naive values are treated as UTC like the logs."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid --since value: {value!r}") from error
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return parsed


def _timestamp_to_iso(timestamp: Optional[dt.datetime]) -> Optional[str]:
    if timestamp is None:
        return None
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_position(text: str) -> Optional[tuple[chess.Board, list[str], str, int, int, str]]:  # noqa: C901, PLR0911, PLR0912
    """Parse a UCI `position` command into root board, moves, FEN, ply, move number and color."""
    tokens = text.strip().split()
    if not tokens or tokens[0] != "position":
        return None
    index = 1
    board: chess.Board
    if index < len(tokens) and tokens[index] == "startpos":
        board = chess.Board()
        index += 1
    elif index < len(tokens) and tokens[index] == "fen":
        if len(tokens) < index + 7:
            return None
        fen_text = " ".join(tokens[index + 1:index + 7])
        try:
            board = chess.Board(fen_text)
        except ValueError:
            return None
        index += 7
    else:
        return None
    move_tokens: list[str] = []
    if index < len(tokens) and tokens[index] == "moves":
        index += 1
        move_tokens = tokens[index:]
    elif index < len(tokens):
        return None
    try:
        for token in move_tokens:
            move = chess.Move.from_uci(token)
            if move not in board.legal_moves:
                return None
            board.push(move)
    except (ValueError, chess.IllegalMoveError, chess.InvalidMoveError):
        return None
    root_fen = board.fen()
    root_board = board.copy(stack=False)
    move_number = board.fullmove_number
    if board.turn == chess.WHITE:
        color = "w"
        ply = move_number * 2 - 1
    else:
        color = "b"
        ply = move_number * 2
    return root_board, move_tokens, root_fen, ply, move_number, color


def _parse_game_state_moves(line: str) -> Optional[list[str]]:
    match = GAME_STATE_RE.search(line)
    if not match:
        return None
    try:
        state = ast.literal_eval(match.group(1))
    except (ValueError, SyntaxError):
        return None
    if isinstance(state, dict):
        moves = state.get("moves")
        if isinstance(moves, str):
            return [str(token) for token in moves.split()]
    return None


def _consume_pending_search(pending: deque[str], game_id: Optional[str]) -> bool:
    """Consume one pending `Searching ... for game X` entry for a known game id."""
    if game_id is None:
        return bool(pending)
    for index, queued in enumerate(pending):
        if queued == game_id:
            del pending[index]
            return True
    return False


def parse_log_lines(lines: Sequence[str], since: Optional[dt.datetime] = None) -> tuple[list[_Block], list[_PostEvent], list[_StateEvent]]:  # noqa: C901, E501, PLR0912
    """
    Parse log lines into completed engine search blocks plus POST/game-state verification events.

    `since` is accepted for API symmetry; block times are filtered during resolution so pid/game mapping
    state from older lines is still available for searches that end after the cutoff.
    """
    blocks_by_pid: dict[str, _Block] = {}
    pid_pending_ponder: dict[str, bool] = {}
    pid_games: dict[str, str] = {}
    direct_pid_games: dict[str, str] = {}
    pending_searches: deque[str] = deque()
    completed: list[_Block] = []
    posts: list[_PostEvent] = []
    states: list[_StateEvent] = []
    last_ts: Optional[dt.datetime] = None

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.rstrip("\r\n")
        current_ts = parse_log_timestamp(line)
        if current_ts is not None:
            last_ts = current_ts
        else:
            current_ts = last_ts

        state_moves = _parse_game_state_moves(line)
        if state_moves is not None:
            states.append(_StateEvent(line_no, state_moves))
            continue

        post_match = POST_MOVE_RE.search(line)
        if post_match:
            game_id = sharp_lines.sanitize_game_id(post_match.group(1))
            if game_id:
                posts.append(_PostEvent(line_no, len(posts), game_id, post_match.group(2)))
            continue

        engine_match = ENGINE_GAME_PID_RE.search(line)
        if engine_match:
            game_id = sharp_lines.sanitize_game_id(engine_match.group(1))
            pid = engine_match.group(2)
            if game_id:
                direct_pid_games[pid] = game_id
                pid_games[pid] = game_id
                active = blocks_by_pid.get(pid)
                if active is not None and active.game_id is None:
                    active.game_id = game_id
            continue

        searching_match = SEARCHING_RE.search(line)
        if searching_match:
            game_id = sharp_lines.sanitize_game_id(searching_match.group(1))
            if game_id:
                pending_searches.append(game_id)
            continue

        protocol_match = PROTOCOL_RE.search(line)
        if not protocol_match:
            continue
        pid = protocol_match.group(1)
        direction = protocol_match.group(2)
        payload = protocol_match.group(3).strip()

        if direction == "<<":
            if payload.startswith("position"):
                if pid in blocks_by_pid:
                    blocks_by_pid.pop(pid, None)
                known_game = direct_pid_games.get(pid) or pid_games.get(pid)
                if known_game is not None:
                    game_id = known_game
                    consumed = _consume_pending_search(pending_searches, game_id)
                elif pending_searches:
                    game_id = pending_searches.popleft()
                    pid_games[pid] = game_id
                    consumed = True
                else:
                    game_id = None
                    consumed = False
                pending_ponder = pid_pending_ponder.get(pid, False)
                new_block = _Block(pid=pid, position_line_no=line_no, game_id=game_id,
                                   start_ts=current_ts, end_ts=current_ts)
                new_block.pondering = (not consumed) and pending_ponder
                pid_pending_ponder[pid] = False
                try:
                    parsed_position = _parse_position(payload)
                except Exception:
                    parsed_position = None
                if parsed_position is not None:
                    root_board, move_tokens, root_fen, ply, move_number, color = parsed_position
                    new_block.board = root_board
                    new_block.position_moves = move_tokens
                    new_block.fen = root_fen
                    new_block.ply = ply
                    new_block.move_number = move_number
                    new_block.color = color
                    new_block.valid_position = True
                blocks_by_pid[pid] = new_block
            elif payload.startswith("go"):
                active_block = blocks_by_pid.get(pid)
                if active_block is not None:
                    tokens = payload.split()
                    if "ponder" in tokens[1:]:
                        active_block.pondering = True
                        active_block.raw_info_line = None
                        active_block.raw_sharp_line = None
                        active_block.raw_bestmove_line = None
                    else:
                        active_block.pondering = False
                        active_block.go_seen = True
            elif payload.startswith("ponderhit"):
                active_block = blocks_by_pid.get(pid)
                if active_block is not None:
                    active_block.pondering = False
                    active_block.go_seen = True
                    active_block.raw_info_line = None
                    active_block.raw_sharp_line = None
                    active_block.raw_bestmove_line = None
                    if active_block.game_id is None and pending_searches:
                        active_block.game_id = pending_searches.popleft()
                        pid_games[pid] = active_block.game_id
                    else:
                        _consume_pending_search(pending_searches, active_block.game_id)
            continue

        # direction == ">>"
        current_block = blocks_by_pid.get(pid)
        if current_block is None or current_block.pondering:
            continue
        if payload.startswith("bestmove"):
            if current_block.valid_position:
                current_block.raw_bestmove_line = payload
                current_block.bestmove_line_no = line_no
                current_block.end_ts = current_ts or current_block.end_ts
                completed.append(current_block)
                tokens = payload.split()
                pid_pending_ponder[pid] = "ponder" in tokens[2:]
            else:
                pid_pending_ponder[pid] = False
            blocks_by_pid.pop(pid, None)
            continue
        if not current_block.valid_position:
            continue
        if sharp_lines.is_candidate_info_line(payload):
            current_block.raw_info_line = payload
            current_block.end_ts = current_ts or current_block.end_ts
        if sharp_lines.parse_sharp_line(payload) is not None:
            current_block.raw_sharp_line = payload
            current_block.end_ts = current_ts or current_block.end_ts

    if since is not None:
        filtered_blocks: list[_Block] = []
        for block in completed:
            block_time = block.end_ts or block.start_ts
            if block_time is None or block_time >= since:
                filtered_blocks.append(block)
        completed = filtered_blocks
    return completed, posts, states


def _resolve_blocks(blocks: list[_Block], posts: list[_PostEvent], states: list[_StateEvent],  # noqa: C901, PLR0912
                    since: Optional[dt.datetime]) -> tuple[dict[str, JsonDict], int]:
    """Verify blocks against posted moves and assemble per-game schema v1 records."""
    posts_by_game: dict[str, list[_PostEvent]] = defaultdict(list)
    for post in posts:
        posts_by_game[post.game_id].append(post)
    used_posts: set[int] = set()
    games: dict[str, dict[str, Any]] = {}
    skipped = 0

    for block in sorted(blocks, key=lambda item: item.bestmove_line_no):
        try:
            if not block.valid_position or block.board is None or block.game_id is None:
                skipped += 1
                continue
            block_time = block.end_ts or block.start_ts
            if since is not None and block_time is not None and block_time < since:
                continue
            played = sharp_lines.parse_bestmove_line(block.raw_bestmove_line or "")
            if played is None:
                skipped += 1
                continue
            try:
                played_move = chess.Move.from_uci(played)
            except ValueError:
                skipped += 1
                continue
            if played_move not in block.board.legal_moves:
                skipped += 1
                continue
            info = sharp_lines.parse_uci_info_line(block.raw_info_line or "")
            sharp = sharp_lines.parse_sharp_line(block.raw_sharp_line or "") if block.raw_sharp_line else None
            move_record = sharp_lines.make_move_record(
                ply=block.ply,
                move_number=block.move_number,
                color=block.color,
                fen=block.fen,
                played=played,
                bestmove=played,
                info=info,
                sharp=sharp,
            )
            if move_record is None:
                skipped += 1
                continue

            next_posts = [post for post in posts_by_game.get(block.game_id, [])
                          if post.index not in used_posts and post.line_no > block.bestmove_line_no]
            accepted = False
            if next_posts:
                next_post = min(next_posts, key=lambda post: post.line_no)
                if next_post.move == played:
                    used_posts.add(next_post.index)
                    accepted = True
            else:
                expected = [*block.position_moves, played]
                if (any(state.line_no > block.bestmove_line_no and state.moves[:len(expected)] == expected
                        for state in states) or not posts and not states):
                    accepted = True
            if not accepted:
                skipped += 1
                continue

            game_entry = games.setdefault(block.game_id, {"moves": {}, "updated_at": None, "timestamp": None})
            game_entry["moves"][block.ply] = move_record
            iso_time = _timestamp_to_iso(block_time)
            if iso_time and (game_entry["updated_at"] is None or iso_time > game_entry["updated_at"]):
                game_entry["updated_at"] = iso_time
        except Exception:
            skipped += 1
            continue

    records: dict[str, JsonDict] = {}
    for game_id, entry in games.items():
        moves_by_ply = entry["moves"]
        if not moves_by_ply:
            continue
        moves = [moves_by_ply[ply] for ply in sorted(moves_by_ply)]
        records[game_id] = {
            "schema": sharp_lines.SCHEMA_VERSION,
            "gameId": game_id,
            "source": "log-backfill",
            "updatedAt": entry["updated_at"] or sharp_lines.utc_now_iso(),
            "moves": moves,
        }
    return records, skipped


def backfill_logs(log_paths: Sequence[str], out_dir: str,
                  since: Optional[dt.datetime] = None, max_games: int = 40) -> BackfillSummary:
    """Parse logs, merge records into `out_dir`, and return a short summary."""
    all_lines: list[str] = []
    logs_read = 0
    for path in log_paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                all_lines.extend(file.readlines())
            logs_read += 1
        except OSError as error:
            LOGGER.warning("Could not read log file %s: %s", path, error)
    blocks, posts, states = parse_log_lines(all_lines, since=since)
    records, skipped_blocks = _resolve_blocks(blocks, posts, states, since)
    ordered = sorted(records.items(), key=lambda item: (item[1].get("updatedAt", ""), item[0]), reverse=True)
    if max_games >= 0:
        ordered = ordered[:max_games]
    moves_written = 0
    written_ids: list[str] = []
    for game_id, record in ordered:
        sharp_lines.write_game_record(out_dir, record, prune=False)
        written_ids.append(game_id)
        moves_written += len(record.get("moves", []))
    return {
        "games_written": len(written_ids),
        "moves": moves_written,
        "skipped": skipped_blocks,
        "logs_read": logs_read,
        "written": written_ids,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backfill sharp-lines records from lichess-bot logs.")
    parser.add_argument("logs", nargs="*", help="Log file paths (default: lichess_bot_auto_logs/lichess-bot.log)")
    parser.add_argument("--out-dir", default=sharp_lines.DEFAULT_OUT_DIR, help="Directory for per-game JSON records")
    parser.add_argument("--since", default=None, help="Only include searches at/after this ISO date or timestamp")
    parser.add_argument("--max-games", type=int, default=40, help="Maximum number of newest games to write")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    try:
        since = parse_since(args.since) if args.since else None
    except argparse.ArgumentTypeError as error:
        parser.error(str(error))
    log_paths: list[str] = list(args.logs) if args.logs else [str(Path("lichess_bot_auto_logs") / "lichess-bot.log")]
    summary = backfill_logs(log_paths, args.out_dir, since=since, max_games=args.max_games)
    print(f"Backfilled {summary['games_written']} games ({summary['moves']} moves) into {args.out_dir} "  # noqa: T201
          f"from {summary['logs_read']} log file(s); skipped {summary['skipped']} engine searches.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
