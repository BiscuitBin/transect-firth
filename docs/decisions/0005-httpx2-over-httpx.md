# 0005: Use `httpx2` instead of `httpx`

## Status

Accepted

## Context

Once the receiver implements HTTP behaviour, tests will exercise the ASGI application and any outbound HTTP calls (such as object-store checks) in process on `anyio` across both `asyncio` and `trio`. Upstream `httpx` is unmaintained, and `respx` only patches `httpx` rather than working as a clean transport boundary for `httpx2`.

## Decision

- Use `httpx2` rather than `httpx` wherever an HTTP client or ASGI test client is needed.
- Fake HTTP in tests at the transport boundary using `httpx2`'s own transports (`ASGITransport` / mock transports), never `respx` or mock libraries.
- Ban `httpx` and `respx` in `ruff.toml` and in the `uv.lock` deny list (enforced by bootstrap ticket 02).
- Do not add `httpx2` during bootstrap; the `httpx2` test harness arrives with the post-spike receiver skeleton once receiver spike 02 selects the server stack.

## Consequences

- The project avoids taking a new dependency on an unmaintained HTTP client library.
- HTTP tests run in process without real sockets or global monkey-patching, on both `asyncio` and `trio`.
- Third-party test helpers or integrations that import or patch `httpx` directly (including `respx` or frameworks whose default test client pulls in `httpx`) cannot be used; spike 02 checks candidate stacks against the `uv.lock` deny list before choosing one.
- Revisit only if upstream `httpx` resumes maintenance or the ecosystems converge.
