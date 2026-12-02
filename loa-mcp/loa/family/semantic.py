"""Adapt the semantic MCP tools and workspace policy to the shared Semantic Engine."""

import importlib.util
import json
import os
from pathlib import Path
import stat
import sys

from .common import Failure, canonical, handoff, result, run, unavailable
from .semantic_documents import DocumentScope


_TEXT_BYTES = 65536
_OUTPUT_BYTES = 8 * 1024 * 1024
_WORKER = """
import io
import json
import os
import sys

argv, text, socket, scope = json.load(sys.stdin.buffer)
if socket is not None:
    os.environ['INFERENCE_SOCKET'] = socket
sys.path[:0] = [sys.argv[2], sys.argv[1]]
from semantic_engine.semantic_ingest import main

callbacks = {}
if scope is not None:
    from loa.workspace_policy import WorkspacePolicy
    from loa.family.semantic_documents import DocumentScope
    policy = WorkspacePolicy(scope['config'])
    if policy.hash != scope['hash']:
        raise SystemExit('semantic-engine: Workspace policy changed. Reconnect before retrying.')
    callbacks = DocumentScope(policy, scope['location']).callbacks(scope['path'], scope.get('folder'))

sys.stdin = io.StringIO(text or '')
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
raise SystemExit(main(argv, **callbacks))
"""

_RESULT_KEYS = {
    "create_collection": "collection",
    "list_collections": "collections",
    "show_collection": "collection",
    "rename_collection": "collection",
    "delete_collection": "collection",
    "add_item": "item",
    "list_items": "items",
    "delete_item": "item",
    "search": "matches",
    "ingest_document": "document",
    "search_passages": "passages",
    "rebind_collection": "collection",
}


def semantic_root(source: Path) -> Path | None:
    """Resolve the bundled, source-checkout, or independently installed engine."""
    source = Path(source).resolve()
    candidates = [source / "semantic"]
    if source.name == "loa-mcp":
        candidates.append(source.parent)
    installed = importlib.util.find_spec("semantic_engine")
    if installed and installed.origin:
        candidates.append(Path(installed.origin).resolve().parents[1])
    for candidate in candidates:
        if (candidate / "semantic_engine/semantic_ingest.py").is_file():
            return candidate
    return None


def _registration_handoff(documents):
    selection = "document index" if documents else "named collection store"
    registration = (f"Set up a private {selection} with semantic-engine setup-personal, "
                    "or select existing storage with register-qdrant or register-db. ")
    handoff(
        "Semantic Engine registration",
        "Use the operator's registered semantic index.",
        "This workspace needs a registration for the requested operation.",
        registration + "Pass --config before the subcommand and select semantic.ini beside this workspace's workspace.json.",
    )


def _text(value: str, label: str) -> str:
    try:
        valid_size = len(value.encode("utf-8")) <= _TEXT_BYTES
    except UnicodeEncodeError:
        valid_size = False
    if not value.strip() or not valid_size or "\0" in value:
        raise Failure(
            "invalid_arguments", f"{label} must contain 1–65536 UTF-8 bytes of nonblank text without NUL characters."
        )
    return value


def _arguments(verb: str, args: dict) -> tuple[list[str], str | None]:
    command = verb.replace("_", "-")
    if verb == "list_collections":
        return [command], None
    tag_options = [f"--tag={tag}" for tag in args.get("tags", [])]
    if verb == "ingest_document":
        options = [*tag_options, *(f"--passage-tag={tag}" for tag in args.get("passage_tags", []))]
        if "ocr_language" in args:
            options.append(f"--ocr-language={args['ocr_language']}")
        return ["ingest", *options, "--", args["path"]], None
    if verb in ("search", "search_passages"):
        query = _text(args["query"], "Query")
        selection = ([f"--collection={args['collection']}"] if verb == "search"
                     else [f"--folder={args['folder']}"])
        if verb == "search_passages" and args.get("source") == "directory":
            if tag_options:
                raise Failure("invalid_arguments", "Ridulian directory indexes do not support tags.")
            return ["directory-search", *selection, f"--limit={args.get('limit', 5)}", "--", query], None
        return [
            "search", *selection, f"--limit={min(args.get('limit', 50), 100)}", *tag_options, "--", query,
        ], None
    options = []
    positions = [args["collection"]]
    text = None
    if verb in ("create_collection", "rebind_collection") and "model" in args:
        options.append(f"--model={args['model']}")
    if verb == "rename_collection":
        positions.append(args["new_name"])
    if verb in ("add_item", "delete_item"):
        positions.append(args["item_id"])
    if verb == "list_items":
        options.append(f"--limit={args.get('limit', 50)}")
    if verb == "add_item":
        text = _text(args["text"], "Item text")
        options.append("--stdin")
        options.extend(tag_options)
        if "metadata" in args:
            try:
                metadata = canonical(args["metadata"])
                valid_size = len(metadata.encode("utf-8")) <= _TEXT_BYTES
            except (TypeError, ValueError):
                valid_size = False
            if not isinstance(args["metadata"], dict) or not valid_size:
                raise Failure("invalid_arguments", "Item metadata must be a JSON object of at most 65536 UTF-8 bytes.")
            options.append(f"--metadata={metadata}")
    return [command, *options, "--", *positions], text


def _worker_error(output: dict, documents: bool) -> None:
    if output["timeout"]:
        unavailable(
            "The semantic operation exceeded its time limit. Inspect the index before retrying a change.",
            "semantic_timeout",
        )
    if output["truncated"]:
        raise Failure(
            "semantic_output_limit", "Semantic output exceeded the limit. Use a smaller result limit or inspect one collection."
        )
    if not output["exit_code"]:
        return
    message = next(
        (line.partition(": ")[2] for line in output["stderr"].splitlines()
         if line.startswith(("semantic-engine: ", "loa-semantic: "))),
        "The semantic worker did not return a result.",
    )
    if message.startswith(("No semantic database is registered", "Registered semantic database is missing")):
        _registration_handoff(documents)
    if message.startswith("Qdrant"):
        unavailable("Check the operator's Qdrant connection and Semantic Engine registration.", "semantic_qdrant_unavailable")
    if message.startswith("Directory index service unavailable"):
        unavailable("Check the installed Ridulian directory index service.", "semantic_directory_unavailable")
    if message.startswith("Could not connect to inferenced"):
        unavailable("The configured inference socket could not be reached.", "semantic_inference_unavailable")
    if message.startswith(("Use a Python environment", "inferenced embedding failed")):
        unavailable(message, "semantic_inference_unavailable")
    if message.startswith(("Set the local tokenizer.json path", "Tokenizer asset", "Could not read tokenizer asset",
                           "The registered model has no valid tokenizer asset digest", "Could not load the embedding profile")):
        raise Failure(
            "semantic_tokenizer_unavailable",
            "The selected model's tokenizer assets could not be verified. Ask the operator to configure matching assets.",
            "needs_input",
        )
    if message.startswith(("Embedding profile does not match", "The registered model for", "Collection changed",
                           "Collection was replaced", "Collection already exists", "Collection does not exist",
                           "Workspace policy changed", "Source changed", "The selected document path has changed")):
        raise Failure("semantic_conflict", message, "conflict")
    raise Failure("semantic_error", message)


class Semantic:
    def __init__(self, app):
        self.app = app

    def _config(self, documents: bool) -> Path:
        config = self.app.config_path.with_name("semantic.ini")
        try:
            info = config.lstat()
        except FileNotFoundError:
            _registration_handoff(documents)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Failure(
                "semantic_config_permissions",
                "The operator must own semantic.ini as a private regular file with mode 0600.",
                "needs_input",
            )
        return config

    def call(self, verb, args):
        key = _RESULT_KEYS.get(verb)
        if key is None:
            raise Failure("unknown_tool", "Unknown semantic operation.")
        source = semantic_root(self.app.source)
        if source is None:
            unavailable(
                "Install Semantic Engine in the MCP Python environment or use the full LOA release.", "semantic_backend_missing"
            )
        scope = None
        if verb in ("ingest_document", "search_passages"):
            scope = DocumentScope(self.app.policy, args["location"])
            if verb == "ingest_document":
                path = self.app.policy.target(scope.location, args["path"])
                scope.authorize(path)
                args = {**args, "path": str(path)}
            else:
                relative = args.get("folder", ".")
                if Path(relative).is_absolute():
                    raise Failure("invalid_arguments", "Specify the folder relative to the named location.")
                folder = self.app.policy.target(scope.location, relative)
                scope.authorize(folder)
                if not folder.is_dir():
                    raise Failure("invalid_arguments", "The selected folder is not an existing directory.")
                args = {**args, "folder": str(folder)}
        argv, text = _arguments(verb, args)
        directory = argv[0] == "directory-search"
        if not directory:
            argv = ["--config", str(self._config(scope is not None)), *argv]
        socket = None if directory else self.app.settings.get("inference", {}).get("socket")
        if socket is not None and (not isinstance(socket, str) or not Path(socket).is_absolute()):
            raise Failure("semantic_socket_config", "The configured inference socket must be an absolute path.", "needs_input")
        try:
            authority = None if scope is None else {
                "config": str(self.app.config_path), "hash": self.app.policy.hash,
                "location": scope.location, "path": args.get("path"), "folder": args.get("folder"),
            }
            payload = canonical([argv, text, socket, authority])
            payload.encode("utf-8")
        except (TypeError, ValueError) as error:
            raise Failure("invalid_arguments", "The semantic request must be valid UTF-8 JSON.") from error
        self.app.progress("running semantic operation")
        output = run(
            [sys.executable, "-IB", "-c", _WORKER, str(source), str(self.app.source)],
            timeout=7200 if verb in ("rebind_collection", "ingest_document") else 150,
            cap=_OUTPUT_BYTES,
            check=False,
            input_text=payload,
        )
        _worker_error(output, scope is not None)
        try:
            data = json.loads(output["stdout"])
        except ValueError as error:
            raise Failure("semantic_invalid_reply", "The semantic worker returned invalid JSON.") from error
        records = data if key in ("collections", "items", "matches", "passages") else [data]
        if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
            raise Failure("semantic_invalid_reply", "The semantic worker returned an unexpected result.")
        if key in ("collection", "collections"):
            for record in records:
                record.pop("tokenizer", None)
        if directory:
            relative_folder = str(folder.relative_to(scope.base))
            verified = []
            for record in records:
                stamp = record.get("directory_scope")
                if not isinstance(stamp, dict):
                    raise Failure("semantic_invalid_reply", "The Ridulian service did not supply a directory binding.")
                stamp["folder"] = relative_folder
                if scope.current(record.get("path", ""), record.get("sha256"), stamp):
                    verified.append(record)
            records = data = verified
        if scope is not None:
            for record in records:
                record.pop("database", None)
                record["path"] = str(Path(record["path"]).relative_to(scope.base))
                record["location"] = scope.location
        return result({key: data})
