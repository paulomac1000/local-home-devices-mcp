---
description: Describe the composition root, invocation pipeline, adapters, target registry, and artifacts.
doc_id: reference.system-architecture
type: reference
status: evolving
rigor: operational
owners: [repository-maintainers]
verification: Run unit, adapter integration, real stdio, real Streamable HTTP, wheel, container, and dependency-readiness probes.
---

# System architecture

`server.py` loads immutable `Settings` and delegates to `local_home_devices_mcp.composition`. The composition root creates FastMCP, authentication, the target resolver, `OperationGate`, artifact storage, adapters, and supported transports.

For every tool call, middleware authenticates the principal, authorizes capability and selector namespace, resolves and authorizes a stable target when applicable, applies a bounded principal rate limiter and absolute deadline, acquires concurrency ownership, revalidates identity, invokes the adapter, enforces the final response limit, and maps failures to stable machine-readable MCP error codes.

The HTTP boundary is separate from capability policy. It bounds connections, queue depth, queue wait, ingress read time, headers, body size, Host/Origin policy, and final buffered JSON response bytes before handing the request to FastMCP.

`LegacyRegistrationProxy` is a migration boundary. It replaces model selectors with the authorized address, wraps blocking calls in a bounded worker pool, retains ownership until cancelled physical work ends, and normalizes legacy envelopes. Global compatibility patches obtain Settings from the current invocation context so public calls are not bound to whichever server instance installed a patch first.

The device HTTP adapter treats `timeout_seconds` as the per-socket-operation inactivity limit; it is not silently reused as a cumulative operation budget. Each transport request also has a 30-second monotonic wall-clock limit, three times the default 10-second socket inactivity timeout, and a 2 MiB response-body limit. The inactivity limit bounds a stalled individual socket operation, while the total request limit also bounds a peer that keeps making intermittent progress; the body limit applies incrementally to successful and error responses. Startup configuration calls derive one absolute operation deadline from the invocation policy and share it across discovery, identity checks, pre-read, write, and read-back; the effective per-request deadline is the earlier of this and the 30-second request limit. The direct-IP transport does not consult environment proxies or `.netrc`, and it bounds connection establishment, response headers, successful bodies, and error bodies. A write redirect is refused before its body is read. Permitted read redirects and connection retries share the same remaining request and operation budgets.

When a caller cancels or the invocation deadline expires, the adapter interrupts pending socket I/O. The target permit remains held until its blocking worker exits; an outer response timeout does not itself stop that worker. A startup-write refusal before request dispatch is `REFUSED_NO_MUTATION` with `changed:false` and `write_performed:false`. Once dispatched, a lost or invalid acknowledgement is not evidence of persistence. Only byte-exact read-back yields `APPLIED_VERIFIED`; `ACK_SCHEDULED` remains reserved for the restart operation.

`/ready` checks component registration plus target-registry and artifact-store dependency state. Registration count alone is not considered readiness.

Candidate-local CI is not approval authority for itself. Final adoption/release acceptance is bound outside the assessed tree to one immutable SHA and exact artifact identities.
