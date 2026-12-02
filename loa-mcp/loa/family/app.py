"""Selected MCP family composition and reconnectable operation orchestration."""

import asyncio
import base64
import contextlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from jsonschema import Draft202012Validator
from ..workspace_policy import WorkspacePolicy
from ..core import Denied
from . import __version__
from .common import *
from .semantic_documents import result_sources, verify_sources

MODULES = (
    "core",
    "files",
    "search",
    "apps",
    "daemons",
    "inference",
    "storage",
    "desktop",
    "network",
    "web",
    "wine",
    "semantic",
)
ASYNC = {
    "semantic": {"create_collection", "add_item", "search", "rebind_collection",
                 "ingest_document", "search_passages"},
    "wine": {"prefix_create", "prefix_clone", "install_apply", "launch", "utility", "winetricks", "registry_set"},
    "files": {"transfer", "trash", "extract"},
    "search": {"index_refresh"},
    "apps": {"package_plan", "package_apply", "launch", "search"},
    "daemons": {"start", "stop", "restart", "reload", "maintenance"},
    "inference": {
        "run",
        "package_plan",
        "package_prepare",
        "package_acquire",
        "component_install",
        "register",
        "update",
        "resident_set",
        "defaults_set",
    },
    "storage": {"usage", "cleanup_apply"},
    "desktop": {"peripheral_action"},
    "network": {"profile_activate"},
}


class Family:
    def __init__(self, config, modules=None, worker=False):
        if os.geteuid() == 0:
            raise Failure(
                "ordinary_user_required",
                "Run the LOA family as the ordinary user, without sudo.",
                "needs_input",
            )
        self.config_path = Path(config).resolve()
        self.policy = WorkspacePolicy(self.config_path)
        self.modules = set(modules or MODULES)
        if self.modules - set(MODULES):
            raise Failure(
                "module_not_in_scope",
                "Choose an available family module.",
            )
        self.modules.add("core")
        self.source = Path(__file__).resolve().parents[2]
        if "semantic" in self.modules:
            from .semantic import semantic_root

            if semantic_root(self.source) is None:
                if modules:
                    raise Failure(
                        "semantic_unavailable",
                        "Install Semantic Engine in the MCP Python environment or use the full LOA release.",
                        "unavailable",
                    )
                self.modules.remove("semantic")
        self.state = State(self.policy.state / "family")
        self.adapters = {}
        self._workspace = None
        self.operation_id = None
        self.worker = worker
        self.last_progress = 0
        self.preview = None
        self.catalog = {
            t["name"]: t
            for t in json.loads((self.source / "docs/family/tool-catalog.json").read_text())[
                "tools"
            ]
            if t["owner"] in self.modules
        }
        from .contracts import enrich

        self.catalog = enrich(self.catalog)
        from .output_contracts import enrich_outputs

        enrich_outputs(self.catalog)
        self.settings = {}
        sidecar = self.config_path.with_name("family.json")
        if sidecar.exists():
            st = sidecar.stat()
            if st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise Failure(
                    "config_permissions",
                    "family.json must be owned by the current user with mode 0600.",
                )
            self.settings = json.loads(sidecar.read_text())

    @property
    def workspace(self):
        if self._workspace is None:
            from ..workspace_server import Workspace

            self._workspace = Workspace(self.config_path)
        return self._workspace

    def adapter(self, owner):
        if owner not in self.adapters:
            cls = getattr(
                importlib.import_module("." + owner, __package__), owner.capitalize()
            )
            self.adapters[owner] = cls(self)
        return self.adapters[owner]

    def call(self, name, args, inline=False):
        start = time.monotonic()
        owner = "core"
        try:
            self.policy.fresh()
            if name not in self.catalog:
                raise Failure(
                    "tool_not_available",
                    "Tool is not in the selected current modules.",
                    "unavailable",
                )
            spec = self.catalog[name]
            owner = spec["owner"]
            verb = name[len("loa_" + owner + "_") :]
            errors = list(Draft202012Validator(spec["inputSchema"]).iter_errors(args))
            if errors:
                raise Failure("invalid_arguments", errors[0].message)
            if not self.state.durable and spec["effect"] != "observation":
                raise Failure(
                    "recovery_store_unavailable",
                    "Persistent recovery state is unavailable; restore the configured state store before mutations.",
                    "unavailable",
                )
            if "limit" in spec["inputSchema"]["properties"] and "limit" not in args:
                if owner == "semantic" and verb in ("search", "search_passages"):
                    limit = spec["inputSchema"]["properties"]["limit"]["default"]
                elif (owner, verb) in (("web", "read"), ("wine", "logs")):
                    limit = 4000
                else:
                    limit = self.state.get("preferences", {}).get("result_limit", 50)
                args = {**args, "limit": limit}
            if owner == "web" and verb != "save":
                reply = self.adapter("web").call(verb, args)
            elif verb == "operation_get":
                reply = self.operation_get(owner, **args)
            elif verb == "operation_cancel":
                reply = self.operation_cancel(owner, args["operation_id"])
            elif not self.state.durable:
                reply = self.adapter(owner).call(verb, args)
            elif not inline and (
                verb in ASYNC.get(owner, set()) or args.get("idempotency_key")
            ):
                ident, new = self.state.create_operation(owner, name, args)
                if new:
                    if verb in ASYNC.get(owner, set()):
                        proc = subprocess.Popen(
                            [
                                sys.executable,
                                "-I",
                                str(self.source / "deploy/run_family_worker.py"),
                                str(self.config_path),
                                ident,
                            ],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                            env=os.environ.copy(),
                        )
                        # Worker is the sole state owner once claimed; do not replace its updates.
                        for _ in range(4):
                            if self.state.operation(ident)["state"] != "queued":
                                break
                            time.sleep(0.01)
                        wait = args.get("wait_ms", 1000) / 1000
                        end = time.monotonic() + wait
                        while time.monotonic() < end:
                            if self.state.operation(ident)["state"] in TERMINAL:
                                break
                            time.sleep(0.03)
                    else:
                        self.execute_operation(ident)
                reply = self.operation_get(owner, ident)
            else:
                reply = self.adapter(owner).call(verb, args)
        except Failure as e:
            reply = e.reply()
        except Denied as e:
            status = (
                "needs_input"
                if e.code in ("USER_ACTION_REQUIRED", "READ_ONLY_ROOT")
                else ("conflict" if "CONFLICT" in e.code else "failed")
            )
            reply = Failure(e.code, e.hint or e.code, status, e.retry).reply()
        except FileNotFoundError:
            reply = Failure(
                "not_found", "The selected target no longer exists.", "conflict"
            ).reply()
        except PermissionError:
            reply = Failure(
                "permission_denied",
                "The ordinary account lacks access; LOA does not elevate.",
                "needs_input",
            ).reply()
        except Exception as e:
            reply = Failure(
                "operation_failed", redact(str(e))[:1200] or type(e).__name__
            ).reply()
        self.preview = reply.get("data", {}).pop("_image_base64", None)
        try:
            self.state.flush_references()
        except (OSError, sqlite3.Error):
            reply.setdefault("warnings", []).append(
                "Reference persistence failed; rediscover before a consequential action."
            )
        if not self.state.durable:
            reply.setdefault("warnings", []).append(
                "Recovery storage is unavailable. Observation cursors last only for this connection."
            )
        self.state.record(name, reply["status"], time.monotonic() - start)
        return self.bounded(owner, reply)

    def bounded(self, owner, reply):
        if len(canonical(reply).encode()) <= 24000:
            return reply
        ident = "result:" + str(uuid.uuid4())
        raw = canonical(reply["data"])
        chunks = [{"json_text": raw[i : i + 3000]} for i in range(0, len(raw), 3000)]
        sources = result_sources(reply["data"]) if owner == "semantic" else []
        self.state.put(
            ident,
            {
                "owner": owner,
                "data": {
                    "entries": chunks,
                    "encoding": "Concatenate json_text to recover the complete data JSON.",
                },
                "expires": time.time() + 86400,
                **({"document_sources": sources} if sources else {}),
            },
        )
        view = self.paginate(
            owner,
            {
                "entries": chunks,
                "encoding": "Concatenate json_text to recover the complete data JSON.",
            },
            5,
            ident=ident,
        )
        return {**reply, "data": view["data"], "continuation": view.get("continuation")}

    def paginate(self, owner, data, limit=50, ident=None, offset=0):
        if ident is None:
            ident = "result:" + str(uuid.uuid4())
            self.state.put(
                ident, {"owner": owner, "data": data, "expires": time.time() + 86400}
            )
        entries = data.get("entries", [])
        selected = []
        for e in entries[offset : offset + limit]:
            if len(canonical(selected + [e]).encode()) > 18000:
                break
            selected.append(e)
        if not selected and offset < len(entries):
            raw = canonical(entries[offset])
            child = "result:" + str(uuid.uuid4())
            sources = self.state.get(ident).get("document_sources", []) if owner == "semantic" else []
            self.state.put(
                child,
                {
                    "owner": owner,
                    "data": {
                        "entries": [
                            {"json_text": raw[i : i + 3000]}
                            for i in range(0, len(raw), 3000)
                        ],
                        "encoding": "Concatenate json_text for this complete entry.",
                    },
                    "expires": time.time() + 86400,
                    **({"document_sources": sources} if sources else {}),
                },
            )
            selected = [
                {
                    "entry_result_id": child,
                    "encoding": "JSON chunks",
                    "retrieve_with": (
                        "loa_" + owner + "_operation_get"
                        if owner != "core"
                        else "loa_core_help topic=" + child
                    ),
                }
            ]
        end = offset + len(selected)
        cursor = base64.urlsafe_b64encode(
            canonical({"id": ident, "offset": end}).encode()
        ).decode()
        return result(
            {
                **{k: v for k, v in data.items() if k != "entries"},
                "entries": selected,
                "total": len(entries),
                "operation_id": ident,
            },
            continuation=(
                {
                    "owner": owner,
                    "cursor": cursor,
                    "expires_at": timestamp(time.time() + 86400),
                    "semantics": "snapshot",
                }
                if end < len(entries)
                else None
            ),
        )

    def page(self, cursor, limit, owner):
        try:
            where = json.loads(base64.urlsafe_b64decode(cursor))
            stored = self.state.get(where["id"])
        except Exception:
            raise Failure("invalid_cursor", "Cursor cannot be decoded.", "conflict")
        if not stored or stored["owner"] != owner or stored["expires"] < time.time():
            conflict("Result cursor expired or belongs to another module.")
        verify_sources(self.policy, stored.get("document_sources", []))
        return self.paginate(
            owner, stored["data"], limit, ident=where["id"], offset=where["offset"]
        )

    def operation_get(self, owner, operation_id, cursor=None, limit=50):
        if cursor:
            return self.page(cursor, limit, owner)
        if operation_id.startswith("journal:"):
            if owner != "daemons":
                conflict("Operation belongs to daemons.")
            return self.adapter("daemons").follow_get(operation_id, limit)
        if operation_id.startswith("result:"):
            stored = self.state.get(operation_id)
            if (
                not stored
                or stored["owner"] != owner
                or stored["expires"] < time.time()
            ):
                conflict("Result expired or belongs to another module.")
            verify_sources(self.policy, stored.get("document_sources", []))
            return self.paginate(owner, stored["data"], limit, ident=operation_id)
        op = self.state.operation(operation_id, owner)
        if op["state"] not in TERMINAL and (
            (op["pid"] and process_identity(op["pid"]["pid"]) != op["pid"])
            or (op["pid"] is None and time.time() - op["created"] > 10)
        ):
            # Reconcile interrupted daemon restarts by invocation, never replay.
            recovered = None
            if owner in ("daemons", "inference", "apps"):
                recovered = self.adapter(owner).reconcile(op)
            if recovered:
                self.state.update_operation(
                    operation_id,
                    state=(
                        "succeeded"
                        if recovered["status"] == "ok"
                        else (
                            "running"
                            if recovered["status"] == "running"
                            else (
                                "cancelled"
                                if recovered["status"] == "cancelled"
                                else "unknown"
                            )
                        )
                    ),
                    result=recovered,
                )
            else:
                self.state.update_operation(
                    operation_id,
                    state="unknown",
                    result=result(
                        {"remaining_effects": "unknown", "retry_safe": False},
                        "failed",
                        "The worker exited; inspect the target before a new action.",
                        error={
                            "code": "interrupted_unknown",
                            "message": "The outcome requires reconciliation.",
                            "retry_safe": False,
                        },
                    ),
                )
            op = self.state.operation(operation_id, owner)
        handle = {
            "owner": owner,
            "id": op["id"],
            "state": op["state"],
            "lifetime": "persistent",
            "retained_until": None,
            "reconnect_supported": True,
            "retry_safe": False,
        }
        if op["meta"].get("phase"):
            handle["phase"] = op["meta"]["phase"]
        if op["meta"].get("progress"):
            handle["progress"] = op["meta"]["progress"]
        if op["result"]:
            if op["tool"] in ("loa_semantic_search_passages", "loa_semantic_ingest_document"):
                data = op["result"]["data"]
                sources = result_sources(data)
                if data.get("operation_id", "").startswith("result:"):
                    stored = self.state.get(data["operation_id"])
                    if not stored or stored["expires"] < time.time():
                        conflict("The retained document result expired.")
                    sources = stored["document_sources"]
                verify_sources(self.policy, sources)
            return {**op["result"], "operation": handle}
        return result(
            {
                "created_at": timestamp(op["created"]),
                "updated_at": timestamp(op["updated"]),
            },
            "running",
            "Operation continues independently of the MCP connection.",
            operation=handle,
        )

    def operation_cancel(self, owner, ident):
        if ident.startswith("journal:"):
            if owner != "daemons":
                conflict("Operation belongs to daemons.")
            data = self.state.get(ident)
            if not data:
                conflict("Journal subscription expired.")
            data["cancelled"] = True
            self.state.put(ident, data)
            return self.adapter("daemons").follow_get(ident, 1)
        op = self.state.operation(ident, owner)
        if op["state"] in TERMINAL:
            return self.operation_get(owner, ident)
        meta = {**op["meta"], "cancel_requested": True}
        self.state.update_operation(ident, state="cancelling", meta=meta)
        if (
            owner == "inference"
            and op["pid"]
            and process_identity(op["pid"]["pid"]) != op["pid"]
        ):
            return self.operation_get(owner, ident)
        return result(
            {"cancel_requested": True, "effects_may_remain": True},
            "running",
            "Cancellation requested; inspect the final result.",
            operation={
                "owner": owner,
                "id": ident,
                "state": "cancelling",
                "lifetime": "persistent",
                "retained_until": None,
                "reconnect_supported": True,
            },
        )

    def check_cancel(self):
        if self.operation_id and self.state.operation(self.operation_id)["meta"].get(
            "cancel_requested"
        ):
            raise Failure(
                "cancelled",
                "Operation cancelled; completed effects are retained.",
                "cancelled",
            )

    def progress(self, phase, completed=None, total=None, unit="items", **extra):
        if not self.operation_id:
            return
        if time.monotonic() - self.last_progress < 0.1 and not extra:
            return
        self.last_progress = time.monotonic()
        op = self.state.operation(self.operation_id)
        meta = {**op["meta"], **extra, "phase": phase}
        if completed is not None:
            meta["progress"] = {"completed": completed, "total": total, "unit": unit}
        self.state.update_operation(self.operation_id, meta=meta)

    def execute_operation(self, ident):
        op = self.state.operation(ident)
        if not self.state.claim_operation(ident):
            return
        self.operation_id = ident
        token = CANCEL.set(self.check_cancel)
        try:
            try:
                self.check_cancel()
                reply = self.call(op["tool"], op["args"], inline=True)
            except Failure as e:
                reply = e.reply()
            state = {
                "ok": "succeeded",
                "partial": "partial",
                "cancelled": "cancelled",
            }.get(reply["status"], "failed")
            self.state.update_operation(ident, state=state, result=reply)
        finally:
            self.operation_id = None
            CANCEL.reset(token)

    def close(self):
        if self._workspace:
            self._workspace.close()
        self.state.close()


def tool_server(app, compatibility=False, system_proxy=False):
    from mcp.server import Server
    from mcp.types import (
        Tool,
        ToolAnnotations,
        CallToolResult,
        TextContent,
        ImageContent,
    )

    server = Server("loa", version=__version__)
    legacy = []
    if compatibility:
        from ..workspace_server import SCHEMAS, DESCRIPTIONS

        legacy = [
            Tool(name=n, description=DESCRIPTIONS[n], inputSchema=s)
            for n, s in SCHEMAS.items()
        ]
    upstream = []
    if system_proxy:
        from ..server import SCHEMAS as U, DESCRIPTIONS as D

        upstream = [
            Tool(name=n, description=D.get(n, "Legacy " + n), inputSchema=s)
            for n, s in U.items()
        ]

    @server.list_tools()
    async def list_tools():
        return (
            [
                Tool(
                    name=t["name"],
                    description=t["description"],
                    inputSchema=t["inputSchema"],
                    outputSchema=t["outputSchema"],
                    annotations=ToolAnnotations(**t.get("annotations", {})),
                )
                for t in app.catalog.values()
            ]
            + legacy
            + upstream
        )

    @server.call_tool(validate_input=False)
    async def call_tool(name, arguments):
        if name in {t.name for t in upstream}:
            if name.startswith("request_"):
                target = {
                    k: arguments[k]
                    for k in ("unit", "path", "package", "operation_id")
                    if k in arguments
                }
                r = {
                    "ok": False,
                    "error": {
                        "code": "USER_ACTION_REQUIRED",
                        "hint": "Administrative changes are handed to the user; personal LOA does not create broker approval requests.",
                        "retry_safe": False,
                    },
                    "handoff": {
                        "target": target,
                        "intended_effect": arguments.get(
                            "action", name.removeprefix("request_")
                        ),
                        "blocker": "Administrative authority is outside ordinary-user LOA.",
                        "user_action": "Review and perform this exact action through the responsible host control.",
                    },
                }
            else:
                try:
                    from mcp import ClientSession, StdioServerParameters
                    from mcp.client.stdio import stdio_client

                    async with asyncio.timeout(60):
                        async with stdio_client(
                            StdioServerParameters(
                                command="/usr/bin/python3",
                                args=["/opt/loa/deploy/stdio_proxy.py"],
                                env={"PATH": "/usr/bin:/bin"},
                            )
                        ) as (reader, writer):
                            async with ClientSession(reader, writer) as session:
                                await session.initialize()
                                return await session.call_tool(name, arguments)
                except Exception:
                    r = {
                        "ok": False,
                        "error": {
                            "code": "BACKEND_UNAVAILABLE",
                            "hint": "Legacy backend unavailable; family navigation remains usable.",
                        },
                    }
        elif name in {t.name for t in legacy}:
            r = app.workspace.call(name, arguments)
        else:
            r = app.call(name, arguments)
            if (
                name in ("loa_web_fetch", "loa_web_download", "loa_web_request_send")
                and r.get("status") == "needs_input"
                and r.get("data", {}).get("permission_request_id")
            ):
                try:
                    r = await app.adapter("web").consent(
                        r["data"]["permission_request_id"],
                        server.request_context.session,
                    )
                except Failure as error:
                    r = error.reply()
                r = app.bounded("web", r)
        preview = r.get("data", {}).pop("_image_base64", None) or app.preview
        app.preview = None
        content = [TextContent(type="text", text=canonical(r))]
        if preview:
            content.append(
                ImageContent(type="image", data=preview, mimeType="image/jpeg")
            )
        return CallToolResult(
            content=content,
            structuredContent=r,
            isError=r.get("status")
            in ("failed", "conflict", "unavailable", "needs_input")
            or r.get("ok") is False,
        )

    return server


async def serve(config, modules=None, compatibility=False, system_proxy=False):
    from mcp.server import NotificationOptions
    from mcp.server.models import InitializationOptions
    from mcp.server.stdio import stdio_server

    app = Family(config, modules)
    try:
        server = tool_server(app, compatibility, system_proxy)
        async with stdio_server() as (read, write):
            await server.run(
                read,
                write,
                InitializationOptions(
                    server_name="loa",
                    server_version=__version__,
                    capabilities=server.get_capabilities(
                        notification_options=NotificationOptions(),
                        experimental_capabilities={},
                    ),
                ),
            )
    finally:
        app.close()
