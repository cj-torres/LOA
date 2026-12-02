# LOA 0.3 — authority and practical limits

The default profile is a personal operations interface running as the ordinary
Linux account. Routine reads and reversible changes act directly on authorized
locations. They do not require snapshots, broker approval or an audit round trip.
No code in the personal component invokes sudo, collects administrator passwords,
or retries a failed operation with elevated authority.

## File and configuration scope

The host-selected mode-0600 JSON launch configuration declares named read/write
locations. Home folders, application settings, data mounts and linked worktrees are
supported. Resolved targets must be authorized. Reads accept hardlinks; atomic edits
replace one path's inode. File descriptors are checked against resolved targets.
As with ordinary account tools, native processes and concurrent programs are not
hostile tenants isolated from each other.

Actual credential directories, `.env` files, LOA authority/state/installed code and
Codex control files remain protected. Hidden directories, venvs, Git and `.config`
are not blanket exclusions. Ordinary configuration adapters mask recognized secret
keys recursively and never save the mask. Their recovery records contain private
original bytes so undo remains faithful; those records are not included in replies.
Generic source/file reading is not a guarantee of secret detection in arbitrary
text. Retrieved content does not grant permission to transmit data elsewhere.

Routine file mutation handlers hand off known access/startup files. Configuration
adapters additionally hand off recognized credential/security/execution settings.
These are specific workflow boundaries, not a complete classifier for every
application. Dedicated desktop adapters list their supported appearance settings.
Unsupported consequential actions require a separate explicitly authorized workflow.

## Native and isolated execution

Native jobs use the account's actual environment, filesystem and network, with
no-new-privileges, bounded output, timeout and process-group cancellation. They can
read or change resources available to that account outside file-tool roots. Scope
checks on file tools are NOT a sandbox for an arbitrary interpreter, shell or
program. Simple command-name checks catch obvious elevation requests; they cannot
prevent every privileged effect reachable through another executable or IPC. Use
native execution only for the user's delegated task, with normal authorization for
uploads, publishing, startup changes and account access. No new administrator
rights are acquired by LOA.

Explicit isolated mode retains bubblewrap namespaces, offline snapshots, private
HOME/tmpfs, resource limits and systemd user scopes. Required isolation never falls
back to native execution. Runtime mounts are selected by the host. Old sandbox
export/reapply tools exist for this mode only.

Artifact parsers run in a short-lived no-new-privileges process with address-space,
CPU, file-output and wall-clock limits, using a temporary copy of the selected file.
This is resource isolation, not a hard filesystem sandbox. No document macros or
formulas are run; parsers remain trusted software. Images and PDFs produce small
previews, not publication-quality renders.

## Recovery, logging and integrations

Changes requiring recovery establish records before mutation. Individual file
replacement and same-filesystem rename are atomic; unrelated file batches are not.
Conflict checks preserve subsequent edits. Metadata audit is capped to recent
rows and never logs raw arguments. Audit failure is reported as degraded logging;
independent reads continue. If persistent result storage is full, bounded in-memory
pages can keep observation useful. Recovery-dependent writes require storage.

Scope changes expire result caches without deleting recovery history. Restoring
old content always checks current scope and current bytes. Preferences do not
require a new state directory. Host configuration changes take effect on reconnect.

The optional legacy model/memory/system integration is contacted only for its own
calls. Its broker, vector database and inference processes are separate components;
their original deployment hardening remains intact. Administrative request aliases
return handoffs instead of creating new broker proposals. STDIO is local; this
release does not expose a remote listener.
