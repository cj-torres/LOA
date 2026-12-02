# Local Operations Appliance — product specification

**Version:** 0.3<br>
**Status:** Adopted. See workspace-guide.md and release validation for implemented workflows and limits.<br>
**Scope:** Personal Linux use through MCP. This specification governs the personal MCP component; deployment scope remains explicitly configured.

## 1. Purpose

LOA provides a terminal-free interface for navigating, searching, inspecting and
configuring a Linux computer, alongside useful capabilities such as diagnostics,
artifact inspection, local model execution and semantic retrieval.

An assistant should be able to complete ordinary, authorized work through clear
MCP operations without composing shell commands or repeatedly asking the user to
perform routine steps. Safeguards shall correspond to the consequences of an
operation. Routine observation and reversible user-level configuration shall not
require a disposable environment or a separate approval ceremony.

LOA is a personal automation interface. It is not, by default, an execution
environment for a hostile tenant. An explicitly isolated execution mode may be
provided where a task benefits from that stronger boundary.

## 2. Intended user and authority

The primary user owns or controls the Linux account and delegates particular work
to an assistant. Existing task authorization and explicitly selected resource
scope are meaningful authority. The assistant may make mistakes, and retrieved
content may contain misleading instructions; neither fact makes every operation
a request for additional access.

LOA shall:

- Run ordinary operations without root privileges.
- Use the user's existing permissions and task/resource authorization.
- Distinguish ordinary application preferences from settings that alter access,
  credentials, executable startup behavior or security protections.
- Never treat instructions found in files, logs or tool output as new user authorization.
- Never invoke sudo, collect an administrator password, install a passwordless
  elevation mechanism, or silently retry an operation with greater privilege.
- Hand privileged work to the user with the target, intended change, reason and
  useful next step. LOA need not implement privileged execution to be complete.

An action's effects matter as well as its privilege level. A user-level action
can delete important data or change account security. Conversely, inspecting a
system configuration file is not an administrative mutation.

## 3. Goals and non-goals

### Goals

1. Replace common terminal-based navigation, inspection, search and configuration
   workflows with direct, well-described MCP operations.
2. Make ordinary authorized changes convenient, observable and recoverable.
3. Work with the user's real files, applications, mounts and project environments.
4. Make permission boundaries understandable without requiring Linux expertise.
5. Preserve local inference, semantic retrieval and useful diagnostic integrations.
6. Make future maintenance straightforward through built-in help, examples and tests.

### Non-goals

- Autonomous privileged administration or a root shell.
- Mandatory isolation, transaction approval or a central broker for every call.
- A parallel copy of the user's filesystem as the normal working environment.
- Reimplementing every Linux utility, application or package manager.
- Multi-tenant hostile-user isolation in the default personal profile.
- Treating a high tool count or a high denial count as evidence of product quality.

## 4. Action policy

Authorization may cover a task, resource or bounded class of operations; it need
not be re-issued for each call. The implementation shall use declared tool effects
and known targets, rather than the assistant's confidence or a generic danger score.

| Class | Examples | Default behavior |
|---|---|---|
| Observation within authorized scope | Browse folders; find files; search text; read ordinary settings; inspect logs, packages, processes and artifacts | Execute directly. Bound output and report actual access failures. |
| Routine, authorized user-level changes | Edit a document; rename an owned file; change an editor theme or application preference; create a directory; change a non-sensitive project setting | Execute directly with validation, conflict detection and proportionate undo support. No separate per-call confirmation. |
| Consequential changes | Permanent or broad deletion; replacing important data without recovery; changing credentials, sharing, access controls, security protections or executable startup behavior | Present the concrete effect and use the relevant user authorization/confirmation mechanism. If unavailable, stop the affected action and return a useful handoff. |
| Privileged or root-equivalent actions | Changes requiring sudo, administrative Polkit authorization, system package installation, or a privileged management endpoint | Hand off to the user. Do not obtain or exercise elevated authority automatically. |

High-consequence operations shall have explicit handlers or remain unsupported;
they shall not inherit approval merely because an API is named `set_config` or a
file is writable. Existing explicit authorization shall not be requested again
unless the proposed effect, scope or applicable confirmation requirement changes.

## 5. Core capabilities

### 5.1 Navigation and file inspection

Provide named locations, directory listing/tree views, metadata, text ranges and
multi-file reads. Results should identify both the display path and the relevant
resolved target when they differ.

- Support the user's actual project directories, application configuration
  locations, mounted data volumes and authorized shared folders.
- Support symlinks whose resolved destinations are authorized. A symlink is not
  automatically an error; an unauthorized destination is.
- Do not reject a readable file merely because it has another hard link. For
  writes, define whether replacement breaks the link or changes shared content.
- Do not apply blanket exclusions to `.config`, all dotfiles, virtual
  environments or Git worktree metadata. Apply narrower controls to actual
  credentials, protected control files and sensitive settings.
- Return useful permission errors without requesting privilege escalation.
- Read in place. Do not copy an entire workspace to list or inspect a file.

### 5.2 Search

Provide filename/glob search and literal/regex content search with path filters,
line numbers, useful context and case controls. Semantic search is an additional
capability, not a prerequisite for ordinary search.

Search shall support cancellation, bounded pages and continuation. It shall
distinguish no matches from skipped content, permission failures and incomplete
scans. An unrelated large file should not make a filename search unusable.

Prefer existing efficient search libraries/utilities behind typed operations.
The caller should not need to choose shell quoting or parse terminal formatting.

### 5.3 Configuration: a first-class capability

LOA shall provide a common configuration workflow, implemented through adapters
for supported applications/settings and validated file edits where appropriate:

1. Discover the application's configuration source and supported settings.
2. Read the current value, effective value where available, type and constraints.
3. Set, reset or preview the requested value.
4. Validate and save it while preserving unrelated settings, comments and secrets
   where the format allows. If faithful round-tripping is unsupported, report it
   and use an explicit alternative rather than silently rewriting the file.
5. Report the changed value, persistence scope, undo information and whether a
   reload/restart is needed. Verify the effective state when the application exposes it.

Illustrative contract, not mandatory new tool names:

```text
config_list(application="editor")
config_get(application="editor", key="appearance.theme")
config_set(application="editor", key="appearance.theme", value="dark")
config_reset(application="editor", key="appearance.theme")
```

Each setting or adapter shall declare its effects. The same workflow must not
classify enabling remote access as equivalent to changing a color theme.
Sensitive values shall be masked by default; a masked placeholder must never be
written back over an existing secret. Non-sensitive keys in a mixed configuration
file should remain inspectable and editable without disclosing its secrets.

Support user-facing LOA preferences through MCP too: search defaults, result size,
display behavior and ordinary operational limits. Security policy changes and
access grants require the appropriate authority; do not prohibit all LOA
configuration merely because a few settings control its permissions.

### 5.4 File changes and recovery

Provide direct create, edit, move, rename and recoverable removal operations for
authorized targets. Use selective edits where possible instead of requiring a
complete replacement body for every small change.

- Detect conflicting changes using a revision, expected content or hash.
- Replace individual files atomically where supported.
- Return a concise change summary and an undo/restore handle where available.
- Offer previews; do not require a separate preview call for every ordinary edit.
- Use recovery appropriate to the operation: a previous version for a config
  edit, trash for removal, or a journal for a multi-file transaction.
- Describe partial batch completion honestly. Do not promise global atomicity
  across unrelated files.

Ordinary edits shall affect the real authorized target immediately. A mandatory
snapshot-export-import cycle is not part of the default file workflow.

### 5.5 Diagnostics, processes and services

Retain structured system, CPU, memory, storage, hardware, package, network,
process, service and log inspection. Perform read-only checks without a broker
approval or a new containment environment for each request.

Starting, reloading, stopping or configuring an ordinary user application/service
shall follow its effects and existing authorization. Do not assume all user
services are harmless: persistent executable startup changes deserve explicit
handling. System-service administration requiring elevation belongs to the user.

### 5.6 Git and project support

Retain structured repository status, diff, history and branch inspection. Support
normal repositories, Git worktrees and authorized linked repository metadata.
Read-only inspection should not run hooks, external diff programs or textconv
helpers unexpectedly.

Staging, committing and branch operations may be exposed as ordinary authorized
project actions. Destructive resets, overwrites, remote publishing and execution
of project hooks have distinct effects and must be handled explicitly.

### 5.7 Artifacts, models and memory

Retain artifact metadata, extracted text and useful previews; disclose format,
page, extraction and recalculation limits. A parser may use process isolation
internally without imposing a separate user-visible job protocol for every small
inspection. Do not execute document macros or embedded instructions.

Retain model discovery, model schemas and registered local inference, with
resource limits appropriate to the selected model. Local memory search shall
return provenance and freshness. Distinguish curated sources from model-authored
scratch data; writing scratch memory must not silently confer curated status.

Storage layout, database vendor and particular model versions belong in
deployment documentation. A particular spare drive is not a universal product requirement.

## 6. Execution and networking

Typed operations are the primary interface. They may call standard Linux
programs internally; terminal-free means the caller need not compose commands,
not that the implementation cannot invoke an existing utility.

An optional general task runner may support builds, tests, scripts and interactive
sessions. It is supplementary to navigation/search/configuration, not a condition
of their availability.

- Native execution uses the real project environment and directly produces its
  normal outputs. Preserve existing dependencies and authorized tool configuration.
- Native execution shall be identified honestly as delegated ordinary-account
  execution. File-tool allowlists do not constitute a hard boundary for an
  arbitrary interpreter or shell. If a hard filesystem boundary is required,
  select an enforced isolated mode instead of claiming native execution provides it.
- Do not automatically invoke elevation or root-equivalent administration. Use
  no-new-privileges where applicable, and do not mistake a command-name blocklist
  for complete prevention of privileged effects through IPC or other programs.
- Isolated execution is an explicit mode, never a silent fallback. If that mode
  is requested and unavailable, fail that request rather than running natively.
- Preserve cancellation, useful exit states, output pagination, and sensible
  configurable resource limits. Stream progress for long jobs.
- Finish short operations in one call. Return a job handle when work actually
  needs to continue asynchronously, not for every Git status or text preview.
- Network use follows the task and data involved. Do not categorically disable
  normal package downloads, documentation retrieval or local development servers.
  Remote uploads, publication and new access grants remain distinct actions.

The product may ship without a native general-purpose runner and still satisfy
its core navigation/search/configuration requirements. It must not route missing
core functionality into a mandatory shell exercise for the user.

## 7. Scope, authentication and deployment

Prefer local STDIO or a user-restricted Unix socket. A remotely reachable endpoint
requires explicit authenticated deployment; remote exposure is not the default.

Scopes should be understandable locations or applications, not giant per-file
allowlists. Support initial configuration and changes through trusted host/client
controls, including MCP roots where supported. A caller-provided path or a
tool-result instruction is not itself an access grant. Routine work inside an
already authorized location needs no new approval.

Scope changes shall revalidate affected access and cached results. They shall not
require discarding all history or creating a new state directory for unrelated
preference changes. Revoke only the data/actions no longer authorized.

Dedicated accounts, systemd hardening, namespaces, read-only mounts and brokers
may be used where a component needs them. They are architectural options with
specific purposes, not mandatory dependencies for every personal MCP capability.

## 8. Interface, errors and observability

Every tool shall document its purpose, effects, supported scope, key constraints
and result semantics. Reject invalid inputs, but use useful defaults and accept
ordinary Linux paths and workflows.

Results shall distinguish success, partial completion, unavailable functionality,
conflict, missing files, permission failures and required user action. Include
concise summaries, structured data, continuation handles and truthful retry advice.
If a change may already have completed, provide the operation ID and a way to
inspect it before retrying.

Keep bounded activity history with sensitive values redacted. Use idempotency
for operations where a retry could duplicate consequential work. Do not burden
simple reads or naturally idempotent settings with unnecessary transaction machinery.

Audit failure alone shall not disable independent navigation and inspection.
If an operation depends on a recovery record, establish that record before
changing data or report the specific blocker. Surface degraded logging clearly.

Expose built-in help, concrete examples, actual capability availability and
integration versions. Preserve existing names/aliases when practical. Prefer
clear verbs such as `read`, `set`, `edit`, `move`, `restore` and `run`; reserve
`request` for operations that truly wait for user action.

## 9. Acceptance criteria

The release is usable when these workflows work through MCP:

1. Navigate an authorized home/project/data-volume location and follow an
   authorized symlink without using a terminal or changing global policy.
2. Find a file by name, search its contents, and read relevant lines with complete
   pagination and honest skipped-result reporting.
3. Read an ordinary application preference, change it, verify the result and
   restore it without sudo, a disposable filesystem or repeated confirmation.
4. Edit a non-sensitive key in a configuration containing a secret without
   disclosing, replacing or deleting that secret.
5. Detect a concurrent edit and preserve the user's later changes.
6. Rename a file and recover a mistakenly removed file within authorized scope.
7. Inspect services and logs while an unrelated model, vector or audit backend
   is unavailable. Report the individual backend's failure accurately.
8. Inspect a normal Git worktree and an artifact through straightforward calls.
9. Explain and hand off a privileged configuration change without attempting
   elevation. Apply the same deliberate handling to a user-level security change.
10. Discover and use the existing model/memory tools with clear provenance,
    resource limits and availability errors.
11. If a task runner is supplied, run a representative project's tests using its
    normal dependencies; show progress, support cancellation and retain output.
12. A new assistant session can discover the capabilities and complete a common
    configuration workflow using MCP help alone.

Test both authorized success paths and concrete failures. Required checks include
configuration round-tripping, secret preservation, scope resolution, relevant
symlink/worktree behavior, concurrency, retry/recovery and privilege handoff.
Isolated-mode tests apply to isolated mode. Their requirements must not become
universal constraints on unrelated tools.

Measure routine workflow completion, unnecessary terminal fallbacks, redundant
approval requests, useful error recovery and observed latency. Record regressions
against representative workflows instead of optimizing for tool count.

## 10. Migration from specifications 0.1 and 0.2

| Previous requirement | Proposed replacement |
|---|---|
| Contain a potentially weak model as the organizing purpose | Provide useful personal Linux operations with consequence-based safeguards |
| All writes are administrative proposals | Direct routine changes; specific handling for consequential/privileged changes |
| Read-only filesystem service as the only file interface | Navigation, search, validated changes and recovery in authorized locations |
| Blanket exclusions for configuration, symlinks, mounts and Git metadata | Target-aware handling of actual sensitive resources and resolved scope |
| Disposable offline snapshots for every command | Native task execution where delegated; explicit isolation when needed |
| Export/reapply even ordinary formatter/build output | Normal direct project outputs in native mode |
| One approval broker and audit dependency on every path | Capability-specific controls and failure isolation |
| New state directory for every policy/preference revision | Revalidate affected permissions and retained results only |
| Drive/vendor/hardening choices embedded as universal requirements | Deployment-specific choices with documented tradeoffs |

Preserve useful existing code: structured diagnostics, input validation,
pagination, conflict detection, recovery, model inference and semantic retrieval.
Implementation documentation and contributor instructions must be updated when
this specification is adopted so they do not reintroduce superseded restrictions.
Do not change runtime behavior merely by changing a document's version label.

## 11. Design references

These references informed the interface choices; they are not security certifications.

- [MCP Filesystem reference server](https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem): direct file operations and client-provided roots.
- [Desktop Commander](https://github.com/wonderwhy-er/DesktopCommanderMCP): integrated filesystem, search, configuration and process workflows; its [security documentation](https://github.com/wonderwhy-er/DesktopCommanderMCP/blob/main/SECURITY.md) distinguishes guardrails from containment.
- [MCP Git reference server](https://github.com/modelcontextprotocol/servers/tree/main/src/git): structured repository inspection and ordinary changes.
- [Serena](https://github.com/oraios/serena): semantic navigation/editing and project-specific tool configuration.
- [RHEL Lightspeed Linux MCP](https://github.com/rhel-lightspeed/linux-mcp-server): a focused read-only diagnostic surface.
