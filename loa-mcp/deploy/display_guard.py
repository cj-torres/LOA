"""Independent display rollback; only a real on-screen confirmation keeps a trial."""

import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from loa.family.common import State, run, process_identity
from loa.workspace_policy import WorkspacePolicy


def guard(config, ident):
    policy = WorkspacePolicy(config)
    state = State(policy.state / "family")
    key = "display:" + ident
    dialog = None
    try:
        record = state.get(key)
        record.update(guard_ready=True, guard=process_identity(os.getpid()))
        state.put(key, record)
        while record["state"] == "prepared" and time.time() < record["expires"]:
            time.sleep(0.05)
            record = state.get(key)
        remaining = max(1, int(record["expires"] - time.time()))
        if record["state"] == "trial":
            try:
                dialog = subprocess.Popen(
                    [
                        "zenity",
                        "--question",
                        "--title=LOA display trial",
                        "--text=Is this display layout visible and usable? Keep it?",
                        "--timeout=" + str(remaining),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                pass
        while time.time() < record["expires"]:
            latest = state.get(key)
            if latest["state"] not in ("prepared", "trial"):
                return
            if dialog is not None and dialog.poll() == 0:
                state.put(key, {**latest, "state": "kept", "dialog_confirmation": True})
                return
            if dialog is not None and dialog.poll() is not None:
                break
            time.sleep(0.1)
        latest = state.get(key)
        out = run(latest["revert_argv"], timeout=5, check=False)
        state.put(
            key,
            {
                **latest,
                "state": "reverted" if out["exit_code"] == 0 else "revert_failed",
                "revert_result": out,
            },
        )
    finally:
        if dialog and dialog.poll() is None:
            dialog.terminate()
        state.close()


if __name__ == "__main__":
    guard(sys.argv[1], sys.argv[2])
