"""Typed user Flatpak transaction with commit validation at the ready signal."""

import json
import sys
import gi

gi.require_version("Flatpak", "1.0")
from gi.repository import Flatpak, Gio, GLib


def main():
    data = json.load(sys.stdin)
    installation = Flatpak.Installation.new_user(None)
    transaction = Flatpak.Transaction.new_for_installation(installation, None)
    transaction.set_no_interaction(True)
    action = data["action"]
    ref = data["ref"]
    seen = []
    mismatch = []
    if action in ("install", "repair"):
        if action == "repair":
            transaction.set_reinstall(True)
        transaction.add_install(data["remote"], ref, None)
    elif action == "update":
        transaction.add_update(ref, None, data["commit"])
    elif action == "remove":
        transaction.add_uninstall(ref)
    else:
        raise ValueError("Unsupported transaction action")

    def ready(tx):
        for op in tx.get_operations():
            seen.append(
                {
                    "ref": op.get_ref(),
                    "remote": op.get_remote(),
                    "commit": op.get_commit(),
                    "operation": op.get_operation_type().value_nick,
                    "download_bytes": op.get_download_size(),
                    "installed_bytes": op.get_installed_size(),
                }
            )
        if data.get("preview"):
            return False

        def pins(items):
            return sorted(
                (x["ref"], x["remote"], x["commit"], x["operation"]) for x in items
            )

        if pins(seen) != pins(data["operations"]):
            mismatch.append(True)
            return False
        return True

    transaction.connect("ready", ready)
    error = None
    success = False
    try:
        success = transaction.run(None)
    except GLib.Error as exc:
        if not (seen and (data.get("preview") or mismatch)):
            error = str(exc)
    print(
        json.dumps(
            {
                "operations": seen,
                "success": bool(success),
                "preview": bool(data.get("preview")),
                "conflict": bool(mismatch),
                "error": error,
            }
        )
    )


if __name__ == "__main__":
    main()
