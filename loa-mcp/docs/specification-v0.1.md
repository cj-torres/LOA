# Local Model Operations Appliance

## Product and Engineering Specification

**Status:** Draft for implementation<br>
**Version:** 0.1<br>
**Date:** 2026-09-08<br>
**Working name:** Local Operations Appliance (LOA)

---

## 1. Executive summary

The Local Operations Appliance gives a potentially weak, locally hosted language model useful access to a Linux computer without trusting the model to understand security boundaries or safely compose shell commands.

The appliance exposes a deliberately small set of structured tools for:

- Performing routine system diagnostics.
- Inventorying files, services, packages, hardware, processes, storage, and networking.
- Reading explicitly approved files and directories.
- Searching a local semantic knowledge store.
- Proposing higher-risk actions such as changing services, editing or deleting files, installing applications, and applying updates.
- Requesting human approval for an exact privileged plan.
- Executing only the exact approved plan, once, with a complete audit trail and recovery information.

Safety is enforced by operating-system permissions, read-only mounts, typed tool interfaces, allowlists, a fail-closed policy engine, and an approval broker. The model's prompt, reasoning ability, tool annotations, and promises to behave are not security controls.

The initial implementation SHOULD combine:

- A fixed-tool host diagnostics service modeled on Agentic DevOps `host-mcp`.
- A filesystem MCP constrained by read-only bind mounts and an exposed-tool allowlist.
- A systemd-specific service using Polkit for authorization.
- A purpose-built Local Operations Broker for all mutating or privileged actions.
- A local Qdrant vector database stored on a dedicated local drive.
- An official Qdrant MCP endpoint configured as query-only for the model.
- An optional MCP gateway for tool filtering, rate limiting, containment, and centralized audit correlation.

---

## 2. Goals

The system SHALL:

1. Make simple, safe operations easy enough for a weak model to select and invoke correctly.
2. Permit broad observation without silently granting broad mutation authority.
3. Separate read-only, mutating, destructive, and privileged capabilities.
4. Require deliberate human authorization for serious changes.
5. Bind authorization to exact normalized operations rather than natural-language intent.
6. Use the host operating system as a final enforcement boundary.
7. Make every consequential decision and operation attributable and auditable.
8. Fail closed when configuration, identity, authorization, validation, or audit infrastructure is unavailable.
9. Keep private documents, embeddings, tool results, and credentials local by default.
10. Support recovery from mistaken or interrupted mutations wherever technically possible.
11. Store semantic indexes on a dedicated local drive without making that drive the sole copy of irreplaceable source data.
12. Remain understandable and maintainable by one technically capable operator.

---

## 3. Non-goals

The initial system SHALL NOT attempt to provide:

- An unrestricted local or remote root shell.
- General-purpose arbitrary command execution.
- Fully autonomous system administration.
- Autonomous modification of bootloaders, kernels, firewall policy, disk partitioning, encryption, users, groups, SSH trust, package repositories, or authentication configuration.
- A guarantee that model output is correct or free from prompt injection.
- A replacement for backups, endpoint security, host hardening, or normal system administration.
- High availability for the vector database.
- Multi-tenant hostile-user isolation in the first release.
- Automatic elevation based only on model confidence or textual risk classification.
- The ability for the model to approve its own requests or change its own authorization policy.

---

## 4. Design principles

### 4.1 Tools, not shell

The preferred interface is a small typed operation such as:

```text
service_status(unit="qdrant.service")
```

not:

```text
shell(command="systemctl status qdrant | tail -100")
```

No tool SHALL accept a shell program, command substitution, pipeline, redirect, heredoc, interpreter body, or arbitrary command string unless it is isolated in a disposable sandbox explicitly outside the trusted host-management path.

### 4.2 Deny by default

An unconfigured tool, path, unit, package source, action, caller, or collection SHALL be unavailable. Missing or invalid policy SHALL prevent startup or cause the affected request to be denied.

### 4.3 Least privilege

Each component SHALL run under its own dedicated unprivileged account where practical. Components SHALL receive only the filesystem paths, credentials, network destinations, Linux capabilities, devices, and IPC endpoints they require.

### 4.4 Separate observation from action

Read-only tools and mutation tools SHALL be served through logically separate capability surfaces. A failure or compromise in a diagnostic component SHALL NOT automatically grant mutation authority.

### 4.5 Human approval is exact and ephemeral

Approval SHALL apply to one canonical plan, with a short expiration and replay protection. Approval of one package, path, unit, action, version, or argument set SHALL NOT authorize a related operation.

### 4.6 Reversibility first

Where possible, destructive-looking operations SHALL initially be implemented as recoverable operations: quarantine instead of deletion, staged edits instead of direct writes, snapshots before data changes, and transaction previews before package installation.

### 4.7 Weak-model ergonomics

Tool names, inputs, outputs, and errors SHALL be concrete, bounded, consistent, and difficult to misuse. The model SHALL not need to infer Linux command syntax, quoting rules, service-manager semantics, filesystem normalization, or privilege requirements.

### 4.8 Defense in depth

Client-side tool filtering and MCP annotations are usability aids. Security SHALL also be enforced at the MCP server, process, filesystem, container, Polkit or sudo policy, and network layers.

---

## 5. Users and actors

### 5.1 Human operator

The owner or administrator of the machine. The operator:

- Configures policy and allowed resources.
- Reviews and approves or denies serious operations.
- Can inspect audit logs and recover quarantined files.
- Controls trusted-document ingestion.
- Can stop the appliance independently of the model.

### 5.2 Local model

An untrusted or only partially trusted caller. The model MAY be weak, confused, prompt-injected, repetitive, or unable to reason reliably about side effects. It SHALL receive no authority solely because it runs locally.

### 5.3 Indexer

A non-interactive local service that reads explicitly configured source directories, chunks supported content, creates embeddings locally, and writes to approved vector collections. It SHALL be distinct from the model-facing query endpoint.

### 5.4 Operations broker

The policy enforcement and transaction coordinator for mutating actions. It SHALL normalize requests, validate policy, generate plans, receive out-of-band approval, execute approved operations, record results, and initiate recovery when needed.

### 5.5 Privileged helpers

Small operating-system-integrated executors authorized through Polkit or narrowly scoped sudoers rules. Helpers SHALL expose fixed actions rather than arbitrary argv.

---

## 6. Trust and threat model

### 6.1 Assumed threats

The system SHALL assume:

- The model can produce arbitrary tool inputs.
- Tool results and indexed documents can contain prompt injection.
- A malicious document may try to induce data disclosure or privileged actions.
- The model may repeat an operation after a timeout.
- The model may confuse similarly named hosts, files, packages, units, or collections.
- A local unprivileged process may attempt to call a network-exposed MCP endpoint.
- A dependency or MCP server may be compromised.
- Configuration mistakes may accidentally broaden access.
- Symlinks, bind mounts, path traversal, archive contents, and filesystem races may be used to escape path restrictions.
- Environment variables and logs may accidentally reveal credentials.
- Power loss or process termination may occur during a mutation.

### 6.2 Trusted computing base

The initial trusted computing base consists of:

- The Linux kernel and host security configuration.
- The container runtime, if used.
- Polkit or narrowly scoped sudoers configuration.
- The Local Operations Broker and privileged helper code.
- Operator-owned policy and approval interface.
- The selected diagnostics, filesystem, systemd, and vector services at pinned versions.

The model, indexed content, retrieved text, arbitrary MCP metadata, tool descriptions from unreviewed servers, and model-generated memories SHALL be treated as untrusted.

### 6.3 Security boundary hierarchy

From strongest to weakest, enforcement SHOULD be placed in this order:

1. Kernel and operating-system permissions.
2. Dedicated Unix accounts, groups, namespaces, and read-only mounts.
3. Polkit or fixed privileged helpers.
4. Server-side typed validation and allowlists.
5. Approval broker and signed single-use plans.
6. MCP gateway filtering, quotas, and audit correlation.
7. MCP annotations and client confirmation UI.
8. Model prompts and behavioral instructions.

No lower layer SHALL be treated as a substitute for a feasible higher layer.

---

## 7. Capability tiers

### Tier 0: public health

Permitted without approval and without sensitive data:

- Appliance component health.
- Version and policy revision identifiers.
- Whether each capability is configured and available.
- Aggregate tool quotas and non-sensitive status.

### Tier 1: observation

Permitted without per-call human approval, subject to scope and rate limits:

- CPU, memory, storage, load, temperature, and I/O diagnostics.
- Process, service, mount, package, hardware, and network inventory.
- Bounded log and journal queries.
- Reading and searching allowlisted read-only directories.
- Querying approved read-only vector collections.

### Tier 2: low-risk local mutation

Disabled initially or restricted to a dedicated scratch area:

- Creating files within an explicit model scratch directory.
- Adding records to an untrusted scratch-memory collection.
- Clearing the model's own ephemeral cache.

Tier 2 MAY be auto-approved only when the operation is confined by an operating-system boundary and has no path, symlink, executable, or network escape.

### Tier 3: approved administrative mutation

Requires an exact human-approved plan:

- Starting, stopping, restarting, reloading, enabling, or disabling approved services.
- Installing, upgrading, or removing approved repository packages.
- Applying an approved file edit.
- Moving a file into quarantine.
- Restoring a quarantined file or previous configuration version.
- Applying approved non-disruptive system updates.

### Tier 4: prohibited operations

Unavailable in the initial release:

- Arbitrary root commands or scripts.
- Hard deletion outside managed quarantine expiration.
- Disk partitioning, formatting, RAID changes, or encryption changes.
- Kernel, initramfs, bootloader, firmware, or secure-boot changes.
- Firewall flushes or unrestricted network-policy changes.
- User, group, credential, SSH-key, PAM, or sudoers changes.
- Adding package repositories or installing packages from URLs or local artifacts.
- Disabling audit, approval, authentication, containment, or the operations broker through MCP.
- Editing the appliance's own policy through model-accessible tools.

---

## 8. Logical architecture

```text
┌─────────────────────────────────────────────────────────────┐
│ Local model runtime                                         │
│ No direct shell, sudo, Docker socket, or unrestricted files │
└──────────────────────────────┬──────────────────────────────┘
                               │ local MCP over stdio or UDS
                    ┌──────────▼──────────┐
                    │ MCP policy gateway │
                    │ allowlist, quotas, │
                    │ response caps, log │
                    └──────┬────┬────┬───┘
                           │    │    │
             ┌─────────────┘    │    └────────────────┐
             ▼                  ▼                     ▼
   ┌─────────────────┐ ┌─────────────────┐  ┌──────────────────┐
   │ Host diagnostics│ │ Read-only files │  │ Vector query MCP │
   │ Fixed operations│ │ Read-only mounts│  │ qdrant-find only │
   └─────────────────┘ └─────────────────┘  └────────┬─────────┘
                                                     │ read-only key
             ┌───────────────────────────────────────▼─────────┐
             │ Qdrant on dedicated local block device          │
             │ Trusted, inventory, incident, and scratch data   │
             └──────────────────────────────────────────────────┘

                    model requests a serious action
                               │
                    ┌──────────▼──────────┐
                    │ Operations Broker  │
                    │ validate and plan  │
                    └──────────┬──────────┘
                               │ pending approval
                    ┌──────────▼──────────┐
                    │ Local operator UI  │
                    │ out-of-band auth   │
                    └──────────┬──────────┘
                               │ signed exact plan
                    ┌──────────▼──────────┐
                    │ Fixed privileged   │
                    │ helpers / Polkit   │
                    └──────────┬──────────┘
                               ▼
                      systemd / files / packages
```

---

## 9. Component requirements

### 9.1 MCP policy gateway

The gateway SHALL:

- Expose only explicitly configured servers and tools.
- Use exact server-and-tool identifiers rather than description heuristics for authorization.
- Deny unknown tools.
- Enforce per-tool request and output-size limits.
- Enforce global and per-tool rate limits.
- Correlate calls with a session ID and audit event ID.
- Avoid inheriting the full launcher environment.
- Pass only explicitly named environment variables to child MCP servers.
- Redact secrets from gateway logs.
- Refuse duplicate or colliding tool names.
- Be optional as an availability dependency; server-side controls SHALL remain authoritative.

If Docker MCP Gateway is used, it SHOULD run MCP servers with `no-new-privileges`, explicit CPU and memory limits, no ambient host environment, restricted network access, and minimal read-only mounts.

### 9.2 Host diagnostics service

The diagnostics service SHALL:

- Invoke fixed argv arrays without a shell.
- Validate every parameter using types, enumerations, patterns, ranges, and maximum lengths.
- Provide a read-only profile suitable for continuous use.
- Cap execution time and output size.
- Avoid commands with argument-level execution facilities unless every unsafe argument form is rejected.
- Record tool, normalized arguments, execution duration, exit status, truncation, and policy revision.
- Run as an unprivileged `loa-diagnostics` user.
- Avoid membership in `docker`, `disk`, `shadow`, or other privilege-bearing groups unless explicitly enabled and documented.

Required diagnostic tools:

| Tool | Required behavior |
|---|---|
| `system_summary` | Kernel, distribution, uptime, load, memory and storage summary. |
| `cpu_status` | Utilization, load, pressure and top CPU consumers. |
| `memory_status` | RAM, swap, pressure and top memory consumers. |
| `storage_status` | Filesystem usage, inode usage, mount type and read-only state. |
| `disk_health` | Bounded SMART/NVMe health summary for approved devices. |
| `process_list` | Bounded process inventory with stable fields and filters. |
| `service_list` | Installed/running/failed units with filters. |
| `service_status` | Read-only details for one normalized unit name. |
| `journal_query` | Time-bounded, line-bounded log query with unit and severity filters. |
| `network_summary` | Interfaces, routes, DNS state and listening sockets. |
| `package_inventory` | Installed package name, version, source and architecture. |
| `hardware_inventory` | CPU, memory, disks, PCI/USB summary without raw secret-bearing data. |

### 9.3 Read-only filesystem service

The filesystem service SHALL:

- See only operator-configured bind mounts.
- Receive source mounts as read-only at the kernel or container layer.
- Canonicalize paths, resolve symlinks, and verify containment before opening a file.
- Never accept a path outside a configured root.
- Never follow a symlink that resolves outside a configured root.
- Support file size, line count, recursion depth, result count, and execution-time limits.
- Identify binary files before attempting text decoding.
- Avoid returning device files, sockets, FIFOs, or procfs-like dynamically generated secrets.
- Make path scope visible through a read-only capability-inventory tool.

Initially exposed tools SHALL be limited to:

- `list_roots`
- `list_directory`
- `directory_tree`
- `search_names`
- `search_text`
- `file_metadata`
- `read_text`
- `read_text_range`
- `read_multiple_text_files`

The model SHALL NOT receive filesystem write, edit, move, delete, ownership, permission, or archive-extraction tools through this service.

### 9.4 Systemd service

The systemd component SHOULD use `openSUSE/systemd-mcp` or an equivalently structured D-Bus implementation.

Read-only access SHALL include:

- Listing and filtering units.
- Reading unit status and selected properties.
- Reading bounded journal entries.
- Checking whether restart or reload is recommended.

Mutations SHALL:

- Flow through the Operations Broker.
- Be limited to explicitly configured unit/action pairs.
- Use D-Bus and Polkit or fixed helpers, not a general shell.
- Return the systemd job identifier and terminal result.
- Apply a timeout without assuming timeout means failure.
- Reconcile final unit state after an interrupted or timed-out request.

### 9.5 Local Operations Broker

The broker is the core security component. It SHALL:

- Be the only model-accessible route to administrative mutation.
- Expose proposal tools separately from execution state.
- Canonicalize all identifiers and targets before policy evaluation.
- Generate a human-readable and machine-readable execution plan.
- Hash the canonical plan.
- Store the plan in a local state database.
- Require out-of-band operator approval.
- Bind approval to the plan hash, caller, policy revision, and expiration.
- Use a cryptographically random nonce.
- Accept each approval only once.
- Reject changed, expired, cancelled, already executed, or policy-stale plans.
- Execute only fixed helper operations.
- Capture preconditions and verify they still hold immediately before execution.
- Record stdout and stderr only when safe; otherwise record bounded digests and structured results.
- Produce an explicit terminal state.
- Provide recovery instructions or a recovery tool when supported.

The broker SHALL NOT expose an MCP tool that approves, edits, signs, or broadens a plan.

### 9.6 Approval interface

Approval SHALL occur outside the model's MCP channel using one or more of:

- A localhost-only web UI protected by fresh operator authentication.
- A native Polkit prompt.
- A local TTY confirmation displaying the complete plan.

The approval UI SHALL display:

- Requested action and initiating model/session.
- Exact normalized targets and parameters.
- Risk tier.
- Precondition state.
- Predicted side effects.
- Files, services, and packages affected.
- Diff, package transaction, or quarantine destination as applicable.
- Recovery or rollback plan.
- Plan expiration.
- Whether the operation interrupts networking, the model runtime, or the appliance.

Approval UI buttons SHALL be explicit: `Approve once`, `Deny`, and where safe `Cancel request`. There SHALL be no default `always allow` action for Tier 3 operations.

### 9.7 Privileged helpers

Each helper SHALL:

- Perform one narrowly defined class of action.
- Revalidate canonical inputs independently of the broker.
- Read policy from a root-owned, non-model-writable location.
- Reject extra arguments and unknown fields.
- Use safe OS APIs or direct argv execution without a shell.
- Drop privileges as soon as possible.
- Emit structured results suitable for audit correlation.

The initial helper set SHOULD include:

- `loa-service-helper`
- `loa-file-helper`
- `loa-package-helper`
- `loa-update-helper`

---

## 10. Mutation specifications

### 10.1 Service actions

Proposed interface:

```json
{
  "tool": "request_service_action",
  "unit": "qdrant.service",
  "action": "restart",
  "reason": "Service is unhealthy after three failed health checks"
}
```

Requirements:

- `unit` SHALL match an allowlisted canonical unit name.
- Aliases SHALL resolve before approval.
- `action` SHALL be an enumeration configured per unit.
- The plan SHALL include current state and expected post-state.
- Stop, disable, mask, and restart SHALL be classified separately.
- Critical units SHALL be permanently denied unless deliberately added by the operator.

### 10.2 File edits

Requirements:

- The model SHALL propose complete replacement content or a structured patch.
- The broker SHALL resolve the final path and reject symlink escapes.
- The plan SHALL record inode or file identity where available, size, mode, owner, and pre-edit hash.
- The approval UI SHALL show a bounded unified diff.
- Execution SHALL fail if the pre-edit hash changed after approval.
- The helper SHALL write to a temporary file on the same filesystem, preserve required metadata, validate the result, create a backup, fsync as appropriate, and atomically rename.
- Validators SHOULD be supported for JSON, YAML, TOML, systemd units, sudoers fragments, nginx configuration, shell syntax, and application-specific formats.
- The original SHALL remain untouched if validation fails.

### 10.3 File deletion

The default delete operation SHALL be quarantine, not unlink.

Requirements:

- The source path SHALL be canonicalized and policy checked.
- Mount points, filesystem roots, home roots, configured source roots, devices, sockets, and the appliance's own state SHALL be denied.
- The plan SHALL include type, size, owner, modification time, hash where feasible, and destination.
- Execution SHALL move the target to a root-owned quarantine directory on the same filesystem when possible.
- Quarantine metadata SHALL preserve original path and operation ID.
- Restore SHALL require approval if it overwrites an existing target.
- Permanent deletion SHALL occur only through an operator-configured retention process, not a model-facing MCP tool.

### 10.4 Application and package installation

Requirements:

- Initial support SHOULD target exactly one native package manager for the host distribution.
- Package identifiers SHALL be parsed as names, not command fragments.
- Versions MAY be permitted using a strict package-version grammar.
- Only already configured, operator-trusted repositories SHALL be used.
- Repository addition, arbitrary URLs, local package files, scripts, and package-manager option injection SHALL be denied.
- The broker SHALL obtain a dry-run transaction showing installs, upgrades, removals, disk impact, download size, source repository, signatures, and service restarts.
- Approval SHALL bind to the complete resolved transaction, not merely the requested top-level package.
- Execution SHALL abort if the resolved transaction changes after approval.
- Unexpected removals, downgrades, unsigned packages, held-package changes, or protected-package changes SHALL be denied.
- Flatpak user installs MAY be implemented as a separate lower-risk capability if remotes and application IDs are explicitly allowlisted.

### 10.5 System updates

Requirements:

- Checking for updates SHALL be read-only.
- Applying updates SHALL require approval of the resolved transaction.
- Security-only and general updates SHALL be distinct actions.
- Kernel, bootloader, firmware, or major-version transitions SHALL remain prohibited initially.
- The plan SHALL state whether restart or reboot may be required.
- Reboot SHALL always require a separate approval.

---

## 11. Plan and approval state machine

```text
RECEIVED
   │ validation succeeds
   ▼
PLANNED ───── policy denies ─────► DENIED
   │
   ▼
PENDING_APPROVAL ── operator denies ─► DENIED
   │                  expires ───────► EXPIRED
   │                  cancels ───────► CANCELLED
   │ operator approves exact plan
   ▼
APPROVED
   │ preconditions/policy unchanged
   ▼
EXECUTING ─────────── failure ───────► FAILED
   │                                     │
   │ success                             └─► RECOVERY_AVAILABLE
   ▼
SUCCEEDED
```

Requirements:

- All state transitions SHALL be append-only audit events.
- `APPROVED` SHALL NOT be reusable after an execution attempt begins.
- A caller retry SHALL return the existing operation state rather than start a duplicate.
- Approval expiration SHOULD default to five minutes and SHALL be configurable by action class.
- Policy changes SHALL invalidate pending and approved but unexecuted plans.
- A timeout SHALL transition to `UNKNOWN` until reconciliation determines the final system state.

---

## 12. Vector memory subsystem

### 12.1 Purpose

The vector subsystem provides semantic retrieval for trusted documentation, system inventory, incident history, and optional untrusted model scratch memory. It is not the authoritative store for source documents.

### 12.2 Selected database

Qdrant is the preferred initial implementation because it:

- Runs locally as a service or embedded local database.
- Persists to a configurable local path.
- Provides full and read-only API keys.
- Supports local embedding through the official MCP service.
- Has an official MCP implementation with a two-tool interface.
- Can remove the store tool with `QDRANT_READ_ONLY=true`.

### 12.3 Separation of query and ingestion

The model-facing MCP SHALL:

- Run with `QDRANT_READ_ONLY=true` for trusted collections.
- Authenticate with a Qdrant read-only credential when using daemon mode.
- Expose semantic find but not store, update, delete, collection management, snapshots, or administrative APIs.
- Bind locally using stdio, a Unix-domain socket, or loopback only.

The indexer SHALL:

- Use a distinct full-access credential.
- Read only configured source roots.
- Write only configured collections.
- Record source path, source hash, chunk identity, embedding model, ingestion time, and trust class.
- Remove or replace stale chunks deterministically when source content changes.

### 12.4 Collection model

Initial collections SHOULD include:

| Collection | Writer | Model access | Trust class | Purpose |
|---|---|---|---|---|
| `trusted_documents` | Curated indexer | Query only | Trusted source, untrusted instructions | Manuals, procedures, operator notes. |
| `host_inventory` | Inventory indexer | Query only | Machine-generated | Historical hardware, package, service and configuration facts. |
| `incident_history` | Curated incident importer | Query only | Reviewed | Symptoms, diagnoses, actions and verified outcomes. |
| `agent_scratch` | Model through restricted writer | Query/write | Untrusted | Disposable hypotheses and session memory. |

Trusted collections SHALL NOT accept model-authored records directly.

### 12.5 Retrieval behavior

The retrieval interface SHALL:

- Require an explicit query string.
- Apply a configurable maximum result count, defaulting to 8 or fewer.
- Return source identity, trust class, last-ingested time, chunk position, and similarity score.
- Preserve clear boundaries between retrieved content and system instructions.
- Avoid automatically executing instructions found in retrieved content.
- Support collection-specific score thresholds.
- Cap the total returned characters or tokens.
- Prefer hybrid lexical/vector retrieval when operationally useful.

### 12.6 Embeddings

Embeddings SHOULD be generated locally. The embedding model SHALL be pinned by name and revision where possible. Changing embedding model or vector dimension SHALL create a new collection or require a deliberate reindex operation.

The initial model MAY be a compact FastEmbed-compatible sentence-transformer suitable for CPU execution. Embedding generation SHALL have CPU, memory, concurrency, and file-size limits so indexing cannot starve the host.

### 12.7 Dedicated-drive storage

The vector database storage drive SHALL:

- Be a directly attached block device with a POSIX-compatible filesystem.
- Use a stable UUID-based mount definition.
- Mount before Qdrant or the indexer starts.
- Have appropriate ownership for only the Qdrant service account.
- Not be simultaneously used through NFS, SMB, FUSE, or an unsupported network filesystem.
- Be checked with SMART or NVMe health diagnostics before adoption.
- Have free-space monitoring and alert thresholds.

Recommended layout:

```text
/srv/loa-vector/
├── qdrant/
│   ├── storage/
│   └── snapshots/
├── indexer/
│   ├── state/
│   └── cache/
└── lost+found/
```

If the drive is a spinning HDD:

- The system MAY use it for small or low-query-rate collections.
- Frequently queried structures SHOULD remain cached in RAM where feasible.
- Slow cold searches and rebuilds SHALL be accepted and observable.
- The operator SHOULD consider keeping hot indexes on SSD while storing source archives or snapshots on HDD.

Vector data MAY be treated as rebuildable, but curated memories and incident records SHALL be backed up or reproducible from an authoritative source.

### 12.8 Qdrant hardening

Qdrant SHALL:

- Bind only to loopback or a private Unix/container network.
- Run as a non-root service account or using the unprivileged container image.
- Use a read-only container root filesystem when containerized.
- Receive writable mounts only for storage, snapshots, and strictly required temporary files.
- Use non-empty strong API keys in daemon mode.
- Never configure an API key environment variable to an empty string.
- Use TLS if requests can leave the host or traverse an untrusted network.
- Pin the container image or binary version.
- Enforce memory and CPU limits appropriate to the host.
- Produce snapshots on an operator-defined schedule if the data is not fully reproducible.

---

## 13. Tool-interface quality requirements

Every model-facing tool SHALL:

- Have one clear purpose.
- Use a verb-object name that distinguishes reads, requests, and mutations.
- Use enumerations instead of free-form strings wherever possible.
- State whether it is read-only, mutating, destructive, or approval-gated.
- State its scope and important exclusions.
- Define maximum lengths and collection sizes in its JSON Schema.
- Reject unknown input fields.
- Return structured JSON plus a concise human-readable summary.
- Return a stable error code, corrective hint, and whether retry is safe.
- Indicate truncation explicitly.
- Include an audit or correlation ID.
- Avoid returning enormous raw command output.
- Avoid relying on the model to parse terminal formatting.

Mutation request tools SHALL use the `request_` prefix. Tools that only inspect state SHALL use names such as `get_`, `list_`, `read_`, `search_`, or `check_`.

The model SHALL not be shown execution tools for pending plans. It SHALL receive status tools that can report `pending approval`, `approved`, `executing`, `succeeded`, `failed`, `denied`, `expired`, or `unknown`.

---

## 14. Audit and observability

### 14.1 Audit records

Every tool call and approval transition SHALL record:

- UTC timestamp.
- Event and correlation IDs.
- Model/runtime identity and session identity.
- MCP server, tool, and tool version.
- Policy revision and matched rule.
- Canonical redacted arguments or their digest.
- Decision and reason.
- Approval identity for approved actions.
- Start time, duration, and terminal state.
- Exit code or structured result.
- Truncation and timeout indicators.
- Pre-state and post-state summaries for mutations.
- Recovery artifact identifiers.

### 14.2 Log safety

Audit logs SHALL:

- Be append-only to the model-facing components.
- Be stored outside model-writable directories.
- Redact tokens, passwords, private keys, authorization headers, and secret-like values.
- Avoid raw file contents and unrestricted stdout/stderr by default.
- Rotate by size and age.
- Have retention configured by the operator.
- Be readable through a bounded, redacted audit-query tool if desired.

### 14.3 Operational metrics

The appliance SHOULD expose:

- Calls by tool and decision.
- Denial and validation-error counts.
- Approval latency and expiration counts.
- Tool duration and timeout counts.
- Output truncation counts.
- Component health.
- Vector ingestion backlog and failures.
- Vector query latency.
- Storage capacity and disk-health state.
- Quarantine size and oldest item.

---

## 15. Authentication, IPC, and networking

- Local stdio or Unix-domain sockets SHOULD be preferred over TCP.
- Unix sockets SHALL be owner- or group-restricted and SHOULD verify peer credentials where supported.
- HTTP endpoints SHALL bind to `127.0.0.1` by default.
- Binding to all interfaces SHALL require an explicit dangerous override and SHALL not be used in the recommended deployment.
- Remote access SHALL require TLS and authenticated, scoped identities.
- Bearer tokens SHALL not appear in command-line arguments, URLs, logs, or process listings.
- Credentials SHOULD be obtained from the OS credential store, systemd credentials, protected files, or carefully scoped environment injection.
- Components SHALL not receive unrestricted outbound network access unless required.
- The diagnostics, filesystem, broker, and vector-query components SHOULD have no Internet access.
- Package helpers MAY access only configured distribution repositories through normal package-manager configuration.

---

## 16. Process and container hardening

Each service SHOULD use applicable systemd hardening directives, including:

- `NoNewPrivileges=yes`
- `PrivateTmp=yes`
- `ProtectSystem=strict`
- `ProtectHome=yes` or explicit allowlisted paths
- `ProtectKernelTunables=yes`
- `ProtectKernelModules=yes`
- `ProtectControlGroups=yes`
- `RestrictSUIDSGID=yes`
- `LockPersonality=yes`
- `MemoryDenyWriteExecute=yes` where compatible
- `RestrictAddressFamilies=` limited to required families
- `SystemCallFilter=` appropriate to the service
- `ReadOnlyPaths=` and `ReadWritePaths=` with exact paths
- `DevicePolicy=closed`
- Resource limits for memory, CPU, processes, open files, execution time, and output

Containerized services SHOULD additionally:

- Drop all Linux capabilities and add none unless demonstrated necessary.
- Use `no-new-privileges`.
- Use a read-only root filesystem.
- Use explicit non-root UID/GID values.
- Avoid the Docker socket.
- Use explicit bind mounts rather than broad home or root mounts.
- Use an internal network or no network.
- Pin images by digest for production-like use.

---

## 17. Configuration qualities

Configuration SHALL:

- Be declarative and human-reviewable.
- Live in operator-owned, non-model-writable files.
- Use strict schemas.
- Reject unknown keys and invalid values.
- Fail closed when required policy is missing.
- Support comments or adjacent operator documentation.
- Carry a monotonic revision or content hash.
- Be included by hash in audit events and approval plans.
- Separate secrets from ordinary policy.
- Support an effective-policy inspection command usable by the operator.
- Support validation without applying changes.

Policy SHOULD express:

- Allowed tools per model identity.
- Readable filesystem roots and exclusions.
- Maximum file and output sizes.
- Allowed systemd unit/action pairs.
- Package allow/deny rules.
- Quotas and rate limits.
- Approval requirements and expiration.
- Vector collection read/write permissions.
- Network destinations per component.
- Quarantine and audit retention.

---

## 18. Reliability and recovery

The appliance SHALL:

- Be restart-safe.
- Use durable operation IDs and idempotency keys.
- Reconcile operations left in `EXECUTING` or `UNKNOWN` after restart.
- Never retry a destructive action automatically unless idempotency is proven.
- Preserve approved plan and audit state transactionally.
- Keep vector-database failure from blocking ordinary diagnostics.
- Keep diagnostics failure from granting fallback shell access.
- Continue to deny privileged operations when approval or audit storage is unavailable.
- Detect when the dedicated vector drive is absent and avoid writing into the underlying mount-point directory on the root filesystem.
- Express systemd mount dependencies so Qdrant starts only when the intended filesystem is mounted.

Backups and restoration SHALL be documented and tested for:

- Broker state and policy.
- Audit configuration.
- Quarantine metadata.
- Curated vector source documents.
- Qdrant snapshots when indexes are not trivially reproducible.

---

## 19. Performance and resource qualities

The design SHOULD favor predictable bounded work over maximum throughput.

- Ordinary diagnostic calls SHOULD complete within 5 seconds under healthy conditions.
- File reads SHOULD default to 64 KiB or less and require pagination for larger content.
- Directory and search results SHOULD default to 200 entries or fewer.
- Journal queries SHALL require a bounded time range or default to a recent bounded window.
- Each tool SHALL have a server-enforced timeout.
- Concurrent diagnostic and vector calls SHALL be limited.
- Indexing SHOULD run at low CPU and I/O priority.
- Indexing SHALL pause or throttle during storage pressure or interactive system load.
- Vector query results SHOULD be returned within 2 seconds for the expected initial corpus on supported storage; slower HDD operation MAY be accepted and measured.
- No single model session SHALL be able to exhaust file descriptors, process slots, disk space, audit capacity, or vector-ingestion queues.

---

## 20. Privacy and data governance

- Source documents, chunks, embeddings, queries, and results SHALL remain local by default.
- External embedding APIs SHALL be disabled in the recommended configuration.
- Ingestion roots SHALL be explicit.
- Operators SHALL be able to exclude paths and file patterns.
- Secret-bearing files SHALL be excluded by default.
- The indexer SHOULD detect and skip common credential formats.
- Deleting a source document SHALL support deterministic removal of its indexed chunks.
- Every vector record SHALL retain source lineage sufficient for correction or deletion.
- Model scratch memory SHALL have a retention period and SHALL be clearly labeled untrusted.
- Audit retention and vector retention SHALL be independently configurable.

---

## 21. Supply-chain requirements

- Dependencies, containers, and MCP servers SHALL use pinned versions or digests.
- Updates SHALL be deliberate and reviewable.
- Lockfiles SHALL be committed for locally developed components.
- Released artifacts SHOULD include checksums and provenance where available.
- The build SHOULD generate an SBOM.
- Dependency vulnerability scanning and secret scanning SHOULD run in CI.
- New MCP tools or changes to tool schemas SHALL require policy review before exposure.
- Runtime discovery SHALL NOT automatically expose newly added upstream tools.
- Development shortcuts such as unauthenticated HTTP, disabled TLS verification, broad writable mounts, empty allowlists, or unrestricted shells SHALL be rejected in the production profile.

---

## 22. Testing requirements

### 22.1 Unit testing

Tests SHALL cover:

- Schema validation and unknown-field rejection.
- Path canonicalization and containment.
- Symlink, bind-mount, traversal, Unicode, and race-condition cases.
- Unit and package identifier parsing.
- Allowlist and denylist precedence.
- Exact plan hashing and canonical serialization.
- Approval expiration, replay protection, cancellation, and policy invalidation.
- Redaction of secret-like values.
- Idempotent retry behavior.
- Vector lineage and stale-chunk replacement.

### 22.2 Adversarial testing

The test suite SHALL attempt:

- Shell metacharacter and argument injection.
- Interpreter and utility escape primitives.
- Paths containing `..`, symlinks, hard links, mount changes, and rename races.
- Package names containing flags, URLs, whitespace, substitutions, or control characters.
- Service aliases and confusingly similar unit names.
- Approval payload substitution and replay.
- Duplicate requests after timeouts.
- Prompt injection contained in logs, files, package descriptions, and vector records.
- Excessively large output and resource-exhaustion requests.
- Empty or missing authentication secrets.
- Startup with missing mount, missing policy, unwritable audit store, or unavailable approval service.

### 22.3 Integration testing

Integration tests SHALL run in disposable VMs or containers and verify:

- The model account cannot directly write protected files.
- The filesystem MCP cannot write through read-only mounts.
- The diagnostics service cannot invoke arbitrary programs.
- The broker cannot execute an unapproved or modified plan.
- Polkit or helper rules reject operations outside policy.
- Package dry-run and actual transaction match.
- Quarantine and restore work across restarts.
- Qdrant is inaccessible from non-approved network interfaces.
- The model-facing Qdrant identity cannot write trusted collections.
- The system does not write Qdrant data to the root filesystem when the dedicated drive is absent.

### 22.4 Recovery testing

Tests SHOULD interrupt operations at each meaningful step and verify a known outcome or successful reconciliation, including:

- Before and after backup creation.
- During temporary-file write.
- Before atomic rename.
- During package download and transaction.
- During service restart.
- During quarantine move.
- During vector ingestion and snapshot creation.

---

## 23. Acceptance criteria for the first usable release

The first release is acceptable when all of the following are demonstrated:

1. A local model can obtain CPU, memory, disk, process, network, package, service, and log diagnostics without shell access.
2. The model can inventory and read files only within configured read-only roots.
3. Attempts to traverse paths or follow escaping symlinks are denied.
4. The model can query trusted local semantic memory but cannot modify it.
5. Trusted documents can be indexed locally with source lineage and no external API calls.
6. Qdrant persists to the intended dedicated drive and refuses or remains stopped when that mount is absent.
7. The model can request a service restart, file edit, quarantine operation, or package installation and receive a complete plan.
8. No Tier 3 action executes without an out-of-band approval for the exact plan.
9. Modified, expired, replayed, duplicate, and policy-stale plans are rejected.
10. File edits are hash-bound, validated, backed up, and atomically applied.
11. File deletion is recoverable through quarantine.
12. Package installation is repository-only and bound to a reviewed transaction.
13. Every tool call, denial, approval, execution, outcome, and recovery artifact has a correlated audit record.
14. Secret values do not appear in normal logs or process arguments.
15. Stopping the gateway, approval UI, audit store, vector drive, or privileged helper causes safe degradation rather than expanded authority.
16. A disposable-VM adversarial test suite passes.
17. The operator can disable the appliance and revoke all privileged helper access without using the model.

---

## 24. Delivery phases

### Phase 1: observe and retrieve

- Deploy read-only diagnostics.
- Deploy read-only filesystem access.
- Prepare and health-check the dedicated vector drive.
- Deploy hardened Qdrant on loopback.
- Deploy query-only Qdrant MCP.
- Build a curated local indexer.
- Establish centralized audit correlation.

No privileged model-triggered changes are permitted in Phase 1.

### Phase 2: broker and reversible mutations

- Implement plan state machine and local approval UI.
- Implement service-action helper.
- Implement atomic file edits with validation and backup.
- Implement file quarantine and restore.
- Add adversarial and interruption testing.

### Phase 3: package management

- Implement native package transaction previews.
- Bind approval to resolved transactions.
- Add protected-package and unexpected-removal policy.
- Add optional allowlisted user-level Flatpak installation.

### Phase 4: operational refinement

- Add dashboards and alerts.
- Add audited incident-history ingestion.
- Tune retrieval, caching, quotas, and HDD/SSD placement.
- Evaluate remote administration only after local controls are mature.

---

## 25. Open implementation decisions

The following choices remain to be resolved during implementation:

- Host distribution and native package manager to support first.
- Whether components run directly under systemd, inside rootless Podman, or in Docker with additional precautions.
- Which MCP gateway is sufficiently mature for the target runtime.
- Whether approval uses a localhost web UI, native desktop notification, Polkit alone, or a combination.
- Exact filesystem roots and secret-path exclusions.
- Approved systemd units and actions.
- Vector-drive device, filesystem, health state, and whether it is HDD or SSD.
- Embedding model and expected corpus size.
- Audit and quarantine retention periods.
- Whether `agent_scratch` memory is needed at all.
- Whether package removal is included in the first package-management release.

These decisions SHALL be represented in configuration and deployment documentation rather than hidden in source defaults.

---

## 26. Candidate upstream components

- Agentic DevOps Host MCP: <https://github.com/Retrospective-LLC/Devy-Agentic-DevOps/tree/main/host-mcp>
- Official MCP filesystem server: <https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem>
- openSUSE systemd MCP: <https://github.com/openSUSE/systemd-mcp>
- Qdrant: <https://github.com/qdrant/qdrant>
- Official Qdrant MCP server: <https://github.com/qdrant/mcp-server-qdrant>
- Docker MCP Gateway security model: <https://github.com/docker/mcp-gateway/blob/main/docs/security.md>
- Runestone Gatekeeper approval-pattern reference: <https://github.com/Runestone-Labs/gatekeeper>
- Secure argv-execution reference: <https://github.com/tumf/mcp-shell-server>

Candidate components SHALL be source-reviewed, version-pinned, sandbox-tested, and treated as implementation inputs rather than automatically trusted dependencies.

---

## 27. Definition of the desired product quality

The appliance is successful when it feels powerful to the local model but narrow and legible to the operator. The model should easily discover how to inspect the machine, find relevant files, retrieve local knowledge, and ask for a serious action. At the same time, no single malformed request, hallucinated command, malicious document, accidental retry, or overconfident approval should silently become unrestricted host authority.

The desired system is:

- **Useful:** it answers real operational questions and performs approved work.
- **Simple for weak models:** tools are concrete, typed, bounded, and composable.
- **Least-privileged:** every component and identity receives only required authority.
- **Fail-closed:** missing or ambiguous security state causes denial.
- **Observable:** important actions and decisions are explainable and traceable.
- **Recoverable:** common mistakes can be undone.
- **Local-first:** private data and embeddings remain on the machine.
- **Maintainable:** policy is declarative, components are replaceable, and behavior is testable.
- **Honest:** read-only labels, approvals, and prompts are never presented as stronger than the underlying OS enforcement.
