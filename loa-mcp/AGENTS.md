# Working on LOA MCP

Before editing, read `README_FIRST.md` at the workspace root, this project root,
and each affected directory and its ancestors. If a guide is missing, orient
from the existing documentation and code. After editing, create or refresh the
guides for the root, affected paths, and every new project directory. Explain what
each directory owns and how it fits into the project. Keep these guides and any
edits to them out of commits.

Read docs/family/guide.md and docs/family/validation.md first. The ordinary-user
family supersedes the old containment-first product surface.
Read docs/web/specification.md and docs/web/guide.md for the enforced web
permission boundary. Never add a model-facing approval boolean, automatic redirect,
ambient cookie/auth source or request retry. Default public_reads permits anonymous
public GET/HEAD, including query strings; fragments are never sent. Other methods,
explicit headers and configured local origins need exact trusted UI approval.
approve_all remains an optional stricter policy. Tests use disposable HTTP fixtures;
approval tests use explicit consent clients.

Read docs/wine/guide.md for Wine ownership, execution and recovery contracts.
Wine host tests must use disposable prefixes; never stop or mutate live user
prefixes as a test. Other-manager prefixes remain read-only until cloned.

Legacy broker/deployment code and the 0.3 personal aliases are compatibility
components; preserve their contracts and retained state.

- No sudo, automatic administrative authorization, password collection or grant
  editing. Ordinary authorized work runs directly; previews are optional.
- Keep scope, backend identity, revisions and verification meaningful. An
  unavailable stub is not a completed workflow. Validate against real user
  backends with disposable resources and deterministic failure/race fixtures.
- The semantic MCP adapter calls Semantic Engine using the operator’s document
  and collection backend registrations. The engine owns Qdrant and SQLite routing.
  Preserve the existing Qdrant database and service ownership on /srv/loa-vector.
- Independent operation workers own durable effects; reuse idempotency keys and
  reconcile before retry. Cancellation does not imply rollback. Keep user edits
  and completed effects recoverable. State is not an audit log of raw contents.
- Update loa/family/contracts.py examples and output_contracts.py with adapter
  changes. Help must be sufficient for the next Codex without terminal discovery.
- Keep navigation and basic observations independent of optional model/desktop/
  vector failures. The generic native-execution aliases use ordinary-account
  authority; file scope is not a sandbox for arbitrary code.

Use the workspace README to install the development environment. Run tests from
this directory with `python -m pytest`. Host integration tests use disposable
desktop fixtures. The legacy deployment isolation tests require a separately
provisioned test VM. Regenerate the tool reference with
`python deploy/document_family.py` and use the root workspace installer and a
fresh STDIO client to verify an installed release.
