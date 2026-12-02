import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from .core import Policy, Denied, canonical
from .family import PROFILES


def main():
    parser = argparse.ArgumentParser(prog="loa")
    parser.add_argument("--policy", default="/etc/loa/policy.json")
    sub = parser.add_subparsers(dest="command", required=True)
    tools = sub.add_parser("tools", help="discover, inspect, or call LOA tools from a terminal")
    tools.add_argument(
        "--config", type=Path,
        default=Path.home() / ".config/loa-workspace/workspace.json",
        help="ordinary-user workspace configuration",
    )
    actions = tools.add_subparsers(dest="tool_action", required=True)
    listing = actions.add_parser("list", help="list available tool names")
    listing.add_argument("prefix", nargs="?", default="", help="filter by tool name prefix")
    actions.add_parser("help", help="show a tool's contract").add_argument("tool")
    call = actions.add_parser("call", help="call a tool once and print its result")
    call.add_argument("tool")
    payload = call.add_mutually_exclusive_group()
    payload.add_argument("arguments", nargs="?", metavar="JSON", help="tool arguments as a JSON object")
    payload.add_argument("--args-file", metavar="PATH", help="read a JSON object from PATH or - for stdin")
    s = sub.add_parser("serve")
    s.add_argument("--control", default="/run/loa/control.sock")
    s.add_argument("--config")
    s.add_argument("--module", action="append")
    s.add_argument(
        "--profile", choices=PROFILES, default="all"
    )
    s.add_argument("--compatibility", action="store_true")
    s.add_argument("--system-proxy", action="store_true")
    s = sub.add_parser("control")
    s.add_argument("--state", default="/var/lib/loa")
    s.add_argument("--socket", default="/run/loa/control.sock")
    s.add_argument("--allowed-uid", type=int, required=True)
    sub.add_parser("validate")
    sub.add_parser("effective-policy")
    s = sub.add_parser("review")
    s.add_argument("operation")
    s.add_argument("--state", default="/var/lib/loa")
    s = sub.add_parser("ingest")
    s.add_argument("--key-file", default="/etc/loa/qdrant-full.key")
    s.add_argument("--collection", default="trusted_documents")
    sub.add_parser("check-vector-mount")
    s = sub.add_parser(
        "workspace-serve", help="Unprivileged scoped workspace MCP; never run with sudo"
    )
    s.add_argument("--config", required=True)
    s.add_argument(
        "--system-proxy",
        action="store_true",
        help="Also expose the existing protected LOA tools through its fixed local proxy",
    )
    args = parser.parse_args()
    try:
        if args.command == "tools":
            from .terminal import run

            raise SystemExit(run(args))
        if args.command == "serve" and args.config:
            from .family.app import serve as family_serve

            modules = args.module or PROFILES[args.profile]
            asyncio.run(
                family_serve(
                    args.config, modules, args.compatibility, args.system_proxy
                )
            )
            return
        if args.command == "workspace-serve":
            from .workspace_server import serve as workspace_serve

            asyncio.run(workspace_serve(args.config, args.system_proxy))
            return
        p = Policy(args.policy)
        if args.command == "serve":
            from .server import serve

            asyncio.run(serve(p, args.control))
        elif args.command == "control":
            from .ipc import serve_control

            serve_control(p, args.state, args.socket, args.allowed_uid)
        elif args.command == "validate":
            print(canonical({"valid": True, "hash": p.hash}))
        elif args.command == "effective-policy":
            print(json.dumps(p.data, indent=2))
        elif args.command == "check-vector-mount":
            from .vector import check_mount

            check_mount(p.data["vector"])
        elif args.command == "review":
            if os.geteuid() != 0 or not sys.stdin.isatty() or not sys.stdout.isatty():
                raise Denied("OPERATOR_TTY_REQUIRED")
            from .broker import Broker

            broker = Broker(p, args.state)
            row = broker.db.execute(
                "SELECT * FROM operations WHERE id=?", (args.operation,)
            ).fetchone()
            if not row:
                raise Denied("OPERATION_NOT_FOUND")
            print(json.dumps(json.loads(row["plan"]), indent=2, ensure_ascii=True))
            print("Plan hash:", row["hash"], "State:", row["state"])
            decision = input(
                'Type "Approve once ' + row["hash"] + '", "Deny", or "Cancel request": '
            )
            if decision == "Approve once " + row["hash"]:
                if row["state"] == "PENDING_APPROVAL":
                    broker.approve(args.operation, row["hash"], "root-tty")
                elif row["state"] != "APPROVED":
                    raise Denied("NOT_PENDING")
                print(json.dumps(broker.execute(args.operation), indent=2))
            elif decision in ("Deny", "Cancel request"):
                if row["state"] not in ("PENDING_APPROVAL", "APPROVED"):
                    raise Denied("NOT_PENDING")
                broker.transition(
                    args.operation,
                    "DENIED" if decision == "Deny" else "CANCELLED",
                    {"operator": "root-tty"},
                )
            else:
                raise Denied("NO_APPROVAL")
        elif args.command == "ingest":
            import pwd

            if (
                os.geteuid() != 0
                and pwd.getpwuid(os.geteuid()).pw_name != "loa-indexer"
            ):
                raise Denied("OPERATOR_REQUIRED")
            from .vector import ingest

            print(canonical(ingest(p, args.key_file, args.collection)))
    except Denied as e:
        print(canonical({"error": e.code, "hint": e.hint}), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
