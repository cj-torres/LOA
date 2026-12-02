"""Source-span settings edits preserving comments and unrelated secret bytes."""

import copy
import json
from pathlib import Path
import re
import tomllib
from .common import Failure, check_revision, digest, result
from ..workspace_config import mask, SECRET, EFFECT, MASK, spans


def jsonc(text):
    chars = list(text)
    i = 0
    quoted = False
    while i < len(chars):
        if text[i] == '"':
            i += 1
            while i < len(chars):
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if text[i : i + 2] in ("//", "/*"):
            end = (
                text.find("\n", i + 2)
                if text[i : i + 2] == "//"
                else text.find("*/", i + 2)
            )
            if end < 0:
                if text[i : i + 2] == "/*":
                    raise ValueError("Unclosed comment")
                end = len(text)
            elif text[i : i + 2] == "/*":
                end += 2
            for j in range(i, end):
                if chars[j] != "\n":
                    chars[j] = " "
            i = end
            continue
        i += 1
    clean = "".join(chars)
    i = 0
    while i < len(chars):
        if clean[i] == '"':
            i += 1
            while i < len(chars):
                if clean[i] == "\\":
                    i += 2
                    continue
                if clean[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if clean[i] == ",":
            j = i + 1
            while j < len(chars) and clean[j].isspace():
                j += 1
            if j < len(chars) and clean[j] in "}]":
                chars[i] = " "
        i += 1
    return "".join(chars)


def type_schema(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if isinstance(value, list):
        return {"type": "array"}
    return {"type": "object"}


class Configurations:
    def __init__(self, app):
        self.app = app
        self.files = app.adapter("files")

    def parse(self, ref):
        p = self.files.target(ref)
        raw = p.read_bytes()
        if len(raw) > self.app.policy.limits["file_bytes"]:
            raise Failure(
                "config_too_large", "Configuration exceeds the configured text limit."
            )
        text = raw.decode("utf-8")
        suffix = p.suffix.lower()
        if suffix in (".json", ".jsonc"):
            clean = jsonc(text)
            data = json.loads(clean)
            positions = spans(clean)
            kind = "jsonc" if suffix == ".jsonc" or clean != text else "json"
        elif suffix in (".yaml", ".yml"):
            import yaml

            data = yaml.safe_load(text)
            node = yaml.compose(text)
            positions = {}
            seen = set()

            def visit(n, path):
                if id(n) in seen:
                    raise Failure(
                        "yaml_alias_edit_unsupported",
                        "Aliases require a dedicated semantic edit; no configuration was changed.",
                    )
                seen.add(id(n))
                positions[path] = (n.start_mark.index, n.end_mark.index)
                if isinstance(n, yaml.MappingNode):
                    for k, v in n.value:
                        if not isinstance(k, yaml.ScalarNode):
                            raise Failure(
                                "yaml_key_unsupported",
                                "Only scalar mapping keys are supported.",
                            )
                        visit(v, path + (k.value,))

            if node:
                visit(node, ())
            kind = "yaml"
        else:
            raw, text, data, kind = self.app.workspace.config.load(
                ref["location"], ref["path"]
            )
            positions = {}
        if not isinstance(data, dict):
            raise Failure("config_root_type", "Configuration root must be a mapping.")
        return raw, text, data, kind, positions

    def call(self, verb, a):
        if verb == "discover":
            entries = []
            for p, st, error in self.files.walk(
                {"location": a["location"], "path": a.get("path", ".")}, 5
            ):
                if (
                    not error
                    and p.is_file()
                    and p.suffix.lower()
                    in (
                        ".json",
                        ".jsonc",
                        ".yaml",
                        ".yml",
                        ".ini",
                        ".cfg",
                        ".conf",
                        ".toml",
                    )
                ):
                    entries.append(
                        {"target": self.files.ref(p), "format": p.suffix[1:]}
                    )
                if len(entries) >= 50000:
                    break
            return self.app.paginate(
                "files",
                {"entries": entries, "complete": len(entries) < 50000},
                a.get("limit", 50),
            )
        ref = a["target"]
        raw, text, data, kind, positions = self.parse(ref)
        parts = tuple(a.get("key", []))
        value = data
        for part in parts:
            if not isinstance(value, dict) or part not in value:
                raise Failure(
                    "setting_not_found",
                    "Inspect config_get to choose an existing setting.",
                    "conflict",
                )
            value = value[part]
        import hashlib

        rev = hashlib.sha256(raw).hexdigest()
        if verb == "get":
            return result(
                {
                    "target": ref,
                    "format": kind,
                    "key": list(parts),
                    "value": (
                        MASK if any(SECRET.search(p) for p in parts) else mask(value)
                    ),
                    "revision": rev,
                    "value_schema": type_schema(value),
                    "verification_level": "persisted_file",
                    "effective_value_known": False,
                    "reset_semantics": "remove selected override",
                }
            )
        if not parts:
            raise Failure("key_required", "Select a leaf key.")
        if any(SECRET.search(p) or EFFECT.search(p) for p in parts):
            raise Failure(
                "deliberate_setting_required",
                "This key controls credentials, access or execution; use its specific owner adapter.",
                "needs_input",
            )
        if MASK in json.dumps(a.get("value")):
            raise Failure("masked_value", "A redaction marker is never saved.")
        check_revision(a.get("expected_revision"), rev)
        if kind not in ("json", "jsonc", "yaml"):
            out = self.app.workspace.config.set(
                ref["location"],
                ref["path"],
                list(parts),
                a.get("value"),
                rev,
                a.get("reset", False),
                a.get("preview", False),
            )
            return self.files.wrap_undo(out)
        if isinstance(value, (dict, list)) or isinstance(a.get("value"), (dict, list)):
            raise Failure(
                "leaf_setting_required",
                "Choose a scalar leaf to preserve unrelated settings.",
            )
        if (
            not a.get("reset")
            and value is not None
            and type(value) is not type(a.get("value"))
        ):
            raise Failure(
                "setting_type", "Value does not match the advertised setting type."
            )
        start, end = positions[parts]
        if kind == "yaml":
            import yaml

            if a.get("reset"):
                line_start = text.rfind("\n", 0, start) + 1
                line_end = text.find("\n", end)
                if line_end < 0:
                    line_end = len(text)
                # A standalone scalar mapping entry only: flow mappings require a separate edit.
                if "{" in text[line_start:start] or "," in text[line_start:start]:
                    raise Failure(
                        "yaml_flow_reset_unsupported",
                        "Reset this flow-mapping key using a selective file edit.",
                    )
                changed = text[:line_start] + text[min(len(text), line_end + 1) :]
            else:
                new = json.dumps(a["value"], ensure_ascii=False, allow_nan=False)
                changed = text[:start] + new + text[end:]
            parsed = yaml.safe_load(changed)
        else:
            clean = jsonc(text)
            if a.get("reset"):
                parent_start, parent_end = positions[parts[:-1]]
                scan = parent_start + 1
                decoder = json.JSONDecoder()
                while scan < start:
                    while clean[scan].isspace() or clean[scan] == ",":
                        scan += 1
                    k, at = decoder.raw_decode(clean, scan)
                    if k == parts[-1]:
                        break
                    scan = positions[parts[:-1] + (k,)][1]
                after = end
                while after < len(clean) and clean[after].isspace():
                    after += 1
                if after < len(clean) and clean[after] == ",":
                    start = scan
                    end = after + 1
                else:
                    start = scan
                    prev = scan - 1
                    while prev > parent_start and clean[prev].isspace():
                        prev -= 1
                    if clean[prev] == ",":
                        start = prev
                changed = text[:start] + text[end:]
            else:
                changed = (
                    text[:start]
                    + json.dumps(a["value"], ensure_ascii=False, allow_nan=False)
                    + text[end:]
                )
            parsed = json.loads(jsonc(changed))
        desired = copy.deepcopy(data)
        parent = desired
        for p in parts[:-1]:
            parent = parent[p]
        if a.get("reset"):
            del parent[parts[-1]]
        else:
            parent[parts[-1]] = a["value"]
        if parsed != desired:
            raise Failure(
                "roundtrip_mismatch",
                "Edit changed unrelated configuration; no file was written.",
            )
        reply = self.files.legacy(
            "workspace_patch",
            {
                "root": ref["location"],
                "edits": [
                    {"path": ref["path"], "content": changed, "expected_sha256": rev}
                ],
                "dry_run": a.get("preview", False),
                "include_diff": False,
            },
        )
        reply.update(
            previous=mask(value),
            value=None if a.get("reset") else a["value"],
            reset=a.get("reset", False),
            verified=not a.get("preview", False),
            verification_level="persisted_file",
            effective_value_known=False,
        )
        return self.files.wrap_undo(reply)
