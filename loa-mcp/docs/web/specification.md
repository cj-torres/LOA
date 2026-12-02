# loa-web specification

The original 0.5.1 validation record covers request permission and retained snapshots.
The current adapter also supports structured queries and scoped file delivery.

## Purpose and workflows

loa-web retrieves HTTP(S) website/API responses and provides local, bounded queries
against immutable saved responses. It is a tenth optional module in the aggregate
LOA server and can run alone with core discovery using `--profile web` or
`--module web`. A weak model should receive that narrow profile rather than native
execution tools that could bypass its network policy.

Workflows: fetch a document, read selected text, find literal text with context,
extract links/headings/tables/forms, query JSON by RFC 6901 pointer, inspect HTTP
errors/headers, prepare and approve an explicit API request, reconnect to an
in-flight request, cancel, and retrieve retained results without sending again.
No JavaScript, subresource loading, form automation, browser cookies, .netrc,
ambient credentials, environment proxies or background crawling is used.

## Permission boundary

Default `web.read_policy = "public_reads"`: anonymous public GET/HEAD requests run
automatically, preserving query strings. Removing queries would change search,
pagination, filtering and signed resource URLs. Fragments (`#...`) are removed
before transmission; encoded `%23` or `%3F` inside a query remain query data.
GET/HEAD bodies are unsupported. POST/PUT/PATCH/DELETE/OPTIONS, explicit headers
(including Authorization and Cookie) and configured local origins require human
approval of the exact normalized URL, method, headers and body.

The optional trusted-host `approve_all` policy requires permission for every
request, including GET/HEAD with or without a query. Neither policy can be changed
through a model-facing preference. Existing explicit settings survive upgrades.
Planning, approval review and saved-page queries make no DNS/HTTP requests.
The public_reads default accepts URL-based disclosure and potentially stateful
GET endpoints; it does not claim to prevent all data transmission through URLs.

Approval comes from a trusted MCP client's form elicitation UI, with explicit
accept plus a checked consent field. A local plain-text desktop review dialog is
a fallback for clients without form elicitation. Neither a tool argument such as
approved=true nor website text can authorize transmission. There is no approval
MCP tool. Cancellation, declined/empty responses, timeouts, missing UI and expired
plans authorize nothing. Complete request text is available for review; request
body size is bounded to make review possible. No new secret is requested by the UI.
The preview is fenced JSON with backticks and HTML delimiters escaped as JSON
Unicode sequences. A Markdown-rendering client cannot turn request content into
an image or HTML element; parsing the JSON recovers the exact reviewed text.

Approval binds one request digest, private owner, policy revision, expiry and
single execution. The server claims it atomically before dispatch. There are no
wildcard/domain grants, automatic retries, redirect forwarding, method rewriting,
cookie storage, or automatic sending of response-provided tokens. A redirect is
returned as data. Following it is a separate request evaluated under the same
permission policy; anonymous public GET/HEAD may proceed automatically.

This enforces the stated request boundary for a model confined to loa-web. It is not a sandbox against
other tools with arbitrary execution or a malicious MCP host running as this user.
The host is trusted to show the elicitation and report the human's actual choice.

## HTTP transport

HTTP and HTTPS are supported. TLS certificates and hostnames are verified. Only
GET, HEAD, OPTIONS, POST, PUT, PATCH and DELETE are accepted. CONNECT, TRACE,
non-HTTP schemes, URL userinfo, malformed authorities, header injection, and
caller-supplied framing/routing/hop-by-hop headers are rejected before network I/O.
Bodies are explicit UTF-8 text or JSON, at most 16 KiB; GET/HEAD bodies are rejected.
Cookies and authorization are never discovered or inherited; explicit headers
are reviewable request data requiring approval.

DNS is bounded and performed after permission. Resolve once and connect to the
validated address while retaining the original TLS SNI/Host. Private/loopback
origins require an exact entry in trusted family.json `web.local_origins`; the
model cannot add that entry. Link-local/metadata, multicast, unspecified and
reserved destinations remain blocked. Mixed public/private DNS cannot bypass
scope. Proxies, redirects, HTML resources and content-supplied requests never run.

Requests have bounded connection/overall deadlines, response headers and body
sizes. Identity content encoding is requested; gzip is decoded with a strict
expanded-size bound. Unsupported content encodings are reported. A response-size
limit returns an explicit partial snapshot. HTTP 4xx/5xx responses retain their
status and readable body. Broken TLS/network delivery is distinguished from an
HTTP status failure. A failed or uncertain send is never silently retried.

## Content, results and state

Every retained snapshot records source URL, HTTP status, retrieval time, media type, body
SHA-256, completeness and a stable response ID. Response content and derived
links/forms are labeled untrusted website data. Script/style content is excluded
from ordinary HTML text; raw content is available explicitly as inert data.
No executable page context or templating engine is created.

MCP responses retain LOA's 24,000-byte envelope limit and real continuation.
Text/raw reads use offsets; local query results use owner cursors. JSON pointers
are parsed without eval; text search is literal to avoid unbounded regex execution.
Plans expire after five minutes, response snapshots after 24 hours. The cache
retains at most 64 snapshots (2 MiB each); eviction/expiry is an explicit conflict.
Request journals keep minimal identity/status plus necessary private recovery data.
Usage records contain tool/status/duration, never raw URLs, headers or bodies.

Long requests run in detached ordinary-user workers, survive MCP disconnect and
expose operation_get/cancel. Idempotency keys bind the same logical request. A
lost worker after dispatch yields an uncertain outcome, not a repeat POST.
Cancellation does not undo bytes already sent or remote effects.
Pending plans from 0.5.0 must be recreated: the policy revision includes the new
default semantics. Completed response snapshots and history remain available.

## Public tools

- `loa_web_fetch`: GET/HEAD convenience; request permission as required and retain response.
- `loa_web_read`: bounded text/raw/metadata reads of a retained response.
- `loa_web_query`: local text/HTML queries and JSON Pointer queries with optional bounded array filters and field selection.
- `loa_web_save`: copy a retained snapshot to a new scoped file, verifying its digest and reporting any truncation.
- `loa_web_download`: stream one pinned GET into a new scoped file, with existing request consent, no redirect following, a 256 MiB maximum and independent decoded/wire limits. A complete successful response is verified before atomic publication.
- `loa_web_request_plan`: validate and prepare an exact HTTP request without network I/O.
- `loa_web_request_send`: apply the permission policy and dispatch a prepared request once.
- `loa_web_history`: bounded local request history without raw bodies or credentials.
- `loa_web_operation_get`: reconnect/status/result pages, including indeterminate sends.
- `loa_web_operation_cancel`: stop pending/active work, reporting possible completed effects.

All tools have explicit input/output schemas, examples, backend information and
permission/recovery guidance. MCP destructive/read-only annotations cannot stand
in for enforcement.

## Release gates

1. Native STDIO discovery exposes all ten web tools and only core+web in the narrow profile.
2. Pending/denied/cancelled/expired requests send zero HTTP requests; strict planning also sends no DNS queries.
3. Only the exact reviewed request executes. Forged approval args, changed plans,
   concurrent sends, stale policy, reused keys and expired approvals cannot bypass consent.
4. Default public GET/HEAD works without a permission UI, preserves query bytes
   and omits fragments. Explicit approve_all still gates those same requests.
5. Redirects (including 307/308), cookies, credentials, proxies and HTML/script requests cannot send implicitly.
6. DNS rebinding/private destinations, malformed URLs/headers, insecure TLS and forbidden methods are rejected.
7. Real HTTP GET/HEAD/POST/JSON workflows work through MCP with a disposable server and test consent client.
8. Unicode HTML/text/JSON queries and pagination reconstruct results; binary/oversize/gzip handling is bounded.
9. Disconnect/reconnect, cancellation, uncertain delivery and duplicate keys preserve at-most-once dispatch semantics.
10. Existing 106 family and 72 compatibility tools remain accounted for; optional web failure leaves file/search available.
11. Install under the existing ordinary-user release link, preserve settings/state/services/database, and verify a fresh client.

## Design references

HTTP method and URI privacy semantics: [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110.html).
Human permission transport: [MCP elicitation](https://modelcontextprotocol.io/specification/2025-11-25/client/elicitation).
DNS/redirect destination checks: [MCP security guidance](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices).
Local JSON selection: RFC 6901 semantics, implemented without code evaluation.
