# The Go Server

Ephaptic has a Go server too. The JavaScript, Python and Kotlin clients talk to it exactly the same way they talk to the Python server.

!!! warning
    It's **experimental** (`v0.x`), so the API can still change. Some features of the Python server [aren't there yet](#whats-missing).

## Install

You'll need Go 1.23 or newer.

```console
$ go get github.com/ephaptic/ephaptic/packages/go
```

## Your first server

```go title="main.go"
package main

import (
    "context"
    "log"
    "net/http"

    "github.com/ephaptic/ephaptic/packages/go"
)

func main() {
    server := &ephaptic.Server{
        Methods: map[string]ephaptic.Method{
            "add": {
                Params: []string{"a", "b"},
                Handle: func(c *ephaptic.Call) (any, error) {
                    a, okA := c.Args[0].(int64)
                    b, okB := c.Args[1].(int64)
                    if !okA || !okB {
                        return nil, &ephaptic.ServiceError{Code: "VALIDATION_ERROR", Message: "Expected integers."}
                    }
                    return a + b, nil
                },
            },
        },
    }

    mux := http.NewServeMux()
    mux.Handle("/_ephaptic", server.Handler(context.Background()))
    log.Fatal(http.ListenAndServe("127.0.0.1:8000", mux))
}
```

Now `await client.add(2, 3)` gives you `5`.

There's no Pydantic here, so **you check the argument types yourself**. Integers arrive as `int64` (or `uint64` if they're too big for that), other numbers as `float64`, objects as `map[string]any` and arrays as `[]any`.

To make an argument optional, give it a default:

```go
"search": {
    Params:   []string{"query", "limit"},
    Defaults: map[string]any{"limit": int64(20)},
    Handle:   search,
},
```

Passing a context you can cancel to `Handler` lets you close every open connection when your app shuts down.

## Connecting from a browser

The Python server accepts connections from every origin until you configure it. The Go server is stricter: browsers can only connect from the **same host and port** as the server. If your frontend lives anywhere else (including a Vite dev server!), list it:

```go
server.AllowedOrigins = []string{"https://my-frontend.app", "http://localhost:5173"}
```

Otherwise you'll get a `403`. `"*"` allows everyone.

## Authentication

`LoadIdentity` receives whatever the client passed as `auth`, and what it returns becomes `c.User`:

```go
server.LoadIdentity = func(ctx context.Context, auth any) (any, error) {
    fields, _ := auth.(map[string]any)
    token, _ := fields["jwt"].(string)
    return verifyToken(token) // the user's ID, or nil for anonymous
}
```

Return a string, an integer or a boolean. Anything else (like a struct) is logged and the connection is treated as anonymous, so return the user's ID and not the whole user. If it returns an error or panics, the connection is anonymous too.

Set `RequiresLogin: true` on a method to reject anonymous callers with `UNAUTHORIZED`, or `RequireLogin: true` on the server to do it for all of them.

## Errors

Return a `*ephaptic.ServiceError` and the client gets it as-is:

```go
return nil, &ephaptic.ServiceError{
    Code:    "INSUFFICIENT_FUNDS",
    Message: "You are broke.",
    Data:    map[string]any{"available": 3},
}
```

Any other error (or a panic) reaches the client as a generic `INTERNAL` error, and the details are logged on the server. They go to `slog.Default()`, or to `server.Logger` if you set one.

## Streaming

Return an `ephaptic.Stream`, and call `yield` for each chunk:

```go
return ephaptic.Stream(func(yield func(any) error) error {
    for i := 3; i > 0; i-- {
        if err := yield(i); err != nil {
            return err // the client is gone, so stop
        }
    }
    return nil
}), nil
```

## Events

```go
// only to the connection making this call
c.Emit("SomethingHappened", map[string]any{"message": "hi"})

// to every connection of these users, from anywhere in your app
server.Broadcast([]any{"alice", int64(42)}, "SomethingHappened", map[string]any{"message": "hi"})
```

## Limits

- A message to the server can be at most 1 MiB.
- Each connection runs up to 64 calls at once, and the rest wait their turn. Change it with `server.MaxConcurrentCalls`. Open streams don't count.
- A `time.Time` is sent as a MessagePack timestamp, so it shows up as a `Date` in JavaScript. The Python server sends an ISO string instead. Return `t.Format(time.RFC3339Nano)` if that's what your client expects.

## What's missing

Compared to the Python server, there's no:

- schema generation, so no generated client types
- argument validation from types
- rate limiting
- Redis, so `Broadcast` only reaches users connected to the same server instance
- router for normal HTTP requests

The finer details are in the [package README](https://github.com/ephaptic/ephaptic/blob/main/packages/go/README.md).
