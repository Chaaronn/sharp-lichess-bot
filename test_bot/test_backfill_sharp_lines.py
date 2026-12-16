"""Tests for the log backfill script that recovers sharp-lines records from bot logs."""
from __future__ import annotations

import json
from pathlib import Path

import chess

from scripts import backfill_sharp_lines


def _protocol(ts: str, pid: str, direction: str, message: str) -> str:
    return f"{ts} chess.engine (engine.py:10) DEBUG <_LoggingUCIProtocol (pid={pid})>: {direction} {message}"


def _searching(ts: str, game_id: str) -> str:
    return f"{ts} lib.engine_wrapper (engine_wrapper.py:897) INFO Searching for wtime 0:10 btime 0:10 for game {game_id}"


def _post(ts: str, game_id: str, move: str) -> str:
    return (f'{ts} urllib3.connectionpool (connectionpool.py:1) DEBUG https://lichess.org:443 '
            f'"POST /api/bot/game/{game_id}/move/{move}?offeringDraw=false HTTP/1.1" 200 0')


def _write_log(tmp_path: Path, lines: list[str], name: str = "lichess-bot.log") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_backfill_interleaved_pids_pondering_sharp_and_multiple_games(tmp_path: Path) -> None:
    """Interleaved engine pids are paired via Searching/position, pondering ignored, sharp parsed."""
    ts = "2026-12-16 09:00:00,000"
    lines = [
        _searching(ts, "gameAAAA"),
        _searching(ts, "gameBBBB"),
        _protocol(ts, "1001", "<<", "position startpos"),
        _protocol(ts, "1001", "<<", "go wtime 10000 btime 10000"),
        _protocol(ts, "1001", ">>", "info depth 5 seldepth 8 score cp 37 time 10 nodes 100 pv e2e4 e7e5 g1f3"),
        _protocol(ts, "1001", ">>", "info string Sharp line chosen: e2e4 (eval: 37) -> e7e5 | "
                                            "Alternatives: g1f3 (37), d2d4 (20)"),
        _protocol(ts, "2002", "<<", "position startpos moves e2e4 e7e5"),
        _protocol(ts, "2002", "<<", "go wtime 10000 btime 10000"),
        _protocol(ts, "2002", ">>", "info depth 6 score cp -20 time 20 nodes 200 pv g1f3 b8c6"),
        _protocol(ts, "1001", ">>", "bestmove e2e4 ponder e7e5"),
        # The engine starts pondering the predicted line; its info output must be ignored.
        _protocol(ts, "1001", "<<", "position startpos moves e2e4"),
        _protocol(ts, "1001", "<<", "go wtime 10000 btime 10000 ponder"),
        _protocol(ts, "1001", ">>", "info depth 99 score cp 999 time 999 nodes 999 pv e2e4 e7e5"),
        _protocol(ts, "1001", "<<", "stop"),
        _protocol(ts, "1001", ">>", "bestmove e7e5"),
        _post(ts, "gameAAAA", "e2e4"),
        _protocol(ts, "2002", ">>", "bestmove g1f3"),
        _post(ts, "gameBBBB", "g1f3"),
    ]
    log = _write_log(tmp_path, lines)
    out_dir = tmp_path / "records"
    summary = backfill_sharp_lines.backfill_logs([str(log)], str(out_dir), max_games=40)
    assert summary["games_written"] == 2
    assert summary["moves"] == 2
    assert summary["logs_read"] == 1
    assert sorted(summary["written"]) == ["gameAAAA", "gameBBBB"]

    record_a = json.loads((out_dir / "gameAAAA.json").read_text(encoding="utf-8"))
    assert record_a["schema"] == 1
    assert record_a["source"] == "log-backfill"
    assert record_a["updatedAt"] == "2026-12-16T09:00:00Z"
    move_a = record_a["moves"][0]
    assert move_a["ply"] == 1
    assert move_a["moveNumber"] == 1
    assert move_a["color"] == "w"
    assert move_a["fen"] == chess.STARTING_FEN
    assert move_a["played"] == "e2e4"
    assert move_a["bestmove"] == "e2e4"
    assert move_a["score"] == {"cp": 37}
    assert move_a["depth"] == 5
    assert move_a["seldepth"] == 8
    assert move_a["timeMs"] == 10
    assert move_a["nodes"] == 100
    assert move_a["pv"] == ["e2e4", "e7e5", "g1f3"]
    assert move_a["sharp"] == {
        "move": "e2e4",
        "evalCp": 37,
        "continuation": "e7e5",
        "bestMove": "g1f3",
        "bestEvalCp": 37,
        "alternatives": [{"move": "g1f3", "evalCp": 37}, {"move": "d2d4", "evalCp": 20}],
    }

    record_b = json.loads((out_dir / "gameBBBB.json").read_text(encoding="utf-8"))
    move_b = record_b["moves"][0]
    board_after = chess.Board()
    board_after.push_uci("e2e4")
    board_after.push_uci("e7e5")
    assert move_b["ply"] == 3
    assert move_b["moveNumber"] == 2
    assert move_b["color"] == "w"
    assert move_b["fen"] == board_after.fen()
    assert move_b["played"] == "g1f3"
    assert move_b["score"] == {"cp": -20}
    assert move_b["pv"] == ["g1f3", "b8c6"]
    assert "sharp" not in move_b
    assert "999" not in move_b["pv"]


def test_backfill_skips_posted_move_mismatch_and_corrupt_blocks_uses_state_fallback(tmp_path: Path) -> None:
    """A search whose posted move differs is skipped; corrupt positions are ignored; game-state prefix verifies."""
    ts = "2026-12-16 09:00:00,000"
    lines = [
        # Stale search: engine bestmove d2d4 but Lichess received e2e4.
        _searching(ts, "gameCCCC"),
        _protocol(ts, "3001", "<<", "position startpos"),
        _protocol(ts, "3001", "<<", "go wtime 100 btime 100"),
        _protocol(ts, "3001", ">>", "info depth 5 score cp 55 pv d2d4"),
        _protocol(ts, "3001", ">>", "bestmove d2d4"),
        _post(ts, "gameCCCC", "e2e4"),
        # Corrupt position with an illegal repeated move.
        _searching(ts, "gameDDDD"),
        _protocol(ts, "4001", "<<", "position startpos moves e2e4 e2e4"),
        _protocol(ts, "4001", "<<", "go wtime 100 btime 100"),
        _protocol(ts, "4001", ">>", "info depth 5 score cp 10 pv e2e4"),
        _protocol(ts, "4001", ">>", "bestmove e2e4"),
        # No POST line for this game; a later Game state update confirms the posted move.
        _searching(ts, "gameEEEE"),
        _protocol(ts, "5001", "<<", "position startpos moves d2d4"),
        _protocol(ts, "5001", "<<", "go wtime 100 btime 100"),
        _protocol(ts, "5001", ">>", "info depth 4 score cp 15 pv e7e5"),
        _protocol(ts, "5001", ">>", "bestmove e7e5"),
        ("2026-12-16 09:00:00,001 lib.lichess_bot (lichess_bot.py:1) DEBUG "
         "Game state: {'type': 'gameState', 'moves': 'd2d4 e7e5'}"),
    ]
    log = _write_log(tmp_path, lines)
    out_dir = tmp_path / "records"
    summary = backfill_sharp_lines.backfill_logs([str(log)], str(out_dir), max_games=40)
    assert summary["written"] == ["gameEEEE"]
    assert not (out_dir / "gameCCCC.json").exists()
    assert not (out_dir / "gameDDDD.json").exists()
    record = json.loads((out_dir / "gameEEEE.json").read_text(encoding="utf-8"))
    move = record["moves"][0]
    assert move["ply"] == 2
    assert move["color"] == "b"
    assert move["moveNumber"] == 1
    assert move["played"] == "e7e5"
    assert move["pv"] == ["e7e5"]


def test_backfill_direct_pid_mapping_and_reversed_interleaving(tmp_path: Path) -> None:
    """The `The engine for game ... has pid=` line maps pids reliably even when searching lines interleave."""
    ts = "2026-12-16 09:00:00,000"
    lines = [
        f"{ts} lib.lichess_bot (lichess_bot.py:669) DEBUG The engine for game gameAAAA has pid=1001",
        f"{ts} lib.lichess_bot (lichess_bot.py:669) DEBUG The engine for game gameBBBB has pid=2002",
        _searching(ts, "gameBBBB"),
        _searching(ts, "gameAAAA"),
        _protocol(ts, "1001", "<<", "position startpos"),
        _protocol(ts, "2002", "<<", "position startpos"),
        _protocol(ts, "1001", ">>", "info depth 3 score cp 10 pv e2e4"),
        _protocol(ts, "2002", ">>", "info depth 3 score cp 20 pv d2d4"),
        _protocol(ts, "1001", ">>", "bestmove e2e4"),
        _post(ts, "gameAAAA", "e2e4"),
        _protocol(ts, "2002", ">>", "bestmove d2d4"),
        _post(ts, "gameBBBB", "d2d4"),
    ]
    log = _write_log(tmp_path, lines)
    out_dir = tmp_path / "records"
    summary = backfill_sharp_lines.backfill_logs([str(log)], str(out_dir), max_games=40)
    assert sorted(summary["written"]) == ["gameAAAA", "gameBBBB"]
    record_a = json.loads((out_dir / "gameAAAA.json").read_text(encoding="utf-8"))
    record_b = json.loads((out_dir / "gameBBBB.json").read_text(encoding="utf-8"))
    assert record_a["moves"][0]["played"] == "e2e4"
    assert record_b["moves"][0]["played"] == "d2d4"


def test_backfill_since_max_games_and_cli(tmp_path: Path) -> None:
    """--since filters by block timestamp, --max-games keeps newest, and CLI main writes records."""
    lines: list[str] = []
    for pid, (ts, game_id, played) in enumerate([
        ("2026-12-16 09:00:00,000", "game0001", "e2e4"),
        ("2026-12-16 10:00:00,000", "game0002", "d2d4"),
        ("2026-12-16 11:00:00,000", "game0003", "g1f3"),
    ], start=1):
        lines.extend([
            _searching(ts, game_id),
            _protocol(ts, str(1000 + pid), "<<", "position startpos"),
            _protocol(ts, str(1000 + pid), ">>", f"info depth 4 score cp {pid} pv {played} e7e5"),
            _protocol(ts, str(1000 + pid), ">>", f"bestmove {played}"),
            _post(ts, game_id, played),
        ])
    log = _write_log(tmp_path, lines)

    since_dir = tmp_path / "since"
    since = backfill_sharp_lines.parse_since("2026-12-16T09:30:00Z")
    summary = backfill_sharp_lines.backfill_logs([str(log)], str(since_dir), since=since, max_games=40)
    assert sorted(summary["written"]) == ["game0002", "game0003"]

    newest_dir = tmp_path / "newest"
    summary = backfill_sharp_lines.backfill_logs([str(log)], str(newest_dir), max_games=1)
    assert summary["written"] == ["game0003"]
    record = json.loads((newest_dir / "game0003.json").read_text(encoding="utf-8"))
    assert record["updatedAt"] == "2026-12-16T11:00:00Z"

    cli_dir = tmp_path / "cli"
    assert backfill_sharp_lines.main([str(log), "--out-dir", str(cli_dir), "--since", "2026-12-16", "--max-games", "1"]) == 0
    assert (cli_dir / "game0003.json").exists()
    assert not (cli_dir / "game0002.json").exists()


def test_backfill_merges_with_existing_tap_record(tmp_path: Path) -> None:
    """Backfill adds missing plies but does not clobber richer tap moves or older updatedAt."""
    ts = "2026-12-16 09:00:00,000"
    lines = [
        _searching(ts, "gameAAAA"),
        _protocol(ts, "1001", "<<", "position startpos"),
        _protocol(ts, "1001", ">>", "info depth 5 score cp 37 pv e2e4 e7e5"),
        _protocol(ts, "1001", ">>", "bestmove e2e4"),
        _post(ts, "gameAAAA", "e2e4"),
        _searching(ts, "gameAAAA"),
        _protocol(ts, "1001", "<<", "position startpos moves e2e4 e7e5"),
        _protocol(ts, "1001", ">>", "info depth 6 score cp -20 pv g1f3 b8c6"),
        _protocol(ts, "1001", ">>", "bestmove g1f3"),
        _post(ts, "gameAAAA", "g1f3"),
    ]
    log = _write_log(tmp_path, lines)
    out_dir = tmp_path / "records"
    out_dir.mkdir()
    existing = {
        "schema": 1,
        "gameId": "gameAAAA",
        "source": "tap",
        "updatedAt": "2030-01-01T00:00:00Z",
        "moves": [{
            "ply": 1, "moveNumber": 1, "color": "w", "fen": chess.STARTING_FEN,
            "played": "e2e4", "bestmove": "e2e4", "score": {"cp": 99}, "depth": 20,
            "seldepth": 30, "timeMs": 500, "nodes": 9999, "pv": ["e2e4", "e7e5"],
        }],
    }
    (out_dir / "gameAAAA.json").write_text(json.dumps(existing), encoding="utf-8")

    backfill_sharp_lines.backfill_logs([str(log)], str(out_dir), max_games=40)
    merged = json.loads((out_dir / "gameAAAA.json").read_text(encoding="utf-8"))
    assert merged["source"] == "tap"
    assert merged["updatedAt"] == "2030-01-01T00:00:00Z"
    assert [move["ply"] for move in merged["moves"]] == [1, 3]
    assert merged["moves"][0]["score"] == {"cp": 99}
    assert merged["moves"][0]["depth"] == 20
    assert merged["moves"][1]["score"] == {"cp": -20}


def test_backfill_from_position_uses_fen_side_and_fullmove_for_ply(tmp_path: Path) -> None:
    """A fromPosition search derives ply, moveNumber and color from the FEN board after its moves."""
    ts = "2026-12-16 08:50:56,000"
    fen_prefix = "r1bqk2r/pppp1Npp/2n2n2/2b1p3/2B1P3/8/PPPP1PPP/RNBQK2R b KQkq - 0 1"
    prior_moves = ("c5f2 e1f1 d8e7 f7h8 d7d5 e4d5 c6d4 d5d6 e7d6 h8f7 d6e7")
    lines = [
        _searching(ts, "HegkCm0k"),
        _protocol(ts, "30256", "<<", f"position fen {fen_prefix} moves {prior_moves}"),
        _protocol(ts, "30256", ">>", "info depth 12 seldepth 20 score cp -20 time 100 nodes 2000 pv h2h3 f2h4"),
        _protocol(ts, "30256", ">>", "bestmove h2h3"),
        _post(ts, "HegkCm0k", "h2h3"),
    ]
    log = _write_log(tmp_path, lines)
    out_dir = tmp_path / "records"
    summary = backfill_sharp_lines.backfill_logs([str(log)], str(out_dir), max_games=40)
    assert summary["written"] == ["HegkCm0k"]
    record = json.loads((out_dir / "HegkCm0k.json").read_text(encoding="utf-8"))
    first = record["moves"][0]
    assert first["played"] == "h2h3"
    assert first["ply"] == 13
    assert first["moveNumber"] == 7
    assert first["color"] == "w"
    assert first["fen"] == "r1b1k3/ppp1qNpp/5n2/4p3/2Bn4/8/PPPP1bPP/RNBQ1K1R w q - 2 7"


def test_backfill_tolerates_missing_log_file(tmp_path: Path) -> None:
    """A missing log path is reported as a warning and produces no records instead of crashing."""
    summary = backfill_sharp_lines.backfill_logs([str(tmp_path / "missing.log")], str(tmp_path / "out"))
    assert summary == {"games_written": 0, "moves": 0, "skipped": 0, "logs_read": 0, "written": []}
