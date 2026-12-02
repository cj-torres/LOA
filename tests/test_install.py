import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys

import pytest


INSTALLER = Path(__file__).resolve().parents[1] / "install.py"


@pytest.mark.skipif(os.geteuid() == 0, reason="LOA installation requires an ordinary user")
def test_install_records_inference_socket_and_preserves_family_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    family = tmp_path / "family.json"
    family.touch(mode=0o600)
    family.write_text(json.dumps({
        "inference": {"socket": "/previous/socket", "job_timeout_ms": 3000},
        "web": {"read_policy": "approve_all"},
    }))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint:
        endpoint.bind("inference.sock")
        result = subprocess.run(
            [INSTALLER, "--python", sys.executable, "--prefix", tmp_path / "installed",
             "--config", tmp_path / "workspace.json", "--state", tmp_path / "state",
             "--root", f"project={project}", "--inference-socket", "inference.sock"],
            capture_output=True, text=True, timeout=45,
        )
    assert result.returncode == 0, result.stderr
    assert json.loads(family.read_text()) == {
        "inference": {"socket": str(tmp_path / "inference.sock"), "job_timeout_ms": 3000},
        "web": {"read_policy": "approve_all"},
    }


@pytest.mark.skipif(os.geteuid() == 0, reason="LOA installation requires an ordinary user")
def test_install_upgrade_and_failed_release_preserve_state(tmp_path):
    prefix = tmp_path / "installed LOA"
    current = prefix / "current"
    config = tmp_path / "config" / "workspace.json"
    state = tmp_path / "state"
    project = tmp_path / "project"
    project.mkdir()
    semantic_config = config.with_name("semantic.ini")
    database = tmp_path / "index" / "passages.sqlite3"
    semantic_command = current / "semantic" / "loa-semantic"
    engine_command = current / "semantic" / "semantic-engine"
    environment = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
    }
    environment.pop("PYTHONPATH", None)
    environment.pop("LOA_SEMANTIC_PYTHON", None)

    def run(*arguments, env=environment):
        return subprocess.run(
            [os.fspath(argument) for argument in arguments],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )

    def checked_output(*arguments, env=environment):
        result = run(*arguments, env=env)
        assert result.returncode == 0, result.stderr
        return result.stdout

    installer = (INSTALLER, "--prefix", prefix, "--config", config, "--state", state)
    first = json.loads(checked_output(
        *installer, "--python", sys.executable, "--root", f"project={project}",
    ))
    assert current.is_symlink()
    first_release = current.resolve(strict=True)
    assert first["config"] == str(config)
    assert first["semantic_command"] == str(semantic_command)
    assert first["semantic_engine_command"] == str(engine_command)
    recorder_script = current / "state-recorder" / "record.py"
    assert first["recorder_script"] == str(recorder_script)
    native_recorder = recorder_script.parent / "loa-state-recorder"
    assert first["recorder_command"] == str(native_recorder)
    assert (recorder_script.parent / "loa-state-recorder.service").is_file()
    checked_output(sys.executable, recorder_script, "--output", tmp_path / "recordings", "--count", "1")
    # Install the staged native executable as a disposable desktop user.
    user_home = tmp_path / "desktop user"
    user_state = tmp_path / 'state with "quotes"'
    desktop_env = {**environment, "HOME": str(user_home), "XDG_STATE_HOME": str(user_state)}
    standalone = (recorder_script.parent / "install.sh", "--no-start")
    checked_output(*standalone, env=desktop_env)
    settings = Path(desktop_env["XDG_CONFIG_HOME"]) / "loa-state-recorder/config.json"
    configured = json.loads(settings.read_text())
    assert configured == {
        "output_directory": str(user_state / "loa-state-recorder"),
        "max_mib": 1024, "interval_seconds": 5,
    }
    configured.update(output_directory=str(tmp_path / "my records"), max_mib=3)
    settings.write_text(json.dumps(configured))
    checked_output(*standalone, env=desktop_env)
    assert json.loads(settings.read_text()) == configured
    checked_output(user_home / ".local/bin/loa-state-recorder", "--count", "1", env=desktop_env)
    assert list((tmp_path / "my records").glob("state-*.jsonl"))
    terminal_command = current / "loa-cli"
    assert first["terminal_command"] == str(terminal_command)
    assert "list" in checked_output(terminal_command, "tools", "--help")
    semantic_tools = checked_output(terminal_command, "tools", "--config", config, "list", "loa_semantic_")
    assert "loa_semantic_create_collection" in semantic_tools.splitlines()
    assert "loa_semantic_rebind_collection" in semantic_tools.splitlines()
    mcp_launcher = Path(first["args"][1])
    assert mcp_launcher.is_relative_to(current)
    assert "usage: loa serve" in checked_output(first["command"], *first["args"], "--help")

    workspace_settings = json.loads(config.read_text())
    assert workspace_settings["roots"]["project"]["path"] == str(project)
    assert workspace_settings["state_dir"] == str(state)
    workspace_settings["exclusions"].append("install-test-preserved")
    config.write_text(json.dumps(workspace_settings, indent=4) + "\n")
    original_config = config.read_bytes()
    state_file = state / "install-test-preserved.txt"
    state_file.write_text("existing state")
    registered = json.loads(checked_output(
        semantic_command, "--config", semantic_config, "register-db", database, "--model", "installer-test",
    ))
    assert registered["database"] == str(database)
    original_semantic_config = semantic_config.read_bytes()
    original_database = database.read_bytes()
    assert json.loads(checked_output(engine_command, "--config", semantic_config, "status")) == registered

    upgraded = json.loads(checked_output(*installer, "--python", sys.executable))
    upgraded_release = current.resolve(strict=True)
    assert upgraded_release != first_release
    assert first_release.is_dir()
    assert upgraded["args"] == first["args"]
    assert upgraded["semantic_command"] == first["semantic_command"]
    assert upgraded["terminal_command"] == first["terminal_command"]
    assert json.loads(checked_output(semantic_command, "--config", semantic_config, "status")) == registered

    failing_python = tmp_path / "failing python"
    attempt = tmp_path / "attempted validation"
    failing_python.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(attempt))}\nexit 42\n")
    failing_python.chmod(0o700)

    failed = run(*installer, "--python", failing_python)
    assert attempt.is_file()
    assert failed.returncode != 0
    assert current.resolve(strict=True) == upgraded_release
    assert config.read_bytes() == original_config
    assert state_file.read_text() == "existing state"
    assert semantic_config.read_bytes() == original_semantic_config
    assert database.read_bytes() == original_database
