"""Exercise the same single-file installer a GitHub release user downloads."""

import json
import os
from pathlib import Path
import platform
import subprocess

import pytest


REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "state-recorder" if (REPO / "state-recorder/package-release.sh").is_file() else REPO


@pytest.fixture(scope="module")
def installer(tmp_path_factory):
    release = tmp_path_factory.mktemp("recorder-release")
    subprocess.run([SOURCE / "package-release.sh", release], check=True)
    asset = release / f"loa-state-recorder-linux-{platform.machine()}.run"
    subprocess.run(["sha256sum", "-c", asset.name + ".sha256"], cwd=release, check=True)
    return asset


@pytest.fixture
def install_env(tmp_path):
    home = tmp_path / "new user"
    home.mkdir()
    scratch = tmp_path / "extract here"
    scratch.mkdir()
    return {
        **os.environ,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={tmp_path}/unused-bus",
        "XDG_RUNTIME_DIR": str(tmp_path),
        "TMPDIR": str(scratch),
    }


@pytest.mark.skipif(os.geteuid() == 0, reason="the recorder installs for an ordinary user")
def test_download_installs_in_one_command_and_preserves_settings(installer, install_env, tmp_path):
    home = Path(install_env["HOME"])
    help_text = subprocess.check_output(["sh", installer, "--help"], cwd=tmp_path, env=install_env)
    assert b"--no-start" in help_text
    assert not list(home.iterdir())

    command = ["sh", installer, "--no-start"]
    subprocess.run(command, cwd=tmp_path, env=install_env, check=True)
    config = home / ".config/loa-state-recorder/config.json"
    settings = json.loads(config.read_bytes())
    output = tmp_path / "custom recordings"
    settings.update(max_mib=7, output_directory=str(output))
    config.write_text(json.dumps(settings))
    before = config.read_bytes()
    subprocess.run(command, cwd=tmp_path, env=install_env, check=True)
    assert config.read_bytes() == before
    assert not list(Path(install_env["TMPDIR"]).iterdir())

    binary = home / ".local/bin/loa-state-recorder"
    subprocess.run([binary, "--count", "1"], cwd=tmp_path, env=install_env, check=True, timeout=10)
    recording, = output.glob("state-*.jsonl")
    header, sample = [json.loads(line) for line in recording.read_bytes().splitlines()]
    assert header["schema_version"] == 1 and sample["type"] == "sample"


def test_incomplete_download_leaves_home_untouched(installer, install_env, tmp_path):
    partial = tmp_path / "partial-download.run"
    partial.write_bytes(installer.read_bytes()[:-1024])
    result = subprocess.run(
        ["sh", partial, "--no-start"], cwd=tmp_path, env=install_env, capture_output=True,
    )
    assert result.returncode != 0
    assert not list(Path(install_env["HOME"]).iterdir())
    assert not list(Path(install_env["TMPDIR"]).iterdir())


@pytest.mark.skipif(os.geteuid() == 0, reason="the recorder installs for an ordinary user")
def test_default_install_enables_and_starts_the_user_service(installer, install_env, tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    systemctl = fake_bin / "systemctl"
    systemctl.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$LOA_TEST_SYSTEMCTL_LOG\"\n")
    systemctl.chmod(0o755)
    log = tmp_path / "systemctl.log"
    env = {**install_env, "PATH": f"{fake_bin}:{install_env['PATH']}", "LOA_TEST_SYSTEMCTL_LOG": str(log)}
    subprocess.run(["sh", installer], cwd=tmp_path, env=env, check=True)
    assert log.read_text().splitlines() == [
        "--user daemon-reload",
        "--user enable loa-state-recorder.service",
        "--user restart loa-state-recorder.service",
    ]
    unit = Path(env["XDG_CONFIG_HOME"]) / "systemd/user/loa-state-recorder.service"
    assert "ExecStart=%h/.local/bin/loa-state-recorder" in unit.read_text()
