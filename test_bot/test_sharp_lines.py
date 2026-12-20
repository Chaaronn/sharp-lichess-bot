"""Tests for the runner-side sharp-lines tap and per-game record storage."""
from __future__ import annotations

import json
import os
from pathlib import Path
from sys import platform
from types import SimpleNamespace
from typing import Any, Iterator, cast

import chess
import chess.engine
import pytest

from lib import config, engine_wrapper, model, sharp_lines
from lib.config import Configuration
from lib.lichess_types import CONFIG_DICT_TYPE


@pytest.fixture(autouse=True)
def _flush_tap_writer(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensure the background tap writer has processed prior jobs before/after each test."""
    monkeypatch.setenv("SHARP_LINES_PUBLISH_DISABLED", "1")
    sharp_lines.flush(5.0)
    yield
    sharp_lines.flush(5.0)


def _game(game_id: str) -> model.Game:
    return cast(model.Game, SimpleNamespace(id=game_id, opponent=SimpleNamespace(is_bot=False)))


def _engine_config() -> Configuration:
    raw_config: CONFIG_DICT_TYPE = {"engine": {"dir": "test_bot",
                                               "name": "pv_tap_engine.py",
                                               "protocol": "uci",
                                               "interpreter": "python" if platform == "win32" else "python3"}}
    config.insert_default_values(raw_config)
    return config.Configuration(raw_config)


def _tap_job(ply: int = 1, move_number: int = 1, color: str = "w", played: str = "e2e4") -> dict[str, Any]:
    return {
        "game_id": "QGvQo3E3",
        "fen": chess.STARTING_FEN,
        "ply": ply,
        "move_number": move_number,
        "color": color,
        "played": played,
        "raw_info_line": "info depth 15 seldepth 32 score cp 914 time 4246 nodes 4426050 pv f1g1 d8e8 g1f1",
        "raw_bestmove_line": f"bestmove {played} ponder d8e8",
        "raw_sharp_line": ("info string Sharp line chosen: e2e4 (eval: 37) -> e7e5 | "
                           "Alternatives: g1f3 (37), d2d4 (20)"),
        "sharp_choice": None,
        "fallback_info": None,
    }


def test_parse_info_line_fields_and_pv_cap() -> None:
    """Raw UCI info parsing extracts score, depth, timing, nodes and caps PV at 24 plies."""
    pv_moves = " ".join(f"a{index % 8 + 1}b{index % 8 + 1}" for index in range(30))
    raw = f"info depth 15 seldepth 32 score cp 914 time 4246 nodes 4426050 pv  {pv_moves}"
    parsed = sharp_lines.parse_uci_info_line(raw)
    assert parsed["score"] == {"cp": 914}
    assert parsed["depth"] == 15
    assert parsed["seldepth"] == 32
    assert parsed["timeMs"] == 4246
    assert parsed["nodes"] == 4426050
    assert len(parsed["pv"]) == 24
    assert parsed["pv"][0] == "a1b1"

    mate = sharp_lines.parse_uci_info_line("info depth 9 score mate -3 pv e2e4 e7e5")
    assert mate["score"] == {"mate": -3}
    assert sharp_lines.parse_uci_info_line("info string Sharp line chosen: e2e4") == {}


def test_parse_sharp_line_keeps_all_alternatives() -> None:
    """The sharp object parses move/eval/continuation/first best move plus every alternative entry."""
    raw = ("info string Sharp line chosen: c2c3 (eval: -37) -> b2b4 | "
           "Alternatives: e2e4 (-37), d2d3 (-41), e2e3 (-50)")
    sharp = sharp_lines.parse_sharp_line(raw)
    assert sharp == {
        "move": "c2c3",
        "evalCp": -37,
        "continuation": "b2b4",
        "bestMove": "e2e4",
        "bestEvalCp": -37,
        "alternatives": [
            {"move": "e2e4", "evalCp": -37},
            {"move": "d2d3", "evalCp": -41},
            {"move": "e2e3", "evalCp": -50},
        ],
    }
    assert sharp_lines.parse_sharp_line("info string Other sharp lines available: g1f3 -> e7e5") is None


def test_candidate_info_and_bestmove_helpers() -> None:
    """Only info lines with score+pv+depth are candidates, and bestmove ignores the ponder move."""
    assert sharp_lines.is_candidate_info_line("info depth 1 score cp 0 pv e2e4")
    assert not sharp_lines.is_candidate_info_line("info depth 1 score cp 0")
    assert not sharp_lines.is_candidate_info_line("info string score pv depth")
    assert not sharp_lines.is_candidate_info_line("bestmove e2e4")
    assert sharp_lines.parse_bestmove_line("bestmove f1g1 ponder d8e8") == "f1g1"
    assert sharp_lines.parse_bestmove_line("bestmove 0000") is None
    assert sharp_lines.sanitize_game_id("../evil id") == "evilid"
    assert sharp_lines.sanitize_game_id("") is None


def test_tap_writer_creates_and_updates_game_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tap jobs write schema v1 per-game files, replace duplicate plies, sort and keep sharp data."""
    monkeypatch.setenv("SHARP_LINES_DIR", str(tmp_path))
    job = _tap_job()
    sharp_lines.record_tap_search(**job)
    sharp_lines.flush(5.0)
    path = tmp_path / "QGvQo3E3.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["schema"] == 1
    assert record["gameId"] == "QGvQo3E3"
    assert record["source"] == "tap"
    assert record["updatedAt"].endswith("Z")
    assert len(record["moves"]) == 1
    move = record["moves"][0]
    assert move["ply"] == 1
    assert move["moveNumber"] == 1
    assert move["color"] == "w"
    assert move["fen"] == chess.STARTING_FEN
    assert move["played"] == "e2e4"
    assert move["bestmove"] == "e2e4"
    assert move["score"] == {"cp": 914}
    assert move["depth"] == 15
    assert move["seldepth"] == 32
    assert move["timeMs"] == 4246
    assert move["nodes"] == 4426050
    assert move["pv"] == ["f1g1", "d8e8", "g1f1"]
    assert move["sharp"]["move"] == "e2e4"
    assert move["sharp"]["continuation"] == "e7e5"
    assert move["sharp"]["bestMove"] == "g1f3"
    assert move["sharp"]["alternatives"] == [{"move": "g1f3", "evalCp": 37}, {"move": "d2d4", "evalCp": 20}]

    # A later ply is appended and a duplicate ply replaces the older record.
    later_job = _tap_job(ply=3, move_number=2, color="w", played="g1f3")
    later_job["raw_info_line"] = "info depth 8 score cp -20 pv g1f3 b8c6"
    later_job["raw_sharp_line"] = None
    sharp_lines.record_tap_search(**later_job)
    replacement_job = _tap_job(ply=1, move_number=1, color="w", played="e2e4")
    replacement_job["raw_info_line"] = "info depth 16 score cp 100 pv e2e4 e7e5"
    sharp_lines.record_tap_search(**replacement_job)
    sharp_lines.flush(5.0)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert [move["ply"] for move in record["moves"]] == [1, 3]
    assert record["moves"][0]["score"] == {"cp": 100}
    assert record["moves"][1]["score"] == {"cp": -20}
    assert "sharp" not in record["moves"][1]


def test_tap_writer_disabled_ignores_no_game_and_fallback_info(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Disabled env writes nothing, missing game ids are ignored, and fallback info is used if needed."""
    disabled_dir = tmp_path / "disabled"
    monkeypatch.setenv("SHARP_LINES_DIR", str(disabled_dir))
    monkeypatch.setenv("SHARP_LINES_DISABLED", "1")
    sharp_lines.record_tap_search(**_tap_job())
    sharp_lines.flush(5.0)
    assert not disabled_dir.exists()

    monkeypatch.delenv("SHARP_LINES_DISABLED")
    active_dir = tmp_path / "active"
    monkeypatch.setenv("SHARP_LINES_DIR", str(active_dir))
    no_game = _tap_job()
    no_game["game_id"] = ""
    sharp_lines.record_tap_search(**no_game)
    fallback = _tap_job()
    fallback["raw_info_line"] = None
    fallback["fallback_info"] = {"score": {"cp": 55}, "depth": 3, "pv": ["d2d4"], "timeMs": 7}
    sharp_lines.record_tap_search(**fallback)
    sharp_lines.flush(5.0)
    files = list(active_dir.glob("*.json"))
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["moves"][0]["score"] == {"cp": 55}
    assert record["moves"][0]["depth"] == 3
    assert record["moves"][0]["pv"] == ["d2d4"]


def test_tap_writer_prunes_pv_and_merges_tap_over_backfill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tap records cap PV length and win merge conflicts against log-backfill records."""
    monkeypatch.setenv("SHARP_LINES_DIR", str(tmp_path))
    job = _tap_job()
    long_pv = " ".join(["e2e4", "e7e5"] * 20)
    job["raw_info_line"] = f"info depth 12 score cp 10 pv {long_pv}"
    sharp_lines.record_tap_search(**job)
    sharp_lines.flush(5.0)
    path = tmp_path / "QGvQo3E3.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert len(record["moves"][0]["pv"]) == 24

    existing = json.loads(path.read_text(encoding="utf-8"))
    existing_moves = existing["moves"]
    backfill = {
        "schema": 1,
        "gameId": "QGvQo3E3",
        "source": "log-backfill",
        "updatedAt": "2030-01-01T00:00:00Z",
        "moves": [
            {**existing_moves[0], "score": {"cp": 999}},
            {"ply": 3, "moveNumber": 2, "color": "w", "fen": chess.STARTING_FEN, "played": "g1f3",
             "bestmove": "g1f3", "score": {"cp": 5}, "pv": ["g1f3"]},
        ],
    }
    sharp_lines.write_game_record(str(tmp_path), backfill)
    merged = json.loads(path.read_text(encoding="utf-8"))
    assert merged["source"] == "tap"
    assert merged["updatedAt"] == "2030-01-01T00:00:00Z"
    assert [move["ply"] for move in merged["moves"]] == [1, 3]
    assert merged["moves"][0]["score"] == {"cp": 10}
    assert merged["moves"][1]["score"] == {"cp": 5}


def test_serialize_game_record_enforces_64kb_cap() -> None:
    """Per-game serialisation keeps the newest moves that fit within 64 KB."""
    moves = [{
        "ply": ply,
        "moveNumber": (ply + 1) // 2,
        "color": "w" if ply % 2 else "b",
        "fen": chess.STARTING_FEN,
        "played": "e2e4",
        "bestmove": "e2e4",
        "score": {"cp": 10},
        "depth": 10,
        "seldepth": 20,
        "timeMs": 100,
        "nodes": 5000,
        "pv": ["e2e4", "e7e5", "g1f3", "b8c6"] * 6,
    } for ply in range(1, 601)]
    data = sharp_lines.serialize_game_record({"schema": 1, "gameId": "QGvQo3E3", "source": "tap",
                                              "updatedAt": "2026-12-16T09:00:00Z", "moves": moves})
    assert len(data) <= sharp_lines.MAX_GAME_FILE_BYTES
    decoded = json.loads(data)
    assert decoded["moves"][-1]["ply"] == 600
    assert decoded["moves"][0]["ply"] > 1


def test_prune_game_files_retention_and_total_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pruning keeps the newest game files by mtime and trims the directory under the byte cap."""
    monkeypatch.setattr(sharp_lines, "MAX_GAME_FILES", 3)
    monkeypatch.setattr(sharp_lines, "MAX_DIR_BYTES", 1024 * 1024)
    for index in range(5):
        path = tmp_path / f"game{index}.json"
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (1000 + index, 1000 + index))
    sharp_lines.prune_game_files(str(tmp_path))
    remaining = sorted(path.name for path in tmp_path.glob("*.json"))
    assert remaining == ["game2.json", "game3.json", "game4.json"]

    monkeypatch.setattr(sharp_lines, "MAX_GAME_FILES", 5)
    monkeypatch.setattr(sharp_lines, "MAX_DIR_BYTES", 250)
    size_dir = tmp_path / "sized"
    size_dir.mkdir()
    for index in range(5):
        path = size_dir / f"game{index}.json"
        path.write_bytes(b"x" * 100)
        os.utime(path, (1000 + index, 1000 + index))
    sharp_lines.prune_game_files(str(size_dir))
    kept = list(size_dir.glob("*.json"))
    assert len(kept) == 2
    assert sum(path.stat().st_size for path in kept) <= 250
    assert (size_dir / "game4.json").exists()


@pytest.mark.timeout(30, method="thread")
def test_uci_engine_search_records_tap_move(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real UCI engine search queues one move record while preserving the existing sharp-line capture."""
    monkeypatch.setenv("SHARP_LINES_DIR", str(tmp_path))
    with engine_wrapper.create_engine(_engine_config(), _game("TapGame1")) as engine:
        result = engine.search(chess.Board(), chess.engine.Limit(time=0.1), False, False, [])
    sharp_lines.flush(5.0)
    assert result.move == chess.Move.from_uci("e2e4")
    assert engine.sharp_line_chosen == engine_wrapper.SharpLineChoice("e2e4", 37, "e7e5", "g1f3", 37)
    record = json.loads((tmp_path / "TapGame1.json").read_text(encoding="utf-8"))
    assert record["source"] == "tap"
    move = record["moves"][0]
    assert move["ply"] == 1
    assert move["moveNumber"] == 1
    assert move["color"] == "w"
    assert move["fen"] == chess.STARTING_FEN
    assert move["played"] == "e2e4"
    assert move["bestmove"] == "e2e4"
    assert move["score"] == {"cp": 37}
    assert move["depth"] == 5
    assert move["seldepth"] == 8
    assert move["timeMs"] == 12
    assert move["nodes"] == 345
    assert move["pv"] == ["e2e4", "e7e5", "g1f3", "b8c6", "f1b5"]
    assert move["sharp"]["alternatives"] == [{"move": "g1f3", "evalCp": 37}, {"move": "d2d4", "evalCp": 20}]
    assert isinstance(record["updatedAt"], str)
    assert record["updatedAt"].endswith("Z")
