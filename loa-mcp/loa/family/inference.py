"""Negotiated inferenced execution and durable, explicitly initiated package workflows."""

import base64
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import time
from ..inference import map_media_parts, media_schema
from .common import *


MEDIA_FILE = {
    "type": "object",
    "properties": {"location": {"type": "string"}, "path": {"type": "string"}},
    "required": ["location", "path"],
    "additionalProperties": False,
}


def backend_failure(code, message, retryable=False):
    if any(marker in code for marker in ("CHANGED", "CONFLICT", "MISMATCH", "STALE")):
        status = "conflict"
    elif code in ("NEEDS_INPUT", "NEEDS_ASSETS", "UNAUTHORIZED"):
        status = "needs_input"
    else:
        status = "unavailable"
    return Failure(code, message, status, retryable)


class Inference:
    def __init__(self, app):
        self.app = app
        self.state = app.state

    def api(self, control=False):
        from inference_client import API

        return API(
            self.app.settings.get("inference", {}).get("socket"),
            control=control,
            timeout=2,
        )

    def call(self, verb, a):
        if verb in ("component_catalog", "component_install"):
            return self.component(verb, a)

        from inference_client import Fault

        try:
            if verb == "package_plan":
                return self.plan(a)
            if verb in ("package_acquire", "package_prepare"):
                return self.prepare(a, verb == "package_prepare")
            with self.api(
                control=verb in ("register", "update", "defaults_set")
            ) as api:
                if verb == "status":
                    return result(
                        {
                            "endpoint": api.path,
                            "capabilities": sorted(api.capabilities),
                            "status": api.call("status", timeout_ms=2000),
                            "visibility": "current caller; active_jobs is not a global drain fence",
                            "lifecycle_tool": "loa_daemons_inspect",
                        }
                    )
                if verb == "models":
                    return result(
                        api.call(
                            "models.list",
                            {
                                "limit": min(a.get("limit", 50), 100),
                                **({"cursor": a["cursor"]} if a.get("cursor") else {}),
                            },
                            timeout_ms=2000,
                        )
                    )
                if verb == "jobs":
                    if a.get("cursor"):
                        return self.app.page(
                            a["cursor"], a.get("limit", 50), "inference"
                        )
                    data = api.call("job.list", timeout_ms=2000)
                    return self.app.paginate(
                        "inference",
                        {"entries": data["jobs"], "visibility": "caller-owned"},
                        a.get("limit", 50),
                    )
                if verb == "describe":
                    data = api.call(
                        "models.describe", {"model": a["model"]}, timeout_ms=2000
                    )
                    data = copy.deepcopy(data)
                    if data.get("io"):
                        data["io"]["input_schema"] = media_schema(
                            data["io"]["input_schema"], MEDIA_FILE
                        )
                    return result(data)
                if verb == "run":
                    return self.execute(api, a)
                if verb == "resident_set":
                    return self.residency(api, a)
                if verb in ("register", "update"):
                    return self.publish(api, a)
                if verb == "defaults_set":
                    # Publication of the same caller-owned prepared package is the backend's
                    # existing atomic defaults path; no hidden catalogue-file writer.
                    with self.api() as public:
                        model = public.call("models.describe", {"model": a["model"]})
                    self.binding(a.get("expected_binding"), model.get("name_binding"))
                    prepared = self.state.get(
                        "prepared_for:" + str(model.get("package_id"))
                    )
                    if not prepared:
                        unavailable(
                            "No retained caller-owned prepared handle is available for this model. The installed backend has no standalone defaults setter.",
                            "defaults_backend_gap",
                        )
                    return self.publish(
                        api,
                        {
                            "name": a["model"],
                            "prepared_id": prepared,
                            "expected_binding": a["expected_binding"],
                            "defaults": a["values"],
                            "idempotency_key": self.app.operation_id or digest(a),
                        },
                    )
            raise Failure("unknown_tool", "Unknown inference operation.")
        except Fault as e:
            raise backend_failure(e.code, e.message, e.retryable) from None
        except (ConnectionError, OSError) as e:
            unavailable(
                "The configured inference endpoint is unavailable: " + type(e).__name__
            )

    def component(self, verb, args):
        settings = self.app.settings.get("inference", {})
        configured = settings.get("components_cli")
        if configured and not Path(configured).is_absolute():
            raise Failure("invalid_config", "inference.components_cli must be an absolute executable path.")
        executable = shutil.which(configured or "inference-components")
        if not executable:
            unavailable(
                "Install the inference-components command from inferenced, or set "
                "inference.components_cli to its absolute path in family.json.",
                "component_manager_missing",
            )
        argv = [executable]
        catalog = verb == "component_catalog"
        if catalog:
            argv.append("list")
        elif args["kind"] == "model":
            if settings.get("socket"):
                argv.extend(["--socket", settings["socket"]])
            argv.extend(["install-model", args["id"]])
        else:
            argv.extend(["install", args["id"]])
        if not catalog:
            if "device" in args:
                argv.extend(["--device", args["device"]])
            self.app.progress("installing")
        proc = run(argv, timeout=15 if catalog else 7200, cap=1024**2, check=False)
        if proc["timeout"]:
            raise Failure("component_timeout", "The component manager timed out. Inspect the catalog and registered models for completed work.", "unavailable")
        if proc["truncated"]:
            raise Failure("component_output_limit", "The component manager exceeded its 1 MiB response limit.")
        try:
            value = json.loads(proc["stdout"])
        except ValueError:
            value = None
        if proc["exit_code"]:
            detail = value.get("error") if isinstance(value, dict) else None
            if isinstance(detail, dict):
                message = redact(str(detail.get("message") or "The component manager failed."))[:2000]
                if isinstance(detail.get("code"), str) and detail["code"]:
                    raise backend_failure(detail["code"], message, detail.get("retryable") is True)
                detail = message
            raise Failure(
                "component_manager_failed",
                redact(str(detail or proc["stderr"] or "The component manager failed."))[:2000],
            )
        if not isinstance(value, dict):
            raise Failure("component_protocol_error", "The component manager did not return a JSON object.")
        return result({"catalog" if catalog else "installation": value})

    def reconcile(self, op):
        from inference_client import API

        meta = op["meta"]
        job = meta.get("backend_job")
        prefix = meta.get("backend_prefix")
        try:
            if job and prefix:
                with API(meta["backend_endpoint"], timeout=2) as api:
                    observed = api.call(prefix + ".get", {"job_id": job})
                    if meta.get("cancel_requested") and observed["state"] not in (
                        "SUCCEEDED",
                        "FAILED",
                        "CANCELLED",
                        "DEADLINE_EXCEEDED",
                    ):
                        api.call(
                            prefix + ".cancel",
                            {
                                "job_id": job,
                                **(
                                    {"idempotency_key": op["id"] + ".cancel"}
                                    if prefix == "preparation"
                                    else {}
                                ),
                            },
                        )
                        observed = api.call(prefix + ".get", {"job_id": job})
                    if observed["state"] == "SUCCEEDED":
                        return result(
                            {
                                "result": api.call(prefix + ".result", {"job_id": job}),
                                "backend_job_id": job,
                                "reconciled": True,
                                "resubmitted": False,
                            }
                        )
                    if observed["state"] in (
                        "FAILED",
                        "CANCELLED",
                        "DEADLINE_EXCEEDED",
                    ):
                        return Failure(
                            "backend_job_ended",
                            "The retained backend job ended without success.",
                            (
                                "cancelled"
                                if observed["state"] == "CANCELLED"
                                else "failed"
                            ),
                            data={"job": observed, "reconciled": True},
                        ).reply()
                    return result(
                        {"backend_job": observed, "resubmitted": False},
                        "running",
                        "Backend work remains active; its state was reconciled without repeating submission.",
                    )
            if op["tool"] in ("loa_inference_register", "loa_inference_update"):
                with self.api(control=True) as api:
                    value = api.call(
                        "registration.get",
                        {"idempotency_key": op["args"]["idempotency_key"]},
                    )
                    return result(
                        {"publication": value, "reconciled": True, "resubmitted": False}
                    )
        except Exception:
            return None
        return None

    def binding(self, expected, actual):
        if expected != actual:
            conflict("Complete model/name binding changed; inspect before retrying.")

    def poll(self, api, job_id, preparation=False):
        prefix = "preparation" if preparation else "job"
        revision_ = 0
        self.app.progress(
            "waiting",
            backend_job=job_id,
            backend_prefix=prefix,
            backend_endpoint=api.path,
        )
        while True:
            try:
                self.app.check_cancel()
            except Failure:
                with contextlib.suppress(Exception):
                    api.call(
                        prefix + ".cancel",
                        {
                            "job_id": job_id,
                            **(
                                {"idempotency_key": self.app.operation_id + ".cancel"}
                                if preparation
                                else {}
                            ),
                        },
                    )
                raise
            s = api.call(
                prefix + ".wait",
                {"job_id": job_id, "after_revision": revision_, "wait_ms": 500},
                timeout_ms=2000,
            )
            revision_ = s["revision"]
            self.app.progress(s["state"])
            if s["state"] in ("SUCCEEDED", "FAILED", "CANCELLED", "DEADLINE_EXCEEDED"):
                value = api.call(
                    prefix + ".result", {"job_id": job_id}, timeout_ms=5000
                )
                return value

    def execute(self, api, a):
        from jsonschema import Draft202012Validator

        model = api.call("models.describe", {"model": a["model"]})
        io = model.get("io")
        if not io:
            unavailable(
                "The model does not expose a supported input/output contract.",
                "model_contract_missing",
            )
        schema = media_schema(io["input_schema"], MEDIA_FILE)
        if not Draft202012Validator(schema).is_valid(
            a["input"]
        ) or not Draft202012Validator(io["options_schema"]).is_valid(
            a.get("options", {})
        ):
            raise Failure(
                "model_input_invalid",
                "Input/options do not match loa_inference_describe.",
            )
        tokens = []
        job_id = None
        key = a["idempotency_key"]

        def upload_part(v):
            part = {k: x for k, x in v.items() if k not in ("file", "data_base64")}
            if "file" in v:
                path = self.app.adapter("files").target(v["file"])
                token = api.upload(path, timeout=600)
            else:
                raw = base64.b64decode(v["data_base64"], validate=True)
                if not 0 < len(raw) <= 64 * 1024**2:
                    raise Failure(
                        "input_limit", "Media exceeds the daemon input limit."
                    )
                token = api.call(
                    "input.begin",
                    {
                        "encoded_bytes": len(raw),
                        "media_type_hint": "application/octet-stream",
                        "idempotency_key": key + ".input." + str(len(tokens)),
                    },
                )["blob_id"]
                for offset in range(0, len(raw), 131072):
                    self.app.check_cancel()
                    api.call(
                        "input.chunk",
                        {
                            "blob_id": token,
                            "offset": offset,
                            "data_base64": base64.b64encode(
                                raw[offset : offset + 131072]
                            ).decode(),
                        },
                    )
                api.call(
                    "input.commit",
                    {
                        "blob_id": token,
                        "encoded_bytes": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    },
                )
            tokens.append(token)
            part["blob_id"] = token
            return part

        try:
            defaults = (model.get("name_binding") or {}).get("defaults", {})
            request = {
                "model": model["model_id"],
                "input": (map_media_parts(a["input"], upload_part)
                          if io["inference_method"] == "infer.submit" else a["input"]),
                "timeout_ms": self.app.settings.get("inference", {}).get(
                    "job_timeout_ms", 600000
                ),
                "schedule": {**defaults, "device": a.get("device", "auto")},
            }
            if io["inference_method"] == "infer.submit":
                request.update(
                    schema_version=1, task=model["task"], options=a.get("options", {})
                )
            if io["inference_method"] not in ("infer.submit", "tensor.submit"):
                unavailable("Unsupported model submission contract.")
            self.app.progress(
                "submitting",
                resolved_binding=model.get("name_binding"),
                resolved_model_id=model["model_id"],
            )
            job = api.call(
                io["inference_method"], {"request": request, "idempotency_key": key}
            )
            job_id = job["job_id"]
            value = self.poll(api, job_id)
            receipt = value.get("receipt", {})
            if receipt.get("model_id") != model["model_id"]:
                conflict("The inference receipt belongs to a different model.")
            if model.get("package_id") and receipt.get("package_id") not in (
                None,
                model["package_id"],
            ):
                conflict("Model package changed during submission.")
            if not Draft202012Validator(io["output_schema"]).is_valid(value):
                raise Failure(
                    "model_output_invalid", "Output does not match the model contract."
                )
            return result(
                {
                    "result": value,
                    "resolved_binding": model.get("name_binding"),
                    "backend_job_id": job_id,
                    "provenance": "Model output is generated data, not curated evidence.",
                }
            )
        finally:
            for token in tokens:
                with contextlib.suppress(Exception):
                    api.call("input.release", {"blob_id": token})
            # Retain daemon results to support reconnect/reconciliation; never release a
            # job merely because the MCP connection ended.

    def residency(self, api, a):
        if "residency" not in api.capabilities:
            unavailable(
                "The daemon does not advertise residency management.",
                "residency_unsupported",
            )
        model = api.call("models.describe", {"model": a["model"]})
        if "expected_binding" in a:
            self.binding(a["expected_binding"], model.get("name_binding"))
        if a["resident"]:
            j = api.call(
                "residency.acquire",
                {
                    "model": model["model_id"],
                    "ttl_seconds": 3600,
                    "idempotency_key": a["idempotency_key"],
                },
            )
            data = self.poll(api, j["job_id"])
            owned = self.state.get("inference_pin:" + model["model_id"]) or {}
            pins = owned.get("pins", [owned] if owned.get("pin_id") else [])
            self.state.put(
                "inference_pin:" + model["model_id"], {"pins": [*pins, data]}
            )
            return result(data)
        owned = self.state.get("inference_pin:" + model["model_id"])
        if not owned:
            return result(
                {
                    "released": False,
                    "reason": "LOA owns no recorded residency pin for this model.",
                    "other_callers_untouched": True,
                }
            )
        pins = owned.get("pins", [owned] if owned.get("pin_id") else [])
        releases = []
        for pin in pins:
            releases.append(api.call("residency.release", {"pin_id": pin["pin_id"]}))
        self.state.put("inference_pin:" + model["model_id"], None)
        return result(
            {"released": True, "pins": releases, "other_callers_untouched": True}
        )

    def publish(self, api, a):
        if "json_packages_v1" not in api.capabilities:
            unavailable("Daemon does not advertise package publication.")
        from inference_client import Fault

        # The backend also accepts an already-equal desired binding as a no-op.
        # Enforce the caller's explicit expectation before that shortcut; the
        # backend's atomic compare still protects every actual binding change.
        with self.api() as public:
            try:
                current = public.call("models.describe", {"model": a["name"]})
            except Fault as error:
                if error.code != "UNAUTHORIZED":
                    raise
                if a.get("expected_binding") is not None:
                    conflict(
                        "The expected model name is no longer visible to this caller."
                    )
            else:
                self.binding(a.get("expected_binding"), current.get("name_binding"))
        defaults = a.get(
            "defaults",
            (
                a.get("expected_binding", {}).get("defaults", {})
                if a.get("expected_binding")
                else {}
            ),
        )
        d = api.call(
            "registration.commit",
            {
                "prepared_id": a["prepared_id"],
                "name": a["name"],
                "name_defaults": defaults,
                "expected_name_binding": a.get("expected_binding"),
                "idempotency_key": a["idempotency_key"],
            },
            timeout_ms=30000,
        )
        if d.get("package_id"):
            self.state.put("prepared_for:" + d["package_id"], a["prepared_id"])
        return result(
            {
                "publication": d,
                "atomic_compare": "complete expected name binding",
                "backend_method": "registration.commit",
            }
        )

    def helper(self, action, payload):
        executable = self.app.settings.get("inference", {}).get("acquisition_python")
        if not executable:
            cli = shutil.which("hf-infget")
            if cli:
                line = Path(cli).read_text().splitlines()[0]
                if line.startswith("#!/") and " " not in line[2:]:
                    executable = line[2:]
        if not executable:
            unavailable(
                "An explicit acquisition client is not installed/configured. Registered model execution remains available.",
                "acquisition_client_missing",
            )
        out = run(
            [
                executable,
                "-I",
                str(self.app.source / "deploy/acquire_assets.py"),
                action,
            ],
            timeout=3600 if action == "download" else 60,
            cap=4 * 1024**2,
            input_text=canonical(payload),
        )
        value = json.loads(out["stdout"])
        if value.get("error"):
            raise Failure(
                value["error"]["code"], value["error"]["message"], "unavailable"
            )
        return value

    def plan(self, a):
        source = a["source"]
        strict_keys(
            source,
            ["provider", "repository", "revision", "root", "origin"],
            ["provider"],
        )
        hashes = {}
        if source["provider"] == "huggingface":
            if not source.get("repository"):
                raise Failure("repository_required", "Specify provider and repository.")
            inventory = self.helper(
                "resolve",
                {
                    "repository": source["repository"],
                    "revision": source.get("revision"),
                },
            )
            local = {}
        elif source["provider"] == "local":
            if not source.get("root") or not source.get("origin"):
                raise Failure(
                    "local_source_required",
                    "Supply a named root and immutable origin reference/revision.",
                )
            strict_keys(
                source["origin"], ["reference", "revision"], ["reference", "revision"]
            )
            root = self.app.adapter("files").target(source["root"])
            files = []
            local = {}
            for path, st, error in self.app.adapter("files").walk(source["root"]):
                if error:
                    raise Failure(
                        "source_inventory_incomplete",
                        "Source inventory could not read every selected path.",
                    )
                if path.is_file():
                    self.app.check_cancel()
                    name = str(path.relative_to(root))
                    ident = "f_" + hashlib.sha256(name.encode()).hexdigest()[:40]
                    files.append(
                        {
                            "file_id": ident,
                            "source_key": "main",
                            "path": name,
                            "encoded_bytes": st.st_size,
                        }
                    )
                    local[ident] = self.app.adapter("files").ref(path)
                    hashes[ident] = revision(path)
            inventory = {
                "sources": [
                    {
                        "source_key": "main",
                        "origin": {"provider": "local", **source["origin"]},
                    }
                ],
                "files": files,
            }
        else:
            unavailable(
                "Supported sources: local bundles and explicit Hugging Face acquisition.",
                "source_provider_unsupported",
            )
        settings = a.get("settings", {})
        strict_keys(settings, ["task", "require_all_targets", "timeout_ms"])
        data = {
            "source": source,
            "inventory": inventory,
            "local_files": local,
            "local_revisions": hashes,
            "settings": settings,
            "targets": a.get("targets", []),
            "download_bytes": sum(f["encoded_bytes"] for f in inventory["files"]),
            "recipe": a.get("recipe"),
            "phase": "source_inventory",
            "preparation_owner": "inferenced",
            "publication_automatic": False,
        }
        if source["provider"] == "local" and "model.json" in {
            f["path"] for f in inventory["files"]
        }:
            data["bundle"] = True
            return result(
                self.state.plan(
                    "inference",
                    {
                        **data,
                        "backend_method": "packages.import",
                        "certification": "Existing local execution evidence is required; unrecognized bundles need source/reference preparation.",
                    },
                )
            )
        plan = self.state.plan("inference", data)
        from inference_client.packages import Packages

        with self.api(control=True) as api:
            packages = Packages(api)
            key = "loa-plan-" + plan["plan_id"]
            sid = packages.source(inventory["sources"], inventory["files"], key)
            request = {
                "schema_version": 1,
                "source_set_id": sid,
                "targets": data["targets"] or packages.default_targets(),
                "require_all_targets": settings.get("require_all_targets", False),
                "timeout_ms": settings.get("timeout_ms", 7200000),
            }
            if settings.get("task"):
                request["task"] = settings["task"]
            if a.get("recipe"):
                request["recipe_id"] = a["recipe"]
            job = api.call(
                "packages.plan",
                {"request": request, "idempotency_key": key + ".plan.0"},
            )
            observed = self.poll(api, job["job_id"], True)
            checkpoint = {"source_set_id": sid, "round": 0, "last_plan": observed}
            if observed["status"] == "READY":
                checkpoint["backend_plan_id"] = observed["plan_id"]
            self.state.put("inference_acquisition:" + plan["plan_id"], checkpoint)
            plan["daemon_plan"] = observed
        return result(plan)

    def prepare(self, a, build):
        from inference_client.packages import Packages

        plan = self.state.get_plan(
            a["plan_id"], "inference", a.get("expected_revision")
        )
        key = "loa-plan-" + a["plan_id"]
        statekey = "inference_acquisition:" + a["plan_id"]
        checkpoint = self.state.get(statekey, {})
        if (
            build
            and plan["source"]["provider"] != "local"
            and not checkpoint.get("backend_plan_id")
        ):
            raise Failure(
                "explicit_acquisition_required",
                "Run loa_inference_package_acquire for this pinned plan before preparing remote assets.",
                "needs_input",
            )
        if a.get("provider") and a["provider"] != plan["source"]["provider"]:
            conflict("Acquisition provider differs from the pinned plan.")
        with self.api(control=True) as api:
            packages = Packages(api)
            inventory = plan["inventory"]
            if not checkpoint.get("source_set_id"):
                checkpoint["source_set_id"] = packages.source(
                    inventory["sources"], inventory["files"], key
                )
                self.state.put(statekey, checkpoint)
            source_set_id = checkpoint["source_set_id"]
            targets = plan["targets"] or packages.default_targets()
            if plan.get("bundle"):
                bypath = {f["path"]: f for f in inventory["files"]}
                manifest_entry = bypath["model.json"]
                manifest_path = self.app.adapter("files").target(
                    plan["local_files"][manifest_entry["file_id"]]
                )
                check_revision(
                    plan["local_revisions"][manifest_entry["file_id"]],
                    revision(manifest_path),
                )
                manifest = json.loads(manifest_path.read_text())
                selected = ["model.json"] + [f["path"] for f in manifest["files"]]
                for name in selected:
                    if name not in bypath:
                        raise Failure(
                            "bundle_asset_missing",
                            "A manifest asset is absent from the local inventory.",
                        )
                    entry = bypath[name]
                    path = self.app.adapter("files").target(
                        plan["local_files"][entry["file_id"]]
                    )
                    check_revision(
                        plan["local_revisions"][entry["file_id"]], revision(path)
                    )
                    packages.upload(
                        source_set_id,
                        entry,
                        path,
                        key + "." + entry["file_id"],
                        lambda p: (
                            self.app.check_cancel(),
                            self.app.progress(
                                "transfer",
                                p["completed_bytes"],
                                p["total_bytes"],
                                "bytes",
                            ),
                        ),
                    )
                if not build:
                    return result(
                        {
                            "source_set_id": source_set_id,
                            "assets_ready": True,
                            "preparation_started": False,
                            "plan_id": a["plan_id"],
                        }
                    )
                job = api.call(
                    "packages.import",
                    {
                        "source_set_id": source_set_id,
                        "manifest_file_id": manifest_entry["file_id"],
                        "targets": targets,
                        "require_all_targets": plan["settings"].get(
                            "require_all_targets", False
                        ),
                        "timeout_ms": plan["settings"].get("timeout_ms", 7200000),
                        "idempotency_key": a["idempotency_key"],
                    },
                )
                prepared = self.poll(api, job["job_id"], True)
                if prepared.get("package_id") and prepared.get("prepared_id"):
                    self.state.put(
                        "prepared_for:" + prepared["package_id"],
                        prepared["prepared_id"],
                    )
                return result(
                    {
                        "prepared": prepared,
                        "registered": False,
                        "backend_job_id": job["job_id"],
                    }
                )
            if not checkpoint.get("backend_plan_id"):
                for round_ in range(checkpoint.get("round", 0), 32):
                    self.app.check_cancel()
                    request = {
                        "schema_version": 1,
                        "source_set_id": source_set_id,
                        "targets": targets,
                        "require_all_targets": plan["settings"].get(
                            "require_all_targets", False
                        ),
                        "timeout_ms": plan["settings"].get("timeout_ms", 7200000),
                    }
                    if plan["settings"].get("task"):
                        request["task"] = plan["settings"]["task"]
                    if plan.get("recipe"):
                        request["recipe_id"] = plan["recipe"]
                    j = api.call(
                        "packages.plan",
                        {
                            "request": request,
                            "idempotency_key": key + ".plan." + str(round_),
                        },
                    )
                    d = self.poll(api, j["job_id"], True)
                    checkpoint.update(round=round_, last_plan=d)
                    self.state.put(statekey, checkpoint)
                    if d["status"] == "READY":
                        checkpoint["backend_plan_id"] = d["plan_id"]
                        self.state.put(statekey, checkpoint)
                        break
                    if d["status"] == "NEEDS_INPUT":
                        raise Failure(
                            "preparation_needs_input",
                            "Create a new plan with the daemon-required settings.",
                            "needs_input",
                            data={
                                "required_fields": d.get("required_fields"),
                                "plan": d,
                            },
                        )
                    requested = d.get("required_assets", [])
                    byid = {f["file_id"]: f for f in inventory["files"]}
                    if not requested:
                        raise Failure(
                            "preparation_stalled",
                            "The daemon returned neither a ready plan nor requested assets.",
                        )
                    for wanted in requested:
                        entry = byid.get(wanted["file_id"])
                        if entry is None or any(
                            entry[k] != wanted[k]
                            for k in ("source_key", "path", "encoded_bytes")
                        ):
                            raise Failure(
                                "asset_outside_inventory",
                                "Daemon requested an asset outside the immutable inventory.",
                            )
                        self.app.check_cancel()
                        if entry["file_id"] in plan["local_files"]:
                            path = self.app.adapter("files").target(
                                plan["local_files"][entry["file_id"]]
                            )
                            check_revision(
                                plan["local_revisions"][entry["file_id"]],
                                revision(path),
                            )
                        else:
                            origin = inventory["sources"][0]["origin"]
                            download = self.helper(
                                "download",
                                {
                                    "repository": origin["reference"],
                                    "revision": origin["revision"],
                                    "path": entry["path"],
                                },
                            )
                            path = Path(download["path"])
                        packages.upload(
                            source_set_id,
                            entry,
                            path,
                            key + "." + entry["file_id"],
                            lambda p: (
                                self.app.check_cancel(),
                                self.app.progress(
                                    "transfer",
                                    p["completed_bytes"],
                                    p["total_bytes"],
                                    "bytes",
                                ),
                            ),
                        )
                    checkpoint["round"] = round_ + 1
                    self.state.put(statekey, checkpoint)
                else:
                    raise Failure(
                        "preparation_stalled",
                        "Planning exceeded its bounded source-selection rounds.",
                    )
            if not build:
                return result(
                    {
                        "source_set_id": source_set_id,
                        "backend_plan_id": checkpoint["backend_plan_id"],
                        "assets_ready": True,
                        "preparation_started": False,
                        "plan_id": a["plan_id"],
                    }
                )
            job = api.call(
                "packages.prepare",
                {
                    "plan_id": checkpoint["backend_plan_id"],
                    "idempotency_key": a["idempotency_key"],
                },
            )
            d = self.poll(api, job["job_id"], True)
            if d.get("package_id") and d.get("prepared_id"):
                self.state.put("prepared_for:" + d["package_id"], d["prepared_id"])
            return result(
                {"prepared": d, "registered": False, "backend_job_id": job["job_id"]}
            )
