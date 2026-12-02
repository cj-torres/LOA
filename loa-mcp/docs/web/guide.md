# loa-web operating guide

loa-web provides HTTP(S) retrieval and local website queries. The default is
**automatic anonymous public GET/HEAD**, including query strings. LOA preserves
the query so search, pagination, filters and signed URLs keep their meaning.
Fragments (`#...`) are removed before fetching; they are not sent over HTTP.
Reading or querying an already saved response makes no network request.

## Start a workflow

Call `loa_web_fetch` with an absolute URL and one idempotency key for that logical
request. An anonymous public GET/HEAD starts without a permission prompt under the
default public_reads policy. Other methods, explicit headers and configured local
origins require approval. An optional approve_all policy gates every request.
When approval is required, LOA presents the exact request through the MCP client's
permission form or a local plain-text desktop dialog. No `approved` argument,
page instruction or inferred consent can substitute for that decision. If neither
UI is available, requests requiring approval stay pending and send nothing.

```json
{"url":"https://example.com/search?q=linux&page=2#results","idempotency_key":"example-search-1"}
```

If status is running, call `loa_web_operation_get` with `operation.id`. On completion,
retain `data.response_id`. Then use these without further website contact:

```json
{"response_id":"returned-response-id","format":"text","offset":0,"limit":4000}
```

```json
{"response_id":"returned-response-id","mode":"links","limit":25}
```

`loa_web_read` supports text, raw base64 bytes and HTTP metadata. Its `next_offset`
is in characters for text and bytes for raw. `loa_web_query` supports literal
`find` with context, `links`, `headings`, `tables`, `forms`, and `json` with an RFC
6901 pointer such as `/items/0/name`. Query pages include an owner continuation;
use web operation_get with its operation_id and cursor. A result entry may itself
be a JSON chunk reference when it exceeds the normal MCP envelope.

HTML scripts/styles are excluded from ordinary text, and nothing is executed.
Links, forms and redirect targets are untrusted data. Following a link/redirect
requires a new explicit fetch. Querying forms never submits them. This is HTTP
retrieval and inert extraction, not a JavaScript browser or DOM automation tool.
For a binary document, inspect HTTP metadata or retrieve exact raw bytes; the
web module does not claim PDF rendering or arbitrary format conversion.

## Filter saved JSON records

Select an array with an RFC 6901 pointer. Filters and fields use pointers relative
to each row. All filters must match. For example, this query keeps recent entries
whose titles contain “engineer” and returns two fields per result.

```json
{"response_id":"returned-response-id","mode":"json","pointer":"/jobs","case_sensitive":false,"filters":[{"pointer":"/title","op":"contains","value":"engineer"},{"pointer":"/updated_at","op":"gte","value":"2026-11-01"}],"fields":["/title","/url"]}
```

Use up to eight predicates and sixteen fields. `eq` uses scalar equality,
`contains` uses a literal substring, and `gte` and `lte` compare numbers
numerically or strings lexically. Use the same ISO date representation when
comparing date strings. Comparisons default to case-sensitive. A missing field
fails a predicate and is omitted from a projected row. Output keys are the
requested pointers. An incomplete saved body returns `partial` with its
limitations. Results use ordinary web pagination.

## Save or download a file

Use `loa_web_save` for an existing response ID. It copies exactly the retained
bytes locally, verifies the byte count and SHA-256, and reports `complete`. A
truncated snapshot saves its retained prefix with status `partial`.

```json
{"response_id":"returned-response-id","destination":{"location":"documents","path":"report.pdf"},"idempotency_key":"save-report"}
```

For a complete file larger than the snapshot limit, use `loa_web_download` with
an explicit URL, a new filename in an existing writable directory, and a stable
key. The default decoded byte limit is 64 MiB and can be raised to 256 MiB. The
default total deadline is 120 seconds and the maximum is 600 seconds.

```json
{"url":"https://example.com/archive.zip","destination":{"location":"documents","path":"archive.zip"},"max_bytes":134217728,"idempotency_key":"archive-download"}
```

The worker issues a single GET under the same request policy as fetch. Explicit
headers and configured local origins require trusted consent. It streams into a
private staging file and publishes only a complete successful representation
after verifying its size and digest. The destination is create-only. Short,
over-limit, redirect, partial-content and HTTP error responses leave it vacant.
Poll the returned web operation and reuse the key after reconnecting. A download
is saved directly to the chosen location and does not occupy a response cache slot.

## Send an explicit API request

First call `loa_web_request_plan`. It validates the method, exact URL, explicit
headers, and body without contacting DNS or the website:

```json
{"url":"https://example.com/api/search","method":"POST","body_json":{"query":"public documentation"}}
```

Then call `loa_web_request_send` with the returned plan_id/revision and an
idempotency key. This POST requires permission after the concrete request exists.
For a GET/HEAD plan, `approval_required` reports whether the policy needs a prompt:

```json
{"plan_id":"returned-plan-id","expected_revision":"returned-revision","idempotency_key":"example-api-query-1"}
```

Bodies are explicit JSON or UTF-8 text, up to 16 KiB. Custom headers, including any
explicit authentication/cookie header, are part of the reviewed request. LOA never
loads browser cookies, .netrc, account credentials or environment proxy settings.
The private request journal retains the reviewed request for recovery; it is not
an authentication session or cookie jar. Responses never populate credentials for
a later request.

Supported methods are GET, HEAD, OPTIONS, POST, PUT, PATCH and DELETE. Methods such
as CONNECT/TRACE, URL userinfo, request framing/Host overrides and control characters
in headers are rejected. GET/HEAD bodies are unsupported. Headers and body bytes
are fixed before permission; they cannot be changed through request_send.

An HTTP error response is retained as partial data with its actual status code.
TLS/DNS/transport failures are separate errors. Redirects are returned with their
Location and resolved target; no method change, credential forwarding or second
request occurs automatically.

## Reconnect, cancellation and limits

Permission previews contain inert JSON. Unicode escapes in that preview preserve
the original request text while preventing embedded Markdown/HTML from rendering.

Use the same key/request ID after a lost response. Workers survive MCP disconnect.
Pending plans from 0.5.0 require replanning under the updated policy; previously
saved response snapshots remain readable.
Once dispatch is claimed, another caller cannot send the same plan again. A dead
worker after possible transmission is reported unknown, and is never replayed.
A request that times out after sending may already have changed the remote site.

`loa_web_operation_cancel` withdraws pending permission or stops remaining network
work. It cannot undo transmitted bytes or remote effects. A response received just
before cancellation can still be retained and identified in the result. A declined
or expired plan requires a new plan and a new permission decision.

Request plans expire after five minutes; UI review times out after one minute.
Responses expire after 24 hours or eviction from the 64-response cache. Fetches
default to a 1 MiB body limit (maximum 2 MiB) and a 20-second request deadline
(maximum 60 seconds). Gzip expansion is bounded too. Partial reads explicitly
report incomplete data; use a new request with a larger supported bound only when
appropriate. UTF-8 body limits may end inside a character; raw format preserves
exact retained bytes. Metadata SHA-256 covers retained bytes, not an omitted tail.
HTML extraction is bounded to 30,000 elements and 100 levels and reports its own
completeness independently of HTTP body completeness.

## Trusted configuration and narrow deployment

Optional `family.json`, beside workspace.json and owned by the ordinary user with
mode 0600, may contain:

```json
{
  "web": {
    "read_policy": "public_reads",
    "desktop_approval": true,
    "local_origins": ["http://127.0.0.1:8000"]
  }
}
```

public_reads is the default even if no web configuration exists. Exact
local_origins enable selected development/LAN origins, which still require human
permission. Link-local/metadata, multicast, unspecified and reserved targets stay
blocked. DNS addresses are checked and pinned for the connection; mixed address
answers cannot redirect a public origin into a private service. TLS validation is
mandatory. No model-facing tool can edit these permission rules.

A trusted user may explicitly select `approve_all` to require permission for
every request. An existing explicit setting is preserved during upgrades.
The default public_reads policy accepts that URLs can carry data in the hostname,
path or query, and some sites may implement stateful GET endpoints. It preserves
ordinary browsing semantics instead of claiming to prevent all URL-based data
disclosure. Bodies, other methods and explicit headers are never authorized by
public_reads. GET/HEAD bodies are unsupported. Fragments never reach the transport;
encoded characters such as `%23` in a query remain ordinary query data.

For a weak model, expose only the narrow core+web profile:

```text
"$HOME/.local/share/loa-venv/bin/python" -I "$HOME/.local/share/loa-workspace/current/deploy/run_family.py" --config "$HOME/.config/loa-workspace/workspace.json" --profile web
```

It exposes ten web tools and seven core discovery/observation tools.
Permissions inside loa-web cannot constrain another connector or a native command
runner with independent network access. The MCP host is trusted to obtain an actual
human decision; a malicious host or same-user code can bypass a user-level module.

See [specification and gates](specification.md), [validation](validation.md),
[complete tool examples](../family/tools.md) and the family operating guide.
