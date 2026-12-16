"""Tests for the publisher script that builds the live site sharp-lines JSON payload."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import chess

from scripts import publish_sharp_lines

JsonDict = dict[str, Any]


def _move(ply: int = 1, *, fen: str = chess.STARTING_FEN, color: str = "w", played: str = "e2e4",
          pv: Optional[list[str]] = None, score: Optional[JsonDict] = None,
          sharp: Optional[JsonDict] = None) -> JsonDict:
    move: JsonDict = {
        "ply": ply,
        "moveNumber": (ply + 1) // 2,
        "color": color,
        "fen": fen,
        "played": played,
        "bestmove": played,
        "score": score if score is not None else {"cp": 37},
        "depth": 5,
        "seldepth": 8,
        "timeMs": 10,
        "nodes": 100,
        "pv": pv if pv is not None else [played],
    }
    if sharp is not None:
        move["sharp"] = sharp
    return move


def _record(game_id: str, moves: list[JsonDict], source: str = "tap") -> JsonDict:
    return {
        "schema": 1,
        "gameId": game_id,
        "source": source,
        "updatedAt": "2026-12-16T09:00:00Z",
        "moves": moves,
    }


def _metadata(game_id: str, *, bot_white: bool = True, winner: Optional[str] = "white",
              status: str = "resign", **overrides: Any) -> JsonDict:
    bot_name = "SharpRustic"
    opponent_name = "Opponent"
    white_name = bot_name if bot_white else opponent_name
    black_name = opponent_name if bot_white else bot_name
    metadata: JsonDict = {
        "id": game_id,
        "rated": True,
        "speed": "blitz",
        "createdAt": 1790939985642,
        "status": status,
        "winner": winner,
        "players": {
            "white": {"user": {"name": white_name, "title": "BOT"}, "rating": 2891},
            "black": {"user": {"name": black_name, "title": "BOT"}, "rating": 2870},
        },
        "opening": {"eco": "C50", "name": "Italian Game"},
        "clock": {"initial": 180, "increment": 2},
    }
    metadata.update(overrides)
    return metadata


FIXED_TIME = "2026-12-16T09:00:00Z"


def test_publisher_san_conversion_and_full_game_payload() -> None:
    """UCI played move, PV, sharp continuation/best move and alternatives all convert to SAN."""
    sharp = {
        "move": "e2e4",
        "evalCp": 37,
        "continuation": "e7e5",
        "bestMove": "g1f3",
        "bestEvalCp": 37,
        "alternatives": [{"move": "g1f3", "evalCp": 37}, {"move": "d2d4", "evalCp": 20}],
    }
    records = {"QGvQo3E3": _record("QGvQo3E3", [
        _move(1, pv=["e2e4", "e7e5", "g1f3"], sharp=sharp),
    ])}
    metadata = {"QGvQo3E3": _metadata("QGvQo3E3")}
    payload = publish_sharp_lines.build_payload(records, metadata, generated_at=FIXED_TIME)
    assert payload["schema"] == 1
    assert payload["generatedAt"] == FIXED_TIME
    assert payload["source"] == "SharpRustic engine UCI info lines"
    assert len(payload["games"]) == 1
    game = payload["games"][0]
    assert game["id"] == "QGvQo3E3"
    assert game["url"] == "https://lichess.org/QGvQo3E3"
    assert game["white"] == {"name": "SharpRustic", "rating": 2891, "title": "BOT"}
    assert game["black"] == {"name": "Opponent", "rating": 2870, "title": "BOT"}
    assert game["botColor"] == "white"
    assert game["result"] == "1-0"
    assert game["outcome"] == "win"
    assert game["speed"] == "blitz"
    assert game["clock"] == "3+2"
    assert game["rated"] is True
    assert game["playedAt"] == 1790939985642
    assert game["opening"] == {"eco": "C50", "name": "Italian Game"}
    move = game["moves"][0]
    assert move["ply"] == 1
    assert move["moveNumber"] == 1
    assert move["color"] == "w"
    assert move["played"] == "e2e4"
    assert move["playedSan"] == "e4"
    assert move["score"] == {"cp": 37}
    assert move["depth"] == 5
    assert move["seldepth"] == 8
    assert move["timeMs"] == 10
    assert move["nodes"] == 100
    assert move["pv"] == ["e2e4", "e7e5", "g1f3"]
    assert move["pvSan"] == ["e4", "e5", "Nf3"]
    assert move["sharp"] == {
        "move": "e2e4",
        "evalCp": 37,
        "continuation": "e7e5",
        "continuationSan": "e5",
        "bestMove": "g1f3",
        "bestMoveSan": "Nf3",
        "bestEvalCp": 37,
        "alternatives": [
            {"move": "g1f3", "evalCp": 37, "san": "Nf3"},
            {"move": "d2d4", "evalCp": 20, "san": "d4"},
        ],
    }


def test_publisher_bot_black_outcomes_mate_score_and_draw() -> None:
    """Bot black win/loss outcomes and mate scores are derived correctly from botColor."""
    board = chess.Board()
    board.push_uci("e2e4")
    black_fen = board.fen()
    move = _move(2, fen=black_fen, color="b", played="e7e5", pv=["e7e5", "g1f3"], score={"mate": -3})
    records = {"gameBBBB": _record("gameBBBB", [move])}
    metadata = {"gameBBBB": _metadata("gameBBBB", bot_white=False, winner="black", status="timeout")}
    payload = publish_sharp_lines.build_payload(records, metadata, generated_at=FIXED_TIME)
    game = payload["games"][0]
    assert game["botColor"] == "black"
    assert game["result"] == "0-1"
    assert game["outcome"] == "win"
    game_move = game["moves"][0]
    assert game_move["playedSan"] == "e5"
    assert game_move["score"] == {"mate": -3}
    assert game_move["pvSan"] == ["e5", "Nf3"]

    metadata_loss = {"gameBBBB": _metadata("gameBBBB", bot_white=False, winner="white", status="resign")}
    payload_loss = publish_sharp_lines.build_payload(records, metadata_loss, generated_at=FIXED_TIME)
    assert payload_loss["games"][0]["outcome"] == "loss"

    metadata_draw = {"gameBBBB": _metadata("gameBBBB", bot_white=False, winner=None, status="draw")}
    payload_draw = publish_sharp_lines.build_payload(records, metadata_draw, generated_at=FIXED_TIME)
    assert payload_draw["games"][0]["result"] == "1/2-1/2"
    assert payload_draw["games"][0]["outcome"] == "draw"


def test_publisher_invalid_fen_and_missing_metadata_fields() -> None:
    """Invalid FEN keeps UCI fallbacks and drops PV/sharp SAN; minimal metadata doesn't crash."""
    sharp = {
        "move": "e2e4",
        "evalCp": 37,
        "continuation": "e7e5",
        "bestMove": "g1f3",
        "bestEvalCp": 37,
        "alternatives": [{"move": "g1f3", "evalCp": 37}],
    }
    records: dict[str, JsonDict] = {
        "badFen01": _record("badFen01", [_move(1, fen="not a fen", played="e2e4", pv=["e2e4", "e7e5"], sharp=sharp)]),
        "minMeta1": _record("minMeta1", [_move(1, played="e2e4", pv=["e2e4"])]),
    }
    metadata: dict[str, JsonDict] = {
        "badFen01": {"id": "badFen01", "status": "mate", "winner": "white", "players": {}, "createdAt": 123},
        "minMeta1": {"id": "minMeta1", "status": "draw"},
    }
    payload = publish_sharp_lines.build_payload(records, metadata, generated_at=FIXED_TIME)
    by_id = {game["id"]: game for game in payload["games"]}
    bad_move = by_id["badFen01"]["moves"][0]
    assert bad_move["played"] == "e2e4"
    assert bad_move["playedSan"] == "e2e4"
    assert "pvSan" not in bad_move
    assert bad_move["sharp"]["move"] == "e2e4"
    assert "continuationSan" not in bad_move["sharp"]
    assert "bestMoveSan" not in bad_move["sharp"]
    assert "san" not in bad_move["sharp"]["alternatives"][0]
    assert by_id["badFen01"]["white"] == {"name": "Unknown"}
    assert by_id["badFen01"]["black"] == {"name": "Unknown"}
    assert by_id["badFen01"]["botColor"] == "white"
    assert by_id["badFen01"]["clock"] == ""
    assert by_id["badFen01"]["speed"] == ""
    assert by_id["badFen01"]["rated"] is False
    assert by_id["badFen01"]["playedAt"] == 123
    assert "opening" not in by_id["badFen01"]

    min_game = by_id["minMeta1"]
    assert min_game["outcome"] == "draw"
    assert min_game["result"] == "1/2-1/2"
    assert min_game["botColor"] == "white"


def test_publisher_skips_unfinished_missing_metadata_and_respects_max_games(tmp_path: Path) -> None:
    """Unfinished games are omitted, missing metadata ids are reported, and newest games win."""
    records = {
        "game0001": _record("game0001", [_move(1, played="e2e4")]),
        "game0002": _record("game0002", [_move(1, played="d2d4")]),
        "game0003": _record("game0003", [_move(1, played="g1f3")]),
        "game0004": _record("game0004", [_move(1, played="c2c4")]),
    }
    metadata = {
        "game0001": _metadata("game0001", createdAt=1000),
        "game0002": _metadata("game0002", createdAt=2000),
        "game0003": _metadata("game0003", createdAt=3000, status="started", winner=None),
    }
    games, skipped_ids = publish_sharp_lines.collect_games(records, metadata, "SharpRustic", 20)
    assert sorted(skipped_ids) == ["game0004"]
    assert [game["id"] for game in games] == ["game0002", "game0001"]
    payload = publish_sharp_lines.build_payload(records, metadata, max_games=1, generated_at=FIXED_TIME)
    assert [game["id"] for game in payload["games"]] == ["game0002"]

    summary = publish_sharp_lines.publish(records, metadata, str(tmp_path / "sharp-lines.json"),
                                          generated_at=FIXED_TIME)
    assert summary["games"] == 2
    assert summary["moves"] == 2
    assert summary["skipped_ids"] == ["game0004"]
    assert summary["trimmed"] is False
    written = json.loads((tmp_path / "sharp-lines.json").read_text(encoding="utf-8"))
    assert written["generatedAt"] == FIXED_TIME
    assert [game["id"] for game in written["games"]] == ["game0002", "game0001"]


def test_publisher_compact_serialization_and_pv_shortening_keeps_game_count() -> None:
    """Compact output plus PV shortening keeps every newest game under the cap before dropping any."""
    records: dict[str, JsonDict] = {}
    metadata: dict[str, JsonDict] = {}
    pv = ["g1f3", "g8f6", "f3g1", "f6g8"] * 6
    for index in range(10):
        game_id = f"game{index:04d}"
        moves = [_move(ply, fen=chess.STARTING_FEN, played="e2e4", pv=pv, score={"cp": index})
                 for ply in range(1, 51)]
        records[game_id] = _record(game_id, moves)
        metadata[game_id] = _metadata(game_id, createdAt=1_000_000 + index, opening={"eco": "C50", "name": "Italian"})
    payload = publish_sharp_lines.build_payload(records, metadata, max_games=20, generated_at=FIXED_TIME)
    data = publish_sharp_lines.serialize_payload(payload)
    assert len(data) <= publish_sharp_lines.MAX_PAYLOAD_BYTES
    assert data.startswith(b'{"schema":1,')
    assert b"\n  " not in data
    assert payload["games"][0]["id"] == "game0009"
    assert len(payload["games"]) == 10
    pv_lengths = {len(move["pv"]) for game in payload["games"] for move in game["moves"]}
    pv_san_lengths = {len(move["pvSan"]) for game in payload["games"] for move in game["moves"]}
    assert pv_lengths == pv_san_lengths
    assert max(pv_lengths) < 24
    assert min(pv_lengths) >= 12
    second = publish_sharp_lines.build_payload(records, metadata, max_games=20, generated_at=FIXED_TIME)
    assert publish_sharp_lines.serialize_payload(second) == data
    decoded = json.loads(data)
    assert decoded["schema"] == 1
    assert decoded["generatedAt"] == FIXED_TIME


def test_publisher_limit_payload_size_drops_oldest_only_after_pv_cap() -> None:
    """Shorten PVs for all games first; once at 1 ply still over cap, drop oldest games only."""
    def synthetic_games() -> list[JsonDict]:
        return [{
            "id": f"game{index}",
            "moves": [{
                "ply": 1, "moveNumber": 1, "color": "w", "played": "e2e4", "playedSan": "e4",
                "pv": ["e2e4"] * 24, "pvSan": ["e4"] * 24,
            }],
        } for index in range(3)]

    def synthetic_payload(games: list[JsonDict]) -> JsonDict:
        return {"schema": 1, "generatedAt": FIXED_TIME, "source": "test", "games": games}

    # Cap chosen so three games fit only after shortening PVs to 1 ply.
    capped_games: list[JsonDict] = []
    for game in synthetic_games():
        capped_move = dict(game["moves"][0])
        capped_move["pv"] = capped_move["pv"][:1]
        capped_move["pvSan"] = capped_move["pvSan"][:1]
        capped_games.append({**game, "moves": [capped_move]})
    three_cap1_bytes = len(publish_sharp_lines.serialize_payload(synthetic_payload(capped_games)))
    payload, trimmed = publish_sharp_lines.limit_payload_size(synthetic_payload(synthetic_games()), three_cap1_bytes)
    assert trimmed is True
    assert len(payload["games"]) == 3
    assert [game["id"] for game in payload["games"]] == ["game0", "game1", "game2"]
    for game in payload["games"]:
        move = game["moves"][0]
        assert move["pv"] == ["e2e4"]
        assert move["pvSan"] == ["e4"]
    assert len(publish_sharp_lines.serialize_payload(payload)) <= three_cap1_bytes
    assert payload["generatedAt"] == FIXED_TIME

    # A cap smaller than all three games at 1 ply forces dropping oldest games, keeping game0.
    one_cap1_bytes = len(publish_sharp_lines.serialize_payload(synthetic_payload([capped_games[0]])))
    small_cap = one_cap1_bytes + max(1, (three_cap1_bytes - one_cap1_bytes) // 4)
    payload_small, trimmed_small = publish_sharp_lines.limit_payload_size(
        synthetic_payload(synthetic_games()), small_cap)
    assert trimmed_small is True
    assert 1 <= len(payload_small["games"]) < 3
    assert payload_small["games"][0]["id"] == "game0"
    assert len(publish_sharp_lines.serialize_payload(payload_small)) <= small_cap


def test_publisher_clock_and_metadata_fixture_parsing(tmp_path: Path) -> None:
    """Clock falls back to PGN TimeControl, NDJSON metadata parses, and CLI writes via --metadata-file."""
    assert publish_sharp_lines.extract_clock_time_control({"clock": {"initial": 60, "increment": 0}}) == "1+0"
    assert publish_sharp_lines.extract_clock_time_control({"pgn": '[TimeControl "300+3"]'}) == "5+3"
    assert publish_sharp_lines.extract_clock_time_control({"pgn": '[TimeControl "-"]'}) == ""
    assert publish_sharp_lines.extract_clock_time_control({}) == ""

    records_dir = tmp_path / "records"
    records_dir.mkdir()
    record = _record("gameAAAA", [_move(1)])
    (records_dir / "gameAAAA.json").write_text(json.dumps(record), encoding="utf-8")
    meta = _metadata("gameAAAA")
    meta.pop("clock")
    meta["pgn"] = '[TimeControl "180+2"]'
    metadata_file = tmp_path / "metadata.ndjson"
    metadata_file.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    out_path = tmp_path / "out" / "sharp-lines.json"
    code = publish_sharp_lines.main([
        "--records-dir", str(records_dir),
        "--out", str(out_path),
        "--metadata-file", str(metadata_file),
        "--max-games", "5",
        "--token", "never-print-this-token",
    ])
    assert code == 0
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["games"][0]["clock"] == "3+2"
    assert "never-print-this-token" not in out_path.read_text(encoding="utf-8")

    offline_out = tmp_path / "offline.json"
    assert publish_sharp_lines.main(["--records-dir", str(records_dir), "--out", str(offline_out),
                                     "--offline-metadata"]) == 0
    offline_payload = json.loads(offline_out.read_text(encoding="utf-8"))
    assert offline_payload["games"] == []


def test_publisher_load_metadata_file_formats(tmp_path: Path) -> None:
    """Metadata fixtures accept JSON lists and id->metadata mappings."""
    meta = _metadata("gameAAAA")
    list_file = tmp_path / "list.json"
    list_file.write_text(json.dumps([meta]), encoding="utf-8")
    assert publish_sharp_lines.load_metadata_file(str(list_file))["gameAAAA"]["id"] == "gameAAAA"
    map_file = tmp_path / "map.json"
    map_file.write_text(json.dumps({"gameAAAA": meta}), encoding="utf-8")
    assert publish_sharp_lines.load_metadata_file(str(map_file))["gameAAAA"]["id"] == "gameAAAA"
    wrapper_file = tmp_path / "wrapper.json"
    wrapper_file.write_text(json.dumps({"games": [meta]}), encoding="utf-8")
    assert publish_sharp_lines.load_metadata_file(str(wrapper_file))["gameAAAA"]["id"] == "gameAAAA"
    assert publish_sharp_lines.parse_metadata_ndjson('{"id": "gameAAAA"}\nnot json\n')["gameAAAA"]["id"] == "gameAAAA"
