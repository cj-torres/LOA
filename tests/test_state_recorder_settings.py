"""Exercise desktop settings against a real recorder and an isolated user service."""

import fcntl
import importlib.util
import json
import subprocess
import time

import pytest

from test_state_recorder import SOURCE, recorder, rows


spec = importlib.util.spec_from_file_location("settings_backend", SOURCE / "settings_backend.py")
settings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settings)


class RecorderService:
    """Simulate systemctl while the Rust subprocess owns its real files and timer."""

    def __init__(self, binary):
        self.binary = binary
        self.native_command = settings._run
        self.process = None
        self.restarts = 0
        self.enabled = True
        self.next_arguments = []

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            self.process.wait(timeout=5)
            self.process = None

    def command(self, argv):
        if argv[0] != "systemctl":
            return self.native_command(argv)
        assert argv[1] == "--user" and argv[3] == settings.UNIT
        if argv[2] == "stop":
            self.stop()
            return ""
        if argv[2] == "restart":
            self.stop()
            self.restarts += 1
            self.process = subprocess.Popen([self.binary, *self.next_arguments], stderr=subprocess.DEVNULL)
            self.next_arguments = []
            return ""
        assert argv[2] == "show"
        code = self.process.poll() if self.process else 0
        state = "active" if code is None else "failed" if code else "inactive"
        substate = {"active": "running", "failed": "failed", "inactive": "dead"}[state]
        return (
            f"LoadState=loaded\nUnitFileState={'enabled' if self.enabled else 'disabled'}\n"
            f"ActiveState={state}\nSubState={substate}\n"
            f"MainPID={self.process.pid if state == 'active' else 0}\n"
            f"Result={'exit-code' if code else 'success'}\n"
        )


@pytest.fixture
def service(recorder, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / ".local/state"))
    binary = tmp_path / ".local/bin/loa-state-recorder"
    binary.parent.mkdir(parents=True)
    binary.symlink_to(recorder)
    fake = RecorderService(binary)
    monkeypatch.setattr(settings, "_run", fake.command)
    try:
        yield fake
    finally:
        fake.stop()


def test_switch_from_legacy_directory_to_selected_file(tmp_path, service):
    old_dir = tmp_path / "old segments"
    config = tmp_path / ".config/loa-state-recorder/config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"output_directory": str(old_dir), "max_mib": 3}))
    legacy = settings.load_settings()
    assert legacy["interval_seconds"] == 5
    settings.apply_settings(legacy)
    segment, = old_dir.glob("state-*.jsonl")
    assert settings.status(legacy) == dict(
        state="Recording", active_file=str(segment), active_interval_seconds=5,
        stored_bytes=segment.stat().st_size,
    )
    original = segment.read_bytes()

    chosen = tmp_path / "data files" / "session.jsonl"
    updated = dict(legacy, output_file=str(chosen), interval_seconds=12.5, max_mib=4)
    settings.apply_settings(updated)
    assert settings.load_settings() == updated
    assert settings.status(updated) == dict(
        state="Recording", active_file=str(chosen), active_interval_seconds=12.5,
        stored_bytes=chosen.stat().st_size,
    )
    header, first = rows(chosen)
    assert header["interval_ns"] == 12_500_000_000
    assert first["sequence"] == 0
    assert segment.read_bytes() == original


def test_rejected_destination_and_failed_restart_preserve_active_settings(tmp_path, service):
    chosen = tmp_path / "active.jsonl"
    original = dict(settings.load_settings(), output_file=str(chosen), interval_seconds=60)
    settings.apply_settings(original)
    config = tmp_path / ".config/loa-state-recorder/config.json"
    previous = config.read_bytes()
    before = chosen.read_bytes()
    notes = tmp_path / "notes.txt"
    notes.write_text("personal notes\n")
    with pytest.raises(RuntimeError):
        settings.apply_settings(dict(original, output_file=str(notes)))
    assert notes.read_text() == "personal notes\n"
    assert config.read_bytes() == previous
    assert service.restarts == 1

    busy = tmp_path / "busy"
    busy.mkdir()
    with (busy / ".device-id").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="Previous settings restored"):
            settings.apply_settings(dict(original, output_file=str(busy / "capture.jsonl")))
    # The rollback starts a fresh run in the original file.
    assert service.restarts == 3
    assert config.read_bytes() == previous
    assert not (busy / "capture.jsonl").exists()
    deadline = time.monotonic() + 5
    while chosen.stat().st_size == len(before) and time.monotonic() < deadline:
        time.sleep(0.01)
    recovered = chosen.read_bytes()
    assert recovered.startswith(before)
    assert len(recovered) > len(before)
    assert settings.status(original)["active_file"] == str(chosen)


def test_full_recording_is_preserved_and_reported_stopped(tmp_path, service):
    chosen = tmp_path / "capped.jsonl"
    command = [service.binary, "--output-file", chosen, "--max-mib", "1", "--interval", "0.0001"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=True)
    assert "limit reached" in result.stderr
    original = chosen.read_bytes()
    options = dict(settings.load_settings(), output_file=str(chosen), max_mib=1)
    message = settings.apply_settings(options)
    assert "limit" in message.lower()
    assert chosen.read_bytes() == original
    assert settings.status(options) == dict(
        state="Stopped", active_file=None, active_interval_seconds=None, stored_bytes=len(original),
    )


@pytest.mark.parametrize("mismatch", ["location", "cadence"])
def test_restart_checks_running_file_and_timer_before_claiming_success(tmp_path, service, mismatch):
    original = dict(settings.load_settings(), output_file=str(tmp_path / "initial.jsonl"), interval_seconds=60)
    if mismatch == "location":
        settings.apply_settings(original)
    options = dict(original, output_file=str(tmp_path / "requested.jsonl"))
    # Simulate a service command-line override that takes precedence over saved settings.
    service.next_arguments = (["--output-file", tmp_path / "actual.jsonl"] if mismatch == "location"
                              else ["--interval", "30"])
    with pytest.raises(RuntimeError, match="Previous settings restored"):
        settings.apply_settings(options)
    if mismatch == "location":
        assert settings.load_settings() == original
        assert service.restarts == 3
    else:
        assert not (tmp_path / ".config/loa-state-recorder/config.json").exists()
        assert service.process is None


def test_save_for_disabled_service_does_not_start_recording(tmp_path, service):
    service.enabled = False
    output = tmp_path / "next capture" / "saved.jsonl"
    options = dict(settings.load_settings(), output_file=str(output), max_mib=7, interval_seconds=2)
    settings.apply_settings(options)
    assert settings.load_settings() == options
    assert service.restarts == 0
    assert not output.parent.exists()
