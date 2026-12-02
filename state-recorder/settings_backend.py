"""Settings and live status for the recorder's desktop window. No GUI imports."""

import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time


UNIT = "loa-state-recorder.service"


def _config_file():
    config = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config.is_absolute():
        config = Path.home() / ".config"
    return config / "loa-state-recorder/config.json"


def _binary():
    return Path.home() / ".local/bin/loa-state-recorder"


def _run(argv):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"{argv[0]} exited with code {result.returncode}")
    return result.stdout


def load_settings():
    try:
        settings = json.loads(_config_file().read_bytes())
    except FileNotFoundError:
        return json.loads(_run([_binary(), "--print-default-config"]))
    if "interval_seconds" not in settings:
        defaults = json.loads(_run([_binary(), "--print-default-config"]))
        settings["interval_seconds"] = defaults["interval_seconds"]
    return settings


def _unit():
    output = _run(["systemctl", "--user", "show", UNIT,
                   "--property=LoadState,UnitFileState,ActiveState,SubState,MainPID,Result"])
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def _active_output(pid):
    """Read the service's writable recording descriptor and periodic timer."""
    folder = Path("/proc") / str(pid)
    filename = interval = None
    try:
        descriptors = list((folder / "fd").iterdir())
    except OSError:
        return None, None
    for fd in descriptors:
        try:
            target = os.readlink(fd)
            if target == "anon_inode:[timerfd]":
                details = (folder / "fdinfo" / fd.name).read_text()
                match = re.search(r"^it_interval:\s*\((\d+),\s*(\d+)\)", details, re.M)
                if match:
                    interval = int(match[1]) + int(match[2]) / 1e9
            elif int(fd.name) > 2 and target.startswith("/") and Path(target).name != ".device-id":
                if stat.S_ISREG(fd.stat().st_mode):
                    details = (folder / "fdinfo" / fd.name).read_text()
                    flags = re.search(r"^flags:\s*([0-7]+)", details, re.M)
                    if flags and (int(flags[1], 8) & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR):
                        filename = target
        except (OSError, ValueError):
            continue  # A rotation or a service exit can close a descriptor mid-read.
    return filename, interval


def _stored_bytes(settings):
    if settings.get("output_file"):
        return Path(settings["output_file"]).stat().st_size
    total = 0
    with os.scandir(settings["output_directory"]) as entries:
        for entry in entries:
            if entry.name.startswith("state-") and entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                try:
                    total += entry.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    continue
    return total


def status(settings):
    try:
        unit = _unit()
        state = {"active": "Recording", "inactive": "Stopped", "activating": "Starting",
                 "deactivating": "Stopping", "failed": "Failed"}.get(unit.get("ActiveState"), "Unknown")
        if unit.get("LoadState") == "not-found":
            state = "Service unavailable"
        active_file, interval = _active_output(int(unit.get("MainPID", 0)))
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        state, active_file, interval = "Service unavailable", None, None
    try:
        stored = _stored_bytes(settings)
    except FileNotFoundError:
        stored = 0
    except OSError:
        stored = None
    return dict(state=state, active_file=active_file, stored_bytes=stored, active_interval_seconds=interval)


def _temp_file(directory, contents):
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".settings-", delete=False) as temp:
        try:
            temp.write(contents)
            temp.flush()
            os.fsync(temp.fileno())
        except OSError:
            os.unlink(temp.name)
            raise
    return Path(temp.name)


def apply_settings(settings):
    """Validate with the native recorder, commit atomically and apply to its user unit."""
    path = _config_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Serialize GUI saves through the restart and rollback of this configuration.
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        try:
            previous = path.read_bytes()
        except FileNotFoundError:
            previous = None
        temp = _temp_file(path.parent, (json.dumps(settings, indent=2, allow_nan=False) + "\n").encode())
        try:
            _run([_binary(), "--config", temp, "--check-config"])
            try:
                unit = _unit()
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                unit = {}
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
        running = unit.get("ActiveState") in ("active", "activating", "reloading")
        if not running and unit.get("UnitFileState") not in ("enabled", "enabled-runtime"):
            return "Settings saved. They take effect the next time the recorder starts."
        try:
            _run(["systemctl", "--user", "restart", UNIT])
            # Type=simple acknowledges process creation before the output has opened.
            mismatch = False
            for _ in range(20):
                current = _unit()
                if current.get("SubState") == "auto-restart" or current.get("ActiveState") == "failed":
                    raise RuntimeError("The recorder could not start with these settings.")
                if current.get("ActiveState") == "inactive" and current.get("Result") == "success":
                    return "Settings saved. Recording stopped at the storage limit."
                if current.get("ActiveState") == "active":
                    filename, interval = _active_output(int(current["MainPID"]))
                    if filename and interval is not None:
                        output = Path(filename)
                        destination = settings.get("output_file")
                        matches = (output == Path(destination).resolve() if destination else
                                   output.parent == Path(settings["output_directory"]).resolve())
                        if matches and abs(interval - settings["interval_seconds"]) <= 1e-9:
                            return "Settings applied. Recording is active."
                        mismatch = True
                time.sleep(0.1)
            if mismatch:
                raise RuntimeError("The running recorder has a different destination or snapshot interval.")
            return "Settings saved. Waiting for recording status."
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            if previous is None:
                path.unlink()
            else:
                os.replace(_temp_file(path.parent, previous), path)
            try:
                _run(["systemctl", "--user", "restart" if running else "stop", UNIT])
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as recovery:
                raise RuntimeError(f"Previous settings restored. Could not restore the service: {recovery}") from error
            raise RuntimeError(f"Previous settings restored. {error}") from error
    finally:
        os.close(directory_fd)
