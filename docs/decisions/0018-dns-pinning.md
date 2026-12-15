# 0018: One DNS answer per hostname per session

Status: Accepted (2026-12-15)

## Context

A server names URLs we later fetch (server cards, icons, the HTTP+SSE
endpoint), and same-origin checks compare hostnames.  With DNS
rebinding, the name stays the same while its address moves, for example
to an internal service, so a same-origin rule alone does not keep the
driver talking to the host the user chose.

## Decision

- `NetConfig` carries a `DnsPins` table shared by every `HttpClient`
  built from it.  A hostname is resolved once; the first address that
  accepts a connection is pinned, and every later direct connection to
  that name goes to it.
- The pool is opened to the address while the TLS server name, the
  certificate check and the `Host` header use the hostname, so pinning
  never weakens TLS.  Proxied targets are not pinned: the proxy
  resolves.  IP literals have nothing to pin.
- A pinned address that stops answering is an error, never a silent
  re-resolution.  Only the user re-resolves, with `/reconnect resolve`.

## Consequences

- Loopback and other local test servers work unchanged: `localhost`
  pins whichever address the server listens on.
- A server that moves address mid-session needs `/reconnect resolve`.
- Through a proxy, rebinding protection is the proxy's; the connection
  report says so.
- `tests/test_net.py::TestDnsPinning` covers a changed answer, address
  fallback, TLS name checks, proxies and `forget()`.
