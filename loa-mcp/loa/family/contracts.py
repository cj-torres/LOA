"""Concrete action inputs and discoverable examples layered on the family contract."""

import copy


def obj(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


S = {"type": "string"}
B = {"type": "boolean"}
N = {"type": "number"}
I = {"type": "integer"}
FILE = obj({"location": S, "path": S}, ["location", "path"])
SOURCE = obj(
    {
        "provider": {"enum": ["local", "huggingface"]},
        "repository": S,
        "revision": S,
        "root": FILE,
        "origin": obj({"reference": S, "revision": S}, ["reference", "revision"]),
    },
    ["provider"],
)
FILTERS = obj(
    {
        "min_bytes": {"type": "integer", "minimum": 0},
        "max_bytes": {"type": "integer", "minimum": 0},
        "modified_after": S,
        "modified_before": S,
        "type": {"enum": ["file", "directory"]},
        "include_generated": B,
    }
)
AUDIO = obj(
    {
        "volume_percent": {"type": "number", "minimum": 0, "maximum": 100},
        "mute": B,
        "default": {"const": True},
        "move_to": S,
    }
)
WINDOW = obj(
    {
        k: {"type": "integer", "minimum": -32768, "maximum": 32768}
        for k in ("x", "y", "width", "height")
    }
)
UNIT = obj(
    {
        "name": S,
        "argv": {"type": "array", "items": S, "minItems": 1},
        "description": S,
        "working_directory": S,
        "restart": {"enum": ["no", "on-failure", "always"]},
    },
    ["name", "argv"],
)
SCHEDULE = obj(
    {
        "device": {"enum": ["auto", "cpu", "gpu", "npu"]},
        "service_class": {"enum": ["interactive", "background"]},
        "cpu_graph_fallback": {"enum": ["allow", "deny"]},
        "expected_runs": {"type": "integer", "minimum": 1},
    }
)

# One syntactically valid example per advertised tool. Discoverable references
# deliberately use placeholders; tools never infer an arbitrary target from them.
EXAMPLES = {
    "semantic": {
        "create_collection": {"collection": "research-notes"},
        "list_collections": {},
        "show_collection": {"collection": "research-notes"},
        "rename_collection": {"collection": "research-notes", "new_name": "lab-notes"},
        "delete_collection": {"collection": "obsolete-notes"},
        "add_item": {
            "collection": "research-notes",
            "item_id": "calibration-2026-11",
            "text": "Calibrate the instrument before collecting new samples.",
            "tags": ["instrument"],
            "metadata": {"kind": "procedure"},
            "idempotency_key": "add-calibration-2026-11",
        },
        "list_items": {"collection": "research-notes", "limit": 10},
        "delete_item": {"collection": "research-notes", "item_id": "obsolete-note"},
        "search": {"collection": "research-notes", "query": "How do I calibrate the instrument?"},
        "ingest_document": {
            "location": "documents", "path": "research/report.pdf", "tags": ["methods"],
            "idempotency_key": "index-report-1",
        },
        "search_passages": {
            "location": "documents", "folder": "research", "source": "directory", "query": "How was the instrument calibrated?", "limit": 5,
        },
        "rebind_collection": {
            "collection": "research-notes",
            "model": "qwen3-0.6b",
            "idempotency_key": "rebind-research-notes-2026-11",
        },
    },
    "web": {
        "fetch": {"url": "https://example.com/", "idempotency_key": "example-fetch-1"},
        "read": {
            "response_id": "returned-response-id",
            "format": "text",
            "limit": 4000,
        },
        "query": {"response_id": "returned-response-id", "mode": "json", "pointer": "/items",
                  "filters": [{"pointer": "/title", "op": "contains", "value": "engineer"}],
                  "case_sensitive": False, "fields": ["/title", "/url"]},
        "save": {"response_id": "returned-response-id",
                 "destination": {"location": "documents", "path": "report.pdf"},
                 "idempotency_key": "save-report-1"},
        "download": {"url": "https://example.com/report.pdf",
                     "destination": {"location": "documents", "path": "report.pdf"},
                     "max_bytes": 67108864, "idempotency_key": "download-report-1"},
        "request_plan": {
            "url": "https://example.com/api/search",
            "method": "POST",
            "body_json": {"query": "public documentation"},
        },
        "request_send": {
            "plan_id": "returned-plan-id",
            "idempotency_key": "example-send-1",
        },
        "history": {},
    },
    "core": {
        "capabilities": {},
        "snapshot": {"areas": ["host", "processes"]},
        "diagnose": {"problem": "slow_machine"},
        "preferences_get": {},
        "preferences_set": {"key": "result_limit", "value": 25},
        "usage": {},
        "help": {"module": "files"},
    },
    "files": {
        "list": {"location": "documents", "path": "."},
        "read": {"location": "documents", "paths": ["notes.txt"]},
        "edit": {
            "location": "documents",
            "path": "notes.txt",
            "edits": [{"old_text": "draft", "new_text": "reviewed"}],
        },
        "create": {
            "location": "documents",
            "path": "notes.txt",
            "kind": "file",
            "content": "Notes\n",
        },
        "transfer": {
            "source": {"location": "documents", "path": "a.bin"},
            "destination": {"location": "documents", "path": "b.bin"},
            "mode": "copy",
            "idempotency_key": "example-copy-1",
        },
        "trash": {
            "targets": [{"location": "documents", "path": "old.txt"}],
            "idempotency_key": "example-trash-1",
        },
        "restore": {"undo_id": "discovered-undo-id"},
        "inspect": {"target": {"location": "documents", "path": "report.pdf"}},
        "extract": {
            "archive": {"location": "documents", "path": "bundle.zip"},
            "members": ["notes.txt"],
            "destination": {"location": "documents", "path": "unpacked"},
            "idempotency_key": "example-extract-1",
        },
        "query": {
            "target": {"location": "documents", "path": "inventory.sqlite"},
            "query": "SELECT name FROM sqlite_master LIMIT 10",
        },
        "stat": {"targets": [{"location": "documents", "path": "notes.txt"}]},
        "history": {},
        "recover": {
            "transaction_id": "discovered-transaction",
            "action": "inspect",
            "idempotency_key": "example-inspect-1",
        },
        "undo": {"undo_id": "discovered-undo-id", "idempotency_key": "example-undo-1"},
        "config_discover": {"location": "documents"},
        "config_get": {"target": {"location": "documents", "path": "settings.jsonc"}},
        "config_set": {
            "target": {"location": "documents", "path": "settings.jsonc"},
            "key": ["theme"],
            "value": "dark",
        },
    },
    "search": {
        "find": {"locations": ["documents"], "mode": "name", "query": "(?i)^readme[.]md$", "regex": True},
        "next": {"query_id": "discovered-query-id", "cursor": "returned-cursor"},
        "cancel": {"query_id": "discovered-query-id"},
        "index_status": {"location": "documents"},
        "index_refresh": {"location": "documents"},
    },
    "apps": {
        "list": {"running": True},
        "describe": {"app_id": "discovered-app-id"},
        "search": {"query": "editor"},
        "package_plan": {
            "action": "install",
            "app_id": "org.example.Editor",
            "source_id": "user:flathub",
        },
        "package_apply": {
            "plan_id": "returned-plan-id",
            "idempotency_key": "example-install-1",
        },
        "launch": {
            "app_id": "discovered-app-id",
            "idempotency_key": "example-launch-1",
        },
        "close": {"instance_id": "discovered-process-id", "mode": "graceful"},
        "config_get": {"app_id": "discovered-app-id"},
        "config_set": {
            "app_id": "discovered-app-id",
            "key": ["theme"],
            "value": "dark",
        },
        "diagnose": {"app_id": "discovered-app-id"},
        "sources": {},
        "source_set": {
            "action": "add",
            "backend": "flatpak",
            "scope": "user",
            "source": {
                "name": "flathub",
                "url": "https://dl.flathub.org/repo/flathub.flatpakrepo",
            },
            "idempotency_key": "example-source-1",
        },
        "startup_set": {
            "app_id": "discovered-app-id",
            "enabled": True,
            "idempotency_key": "example-autostart-1",
        },
    },
    "daemons": {
        "list": {"scope": "user"},
        "inspect": {"daemon": {"scope": "user", "unit": "inferenced-04.service"}},
        "logs": {
            "daemon": {"scope": "user", "unit": "inferenced-04.service"},
            "limit": 20,
        },
        "start": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "idempotency_key": "example-start-1",
        },
        "stop": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "mode": "immediate",
            "interruption_scope": ["example.service"],
            "idempotency_key": "example-stop-1",
        },
        "restart": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "mode": "immediate",
            "interruption_scope": ["example.service"],
            "idempotency_key": "example-restart-1",
        },
        "reload": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "idempotency_key": "example-reload-1",
        },
        "config_get": {"daemon": {"scope": "user", "unit": "example.service"}},
        "config_set": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "key": ["verbosity"],
            "value": "info",
        },
        "startup_set": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "enabled": True,
            "idempotency_key": "example-enable-1",
        },
        "unit_install": {
            "template_id": "simple-user-service",
            "parameters": {
                "name": "example.service",
                "argv": ["/usr/bin/sleep", "60"],
                "restart": "no",
            },
            "idempotency_key": "example-unit-1",
        },
        "maintenance": {
            "daemon": {"scope": "user", "unit": "example.service"},
            "action": "inspect",
        },
    },
    "inference": {
        "status": {},
        "component_catalog": {},
        "component_install": {
            "kind": "model",
            "id": "qwen3.8-27b-q4-k-m",
            "device": "gpu",
            "idempotency_key": "install-qwen-on-gpu-1",
        },
        "models": {"limit": 10},
        "describe": {"model": "minilm-local"},
        "run": {
            "model": "minilm-local",
            "input": {
                "items": [{"parts": [{"type": "text", "text": "A short sentence."}]}]
            },
            "device": "cpu",
            "idempotency_key": "example-infer-1",
        },
        "jobs": {},
        "resident_set": {
            "model": "minilm-local",
            "resident": True,
            "idempotency_key": "example-residency-1",
        },
        "package_plan": {
            "source": {
                "provider": "local",
                "root": {"location": "documents", "path": "model-source"},
                "origin": {"reference": "local-model", "revision": "snapshot-1"},
            },
            "settings": {"task": "scoring"},
            "targets": ["cpu"],
        },
        "package_prepare": {
            "plan_id": "returned-plan-id",
            "idempotency_key": "example-prepare-1",
        },
        "register": {
            "prepared_id": "returned-prepared-id",
            "name": "my-model",
            "expected_binding": None,
            "idempotency_key": "example-register-1",
        },
        "update": {
            "name": "my-model",
            "prepared_id": "returned-prepared-id",
            "expected_binding": {
                "model_id": "current-model-id",
                "package_id": "current-package-id",
                "defaults": {},
            },
            "idempotency_key": "example-update-1",
        },
        "defaults_set": {
            "model": "my-model",
            "values": {"device": "cpu"},
            "expected_binding": {
                "model_id": "current-model-id",
                "package_id": "current-package-id",
                "defaults": {},
            },
        },
        "package_acquire": {
            "plan_id": "returned-plan-id",
            "idempotency_key": "example-acquire-1",
        },
    },
    "storage": {
        "volumes": {},
        "usage": {"target": {"location": "documents", "path": "."}, "depth": 2},
        "health": {"volume_id": "discovered-volume-id"},
        "attach": {
            "volume_id": "discovered-volume-id",
            "mode": "mount",
            "idempotency_key": "example-mount-1",
        },
        "cleanup_plan": {
            "targets": [{"location": "documents", "path": "selected-old-cache"}]
        },
        "cleanup_apply": {
            "plan_id": "returned-plan-id",
            "idempotency_key": "example-cleanup-1",
        },
    },
    "desktop": {
        "snapshot": {},
        "windows": {"limit": 10},
        "window_set": {"window_id": "discovered-window-id", "action": "focus"},
        "audio_get": {},
        "audio_set": {
            "target_id": "discovered-audio-id",
            "changes": {"volume_percent": 35},
        },
        "display_get": {},
        "display_events": {"source": "xorg", "previous": True, "limit": 30},
        "display_apply": {
            "layout": {
                "outputs": [
                    {
                        "id": "discovered-display-id",
                        "enabled": True,
                        "mode": "1920x1080",
                        "rate": 60,
                        "x": 0,
                        "y": 0,
                    }
                ]
            },
            "expected_revision": "returned-revision",
        },
        "display_keep": {"change_id": "returned-display-trial-id"},
        "preferences_get": {"area": "appearance"},
        "preferences_set": {
            "area": "appearance",
            "key": "org.cinnamon.desktop.interface/gtk-theme",
            "value": "Mint-Y-Dark",
        },
        "peripherals": {"kind": "all"},
        "peripheral_action": {
            "device_id": "discovered-device-id",
            "action": "connect",
            "idempotency_key": "example-connect-1",
        },
    },
    "network": {
        "snapshot": {},
        "connections": {},
        "diagnose": {
            "target": "https://example.com",
            "checks": ["dns", "tcp", "tls", "http"],
        },
        "profile_get": {"profile_id": "discovered-profile-id"},
        "profile_set": {
            "profile_id": "discovered-profile-id",
            "changes": {"connection.autoconnect": False},
        },
        "profile_activate": {
            "profile_id": "discovered-profile-id",
            "idempotency_key": "example-activate-1",
        },
    },
}

BACKEND_GROUPS = {
    "semantic": {
        "collections": "named collections in Semantic Engine's registered Qdrant namespace or SQLite index",
        "embeddings": "verified local inferenced model and bound vector space",
        "search": "same-collection cosine similarity with optional tag filtering",
        "documents": "Semantic Engine document index (Qdrant or SQLite), scoped passage search and verified source digests",
        "rebind": "atomic replacement of the collection vector space after re-embedding",
    },
    "wine": {"runners": "native Wine plus discovered Bottles/Lutris runners", "prefixes": "managed current-user prefixes; other managers read-only", "execution": "durable workers and bounded logs; explicit native-code authority", "configuration": "typed launch settings, registry values and DOS drives", "recovery": "verified stopped-prefix clones and recoverable removal"},
    "web": [
        "HTTP/HTTPS with verified TLS and pinned DNS",
        "local inert HTML/text/JSON queries",
        "trusted MCP form elicitation or desktop consent",
    ],
    "core": {
        "host": "procfs",
        "preferences": "private LOA state",
        "diagnose": "independent owner probes",
    },
    "files": {
        "navigation": "ordinary filesystem",
        "edits": "journaled UTF-8",
        "settings": "JSON/JSONC/YAML/TOML/INI",
        "formats": "SQLite/ZIP/TAR and retained 0.3 inspectors",
    },
    "search": {
        "name_metadata": "scoped index candidates checked on disk, then a resumable live scan; regex matches basenames using ripgrep",
        "text": "UTF-8 streaming; regex uses ripgrep",
    },
    "apps": {
        "packages": "user Flatpak with GI transaction ready check",
        "applications": "XDG desktop entries and procfs",
        "settings": "explicit family.json application-to-file bindings",
        "sources": "signature-verified Flatpak descriptors",
    },
    "daemons": {
        "lifecycle": "systemd user manager",
        "logs": "journalctl cursor subscriptions",
        "settings": "explicit family.json unit-to-file bindings",
        "admin": "system unit handoff",
        "self_restart": "handoff when sharing target control group",
    },
    "inference": {
        "execution": "negotiated inference_client API",
        "preparation": "inferenced package_preparation_v1",
        "publication": "atomic registration.commit",
        "acquisition": "explicit local/Hugging Face client",
        "components": "inference-components local catalog and on-demand installer",
        "defaults": "same-package publication using retained prepared handle",
    },
    "storage": {
        "volumes": "lsblk/statvfs",
        "attach": "udisks session authorization",
        "health": "accessible SMART and own-user holders",
        "cleanup": "selected recoverable trash",
    },
    "desktop": {
        "windows_displays": "XRandR/EWMH on X11; visibility dialog and independent rollback",
        "display_history": "bounded current or previous Xorg log or accessible boot journal",
        "audio": "PulseAudio/PipeWire compatibility API",
        "settings": "Cinnamon/GNOME GSettings and MIME defaults",
        "peripherals": "BlueZ/CUPS/SANE",
    },
    "network": {
        "interfaces": "ip/ss independently of manager",
        "profiles": "NetworkManager user profiles",
        "diagnosis": "bounded DNS/TCP/TLS/HTTP at one endpoint",
    },
}


def enrich(catalog):
    from .network import FIELDS
    from .wine_contracts import DEFINITIONS
    examples = {**EXAMPLES, "wine": {k: v[4] for k, v in DEFINITIONS.items()}}

    overrides = {
        "loa_apps_close": {"idempotency_key": {"type": "string", "minLength": 1}},
        "loa_files_config_set": {"idempotency_key": {"type": "string", "minLength": 1}},
        "loa_apps_config_set": {"idempotency_key": {"type": "string", "minLength": 1}},
        "loa_daemons_config_set": {
            "idempotency_key": {"type": "string", "minLength": 1}
        },
        "loa_search_find": {
            "filters": FILTERS,
            "use_index": {
                "type": "boolean", "default": True,
                "description": "In name and metadata modes, return matching candidates from an existing scoped index first. Every candidate is checked live. Continue the scan to discover new or unindexed paths. Set false for direct traversal.",
            },
        },
        "loa_files_trash": {
            "expected_revisions": {"type": "object", "additionalProperties": S}
        },
        "loa_files_query": {
            "parameters": {
                "anyOf": [
                    {
                        "type": "object",
                        "additionalProperties": {
                            "type": ["string", "number", "boolean", "null"]
                        },
                    },
                    {
                        "type": "array",
                        "items": {"type": ["string", "number", "boolean", "null"]},
                    },
                ]
            }
        },
        "loa_apps_source_set": {"source": obj({"name": S, "url": S}, ["name"])},
        "loa_daemons_unit_install": {"parameters": UNIT},
        "loa_desktop_audio_set": {"changes": AUDIO},
        "loa_desktop_window_set": {"values": WINDOW},
        "loa_network_profile_set": {"changes": obj(FIELDS)},
        "loa_inference_package_plan": {
            "source": SOURCE,
            "settings": obj(
                {
                    "task": S,
                    "require_all_targets": B,
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 1000,
                        "maximum": 7200000,
                    },
                }
            ),
            "targets": {"type": "array", "items": {"enum": ["cpu", "gpu", "npu"]}},
        },
        "loa_inference_register": {"defaults": SCHEDULE},
        "loa_inference_defaults_set": {"values": SCHEDULE},
    }
    for name, t in catalog.items():
        owner = t["owner"]
        verb = name[len("loa_" + owner + "_") :]
        t["inputSchema"]["properties"].update(copy.deepcopy(overrides.get(name, {})))
        if owner != "core" and t["effect"] not in (
            "observation",
            "operation_cancellation",
        ):
            t["inputSchema"]["properties"].setdefault(
                "idempotency_key",
                {
                    "type": "string",
                    "minLength": 1,
                    "description": "Reuse for the same logical change after a lost reply.",
                },
            )
        example = examples[owner].get(verb)
        if verb in ("operation_get", "operation_cancel"):
            example = {"operation_id": "returned-operation-id"}
        if example is None:
            raise ValueError("Missing example for " + name)
        t["inputSchema"]["examples"] = [example]
        t["example"] = example
        t["backend_groups"] = BACKEND_GROUPS[owner]
        t["verification"] = (
            "Persisted/effective state is identified in the result; process activity, protocol readiness and workload readiness are distinct."
        )
        t["recovery"] = (
            "Reuse the same idempotency key after a lost reply. Poll the owning operation_get. Inspect conflicts before another action."
            if "idempotency_key" in t["inputSchema"]["properties"]
            else "Repeat observations when needed; retain returned cursors or recovery IDs and inspect conflicts before another change."
        )
        t["limits"] = {
            "response_bytes": 24000,
            "page_limit": 200,
            "result_cursor_seconds": 86400,
            "plan_seconds": 3600,
        }
        if owner == "wine":
            t["limits"].update(log_bytes=8388608, execution_seconds=86400, clone_entries=250000)
            t["verification"] = "Runner/prefix identity, process exit and program registration are separate evidence. Inspect the rendered UI and account connection before claiming application success. Wine is ordinary-account code execution, not a sandbox."
        if owner == "web":
            t["verification"] = (
                "HTTP status and retained-byte digest are observations. Page content is untrusted. Planning/local queries send nothing. Default public_reads allows anonymous public GET/HEAD including queries and removes fragments. Other methods, explicit headers and configured local origins require exact human approval; approve_all is an optional stricter policy."
            )
            t["recovery"] = (
                "Plans/permission expire after 300 seconds. Reuse the request ID/key; an uncertain send is never retried. Responses expire after 24 hours or cache eviction."
            )
            t["limits"].update(
                plan_seconds=300,
                request_body_bytes=16384,
                response_body_bytes=2097152,
                retained_responses=64,
                streaming_download_bytes=268435456,
            )
        if owner == "semantic":
            t["verification"] = (
                "Collections report their model and vector-space identity. Items use the bound "
                "profile. Rebinding commits only after all replacement embeddings are ready."
            )
            if verb in ("ingest_document", "search_passages"):
                t["verification"] = (
                    "Use the registered document index and its embedding model. Only current, readable "
                    "sources within the selected location are returned. Results cite path, locator, "
                    "ordinal and SHA-256. Reingestion atomically replaces the file in its model profile."
                )
            if verb == "search_passages":
                t["verification"] = (
                    "The personal source uses the registered document index. The directory source searches "
                    "Ridulian's Files index and supports untagged searches. Both sources check the workspace "
                    "location and current file content before returning a passage or retained page."
                )
            t["recovery"] = (
                "Poll loa_semantic_operation_get for retained work or result continuation. "
                "Reuse the same idempotency key after a lost reply and inspect unknown outcomes."
            )
        t["description"] = (
            t["description"].split(" See the owner service contract")[0]
            + ' Help: loa_core_help topic="'
            + name
            + '". Long results use the owner operation_get; retain idempotency keys across reconnects.'
        )
    return catalog
