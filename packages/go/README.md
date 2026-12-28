# Ephaptic Go server (experimental)

Import `github.com/ephaptic/ephaptic/packages/go` as `ephaptic`. Given a
`*http.ServeMux` and an application context, register a method like this:

```go
server := ephaptic.Server{Methods: map[string]ephaptic.Method{
    "echo": {
        Params: []string{"message"},
        Handle: func(c *ephaptic.Call) (any, error) { return c.Args[0], nil },
    },
}}
mux.Handle("/_ephaptic", server.Handler(ctx))
```

Configure methods before serving and keep using the same `*Server` without
copying it. Set `LoadIdentity` to validate auth, and
`RequiresLogin` on protected methods. Errors or panics in the loader leave the
caller anonymous. Handlers can return `*ephaptic.ServiceError` for public errors
or `ephaptic.Stream` for incremental output. See `cmd/parity-server` for examples;
its loopback-only test loader trusts the supplied token.

The WebSocket upgrader accepts clients without an `Origin` header and checks
browser origins against the request host by default. Cross-origin browser
connections are rejected.

For a private endpoint set `Server.RequireLogin` to deny anonymous calls
before method lookup or argument binding. `Server.Compression` opts that
server into permessage-deflate without sharing history between messages.
Both flags default to false. Use separate servers for endpoints with different
policies. Large responses also require sufficient read limits in each client.

## Parity contract

Mount the server at `/_ephaptic`. Each binary WebSocket message contains one
MessagePack map, using the same frames as the Python client and TS server:

- An initial `{type: "init", auth?}` loads one identity for this connection.
  There is no acknowledgement. A first RPC without init is anonymous; later
  init frames cannot change the user. Only a nil identity is anonymous.
- `{type: "rpc", id, name, args?, kwargs?}` binds positional and named arguments
  to the registered parameter list. A reply is `{id, result}` or
  `{id, error: {code, message, data}}`. Null, false, zero and empty values count
  as supplied values. Unexpected errors are masked as `INTERNAL`.
- Streams send `{id, stream: true}`, zero or more `{id, chunk}` frames in order,
  then either `{id, done: true}` or one error. Calls can interleave by ID.
- Events use `{type: "event", name, payload: {args: [], kwargs}}`. The list of
  recipients stays on the server.

## Events

`c.Emit("updated", fields)` sends only to the calling socket, even when the
same user has other connections. From a handler or a background task, use
`Server.Broadcast` to reach every active connection for selected users:

```go
queued, err := server.Broadcast([]any{"alice", int64(42)}, "updated", map[string]any{"version": 3})
```

For positional events (including a single object passed as the first argument),
use `server.BroadcastArgs(users, name, []any{object}, nil)` or
`c.EmitArgs(name, []any{object}, nil)`. A nil positional list encodes as `[]`
and a nil keyword map as `{}`.

Targets match the identity returned by `LoadIdentity`. Strings, booleans and
integers are distinct: `false`, `0`, `"0"` and `""` each identify different
users. Named types use their underlying values, and integer widths and
signedness match by value. Other non-nil Go identities retain their usual RPC
access but cannot receive broadcasts. Anonymous sockets never register.

An empty list does nothing. Duplicate users are matched once. A nil or
unsupported target, or a MessagePack encoding error, fails the whole request
before queueing. `queued` counts connections that accepted the event. Each
connection has room for 64 pending broadcasts. A full queue skips that socket
and returns `ephaptic.ErrBroadcastQueueFull`; retrying can duplicate events on
other sockets. Delivery is asynchronous, so an RPC reply can arrive first.
Disconnecting or canceling the handler's server context discards pending events.

## Scope and limits

This slice supports string-keyed maps, signed 64-bit correlation IDs and fixed
parameters. For optional arguments add `Defaults: map[string]any{"limit": 100,
"cursor": nil}` to a method listing those names in `Params`. Defaults apply
only to omitted fields; callers may still pass explicit nil, zero or false.
Shared defaults must be treated as immutable. Missing required, duplicate and
extra arguments return `VALIDATION_ERROR`. `Server.BindingDetails` opts in
to naming the declared parameter when required or supplied twice and to
describing excess positional arguments. Only a login-protected method with
`KeywordDetails` also enabled may identify one unexpected ASCII keyword
(up to 64 bytes). Argument values are never reflected by the binder. Decoded
integers fitting int64 remain signed; larger positive arguments stay uint64
instead of wrapping to negative numbers. The server encodes nonnegative
integers using the smallest unsigned MessagePack width, matching Python
and JS. This matters when a large list is near the client receive limit.
Broadcasts are local to one `Server` instance. There is no Redis forwarding,
Go client, HTTP RPC routing, rate limiting or schema generation.

Calls run concurrently. Keep shared data safe for concurrent use, stop on
`c.Context.Done()` or a failed yield, and cancel the application context on
shutdown to close upgraded sockets. The connection closes on a message over
1 MiB, more than 64 outstanding calls, a failed write or a 10-second write
timeout. An unencodable result or error returns `INTERNAL` on the same socket.

## Tests

From `packages/go` with Go 1.23+ and the Python package's test dependencies:

```sh
go test -race ./...
EPHAPTIC_PARITY_SERVER=go PYTHONPATH=../python python -m pytest ../python/tests/parity_test.py
```

The Python suite defaults to `ts`. Use `EPHAPTIC_PARITY_SERVER=both` to run it
twice after building `packages/js/server`. The Go fixture builds a temporary
binary and starts it on loopback with `PARITY_PORT=0`; it prints `READY <port>`.

To test the built `@ephaptic/client` directly from `packages/go`, use Node
22.12+ and Go 1.23+. The JavaScript suite defaults to `go` and builds the
client before each run:

```sh
npm --prefix ../js/client ci --ignore-scripts
npm --prefix ../js/client run test:parity
```

To run the same checks against both loopback fixtures, also build the TS server:

```sh
npm --prefix ../js/server ci --ignore-scripts
npm --prefix ../js/server run build
EPHAPTIC_PARITY_SERVER=both npm --prefix ../js/client run test:parity
```

The JavaScript client sends positional arguments. The Python suite covers named
arguments. The reconnect check closes the underlying WebSocket and waits for
the client's automatic retry while the server stays up.
