package ephaptic_test

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
	"github.com/ephaptic/ephaptic/packages/go"
)

func receive[T any](t *testing.T, c <-chan T, what string) (v T) {
	t.Helper()
	select {
	case v = <-c:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for " + what)
	}
	return v
}

func TestCallsOverTheLimitWaitInsteadOfClosingTheConnection(t *testing.T) {
	for _, tc := range []struct{ configured, want int }{{0, 64}, {3, 3}} {
		const calls = 200
		var running, peak atomic.Int64
		started, unblock := make(chan struct{}, calls), make(chan struct{})
		p := dial(t, &ephaptic.Server{MaxConcurrentCalls: tc.configured, Methods: map[string]ephaptic.Method{
			"slow": {Handle: func(*ephaptic.Call) (any, error) {
				peak.Store(max(peak.Load(), running.Add(1)))
				defer running.Add(-1)
				started <- struct{}{}
				<-unblock
				return true, nil
			}},
		}})
		for id := range calls {
			p.send(frame{"type": "rpc", "id": id, "name": "slow"})
		}
		for range tc.want {
			receive(t, started, "the first calls to start")
		}
		select {
		case <-started:
			t.Fatal("ran more calls than the limit")
		case <-time.After(50 * time.Millisecond):
		}
		close(unblock)
		seen := make(map[any]bool)
		for range calls {
			f := p.read()
			if f["result"] != true || seen[f["id"]] {
				t.Fatalf("unexpected or duplicate reply: %v", f)
			}
			seen[f["id"]] = true
		}
		if got := peak.Load(); got > int64(tc.want) {
			t.Fatalf("%d calls ran at once, want at most %d", got, tc.want)
		}
	}
}

func TestOpenStreamsDoNotBlockOtherCalls(t *testing.T) {
	p := dial(t, &ephaptic.Server{MaxConcurrentCalls: 1, Methods: map[string]ephaptic.Method{
		"watch": {Handle: func(c *ephaptic.Call) (any, error) {
			return ephaptic.Stream(func(func(any) error) error {
				<-c.Context.Done()
				return c.Context.Err()
			}), nil
		}},
		"ping": {Handle: func(*ephaptic.Call) (any, error) { return "pong", nil }},
	}})
	for id := range int64(5) {
		p.send(frame{"type": "rpc", "id": id, "name": "watch"})
		p.want(frame{"id": id, "stream": true})
	}
	for id := range int64(3) { // releasing a slot twice would deadlock or panic
		p.send(frame{"type": "rpc", "id": id, "name": "ping"})
		p.want(frame{"id": id, "result": "pong"})
	}
}

func TestDisconnectDropsWaitingCalls(t *testing.T) {
	var runs atomic.Int32
	started, stopped := make(chan struct{}, 10), make(chan struct{})
	s := &ephaptic.Server{MaxConcurrentCalls: 1, Methods: map[string]ephaptic.Method{
		"wait": {Handle: func(c *ephaptic.Call) (any, error) {
			runs.Add(1)
			started <- struct{}{}
			<-c.Context.Done()
			return nil, c.Context.Err()
		}},
	}}
	h := s.Handler(context.Background())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(stopped)
		h.ServeHTTP(w, r)
	}))
	defer srv.Close()
	p := connectPeer(t, context.Background(), nil, srv.URL)
	for id := range 10 {
		p.send(frame{"type": "rpc", "id": id, "name": "wait"})
	}
	receive(t, started, "a call to start")
	p.conn.CloseNow()
	receive(t, stopped, "the session to end")
	if n := runs.Load(); n != 1 {
		t.Fatalf("%d calls ran, want only the first", n)
	}
}

func TestPendingRequestMemoryIsBounded(t *testing.T) {
	ephaptic.SetMaxPendingBytes(t, 64<<10)
	var logs bytes.Buffer
	started, stopped := make(chan struct{}, 100), make(chan struct{})
	s := &ephaptic.Server{Logger: slog.New(slog.NewTextHandler(&logs, nil)), Methods: map[string]ephaptic.Method{
		"wait": {Handle: func(c *ephaptic.Call) (any, error) {
			started <- struct{}{}
			<-c.Context.Done()
			return nil, c.Context.Err()
		}},
	}}
	h := s.Handler(context.Background())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(stopped)
		h.ServeHTTP(w, r)
	}))
	defer srv.Close()
	p := connectPeer(t, context.Background(), nil, srv.URL)
	call := frame{"type": "rpc", "id": 1, "name": "wait"}
	for range 60 { // just over 1 KiB each
		p.send(call)
	}
	for range 60 {
		receive(t, started, "calls within the bound")
	}
	for range 5 {
		if p.conn.Write(context.Background(), websocket.MessageBinary, []byte("\x83\xa4type\xa3rpc\xa2id\x01\xa4name\xa4wait")) != nil {
			break // already closed
		}
	}
	receive(t, stopped, "the connection to close")
	if !strings.Contains(logs.String(), "too many pending calls") {
		t.Fatalf("missing warning: %q", logs.String())
	}
}

func TestAllowedOrigins(t *testing.T) {
	const app = "https://app.example.com"
	for _, tc := range []struct {
		allowed []string
		origin  string
		want    bool
	}{
		{nil, "", true},
		{nil, "same host", true},
		{nil, app, false},
		{[]string{app}, "", true},
		{[]string{app}, "same host", true},
		{[]string{app}, app, true},
		{[]string{app}, "HTTPS://App.Example.com", true},
		{[]string{app}, "http://app.example.com", false},
		{[]string{app}, app + ":8443", false},
		{[]string{app}, app + ".evil.example", false},
		{[]string{"https://*.example.com"}, app, false}, // not a glob
		{[]string{"http://localhost:5173", "http://[::1]:5173"}, "http://[::1]:5173", true},
		{[]string{"*"}, app, true},
		{[]string{"*"}, "null", true},
		{[]string{app}, "null", false},
	} {
		srv := httptest.NewServer((&ephaptic.Server{AllowedOrigins: tc.allowed}).Handler(context.Background()))
		header := http.Header{}
		if tc.origin == "same host" {
			header.Set("Origin", srv.URL)
		} else if tc.origin != "" {
			header.Set("Origin", tc.origin)
		}
		conn, _, err := websocket.Dial(context.Background(), srv.URL, &websocket.DialOptions{HTTPHeader: header})
		if (err == nil) != tc.want {
			t.Errorf("AllowedOrigins=%v Origin=%q: accepted=%v, want %v", tc.allowed, tc.origin, err == nil, tc.want)
		}
		if conn != nil {
			conn.CloseNow()
		}
		srv.Close()
	}
}

func TestServiceErrorDefaultsMatchOtherServers(t *testing.T) {
	shared := &ephaptic.ServiceError{}
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"bare":  {Handle: func(*ephaptic.Call) (any, error) { return nil, shared }},
		"coded": {Handle: func(*ephaptic.Call) (any, error) { return nil, &ephaptic.ServiceError{Code: "GONE"} }},
	}})
	for name, code := range map[string]string{"bare": "ERROR", "coded": "GONE"} {
		p.send(frame{"type": "rpc", "id": 1, "name": name})
		p.want(frame{"id": int64(1), "error": frame{"code": code, "message": "An error occurred.", "data": nil}})
	}
	if *shared != (ephaptic.ServiceError{}) {
		t.Fatal("modified the handler's error")
	}
}

type brokenError struct{ text *string }

func (e *brokenError) Error() string { return *e.text }

func TestHiddenErrorsAreLoggedWithoutCredentials(t *testing.T) {
	for _, tc := range []struct {
		name  string
		run   func() (any, error)
		login func() (any, error)
		want  []string
	}{
		{"error", func() (any, error) { return nil, errors.New("db exploded") }, nil, []string{"method=call", "db exploded"}},
		{"panic", func() (any, error) { panic("oops") }, nil, []string{"method=call", "oops", "limits_test.go"}},
		{"stream", func() (any, error) {
			return ephaptic.Stream(func(func(any) error) error { return errors.New("mid-stream") }), nil
		}, nil, []string{"mid-stream"}},
		{"broken error", func() (any, error) { return nil, (*brokenError)(nil) }, nil, []string{"method=call"}},
		{"nil public error", func() (any, error) { return nil, (*ephaptic.ServiceError)(nil) }, nil, []string{"method=call"}},
		{"public error", func() (any, error) { return nil, &ephaptic.ServiceError{Code: "X"} }, nil, nil},
		{"loader error", nil, func() (any, error) { return nil, errors.New("db down") }, []string{"identity loader failed", "db down"}},
		{"loader panic", nil, func() (any, error) { panic("oops") }, []string{"identity loader panicked", "oops", "limits_test.go"}},
		{"identity type", nil, func() (any, error) { return struct{ Token string }{"hunter2"}, nil }, []string{"unsupported identity", "struct"}},
		{"anonymous", nil, func() (any, error) { return nil, nil }, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			s := &ephaptic.Server{Logger: slog.New(slog.NewTextHandler(&logs, nil)), Methods: map[string]ephaptic.Method{
				"call": {Handle: func(*ephaptic.Call) (any, error) {
					if tc.run == nil {
						return true, nil
					}
					return tc.run()
				}},
			}}
			if tc.login != nil {
				s.LoadIdentity = func(context.Context, any) (any, error) { return tc.login() }
			}
			p := dial(t, s)
			p.send(frame{"type": "init", "auth": "hunter2"})
			p.send(frame{"type": "rpc", "id": 1, "name": "call"})
			// The log line is written before the reply that ends each call.
			for f := p.read(); f["stream"] == true; f = p.read() {
			}
			got := logs.String()
			for _, want := range tc.want {
				if !strings.Contains(got, want) {
					t.Errorf("log %q lacks %q", got, want)
				}
			}
			if tc.want == nil && got != "" || strings.Contains(got, "hunter2") {
				t.Errorf("unexpected log: %q", got)
			}
		})
	}
}
