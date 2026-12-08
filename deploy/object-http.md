# Native object download connection reuse

This is an opt-in transport qualification feature. It is disabled by default:

```dotenv
JUDGE_OBJECT_HTTP_REUSE=false
```

It changes how the trusted supervisor obtains testcase/bundle/checker bytes.
It does not change participant compilation, execution, resource corrections,
testcase ordering, sandbox isolation or the8MiB in-memory bundle limit.
The per-file128MiB bound remains in both the reader and the existing spool.

## Scope and trust

Every `JudgeExecutor.judge()` call owns a new pool. Parallel testcase workers
share at most two HTTP/1.1 connections. A job can contact at most four distinct
origins; a connection is never reused across jobs/accounts/leases. No cookies,
Authorization headers, Referer headers, response cache or signed URLs are
stored outside the live request. Pool shutdown closes idle and active sockets
and joins its bounded-lifetime cancellation/deadline watcher.

The initial allowlist is the configured `INTERNAL_API_BASE_URL` origin plus
`JUDGE_OBJECT_URL_ORIGINS`. These may contain up to16 distinct origins, while
the job's used-origin limit remains4. If a separate fixed Core artifact origin
is required, add it explicitly:

```dotenv
JUDGE_OBJECT_HTTP_ALLOWED_ORIGINS=https://approved-judge.example
```

Do not infer trust from the first assigned URL, request headers or redirects.
Inspect each node's effective configuration before qualification. Existing
MinIO origin rewriting keeps its original signed path/query unchanged. HTTP
redirects are bounded to3 hops, each destination must be allowlisted, and an
HTTPS-to-HTTP downgrade is rejected. Paths and signed query strings are passed
unchanged; redirected requests add no inherited credentials or referrer.

HTTPS retains default certificate/hostname verification, configured system CA
settings such as `SSL_CERT_FILE`, SNI and HTTP/1.1 ALPN. No insecure TLS mode is
provided. Local-file URLs and filesystem objects keep their existing path.
An explicitly approved origin using an environment-configured proxy keeps the
existing unpooled urllib reader, including its existing redirect/timeout rules;
connection reuse is not claimed for that compatibility path.

## Completion and failure

Each direct download has one total deadline, including pool admission,
redirects and every resolved TCP address. New sockets are owned before a
nonblocking TCP connect starts. TLS wraps without a hidden blocking handshake;
the owned SSL socket completes its handshake through the same cancellation and
deadline checks. Existing per-read socket timeouts remain bounded by that
deadline. The watcher continues to interrupt socket/header/body waits after
cancellation until the job pool closes.
The operating system's DNS resolver is inherited from the existing stdlib
transport and cannot be forcibly interrupted during `getaddrinfo`; current
fixed-IP internal origins avoid that resolver step.

A response must reach verified EOF before its connection can become idle.
Ambiguous length/transfer framing, truncation, chunk errors, partial reads,
limits and cancellation discard the connection. At most one retry is allowed
for a stale reused connection before a response body has been delivered.
Partial bodies never retry/concatenate and cannot become a completed testcase
input. A failed native spool removes its incomplete private output file.

Errors contain fixed descriptions without URLs, tickets, headers or body
content. Object failures remain infrastructure failures; they are not treated
as participant output or a wrong-answer result.

## Qualification and rollout

The runtime fingerprint binds the transport module and the opt-in flag.
Source changes still require the normal new agent version/revision workflow.
This patch does not assign a release version or modify a running agent.

Local tests use real HTTP/1.1 and ephemeral TLS servers. A bounded saturated
loopback TCP backlog and a TLS peer which never answers ClientHello cover
cancellation before HTTP headers. A separate test cancels at raw-to-SSL socket
ownership transfer, and multiple resolved addresses share one total deadline.
Tests also check two-worker
reuse, separate jobs/accounts, default-off behavior, signed-query preservation,
allowlisted redirects, certificate verification, stale idle sockets, size
boundaries, complete/truncated/chunked bodies, cancellation/deadlines and file
descriptor cleanup. These tests do not execute participant programs.

Before production adoption, run a separately authorized paired transport test
through the actual approved Core endpoint with the same immutable source,
testcase manifest, resource policies and cache state. Measure object admission,
connect/headers/body, progress propagation and total request-to-final latency.
Count real server requests/connections and retain verdict/CPU comparisons.
Offline filesystem fixtures cannot demonstrate the live network speedup.
Cold checker compilation and warm execution must be reported separately; no
checker prewarm or bundle-cap increase is included in this feature.
