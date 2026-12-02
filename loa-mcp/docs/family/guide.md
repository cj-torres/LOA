# LOA 0.7 family operating guide

LOA performs ordinary Linux work through typed MCP tools. Start with
`loa_core_capabilities`, then `loa_core_help` with a module or exact tool name.
Help includes an example, accepted inputs, backend groups, bounds and recovery.
Routine authorized local changes run directly. Anonymous public web GET/HEAD
requests run automatically, including query strings. Other methods, explicit
headers and configured local origins need approval; see [loa-web](../web/guide.md).
No universal approval token is required for the rest of LOA.
Sudo, administrative Polkit authorization and changes to another account's grants
are handed to the user; the adapters never collect administrator passwords.

## Choose a surface

The current modules are **core, files, search, apps, daemons, inference,
storage, desktop, network, web, wine and semantic**. One implementation supports an aggregate server
and individual module selections. Selecting a module also includes core discovery.
The `files` profile selects core/files/search (33 tools); `all` and `desktop`
select all 12 modules in the full project release (163 tools). The `web` profile
selects core/web (17 tools), `wine` selects core/wine (37 tools), and `semantic`
selects core/semantic (21 tools).
Profiles do not launch separate background services.

Use `deploy/run_family.py --config /absolute/workspace.json --module apps` with
Python `-I`. Repeat `--module` to combine modules. The installed stable
`deploy/run_workspace.py` adds the 39 existing personal aliases; its existing
`--system-proxy` option retains 33 legacy tools. The full compatibility surface
has 235 tools in the full project release. `loa serve --config ...` is the
equivalent package CLI entry point.
The old `loa workspace-serve` subcommand still provides the old surface for clients
that deliberately select it. Legacy protected deployment commands remain separate.

An MCP-only installation exposes 11 modules and 149 family tools (221 including
compatibility). Installing the standalone Semantic Engine wheel in the MCP
interpreter also enables the semantic module, bringing the family count to 163
(235 including compatibility). The full project installer bundles the engine.
Projects, backup, and memory also remain available through compatibility tools.

## Semantic collections and documents

LOA Semantic and Ridulian use the same Semantic Engine. Personal document and collection operations read
the private `semantic.ini` beside the selected `workspace.json`. To select
that registration on the CLI, put `--config /path/to/semantic.ini` before the
subcommand. Run `semantic-engine status` to inspect backend selection.

Run `semantic-engine setup-personal --model bge-small-en-v1.5` for a private Qdrant using the registered BGE Small model. Existing registrations that use other models can retain them.
To use an existing server, a fresh `semantic-engine register-qdrant --url http://127.0.0.1:6333 --namespace desktop`
registration enables both document search and named collections in Qdrant. If you already
have a SQLite registration, use `semantic-engine migrate-collections --url http://127.0.0.1:6333 --namespace desktop`
to copy and verify the named collections before switching their routing. If Qdrant is already
registered for documents, the migration command can use that destination without arguments.
Supply an authorized `--api-key-file PATH` when needed. The migration preserves the personal LOA document backend and the original SQLite index.
Ridulian's system directory tables use a separate service and credential. LOA’s scoped file and semantic tools also protect the configured Qdrant key
file and its hard links, including in retained semantic results.
The retained broker’s Qdrant service and collections keep their own operator workflow.

Use `loa_semantic_create_collection` to bind a named collection to a locally
registered embedding model. Use `loa_semantic_add_item` with a stable item ID and
text, and `loa_semantic_search` with that collection and a text query. Searches
use the collection's recorded vector space and can require matching tags.
`loa_semantic_rebind_collection` re-embeds the stored text and commits the new
binding and vectors together. Inspect the current state before deleting a
collection, which removes all its items.

Model-backed requests can return an operation handle. Poll
`loa_semantic_operation_get` using that handle. If a response is paginated,
pass the returned operation ID and continuation cursor to the same tool.
See individual tool examples through `loa_core_help`.

For documents, call `loa_semantic_ingest_document` with a named location and file
path. Use `loa_semantic_search_passages` with the same location and a query to
retrieve passages with their source paths, locators, tags and content digests.
Set `folder` to a directory relative to that location to rank only its indexed descendants.
The default `personal` source uses the registered document index and supports tag filters.
Set `source` to `directory` for untagged searches of files indexed by Ridulian in Nemo.
This source uses the installed directory service and needs no personal index registration.
Both the service and LOA check access before returning passages. LOA also checks the
selected directory, live file content and workspace policy before reopening retained results.
The document index and named collections have separate search commands.

## Results and continuation

Every family response has `status`, `summary`, `data` and `observed_at`. Read the
reported verification level: a saved file, an active process and a responsive
protocol are different observations. `partial` results identify incomplete work;
`needs_input` gives the missing decision or authority; `unavailable` names a real
backend limitation. These states never imply an automatic privileged retry.

Responses target 24,000 UTF-8 bytes. Normal pages default to 50 entries (maximum
200). A `continuation` includes owner, cursor, expiry and snapshot/live semantics.
Use that owner's `operation_get` with the result's `operation_id` and cursor.
For core help, use `loa_core_help` with `topic: "cursor:<cursor>"`; an oversized
core result ID is retrieved by passing that ID verbatim as `topic` (the ID itself
begins with `result:`).

An oversized record supplies `entry_result_id`. Retrieve it through the owner
operation tool. JSON chunk pages contain `json_text`: concatenate every chunk,
then decode the complete JSON. Nested result references use the same rule. The
adapter never substitutes a silently truncated tensor or file record for the full
result. Retained legacy diff IDs can still be read with `workspace_result`.

Search and directory listing cursors resume **unvisited work** as well as page
already found matches. Use `loa_search_next` with both query ID and cursor;
use `loa_files_list` with its cursor for directory traversal. Continue until no
continuation remains. `scan_complete` differs from `coverage_complete`: unreadable
files, oversized lines and excluded binary text are reported. Cursors last 24 hours;
expiry is a conflict, never an empty successful search. Changed cached text is
withheld; removed or newly inaccessible paths are not returned.

In `name` and `metadata` modes, `regex: true` applies a ripgrep expression to
each basename. For example, use `"query": "^(README|CHANGELOG)[.]md$"` with
`"case_sensitive": false` to match either filename. Without regex, a query
matches a literal substring or a shell-style pattern.

`loa_search_index_refresh` indexes all or selected paths in one named location.
Subsequent name and metadata searches use overlapping index entries as early
candidates and check current permissions, size and modification time on disk.
The optional `index` result gives each participating location's generation,
observation time, indexed paths and skipped count (unknown for older indexes).
Continue with the search cursor to include
new files and unindexed directories. `use_index: false` selects a direct scan.
Text searches and directory listings always read the filesystem directly.

## Operations, cancellation and recovery

Long work runs in an independent ordinary-user process with a durable journal.
A returned `operation` names the owning module and persistent operation ID. Poll
`loa_<owner>_operation_get`; request cancellation through its `operation_cancel`.
Cancellation preserves completed effects and recovery records. Native utility
process groups are stopped on cancellation/timeout. It does not cancel unrelated
applications or another inference caller's work.

Reuse **one idempotency key per logical action** after a timeout or lost reply.
The key is bound to its owner and arguments. A different request with that key
conflicts. Operations survive MCP disconnection. A dead worker is reconciled
against supported backend state; uncertain actions are not automatically repeated.
A returned unknown/partial outcome needs inspection before a new action.

Plans expire after one hour; result/query cursors after 24 hours. Operation and
undo records remain retained for recovery and are not automatically replayed or
purged. Usage metadata is capped at 10,000 rows and includes tool/status/duration,
never raw arguments or model/file contents. Private operation journals do contain
arguments and necessary recovery data; they are not telemetry. Keep the configured
state directory private. Restore/retained-copy paths deliberately retain bytes.

## Useful workflows

**Inspect process resource use.** Call
`loa_core_snapshot({"areas":["host","processes"]})` for host context and a
roughly one-second CPU measurement. A process at 100% used one logical CPU
during the interval. RSS is the resident memory at the second scan, in bytes.
Track a process instance using boot ID, PID, and start time. A new process
can have a null CPU rate. The result returns up to ten entries from each
of the CPU and RSS rankings, with duplicates removed. Check the scan counts
and `truncated` before drawing conclusions about omitted processes.

**Find and revise documents:** capabilities → search find/next → files read/stat
→ files edit with expected revision → inspect result → files undo if needed.
Edits accept exact text and an expected occurrence count. Batches report partial
reads. Authorized symlinks, hardlinks and mounted data are usable. Actual credential
and control paths remain protected by the established location policy.

**Move a large binary directory:** files transfer with a stable key → operation
get → retain undo ID. Copies stream and verify hashes; destination publication
never overwrites a concurrent file. Moves retain the original copy for recovery.
Interrupted work exposes a transaction through files history/recover. Inspect,
resume or roll back it; later conflicting files are preserved. Trash is recoverable
adjacent storage, not permanent erasure or immediate disk reclamation. Directory
creation can be undone while the directory remains empty.

**Inspect formats:** files inspect for PDF/image/archive metadata, files extract
for exact regular archive members, files query for a bounded read-only SQLite
query. All selected archive paths are checked before extraction. Traversal and
link members are rejected; completed files have a recovery record. SQLite writes,
ATTACH and extension loading are unavailable in the query interface.

**Change ordinary configuration:** config discover/get → choose a scalar leaf →
config set with revision → inspect saved value → undo if required. JSON, JSONC,
YAML, TOML and INI preserve unrelated text, comments and secret bytes. Reset removes
the selected override. Ambiguous YAML aliases/complex flow resets and unsupported
syntax fail before saving. Redaction markers cannot be written back as secrets.
Generic setters do not certify runtime precedence. App/daemon adapters add the
configured precedence and restart semantics; desktop adapters read effective state.

**Manage software:** apps list/search/sources → package plan → package apply →
operation get. User Flatpak install/update/reinstall repair/remove use a real
transaction. Planning lists exact app, runtime and related refs, commits and size
estimates; the backend ready callback rejects a changed transaction before deploy.
Removal retains user data unless `remove_data` was explicitly selected. Selected
app data removal retains a recovery path. Source descriptors use signature
verification; HTTPS and signed local descriptors are supported. System packages
produce a user handoff. Source removal leaves installed app data intact.

**Manage applications:** list running processes → describe/launch → close the
selected process start identity. Persistent launch survives client disconnect;
launcher acceptance is distinguished from application/window readiness. Graceful
close sends SIGTERM, force sends SIGKILL; unsaved state is unknown. Processes
belonging to an actual user service route to daemon management. Autostart writes a
user desktop override and does not launch immediately. Session-lifetime launch is
unsupported because desktop launchers may reuse existing processes.

**Manage Wine applications:** runners → prefixes/create → install plan/apply →
operation get/logs → launch → inspect the UI → create shortcut. Use config,
registry and drive tools for their respective settings. Clone manager-owned
prefixes instead of taking them over. See [loa-wine](../wine/guide.md).

**Manage services, including inferenced:** daemons list/inspect → exact lifecycle
action → operation get → readiness. Runtime state, startup enablement, public
protocol readiness and workload readiness are separate. Unsupported reload never
falls back to restart. Ordinary services follow their native systemd shutdown policy. inferenced and
services explicitly marked `requires_drain` need an admission/drain mechanism for
active-work preservation; absent that mechanism, an explicit immediate/force
request must name the interruption scope. Socket/timer reactivation is reported.
Self-restart from within the target control group returns an independent-supervisor
handoff. Unit installation validates a declarative user-service template before
saving; it neither starts nor enables the service. Maintenance records preserve
unit definition/readiness evidence and state their rollback limits.

Logs support bounded reads, journal cursors and reconnectable follow subscriptions.
`operation_get` polls new records; cancellation closes that subscription. Cursor
rotation/gaps produce an explicit journal error. No always-running log collector
is installed.

**Use local models:** inference status/models/describe → run → operation get.
Inputs are checked against the model's schema, media uses scoped files or inline
base64 and the shared upload API, and receipts retain immutable execution identity.
Model output is generated data. It never becomes a curated memory record implicitly.
Residency uses caller-owned daemon pins; releasing LOA's pin does not evict others.
The daemon retains ownership of scheduling, preprocessing and execution.

**Prepare or acquire models:** package plan → acquire when remote assets are needed
→ package prepare → register/update with the complete expected name binding.
Source revisions are pinned, local files are hashed, durable uploads resume from
the daemon's verified offsets, and phase/progress observations come from its jobs.
Acquisition and preparation do not publish a name automatically. Prepared portable
local bundles use `packages.import`; uncertified bundles require local source and
reference evidence. Raw local sources use the daemon's supported installed recipe.
Hugging Face acquisition uses the existing client runtime explicitly; it is not a
new daemon. Missing acquisition does not disable already registered models.

**Install a catalog model.** Call `loa_inference_component_catalog` to see the
models and optional runtimes offered by your installed version of `inferenced`.
Use `loa_inference_component_install` with `kind: "model"`, the catalog ID,
and an idempotency key. The component manager installs the required runtime,
fetches the pinned model and registers it on the configured daemon. Use
`kind: "component"` to install a runtime on its own. For either kind, select
`gpu` or `cpu` with the optional `device` argument. Poll `loa_inference_operation_get` with the returned operation
ID. After installation use `loa_inference_describe` with the registered name for
the input schema and supported capabilities.

The public InferenceD distribution provides `hf-infget` for installing models.
The optional LOA component tools require the separate `inference-components`
interface. When present the MCP server finds that executable on PATH. An operator may set
`inference.components_cli` to its absolute path in the private `family.json`
beside `workspace.json`. Model installation uses the configured inference socket
and requires access to its registration control socket.

For a model that advertises tool calling, pass the tool schemas to
`loa_inference_run`. An assistant reply may propose calls with identifiers and
arguments. The caller chooses which proposals to execute and returns each result
in a tool message with the matching identifier. LOA forwards tool definitions
and call arguments as data.

The model catalog and runtime live in [InferenceD](https://github.com/cj-torres/inferenced).

The installed inferenced 0.4 backend publishes names with atomic
`registration.commit`. LOA update uses that complete-binding comparison and reports
the method, rather than claiming a separate activate API. Defaults changes require
a retained caller-owned prepared handle because this backend has no standalone
default setter. Global drain and eviction of other callers are not advertised.

**Inspect disks and clean selected files:** storage volumes → usage/health → inspect
holders → attach/unmount/eject when the session is already authorized. Usage reports
logical and allocated bytes, counts hardlinks once and labels unknown shared extent
accounting. Cleanup plans retain recoverable trash and report zero immediate
reclaimed bytes. Nested database/model/repository/backup resources route to owners.
No formatter, partitioner, force-unmount or grant-changing operation is included.

**Desktop resources:** audio get → set volume/mute/default/stream route → read back
and use returned undo actions. Display get → apply trial → real on-screen visibility
confirmation, otherwise an independent process restores the old layout on timeout.
A backend success response cannot keep the layout. X11 windows use EWMH/GDK;
unsupported Wayland window/display control leaves other desktop capabilities usable.
Preferences cover appearance, input, accessibility, notifications, power and MIME
default applications. Peripheral listing never captures media. Bluetooth pairing
uses the real session agent; scanning and printing require an explicit device action.
Print cancellation checks job ownership.

In `loa_core_capabilities`, the desktop and daemon modules report session probes
under `availability.session`. Check X11, the Wayland compositor socket, the user
bus and the systemd user manager when a backend is installed but unreachable.
`loa_desktop_display_events` reads connector observations from the Xorg log or
system journal even when the display server is inaccessible. Use `previous: true`
for the rotated Xorg log or previous journal boot. An Xorg timestamp is monotonic
seconds from its log. Journal timestamps are UTC. The first observed state of
each connector is labeled separately from transitions. Coverage depends on the
driver logging events and the records available to the current user.

**Connectivity:** network snapshot/connections work from ordinary interface/socket
observations, including partial results when NetworkManager is unavailable.
Diagnose only the requested host/URL, separating DNS, TCP, TLS and HTTP failures;
redirects do not broaden probes. Profile reads omit credentials. Only ordinary
user-profile settings are writable, and activation checks session authority and
remote-session risk before action.

**Query websites:** web fetch → operation get → web read/query the retained response.
The trusted UI requests approval when the active policy requires it. In a JSON
array, use row-relative filter pointers and select the fields to return. Save
retained bytes with `loa_web_save` or stream a larger GET to a new scoped file
with `loa_web_download`. Local queries and exports send nothing.
Explicit HTTP bodies, methods and headers use request plan → request send. No
redirects, browser state, script resources or inferred consent are followed. See
[the web guide](../web/guide.md) and [permission specification](../web/specification.md).

## Trusted configuration and integration

The existing `workspace.json` defines named canonical locations, limits and private
state. Optional sibling `family.json` must be user-owned with mode 0600. It selects
an established inference public socket and explicit application/service setting bindings:

```json
{
  "inference": {"socket": "/absolute/path/to/inference.sock", "job_timeout_ms": 600000},
  "applications": {
    "org.example.Editor": {"target": {"location": "documents", "path": "editor/settings.jsonc"}, "precedence": "selected user override", "restart_required": false}
  },
  "daemons": {
    "example.service": {"target": {"location": "documents", "path": "service/settings.toml"}, "allowed_keys": [["verbosity"]], "restart_required": true}
  }
}
```

Do not add inferenced's operator grants, runtime commands or state/socket paths to
ordinary editable setting keys. There is no endpoint override in inference tool
arguments. The public/control connection uses the already established identity;
LOA never edits grants to make a call succeed. Multiple detected inference sockets
require an explicit configured choice.

## Install and verify

Use Python 3.12+ with the project's MCP, jsonschema and PyYAML dependencies and
`inference-client>=0.4.0,<0.5`. The 0.4.1 client can transfer large local assets
by file descriptor to a daemon advertising `asset_fd_v1`. The Python environment selected at install time supplies the MCP dependencies. Desktop helpers use
system Python with the installed GI/GDK/Flatpak bindings. Missing hardware/backends
produce scoped capability results; no package installation occurs as a read side
effect.

Run `deploy/install_workspace.py` as the ordinary user. An upgrade preserves the
existing configuration/state and atomically changes the versioned `current` link.
`--inference-socket` records an explicit existing public endpoint. Reconnect an MCP
client to pick up the new release and tool list. The installer does not touch
`/opt`, system units, the semantic database or the client's MCP configuration.

See the [verification instructions](validation.md), [tool reference](tools.md)
and [contributor instructions](../../AGENTS.md).
