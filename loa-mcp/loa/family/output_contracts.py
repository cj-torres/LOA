"""Versioned concrete owner result shapes, shared with retained operation results.

Fields supplied by old file inspectors or the negotiated model API are named
explicitly. Model input/output payloads are additionally checked against describe.
"""

import ast
from functools import lru_cache
from pathlib import Path

EXTRA = {
    "semantic": "collection collections item items matches document passages",
    "wine": "initialization_state runner_id prefix_id managed manager values change_schema freshness coverage argv installer kind effects configuration config renderer log_operation_id log_path runner_revision prefix_revision installer_revision signal_sent recovery_id retained_path original_path external_data_removed external_links previous_target readback_exit_code registry_revision effective_on detached_children_may_remain programs_before programs_after reboot_requested shortcut_id wrapper wrapper_revision config_revision removed recovery text offset next_offset offset_unit total_bytes decoding state findings repairs_performed child prefix_path created_path retained_partial",
    "web": "saved verified destination bytes sha256 limitations response response_id request_id plan_id review network_requests approval_required request_may_have_been_sent permission_request_id permission_channel expires_at revision state method url source_url trust complete title extraction_complete decoding_warning text base64 offset next_offset offset_unit total_bytes total_characters entries coverage",
    "core": "version modules locations deferred excluded privileged_operations operation_retention default_transport areas unavailable problem evidence findings next_tool values defaults revision previous value verified undo coverage tool workflow examples",
    "files": "reload scope files created revision source destination verified source_backup_retained undo_id undo skipped reason items restored replayed record legacy_transactions format columns rows truncated read_only target key value value_schema verification_level effective_value_known reset_semantics previous reset status transaction_id diff changes edits root paths conflicts dry_run preview sha256 after before restored_paths failed verification complete path type bytes size pages page text metadata mime preview_available recoverable query_id scan_complete coverage_complete remaining_paths skipped_count recent_skips cursor kind source_ref destination_ref mode state stage hold arguments archive_revision retained_copy resume_required result_id offset next_offset total_entries applied recovered recovery_required missing artifacts encoding line_count start_line end_line next_line media_type width height tables sheets sheets_count line_end line_start content bytes_read detected_type schema_version",
    "search": "query_id matches scan_complete coverage_complete remaining_paths skipped_count recent_skips cursor cancelled workers_running location indexed state observed_at paths files complete backend reason freshness index refreshed_at indexed_at entries_count snapshot_entries",
    "apps": "app_id identity application configuration running installed commit details revision available_sources action source target_commit remove_data runtime_effects verification estimates operations launcher_pid launcher_exit_code instances lifetime requested_lifetime readiness idempotency terminated signal unsaved_work precedence restart_required evidence findings repairs_performed verified user_data_removed recoverable_data_path transaction sources installed_apps_preserved update_effect enabled path launched_now scope reconciled transaction_repeated data_cleanup startup",
    "daemons": "complete daemon properties readiness capabilities reactivation_units before after runtime_action_performed verified manager_result workload_impact verification_level reconciled restarted_again causality replayed cursor truncated follow_semantics cancelled reload_supported restart_required runtime_changed definition revision started enabled recovery_record observed supported automatic_model_changes unit_path definition_revision rollback_limit definition_restored runtime_restarted limits",
    "inference": "endpoint capabilities status visibility lifecycle_tool models next_cursor catalogue_generation registry_revision model_id state task source recipe vector_space_id contract legacy_profile_id registration_state runtime_state io defaults executions name_binding package_id artifact_id semantic_id variants provenance manifest result resolved_binding backend_job_id pin_id expires_at expires_in_seconds ttl_seconds lease receipt released reason other_callers_untouched publication atomic_compare backend_method inventory local_files local_revisions settings targets download_bytes phase preparation_owner publication_automatic daemon_plan source_set_id backend_plan_id assets_ready preparation_started prepared registered reconciled resubmitted backend_job semantic bindings names format_evidence constraints preprocessing created_at prepared_id execution_id device",
    "storage": "volumes observed_at allocated_bytes apparent_bytes paths target largest hardlinks_counted_once shared_extent_accounting previous_observation growth_bytes skipped skipped_count volume smart holders before after mode verified immediate_reclaimed_bytes note items undo_id",
    "desktop": "session audio displays gpu power requested window verification_level server nodes revision change_schema before after verified undo_actions recording_started outputs backend layout_schema change_id trial_active revert_at confirmation observed kept confirmed_by area available key schema name value range writable scope effective_value previous undo value_schema unavailable device accepted receipt printed cancelled_job destination bytes",
    "network": "state devices addresses routes profiles profiles_error meaning profile values revision change_schema credentials scope before after verification_level activation_required undo_values target previous_profiles backend verified checks",
}
COMMON = "changed entries encoding operation_id total plan_id revision created_at updated_at cancel_requested effects_may_remain"
EXTRA["inference"] += " placement catalog installation"
ARRAYS = set(
    "entries modules deferred excluded files created items columns rows changes edits paths conflicts restored_paths failed matches recent_skips models executions variants targets volumes largest holders nodes outputs undo_actions checks profiles previous_profiles".split()
)
BOOLS = set(
    "verified source_backup_retained restored replayed read_only effective_value_known reset dry_run preview complete recoverable scan_complete coverage_complete cancelled indexed terminated repairs_performed user_data_removed installed_apps_preserved enabled launched_now reconciled transaction_repeated runtime_action_performed restarted_again runtime_changed started automatic_model_changes definition_restored runtime_restarted released other_callers_untouched publication_automatic assets_ready preparation_started registered resubmitted hardlinks_counted_once recording_started trial_active kept available writable accepted activation_required cancel_requested effects_may_remain".split()
)
INTS = set(
    "total offset next_offset total_entries line_count bytes size pages page start_line end_line next_line width height remaining_paths skipped_count workers_running launcher_pid launcher_exit_code catalogue_generation registry_revision ttl_seconds download_bytes allocated_bytes apparent_bytes growth_bytes immediate_reclaimed_bytes".split()
)

SEMANTIC_PROFILE = {
    "type": "object",
    "properties": {
        "model_id": {"type": "string", "minLength": 1},
        "vector_space_id": {"type": "string", "minLength": 1},
        "dimension": {"type": "integer", "minimum": 1},
        "distance": {"type": "string"},
    },
    "required": ["model_id", "vector_space_id", "dimension"],
}
SEMANTIC_COLLECTION = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "model": {"type": "string", "minLength": 1},
        "profile": SEMANTIC_PROFILE,
        "collection_id": {"type": "integer", "minimum": 1},
        "revision": {"type": "integer", "minimum": 0},
        "item_count": {"type": "integer", "minimum": 0},
    },
    "required": ["name", "model", "profile", "collection_id", "revision", "item_count"],
    "additionalProperties": False,
}
SEMANTIC_ITEM = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "text": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "metadata": {"type": "object"},
    },
    "required": ["id", "text", "tags", "metadata"],
    "additionalProperties": False,
}
SEMANTIC_MATCH = {
    **SEMANTIC_ITEM,
    "properties": {
        **SEMANTIC_ITEM["properties"],
        "score": {"type": "number", "minimum": -1, "maximum": 1},
        "profile": SEMANTIC_PROFILE,
    },
    "required": [*SEMANTIC_ITEM["required"], "score", "profile"],
}

SEMANTIC_CITATION = {
    "location": {"type": "string"},
    "path": {"type": "string", "description": "Source path relative to the named location, including for a subfolder search."},
    "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
}
SEMANTIC_LOCATOR = {"ordinal": {"type": "integer", "minimum": 0}, "locator": {"type": "string"}}
SEMANTIC_PASSAGE = {
    **SEMANTIC_CITATION, **SEMANTIC_LOCATOR, "text": {"type": "string"},
    "profile": SEMANTIC_PROFILE, "score": SEMANTIC_MATCH["properties"]["score"],
    **{key: {"type": "array", "items": {"type": "string"}} for key in ("tags", "document_tags", "passage_tags")},
}
SEMANTIC_DOCUMENT = {
    **SEMANTIC_CITATION, "model_id": {"type": "string"},
    "passages": {"type": "array", "items": {"type": "object", "properties": SEMANTIC_LOCATOR,
                                             "required": list(SEMANTIC_LOCATOR)}},
}


@lru_cache(maxsize=16)
def declared_names(owner):
    names = set()
    tree = ast.parse((Path(__file__).parent / (owner + ".py")).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            names.update(
                k.value
                for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            )
    return names


def process_area_schema(envelope):
    nonnegative_integer = {"type": "integer", "minimum": 0}
    entry = {
        "pid": {"type": "integer", "minimum": 1},
        "name": {"type": "string", "description": "Kernel process name."},
        "state": {"type": "string", "description": "Linux process state code."},
        "start_time_ticks": {
            **nonnegative_integer,
            "description": "Process start time in clock ticks since boot.",
        },
        "rss_bytes": {
            **nonnegative_integer,
            "description": "Resident memory in bytes at the second scan, including shared pages.",
        },
        "user_cpu_ticks": nonnegative_integer,
        "system_cpu_ticks": nonnegative_integer,
        "cpu_percent": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Interval CPU use, where 100 means one logical CPU. Null when the same process was missing from the first scan or its rate is unknown.",
        },
    }
    data = {
        "schema_version": {"const": 1},
        "boot_id": {"type": "string", "minLength": 1},
        "sample_interval_seconds": {
            "type": "number",
            "exclusiveMinimum": 0,
            "description": "Elapsed monotonic time between scans.",
        },
        "clock_ticks_per_second": {"type": "integer", "minimum": 1},
        "host_cpu_percent": {
            "type": ["number", "null"],
            "minimum": 0,
            "maximum": 100,
            "description": "Percent of aggregate host CPU time spent outside idle and I/O wait, or null when unavailable.",
        },
        "process_scope": {"const": "readable_procfs"},
        "scanned_processes": {
            **nonnegative_integer,
            "description": "Process IDs encountered in the second scan.",
        },
        "observed_processes": {
            **nonnegative_integer,
            "description": "Readable live process records retained from the second scan.",
        },
        "returned_processes": nonnegative_integer,
        "unreadable_processes": {
            **nonnegative_integer,
            "description": "Process records unreadable, vanished, or invalid during the second scan.",
        },
        "truncated": {
            "type": "boolean",
            "description": "Some observed processes are outside the returned rankings.",
        },
        "entries": {
            "type": "array",
            "maxItems": 20,
            "description": "The ten highest interval CPU readings and ten highest RSS readings, with duplicates removed.",
            "items": {
                "type": "object",
                "properties": entry,
                "required": list(entry),
                "additionalProperties": False,
            },
        },
    }
    return {
        "type": "object",
        "properties": {key: envelope["properties"][key] for key in envelope["required"]},
        "required": envelope["required"],
        "if": {"properties": {"status": {"enum": ["ok", "partial"]}}},
        "then": {
            "properties": {
                "data": {
                    "type": "object",
                    "properties": data,
                    "required": list(data),
                    "additionalProperties": False,
                },
            },
        },
    }


def enrich_outputs(catalog):
    for t in catalog.values():
        owner = t["owner"]
        names = set((COMMON + " " + EXTRA[owner]).split())
        if "_config_" in t["name"] and owner in ("apps", "daemons"):
            names.update(EXTRA["files"].split())
        # Named result fields assembled with dictionary literals in this owner's
        # implementation are included in this version's schema. This does not
        # permit arbitrary backend keys at the result root.
        if owner != "semantic":
            names.update(declared_names(owner))
        fields = {k: {} for k in sorted(names)}
        for k in names & ARRAYS:
            fields[k] = {"type": "array"}
        for k in names & BOOLS:
            fields[k] = {"type": "boolean"}
        for k in names & INTS:
            fields[k] = {"type": ["integer", "null"]}
        if owner == "web":
            fields.update(saved={"type": "boolean"}, sha256={"type": "string", "pattern": "^[0-9a-f]{64}$"},
                          limitations={"type": "array", "items": {"type": "string"}})
        if owner == "wine":
            fields["registry_revision"] = {"type": ["string", "null"]}
        if t["name"] == "loa_desktop_display_events":
            fields.update(source={"enum": ["xorg", "journal"]}, log={"type": "string"},
                          truncated={"type": "boolean"}, coverage={"type": "string"},
                          entries={"type": "array", "items": {"type": "object",
                              "required": ["connector", "state", "observation"],
                              "properties": {"connector": {"type": "string"},
                                  "state": {"enum": ["connected", "disconnected"]},
                                  "observation": {"enum": ["initial", "transition"]}}}})
        if owner == "semantic":
            fields.update(
                collection=SEMANTIC_COLLECTION,
                collections={"type": "array", "items": SEMANTIC_COLLECTION},
                item=SEMANTIC_ITEM,
                items={"type": "array", "items": SEMANTIC_ITEM},
                matches={"type": "array", "items": SEMANTIC_MATCH},
                document={"type": "object", "properties": {**SEMANTIC_DOCUMENT,
                          "document_backend": {"enum": ["sqlite", "qdrant"]}}, "required": list(SEMANTIC_DOCUMENT)},
                passages={"type": "array", "items": {"type": "object",
                    "properties": {**SEMANTIC_PASSAGE, "directory_scope": {
                        "type": "object", "description": "Live directory binding for a Ridulian passage.",
                        "properties": {"folder": {"type": "string"}, "folder_identity": {"type": "string"},
                                       "ancestor_levels": {"type": "integer", "minimum": 0},
                                       "table_identity": {"type": "string"}},
                        "required": ["folder", "folder_identity", "ancestor_levels", "table_identity"]}},
                    "required": list(SEMANTIC_PASSAGE)}},
            )
        # Explicit unions for owner-specific meanings.
        for k in (
            "paths",
            "files",
            "verified",
            "source",
            "target",
            "before",
            "after",
            "state",
            "status",
            "unavailable",
            "receipt",
            "skipped",
            "created",
            "variants",
            "capabilities",
            "defaults",
            "changes",
            "edits",
            "conflicts",
        ):
            if k in fields:
                fields[k] = {}
        schema = t["outputSchema"]
        if owner == "search":
            fields["index"] = {
                "type": "object",
                "description": "Index generations used to find candidates, keyed by requested location. Coverage is established by the live traversal.",
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "generation": {"type": "string"},
                        "observed_at": {"type": "string", "format": "date-time"},
                        "paths": {"type": "array", "items": {"type": "string"}},
                        "skipped_count": {"type": ["integer", "null"], "minimum": 0},
                    },
                    "required": ["generation", "observed_at", "paths"],
                    "additionalProperties": False,
                },
            }
        if owner == "inference":
            fields["catalog"] = {"type": "object", "description": "The installed inferenced component manager's catalog."}
            fields["installation"] = {"type": "object", "description": "The component manager's install receipt, including registration when requested."}
        if t["name"] == "loa_core_snapshot":
            fields["areas"] = {
                "type": "object",
                "properties": {"processes": process_area_schema(schema)},
            }
        concrete = {
            "type": "object",
            "properties": fields,
            "additionalProperties": False,
            "description": "LOA "
            + owner
            + " result; named backend records preserve their negotiated schemas. operation_get returns this same owner result or a JSON chunk page.",
        }
        schema["properties"]["data"]["description"] = concrete["description"]
        schema["allOf"].append(
            {
                "if": {
                    "properties": {"status": {"enum": ["ok", "partial", "running"]}}
                },
                "then": {"properties": {"data": concrete}},
            }
        )
