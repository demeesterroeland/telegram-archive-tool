"""Render the systemd units into a temp dir; never touches the real user units."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo(tmp_path):
    """A copy of the installer in a repo with a fake venv and a space in its path."""
    repo = tmp_path / "my repo"
    for name in ("scripts", "systemd"):
        shutil.copytree(ROOT / name, repo / name)
    (repo / "venv" / "bin").mkdir(parents=True)
    (repo / "venv" / "bin" / "python").symlink_to("/usr/bin/python3")
    (repo / "social-archive.py").touch()
    (tmp_path / "sync 100%.toml").touch()
    return repo


def render(repo, tmp_path, *args):
    # A throwaway HOME and a failing systemctl, in case --dest is ever ignored.
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    (stubs / "systemctl").write_text("#!/bin/sh\nexit 99\n")
    (stubs / "systemctl").chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path / "home"),
           "PATH": f"{stubs}:{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(repo / "scripts" / "install-sync-timer.sh"),
         "--dest", str(tmp_path / "units"), *args],
        cwd=tmp_path, env=env, capture_output=True, text=True)


def test_renders_units_with_absolute_paths(repo, tmp_path):
    result = render(repo, tmp_path, "sync 100%.toml")

    assert result.returncode == 0, result.stderr
    service = (tmp_path / "units" / "chat-archive-sync.service").read_text()
    assert f"WorkingDirectory={repo}\n" in service
    assert (f'ExecStart="{repo}/venv/bin/python" "{repo}/social-archive.py" '
            f'sync --config "{tmp_path}/sync 100%%.toml"\n') in service
    assert (tmp_path / "units" / "chat-archive-sync.timer").exists()
    assert not (tmp_path / "home").exists()


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="needs systemd")
def test_rendered_units_pass_systemd_verify(repo, tmp_path):
    render(repo, tmp_path, "sync 100%.toml")

    result = subprocess.run(
        ["systemd-analyze", "--user", "verify",
         str(tmp_path / "units" / "chat-archive-sync.service"),
         str(tmp_path / "units" / "chat-archive-sync.timer")],
        capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "chat-archive-sync" not in result.stderr


@pytest.mark.parametrize("missing", ["config", "python"])
def test_fails_clearly_when_something_is_missing(repo, tmp_path, missing):
    config = "sync 100%.toml"
    if missing == "config":
        config = "nope.toml"
    else:
        (repo / "venv" / "bin" / "python").unlink()

    result = render(repo, tmp_path, config)

    assert result.returncode == 1
    assert "not found" in result.stderr
    assert not (tmp_path / "units").exists()
