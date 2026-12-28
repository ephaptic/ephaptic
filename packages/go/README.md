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

Configure methods before serving. Set `LoadIdentity` to validate auth, and
`RequiresLogin` on protected methods. Errors or panics in the loader leave the
caller anonymous. Handlers can return `*ephaptic.ServiceError` for public errors
or `ephaptic.Stream` for incremental output. See `cmd/parity-server` for examples;
its loopback-only test loader trusts the supplied token.

The WebSocket upgrader accepts clients without an `Origin` header and checks
browser origins against the request host by default. Cross-origin browser
connections are rejected.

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
- `Emit` sends `{type: "event", name, payload: {args: [], kwargs}}` to the caller.

## Scope and limits

This slice supports string-keyed maps, signed 64-bit integers and fixed, required
parameters. Missing, duplicate and extra arguments return `VALIDATION_ERROR`.
Events go only to the calling socket. There is no client, HTTP RPC routing,
broadcast, rate limiting or schema generation.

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
