"""CLI smoke for the advisory on peak search threads."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from test_tournament_composition_timeout import _write_config, _write_engine_assets

from shogiarena._core.platform.engine_runtime.usi_engine_session import AsyncUsiEngine
from shogiarena.cli import main


def test_cli_warns_about_peak_search_threads_before_play(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    black, white = _write_engine_assets(tmp_path, delay_s=0.01)
    for engine_yaml in (black, white):
        script = engine_yaml.with_suffix(".py")
        source = script.read_text(encoding="utf-8")
        script.write_text(
            source.replace(
                '        send("usiok")',
                '        send("option name Threads type spin default 1 min 1 max 16")\n'
                '        send("option name USI_Ponder type check default false")\n'
                '        send("usiok")',
            ),
            encoding="utf-8",
        )
    config_path = _write_config(
        tmp_path,
        black=black,
        white=white,
        time_ms=2_000,
        margin_ms=0,
        games_per_pair=4,
        num_parallel=3,
    )
    instance_path = tmp_path / "local.yaml"
    instance_path.write_text("type: local\nslots: 16\nmax_engines: 8\n", encoding="utf-8")
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["instances"] = [instance_path.as_posix()]
    config["system"]["resource_capacity_preflight"] = "error"
    config["system"]["engine_handshake_timeout"] = 10
    for engine, threads in zip(config["engines"], (8, 2), strict=True):
        engine["options"] = {"Threads": threads, "USI_Ponder": False}
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    original_send = AsyncUsiEngine._send_command
    saw_go = False

    async def send(self, command, *, state=None):
        nonlocal saw_go
        if command.startswith("go "):
            assert "24 search threads across 3 concurrent games" in caplog.text
            assert "16 slots on instance 'local'" in caplog.text
            saw_go = True
        return await original_send(self, command, state=state)

    monkeypatch.setattr(AsyncUsiEngine, "_send_command", send)
    run_dir = tmp_path / "run"
    main(["run", "tournament", str(config_path), "--run-dir", str(run_dir), "--no-resume"])

    assert saw_go
    assert caplog.text.count("24 search threads across 3 concurrent games") == 1
    status = json.loads((run_dir / "completion_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "clean"
    assert status["completed"] == 4
    with closing(sqlite3.connect(run_dir / "game.db")) as db:
        assert db.execute("SELECT COUNT(*) FROM game").fetchone() == (4,)
