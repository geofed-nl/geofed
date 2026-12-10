"""The geofed command (geofed/cli.py): flags become GEOFED_* variables, subcommands reach their modules."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from geofed import __version__, cli

VARS = [var for _, var, _ in cli.SERVE] + ["GEOFED_HOST", "GEOFED_PORT"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # serve writes os.environ. monkeypatch only restores what it touched, so touch every variable
    # (setenv remembers the value from before, or its absence), then start without it
    for var in VARS:
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)


def serve(*argv: str) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def run(app: str, **kw: Any) -> None:
        seen.update(kw, app=app)

    assert cli.serve(list(argv), "geofed serve", run) == 0
    return seen


def test_serve_defaults_to_this_machine() -> None:
    seen = serve()
    assert seen == {"app": "geofed.server:app", "host": "127.0.0.1", "port": 8000, "reload": False, "log_level": "info"}
    assert os.environ["GEOFED_URL"] == "http://127.0.0.1:8000"


def test_flags_set_their_variables() -> None:
    serve("--id", "vught", "--data", "/tmp/d", "--region", "regions/vught.geojson", "--children", "a,b",
          "--index", "sqlite", "--langs", "nl,en", "--port", "8004")
    assert os.environ["GEOFED_NODE_ID"] == "vught"
    assert os.environ["GEOFED_DATA_DIR"] == "/tmp/d"
    assert os.environ["GEOFED_REGION"] == "regions/vught.geojson"
    assert os.environ["GEOFED_CHILDREN"] == "a,b"
    assert os.environ["GEOFED_INDEX"] == "sqlite"
    assert os.environ["GEOFED_LANGS"] == "nl,en"
    assert os.environ["GEOFED_URL"] == "http://127.0.0.1:8004"
    assert "GEOFED_SEEDS" not in os.environ  # a flag not given leaves its variable alone


def test_a_flag_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOFED_NODE_ID", "from-env")
    monkeypatch.setenv("GEOFED_INDEX", "memory")
    serve("--id", "from-flag")
    assert os.environ["GEOFED_NODE_ID"] == "from-flag"
    assert os.environ["GEOFED_INDEX"] == "memory"


def test_url_follows_host_and_port_unless_set(monkeypatch: pytest.MonkeyPatch) -> None:
    serve("--host", "0.0.0.0", "--port", "9000")  # everyone: other nodes on this machine still use 127.0.0.1
    assert os.environ["GEOFED_URL"] == "http://127.0.0.1:9000"
    monkeypatch.delenv("GEOFED_URL")
    serve("--host", "10.0.0.5")
    assert os.environ["GEOFED_URL"] == "http://10.0.0.5:8000"
    monkeypatch.setenv("GEOFED_URL", "https://vught.example.org")
    serve("--host", "0.0.0.0")
    assert os.environ["GEOFED_URL"] == "https://vught.example.org"
    serve("--url", "https://other.example.org")
    assert os.environ["GEOFED_URL"] == "https://other.example.org"


def test_host_and_port_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOFED_HOST", "0.0.0.0")
    monkeypatch.setenv("GEOFED_PORT", "8123")
    seen = serve()
    assert (seen["host"], seen["port"]) == ("0.0.0.0", 8123)


@pytest.mark.parametrize("level,expected", [("DEBUG", "debug"), ("WARN", "warning"), ("fatal", "critical"),
                                            ("15", None)])
def test_log_level_as_uvicorn_knows_it(level: str, expected: str | None) -> None:
    assert serve("--log", level)["log_level"] == expected


def test_serve_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["serve", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: geofed serve")
    for flag, var, _ in cli.SERVE:
        assert flag in out and var in out


def test_usage_version_and_unknown(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == 0
    assert "usage: geofed <command>" in capsys.readouterr().out
    assert cli.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__
    assert cli.main(["nonsense"]) == 2
    assert "no command 'nonsense'" in capsys.readouterr().err


def test_subcommands_reach_their_modules(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["i18n", "build", "--out", str(tmp_path)]) == 0
    assert (tmp_path / "index.nl.html").exists()
    assert capsys.readouterr().out.strip() == str(tmp_path / "index.nl.html")
    for command in ("crawl", "admin"):
        with pytest.raises(SystemExit) as e:
            cli.main([command, "--help"])
        assert e.value.code == 0
        assert capsys.readouterr().out.startswith(f"usage: geofed {command}")


def test_python_dash_m_geofed() -> None:
    out = subprocess.run([sys.executable, "-m", "geofed", "version"], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == __version__
