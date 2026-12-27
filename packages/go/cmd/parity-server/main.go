// Command parity-server provides the same test application as the TS fixture.
package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/ephaptic/ephaptic/packages/go"
)

func main() {
	port := os.Getenv("PARITY_PORT")
	if port == "" {
		port = "0"
	}
	listener, err := net.Listen("tcp4", net.JoinHostPort("127.0.0.1", port))
	if err != nil {
		log.Fatal(err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	mux := http.NewServeMux()
	mux.Handle("/_ephaptic", fixture.Handler(ctx))
	server := &http.Server{Handler: mux, ReadHeaderTimeout: 5 * time.Second}
	go func() {
		<-ctx.Done()
		server.Close()
	}()
	fmt.Printf("READY %d\n", listener.Addr().(*net.TCPAddr).Port)
	if err := server.Serve(listener); !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}

var fixture = ephaptic.Server{
	LoadIdentity: func(_ context.Context, auth any) (any, error) {
		fields, _ := auth.(map[string]any)
		return fields["token"], nil
	},
	Methods: map[string]ephaptic.Method{
		"add": {Params: []string{"a", "b"}, Handle: func(c *ephaptic.Call) (any, error) {
			a, okA := c.Args[0].(int64)
			b, okB := c.Args[1].(int64)
			if !okA || !okB {
				return nil, &ephaptic.ServiceError{Code: "VALIDATION_ERROR", Message: "Expected integers."}
			}
			return a + b, nil
		}},
		"echo": {Params: []string{"msg"}, Handle: func(c *ephaptic.Call) (any, error) {
			return c.Args[0], nil
		}},
		"whoami":       {Handle: func(c *ephaptic.Call) (any, error) { return c.User, nil }},
		"returns_null": {Handle: func(*ephaptic.Call) (any, error) { return nil, nil }},
		"named": {Params: []string{"first", "second"}, Handle: func(c *ephaptic.Call) (any, error) {
			return fmt.Sprintf("%v|%v", c.Args[0], c.Args[1]), nil
		}},
		"boom": {Handle: func(*ephaptic.Call) (any, error) {
			return nil, &ephaptic.ServiceError{
				Code: "INSUFFICIENT_FUNDS", Message: "You are broke.", Data: map[string]any{"available": 3},
			}
		}},
		"kaboom": {Handle: func(*ephaptic.Call) (any, error) {
			return nil, errors.New("test-only sk-proj-abcd")
		}},
		"secret": {RequiresLogin: true, Handle: func(*ephaptic.Call) (any, error) {
			return "sk-proj-1234", nil
		}},
		"countdown": {Params: []string{"n"}, Handle: func(c *ephaptic.Call) (any, error) {
			n, ok := c.Args[0].(int64)
			if !ok {
				return nil, &ephaptic.ServiceError{Code: "VALIDATION_ERROR", Message: "Expected an integer."}
			}
			return ephaptic.Stream(func(yield func(any) error) error {
				for i := n; i > 0; i-- {
					if err := yield(i); err != nil {
						return err
					}
				}
				return nil
			}), nil
		}},
		"falsy_stream": {Handle: func(*ephaptic.Call) (any, error) {
			return ephaptic.Stream(func(yield func(any) error) error {
				for _, v := range []any{0, nil, 1} {
					if err := yield(v); err != nil {
						return err
					}
				}
				return nil
			}), nil
		}},
		"badstream": {Handle: func(*ephaptic.Call) (any, error) {
			return ephaptic.Stream(func(yield func(any) error) error {
				if err := yield(1); err != nil {
					return err
				}
				return &ephaptic.ServiceError{Code: "INSUFFICIENT_FUNDS", Message: "stream broke"}
			}), nil
		}},
		"ping": {Handle: func(c *ephaptic.Call) (any, error) {
			return "sent", c.Emit("pong", map[string]any{"ok": true})
		}},
	},
}
