from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

import pytest
from rsshogi.core import Move
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from shogiarena._core.interfaces.cli.main import main
from shogiarena._core.platform.db.store.entities import Base, Game, GameMove, Player


def _create_result_db(db_path: Path) -> None:
    engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        engine_a = Player(game_type="shogi", player_name="engine-a")
        engine_b = Player(game_type="shogi", player_name="engine-b")
        session.add_all([engine_a, engine_b])
        session.flush()
        session.add_all(
            [
                Game(
                    game_type="shogi",
                    game_name="g1",
                    game_result="BLACK_WIN",
                    num_moves=1,
                    black_player_id=engine_a.id,
                    white_player_id=engine_b.id,
                    initial_position_sfen="startpos",
                    updated_date=datetime(2026, 6, 5, 0, 0, 0),
                ),
                Game(
                    game_type="shogi",
                    game_name="g2",
                    game_result="DRAW_BY_REPETITION",
                    num_moves=1,
                    black_player_id=engine_b.id,
                    white_player_id=engine_a.id,
                    initial_position_sfen="startpos",
                    updated_date=datetime(2026, 6, 5, 0, 0, 1),
                ),
            ]
        )
        session.commit()


def test_results_summary_command_outputs_json_for_run_dir(tmp_path: Path, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _create_result_db(run_dir / "game.db")
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "status": "provenance_sealed",
                "shogiarena_version": "0.test",
                "hashes": {"resume_hash": "resume"},
                "tournament": {"total_scheduled_games": 4},
            }
        ),
        encoding="utf-8",
    )
    failure_dir = run_dir / "failures"
    failure_dir.mkdir()
    (failure_dir / "run_failures.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "failures": [
                    {
                        "game_id": "g3",
                        "scheduled_black_engine": "engine-a",
                        "scheduled_white_engine": "engine-b",
                        "failure_phase": "engine_start",
                        "exception_class": "UsiEngineStartError",
                        "short_message": "failed",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    main(["results", "summary", str(run_dir), "--format", "json"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 1
    assert payload["run_dir"] == str(run_dir)
    assert payload["shogiarena_version"] == "0.test"
    assert payload["manifest_status"] == "provenance_sealed"
    assert payload["is_resumable"] is True
    assert payload["completed_games"] == 2
    assert payload["total_scheduled_games"] == 4
    assert payload["incomplete_games"] == 2
    assert payload["failed_games"] == 1
    assert payload["raw_result_counts"] == {
        "BLACK_WIN": 1,
        "DRAW_BY_REPETITION": 1,
    }
    assert payload["failures_by_phase"] == {"engine_start": 1}
    assert payload["failures"][0]["game_id"] == "g3"
    assert payload["timing_metrics"] == {
        "engine_throughput_wall_time_field": "engine_wall_time_ms",
        "clock_charged_wall_time_field": "wall_time_ms",
        "wall_nps_default_time_field": "engine_wall_time_ms",
    }
    engines = {entry["engine"]: entry for entry in payload["engines"]}
    assert all("speed" not in entry for entry in engines.values())
    assert engines["engine-a"]["wins"] == 1
    assert engines["engine-a"]["draws"] == 1


def test_speed_is_opt_in_on_legacy_archive(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "game.db"
    _create_result_db(db_path)
    engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO game_move(game_id, ply, next_move, nodes, wall_time_ms) VALUES (1, 0, ?, 500, 10)",
            (int(Move.from_usi("7g7f")),),
        )
        conn.exec_driver_sql("DROP TABLE game_timeout_attribution")
        conn.exec_driver_sql("PRAGMA user_version=0")
    engine.dispose()
    (tmp_path / "completed.flag").touch()
    (tmp_path / "manifest.json").write_text(
        json.dumps({"schema_version": 2, "status": "provenance_sealed", "shogiarena_version": "1.0.2"}),
        encoding="utf-8",
    )
    before = db_path.read_bytes()
    args = ["results", "summary", str(db_path)]
    main([*args, "--format", "json"])
    default = json.loads(capsys.readouterr().out)
    main([*args, "--speed-base", "engine-a", "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    a, b = (item.pop("speed") for item in report["engines"])
    assert report == default
    assert a["missing_time"] == 1
    assert a["nps"] is None and b["difference_pct"] is None
    assert db_path.read_bytes() == before
    main(args)
    assert "    speed:" not in capsys.readouterr().out
    main([*args, "--format", "csv"])
    rows = list(csv.reader(capsys.readouterr().out.splitlines()))
    assert "nps" not in rows[0]
    assert all(len(row) == 14 for row in rows)


@pytest.mark.parametrize("start_ply", [17, 18])
def test_results_speed_by_actual_mover(tmp_path: Path, capsys, start_ply: int) -> None:
    db_path = tmp_path / "game.db"
    _create_result_db(db_path)
    with Session(create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")) as session:
        first, second = session.query(Game).order_by(Game.id).all()
        second.initial_position_sfen = f"lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL w - {start_ply}"
        # A starts both games, first as black, then as white. The charged time is deliberately different.
        for game, offset, moves in [
            (
                first,
                0,
                [
                    ("7g7f", 100, 10, "search", None),
                    ("3c3d", 200, 20, None, None),
                    ("2g2f", 999, 1, "book", None),
                    ("8c8d", 999, 1, None, 1),
                    ("2f2e", None, 20, None, None),
                    ("8d8e", 999, None, None, None),
                ],
            ),
            (
                second,
                start_ply - 1,
                [
                    ("3c3d", 400, 90, None, None),
                    ("7g7f", 300, 30, "search", 0),
                    ("8c8d", 999, 0, None, None),
                    ("2g2f", None, None, None, None),
                ],
            ),
        ]:
            game.num_moves = len(moves)
            for ply, (usi, nodes, elapsed, source, hit) in enumerate(moves, offset):
                session.add(
                    GameMove(
                        game=game,
                        ply=ply,
                        next_move=int(Move.from_usi(usi)),
                        nodes=nodes,
                        engine_wall_time_ms=elapsed,
                        wall_time_ms=1000,
                        move_source=source,
                        book_hit=hit,
                    )
                )
            session.add(GameMove(game=game, ply=offset + len(moves), next_move=int(Move.MOVE_END)))
        session.commit()

    args = ["results", "summary", str(db_path)]
    main([*args, "--speed-base", "engine-a", "--format", "json"])
    a, b = json.loads(capsys.readouterr().out)["engines"]
    assert a["speed"] == {
        "eligible_moves": 2,
        "nodes": 500,
        "engine_wall_time_ms": 100,
        "nps": 5000,
        "base_engine": "engine-a",
        "difference_pct": 0,
        "book_moves": 1,
        "missing_nodes": 1,
        "missing_time": 0,
        "missing_both": 0,
        "nonpositive_time": 1,
        "negative_nodes": 0,
    }
    assert b["speed"] == {
        "eligible_moves": 2,
        "nodes": 500,
        "engine_wall_time_ms": 50,
        "nps": 10000,
        "base_engine": "engine-a",
        "difference_pct": 100,
        "book_moves": 1,
        "missing_nodes": 0,
        "missing_time": 1,
        "missing_both": 1,
        "nonpositive_time": 0,
        "negative_nodes": 0,
    }
    main([*args, "--speed-base", "engine-b", "--engine", "engine-a"])
    assert "5000.00 NPS (-50.00% vs engine-b)" in capsys.readouterr().out
    main([*args, "--speed-base", "engine-a", "--format", "csv"])
    rows = list(csv.DictReader(capsys.readouterr().out.splitlines()))
    assert all(None not in row and None not in row.values() for row in rows)
    assert [row["difference_pct"] for row in rows if row["record_type"] == "engine"] == ["0.0", "100.0"]


def test_results_speed_zero_and_unknown_base(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "game.db"
    _create_result_db(db_path)
    with Session(create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")) as session:
        first = session.query(Game).filter_by(game_name="g1").one()
        for ply, nodes in enumerate([0, 10, -1]):
            session.add(
                GameMove(game=first, ply=ply, next_move=int(Move.from_usi("7g7f")), nodes=nodes, engine_wall_time_ms=10)
            )
        session.commit()
    args = ["results", "summary", str(db_path), "--format", "json"]
    for base in ("engine-a", "engine-b"):
        main([*args, "--speed-base", base])
        a, b = json.loads(capsys.readouterr().out)["engines"]
        assert a["speed"]["nps"] == 0
        assert a["speed"]["negative_nodes"] == 1
        assert a["speed"]["difference_pct"] is None
        assert b["speed"]["difference_pct"] == (None if base == "engine-a" else 0.0)
    with pytest.raises(SystemExit) as exc_info:
        main([*args, "--speed-base", "unknown"])
    assert exc_info.value.code == 1


def test_results_summary_command_can_filter_engine(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "game.db"
    _create_result_db(db_path)

    main(["results", "summary", str(db_path), "--format", "csv", "--engine", "engine-a"])

    captured = capsys.readouterr()
    assert "engine-a" in captured.out
    assert "engine-b" not in captured.out


def test_results_summary_command_rejects_invalid_confidence(tmp_path: Path) -> None:
    db_path = tmp_path / "game.db"
    _create_result_db(db_path)

    with pytest.raises(SystemExit) as exc_info:
        main(["results", "summary", str(db_path), "--confidence", "1.5"])

    assert exc_info.value.code == 1


def test_results_summary_command_handles_corrupted_game_result(tmp_path: Path) -> None:
    db_path = tmp_path / "game.db"
    engine = create_engine(f"sqlite+pysqlite:///{db_path.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        engine_a = Player(game_type="shogi", player_name="engine-a")
        engine_b = Player(game_type="shogi", player_name="engine-b")
        session.add_all([engine_a, engine_b])
        session.flush()
        session.add(
            Game(
                game_type="shogi",
                game_name="g1",
                game_result="NOT_A_REAL_RESULT",
                num_moves=1,
                black_player_id=engine_a.id,
                white_player_id=engine_b.id,
                initial_position_sfen="startpos",
                updated_date=datetime(2026, 6, 5, 0, 0, 0),
            )
        )
        session.commit()

    # A corrupted game_result must surface as a clean CLI error (exit 1), not a
    # raw ValueError traceback.
    with pytest.raises(SystemExit) as exc_info:
        main(["results", "summary", str(db_path), "--format", "json"])

    assert exc_info.value.code == 1


def test_results_verify_provenance_reports_ok(tmp_path: Path, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    engine_path = tmp_path / "engine.bin"
    engine_path.write_bytes(b"engine")
    digest = "ed9f6f25068608efd412958da4dfc19328ca3511251fa6d5f9c42baf230e32f8"
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "status": "provenance_sealed",
                "engines": [
                    {
                        "name": "engine-a",
                        "resolved_paths": {"engine_path": str(engine_path), "path_options": {}},
                        "bytes_hash": {"engine_binary_sha256": digest, "path_options": {}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    main(["results", "verify-provenance", str(run_dir)])

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["failures"] == []


def test_results_verify_provenance_exits_for_mismatch(tmp_path: Path, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    engine_path = tmp_path / "engine.bin"
    engine_path.write_bytes(b"engine")
    (run_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "status": "provenance_sealed",
                "engines": [
                    {
                        "name": "engine-a",
                        "resolved_paths": {"engine_path": str(engine_path), "path_options": {}},
                        "bytes_hash": {"engine_binary_sha256": "0" * 64, "path_options": {}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    try:
        main(["results", "verify-provenance", str(run_dir)])
    except SystemExit as exc:
        assert exc.code == 1
    else:  # pragma: no cover - defensive
        raise AssertionError("verify-provenance should fail for a hash mismatch")

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["failures"][0]["reason"] == "engine_binary_sha256_mismatch"


def test_results_verify_provenance_rejects_inputs_only_manifest(tmp_path: Path, capsys) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(
        json.dumps({"schema_version": 2, "status": "inputs_only", "hashes": {"resume_hash": None}}),
        encoding="utf-8",
    )

    try:
        main(["results", "verify-provenance", str(run_dir)])
    except SystemExit as exc:
        assert exc.code == 1
    else:  # pragma: no cover - defensive
        raise AssertionError("verify-provenance should fail for inputs_only manifest")

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["failures"][0]["reason"] == "manifest_not_sealed"
