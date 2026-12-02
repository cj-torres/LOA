import fcntl
import json
import os
from pathlib import Path
import subprocess
from uuid import UUID

import pytest


REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "state-recorder" if (REPO / "state-recorder/Cargo.toml").is_file() else REPO


@pytest.fixture(scope="module")
def recorder(tmp_path_factory):
    target = tmp_path_factory.mktemp("recorder-build")
    subprocess.run(
        ["cargo", "build", "--locked", "--manifest-path", SOURCE / "Cargo.toml", "--target-dir", target],
        check=True,
    )
    return target / "debug/loa-state-recorder"


def run_recorder(recorder, directory, *arguments):
    return subprocess.run(
        [recorder, "--output", directory, *arguments],
        env={**os.environ, "XDG_CONFIG_HOME": str(directory / "test-config")},
        text=True, capture_output=True, timeout=10,
    )


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_restarted_cli_preserves_device_and_keeps_separate_sequences(tmp_path, recorder):
    output = tmp_path / "recordings"
    first = run_recorder(recorder, output, "--count", "2", "--interval", "0.01")
    assert first.returncode == 0, first.stderr
    first_path, = output.glob("state-*.jsonl")
    original = first_path.read_bytes()
    header, a, b = rows(first_path)
    assert header["type"] == "header" and header["schema_version"] == 1
    assert header["interval_ns"] == 10_000_000
    assert (a["sequence"], b["sequence"]) == (0, 1)
    assert b["boottime_ns"] > a["boottime_ns"]
    assert b["metrics"]["memory_total_bytes"] > 0

    restart = run_recorder(recorder, output, "--count", "1")
    assert restart.returncode == 0, restart.stderr
    second_path, = set(output.glob("state-*.jsonl")) - {first_path}
    next_header, sample = rows(second_path)
    assert UUID(next_header["device_id"]) == UUID(header["device_id"])
    assert next_header["run_id"] != header["run_id"]
    assert sample["sequence"] == 0
    assert first_path.read_bytes() == original
    for path in [output, output / ".device-id", first_path, second_path]:
        assert path.stat().st_mode & 0o077 == 0


def test_concurrent_writer_is_rejected(tmp_path, recorder):
    with (tmp_path / ".device-id").open("a+") as identity:
        fcntl.flock(identity, fcntl.LOCK_EX)
        result = run_recorder(recorder, tmp_path, "--count", "1")
        assert result.returncode != 0
        assert "another recorder" in result.stderr
        assert list(tmp_path.glob("state-*.jsonl")) == []


def test_full_output_stops_without_overwriting_recordings(tmp_path, recorder):
    existing = tmp_path / "state-prior.jsonl"
    with existing.open("wb") as stream:
        stream.truncate(1024 * 1024)
    result = run_recorder(recorder, tmp_path, "--max-mib", "1", "--count", "1")
    assert result.returncode == 0, result.stderr
    assert "limit" in result.stderr.lower()
    assert list(tmp_path.glob("state-*.jsonl")) == [existing]
    assert existing.stat().st_size == 1024 * 1024


def test_config_controls_location_limit_and_cli_overrides(tmp_path, recorder):
    output = tmp_path / "saved observations"
    config = tmp_path / "recorder.json"
    config.write_text(json.dumps({"output_directory": str(output), "max_mib": 1}))
    cmd = [recorder, "--config", config, "--count", "1"]
    subprocess.run(cmd, check=True)
    first, = output.glob("state-*.jsonl")
    with (output / "state-filler.jsonl").open("wb") as filler:
        filler.truncate(1024 * 1024 - first.stat().st_size)
    result = subprocess.run(cmd, check=True, text=True, capture_output=True)
    assert "limit" in result.stderr.lower()
    assert len(list(output.glob("*.jsonl"))) == 2
    override = tmp_path / "alternate"
    subprocess.run([*cmd, "--output", override], check=True)
    assert len(list(override.glob("state-*.jsonl"))) == 1


def test_bad_settings_fail_before_recording(tmp_path, recorder):
    out = tmp_path / "data"
    config = tmp_path / "bad.json"
    config.write_text(json.dumps({"output_directory": str(out), "max_mib": 0}))
    result = subprocess.run([recorder, "--config", config, "--count", "1"], text=True, capture_output=True)
    assert result.returncode != 0
    assert "max_mib" in result.stderr
    assert not out.exists()
