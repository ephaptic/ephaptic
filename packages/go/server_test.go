package ephaptic_test

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"
	"github.com/ephaptic/ephaptic/packages/go"
	"github.com/ugorji/go/codec"
)

type frame = map[string]any

type peer struct {
	t        *testing.T
	ctx      context.Context
	shutdown context.CancelFunc
	conn     *websocket.Conn
	mp       codec.MsgpackHandle
}

func dial(t *testing.T, server *ephaptic.Server) *peer {
	t.Helper()
	return servePeers(t, server)()
}

func servePeers(t *testing.T, server *ephaptic.Server) func() *peer {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	t.Cleanup(cancel)
	serverCtx, shutdown := context.WithCancel(ctx)
	httpServer := httptest.NewServer(server.Handler(serverCtx))
	t.Cleanup(httpServer.Close)
	t.Cleanup(shutdown)
	return func() *peer { return connectPeer(t, ctx, shutdown, httpServer.URL) }
}

func connectPeer(t *testing.T, ctx context.Context, shutdown context.CancelFunc, url string) *peer {
	t.Helper()
	conn, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(url, "http")+"/_ephaptic", nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.CloseNow() })
	p := &peer{t: t, ctx: ctx, shutdown: shutdown, conn: conn}
	p.mp.MapType = reflect.TypeOf(frame{})
	p.mp.WriteExt = true
	p.mp.SignedInteger = true
	return p
}

func (p *peer) send(f frame) {
	p.t.Helper()
	var b []byte
	if err := codec.NewEncoderBytes(&b, &p.mp).Encode(f); err != nil {
		p.t.Fatal(err)
	}
	if err := p.conn.Write(p.ctx, websocket.MessageBinary, b); err != nil {
		p.t.Fatal(err)
	}
}

func (p *peer) read() frame {
	p.t.Helper()
	kind, b, err := p.conn.Read(p.ctx)
	if err != nil || kind != websocket.MessageBinary {
		p.t.Fatalf("expected a binary frame: type=%v, error=%v", kind, err)
	}
	var f frame
	if err := codec.NewDecoderBytes(b, &p.mp).Decode(&f); err != nil {
		p.t.Fatal(err)
	}
	return f
}

func (p *peer) want(f frame) {
	p.t.Helper()
	if got := p.read(); !reflect.DeepEqual(got, f) {
		p.t.Fatalf("got %#v, want %#v", got, f)
	}
}

func TestBindingAndValidation(t *testing.T) {
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"triple": {Params: []string{"x", "y", "z"}, Handle: func(c *ephaptic.Call) (any, error) {
			return c.Args, nil
		}},
	}})
	if err := p.conn.Write(p.ctx, websocket.MessageBinary, []byte{0xc1}); err != nil {
		t.Fatal(err)
	}
	p.send(frame{"type": "rpc", "id": 8, "name": "triple", "args": []any{nil},
		"kwargs": frame{"z": []byte{1, 2}, "y": false}})
	p.want(frame{"id": int64(8), "result": []any{nil, false, []byte{1, 2}}})
	for _, tc := range []struct {
		name string
		args []any
		kw   frame
		code string
	}{
		{"absent", nil, nil, "NOT_FOUND"},
		{"triple", nil, frame{"z": false}, "VALIDATION_ERROR"},
		{"triple", []any{nil, 2}, frame{"x": 1, "z": 3}, "VALIDATION_ERROR"},
		{"triple", []any{1, 2, 3}, frame{"other": 0}, "VALIDATION_ERROR"},
	} {
		p.send(frame{"type": "rpc", "id": 9, "name": tc.name, "args": tc.args, "kwargs": tc.kw})
		reply := p.read()
		wire, _ := reply["error"].(frame)
		if reply["id"] != int64(9) || wire["code"] != tc.code {
			t.Errorf("%+v: got %#v", tc, reply)
		}
	}
}

func TestOptionalArgumentsPreserveExplicitFalsyAndRejectUnknownNames(t *testing.T) {
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"page": {Params: []string{"topic", "filters", "cursor", "limit", "reverse"}, Defaults: map[string]any{"filters": nil, "cursor": "start", "limit": int64(100), "reverse": true}, Handle: func(c *ephaptic.Call) (any, error) { return c.Args, nil }},
	}})
	for i, tc := range []struct {
		args   []any
		kwargs frame
		want   []any
	}{
		{[]any{"news"}, nil, []any{"news", nil, "start", int64(100), true}},
		{nil, frame{"topic": "news", "cursor": nil, "limit": 0, "reverse": false}, []any{"news", nil, nil, int64(0), false}},
		{[]any{"", frame{}, ""}, frame{"limit": 12}, []any{"", frame{}, "", int64(12), true}},
		{nil, frame{"cursor": "a"}, nil},
		{[]any{"news"}, frame{"topic": "duplicate"}, nil},
		{[]any{"news"}, frame{"bad": "hidden"}, nil},
		{[]any{1, 2, 3, 4, 5, 6}, nil, nil},
	} {
		id := int64(i + 1)
		p.send(frame{"type": "rpc", "id": id, "name": "page", "args": tc.args, "kwargs": tc.kwargs})
		if tc.want == nil {
			p.want(frame{"id": id, "error": frame{"code": "VALIDATION_ERROR", "message": "Invalid arguments.", "data": nil}})
		} else {
			p.want(frame{"id": id, "result": tc.want})
		}
	}
}

func TestBindingDetailsAreOptInAndNeverReflectUnknownNames(t *testing.T) {
	p := dial(t, &ephaptic.Server{BindingDetails: true, Methods: map[string]ephaptic.Method{"lookup": {Params: []string{"item", "count"}, Defaults: map[string]any{"count": 1}}}})
	for _, tc := range []struct {
		args    []any
		kwargs  frame
		message string
	}{
		{nil, nil, "missing a required argument: 'item'"},
		{[]any{nil}, frame{"item": false}, "multiple values for argument 'item'"},
		{[]any{nil}, frame{"other-private-field": false}, "Invalid arguments."},
	} {
		p.send(frame{"type": "rpc", "name": "lookup", "args": tc.args, "kwargs": tc.kwargs, "id": 1})
		p.want(frame{"id": int64(1), "error": frame{"code": "VALIDATION_ERROR", "message": tc.message, "data": nil}})
	}
}

func TestWideUnsignedArgumentsNeverWrapToNegativeIDs(t *testing.T) {
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{"read": {Params: []string{"value"}, Handle: func(c *ephaptic.Call) (any, error) {
		doc := c.Args[0].(frame)
		nums := doc["nested"].([]any)
		return doc["id"] == uint64(1<<63) && nums[0] == int64(1000) && nums[1] == int64(-1) && nums[2] == ^uint64(0), nil
	}}}})
	p.send(frame{"type": "rpc", "name": "read", "id": 1, "kwargs": frame{"value": frame{"id": uint64(1 << 63), "nested": []any{1000, -1, ^uint64(0)}}}})
	p.want(frame{"id": int64(1), "result": true})
}

func TestPrivateKeywordDiagnosticsAreBounded(t *testing.T) {
	connect := servePeers(t, &ephaptic.Server{BindingDetails: true, LoadIdentity: func(_ context.Context, auth any) (any, error) { return auth, nil },
		Methods: map[string]ephaptic.Method{"read": {Params: []string{"item"}, RequiresLogin: true, KeywordDetails: true}}})
	request := frame{"type": "rpc", "name": "read", "id": 1, "args": []any{1}, "kwargs": frame{"extra": true}}
	anon := connect()
	anon.send(request)
	anon.want(frame{"id": int64(1), "error": frame{"code": "UNAUTHORIZED", "message": "Unauthorized.", "data": nil}})
	p := connect()
	p.send(frame{"type": "init", "auth": "synthetic"})
	for _, tc := range []struct {
		args   []any
		kwargs frame
		want   string
	}{
		{[]any{1, 2}, nil, "too many positional arguments"},
		{[]any{1}, frame{"extra": false}, "got an unexpected keyword argument 'extra'"},
		{[]any{1}, frame{"other_field2": nil}, "got an unexpected keyword argument 'other_field2'"},
		{[]any{1}, frame{"extra\nname": 0}, "Invalid arguments."},
		{[]any{1}, frame{strings.Repeat("a", 65): 0}, "Invalid arguments."},
		{[]any{1}, frame{"two": 1, "names": 1}, "Invalid arguments."},
	} {
		request["args"], request["kwargs"] = tc.args, tc.kwargs
		p.send(request)
		p.want(frame{"id": int64(1), "error": frame{"code": "VALIDATION_ERROR", "message": tc.want, "data": nil}})
	}
}

func TestInvalidNamesCannotReachEmptyKey(t *testing.T) {
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"": {Handle: func(*ephaptic.Call) (any, error) { return "unexpected", nil }},
	}})
	for _, request := range []frame{
		{"type": "rpc", "id": 1},
		{"type": "rpc", "id": 1, "name": false},
	} {
		p.send(request)
		got := p.read()
		wire, _ := got["error"].(frame)
		if got["id"] != int64(1) || wire["code"] != "NOT_FOUND" {
			t.Errorf("%v: got %v", request, got)
		}
	}
}

func TestServerLoginBeforeDispatch(t *testing.T) {
	var calls atomic.Int32
	s := &ephaptic.Server{RequireLogin: true,
		LoadIdentity: func(_ context.Context, auth any) (any, error) { return auth, nil },
		Methods:      map[string]ephaptic.Method{"read": {Handle: func(*ephaptic.Call) (any, error) { calls.Add(1); return true, nil }}},
	}
	connect := servePeers(t, s)
	p := connect()
	for _, name := range []any{"read", "missing", nil, false} {
		p.send(frame{"type": "rpc", "name": name, "id": 1})
		p.want(frame{"id": int64(1), "error": frame{"code": "UNAUTHORIZED", "message": "Unauthorized.", "data": nil}})
	}
	if calls.Load() != 0 {
		t.Fatal("anonymous call reached handler")
	}
	q := connect()
	q.send(frame{"type": "init", "auth": false}) // false is a non-nil identity.
	q.send(frame{"type": "rpc", "name": "missing", "id": 2})
	q.want(frame{"id": int64(2), "error": frame{"code": "NOT_FOUND", "message": "Function 'missing' not found.", "data": nil}})
	q.send(frame{"type": "rpc", "name": "read", "id": 3})
	q.want(frame{"id": int64(3), "result": true})
	if calls.Load() != 1 {
		t.Fatal("unexpected number of authenticated calls")
	}
}

func TestCompressionOptInAndLargeResult(t *testing.T) {
	for _, enabled := range []bool{false, true} {
		t.Run(fmt.Sprint(enabled), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
			defer cancel()
			data := strings.Repeat("synthetic-row-", 160000)
			s := &ephaptic.Server{Compression: enabled, Methods: map[string]ephaptic.Method{
				"rows": {Handle: func(*ephaptic.Call) (any, error) { return data, nil }},
			}}
			h := httptest.NewServer(s.Handler(ctx))
			defer h.Close()
			c, resp, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(h.URL, "http"), &websocket.DialOptions{CompressionMode: websocket.CompressionNoContextTakeover})
			if err != nil {
				t.Fatal(err)
			}
			defer c.CloseNow()
			ext := resp.Header.Get("Sec-WebSocket-Extensions")
			if enabled != strings.Contains(ext, "permessage-deflate") || enabled && !strings.Contains(ext, "server_no_context_takeover") {
				t.Fatalf("unexpected compression negotiation: %q", ext)
			}
			c.SetReadLimit(3 << 20)
			p := &peer{t: t, ctx: ctx, conn: c}
			p.mp.MapType = reflect.TypeOf(frame{})
			p.mp.WriteExt = true
			p.mp.SignedInteger = true
			p.send(frame{"type": "rpc", "name": "rows", "id": 1})
			if f := p.read(); len(f) != 2 || f["id"] != int64(1) || f["result"] != data {
				t.Fatal("large reply changed")
			}
		})
	}
}

func TestInvalidResultsFailBeforeOpeningStream(t *testing.T) {
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"nilStream": {Handle: func(*ephaptic.Call) (any, error) { return ephaptic.Stream(nil), nil }},
		"badResult": {Handle: func(*ephaptic.Call) (any, error) { return complex(1, 2), nil }},
		"badError": {Handle: func(*ephaptic.Call) (any, error) {
			return nil, &ephaptic.ServiceError{Code: "CUSTOM", Data: complex(1, 2)}
		}},
		"next": {Handle: func(*ephaptic.Call) (any, error) { return true, nil }},
	}})
	for _, name := range []string{"badResult", "badError", "nilStream"} {
		p.send(frame{"type": "rpc", "name": name, "id": 1})
		p.want(frame{"id": int64(1), "error": frame{"code": "INTERNAL", "message": "Internal server error.", "data": nil}})
	}
	p.send(frame{"type": "rpc", "name": "next", "id": 2})
	p.want(frame{"id": int64(2), "result": true})
}

func TestIdentityIsConnectionLocalAndLoadedOnce(t *testing.T) {
	s := &ephaptic.Server{
		LoadIdentity: func(_ context.Context, auth any) (any, error) {
			if auth == "invalid" {
				return "must not be used", errors.New("denied")
			}
			if auth == "nil pointer" {
				return (*string)(nil), nil
			}
			return auth, nil
		},
		Methods: map[string]ephaptic.Method{
			"mine": {RequiresLogin: true, Handle: func(c *ephaptic.Call) (any, error) {
				return c.User, c.Emit("update", frame{"user": c.User})
			}},
		},
	}
	call := frame{"type": "rpc", "id": 1, "name": "mine"}
	user := dial(t, s)
	user.send(frame{"type": "init", "auth": false})
	user.send(frame{"type": "init", "auth": "changed"})
	for _, init := range []frame{nil, {"type": "init", "auth": "invalid"}, {"type": "init", "auth": "nil pointer"}} {
		anon := dial(t, s)
		if init != nil {
			anon.send(init)
		}
		anon.send(call)
		anon.want(frame{"id": int64(1), "error": frame{"code": "UNAUTHORIZED", "message": "Unauthorized.", "data": nil}})
	}
	user.send(call)
	user.want(frame{"type": "event", "name": "update", "payload": frame{"args": []any{}, "kwargs": frame{"user": false}}})
	user.want(frame{"id": int64(1), "result": false})
}

func TestShutdownCancelsIdentityLoaderAndPendingCalls(t *testing.T) {
	started, stopped := make(chan struct{}), make(chan struct{})
	p := dial(t, &ephaptic.Server{
		LoadIdentity: func(ctx context.Context, _ any) (any, error) {
			close(started)
			<-ctx.Done()
			close(stopped)
			return nil, ctx.Err()
		},
		Methods: map[string]ephaptic.Method{
			"pending": {Handle: func(*ephaptic.Call) (any, error) {
				t.Error("ran an RPC before identity loading completed or after shutdown")
				return nil, nil
			}},
		},
	})
	p.send(frame{"type": "init"})
	p.send(frame{"type": "rpc", "name": "pending", "id": 1})
	select {
	case <-started:
	case <-p.ctx.Done():
		t.Fatal("loader did not start")
	}
	p.shutdown()
	select {
	case <-stopped:
	case <-p.ctx.Done():
		t.Fatal("loader did not stop on shutdown")
	}
	if _, _, err := p.conn.Read(p.ctx); err == nil || p.ctx.Err() != nil {
		t.Fatal("expected socket to close without a reply")
	}
}

func TestStreamFailureIsTerminalAndPanicsAreMasked(t *testing.T) {
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"partial": {Handle: func(*ephaptic.Call) (any, error) {
			return ephaptic.Stream(func(yield func(any) error) error {
				if err := yield(nil); err != nil {
					return err
				}
				return fmt.Errorf("private: %w", &ephaptic.ServiceError{Code: "STOP", Message: "stopped", Data: false})
			}), nil
		}},
		"panic": {Handle: func(*ephaptic.Call) (any, error) { panic("private") }},
		"empty": {Handle: func(*ephaptic.Call) (any, error) {
			return ephaptic.Stream(func(func(any) error) error { return nil }), nil
		}},
	}})
	p.send(frame{"type": "rpc", "id": 1, "name": "partial"})
	p.want(frame{"id": int64(1), "stream": true})
	p.want(frame{"id": int64(1), "chunk": nil})
	p.want(frame{"id": int64(1), "error": frame{"code": "STOP", "message": "stopped", "data": false}})
	p.send(frame{"type": "rpc", "id": 2, "name": "panic"})
	p.want(frame{"id": int64(2), "error": frame{"code": "INTERNAL", "message": "Internal server error.", "data": nil}})
	p.send(frame{"type": "rpc", "id": 3, "name": "empty"})
	p.want(frame{"id": int64(3), "stream": true})
	p.want(frame{"id": int64(3), "done": true})
}

func TestOpenStreamAllowsOtherCallsAndStopsOnDisconnect(t *testing.T) {
	stopped := make(chan struct{})
	p := dial(t, &ephaptic.Server{Methods: map[string]ephaptic.Method{
		"wait": {Handle: func(c *ephaptic.Call) (any, error) {
			return ephaptic.Stream(func(func(any) error) error {
				<-c.Context.Done()
				close(stopped)
				return c.Context.Err()
			}), nil
		}},
		"other": {Handle: func(*ephaptic.Call) (any, error) { return nil, nil }},
	}})
	p.send(frame{"type": "rpc", "id": 1, "name": "wait"})
	p.want(frame{"id": int64(1), "stream": true})
	p.send(frame{"type": "rpc", "id": 2, "name": "other"})
	p.want(frame{"id": int64(2), "result": nil})
	p.conn.CloseNow()
	select {
	case <-stopped:
	case <-time.After(2 * time.Second):
		t.Fatal("disconnect did not cancel the stream")
	}
}

// Fail writes after the upgrade without closing the underlying connection.
type failingListener struct {
	net.Listener
	fail   atomic.Bool
	writes atomic.Int32
	err    error
	stuck  chan struct{} // if set, block the first failing write until the connection closes
	panics bool
}

type failingConn struct {
	net.Conn
	listener *failingListener
	closed   chan struct{}
	once     sync.Once
}

func (l *failingListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &failingConn{Conn: c, listener: l, closed: make(chan struct{})}, nil
}

func (c *failingConn) Close() error {
	c.once.Do(func() { close(c.closed) })
	return c.Conn.Close()
}

func (c *failingConn) Write(b []byte) (int, error) {
	if c.listener.fail.Load() {
		if c.listener.writes.Add(1) == 1 && c.listener.stuck != nil {
			close(c.listener.stuck)
			<-c.closed
		}
		if c.listener.panics {
			panic("transport write failed")
		}
		return 0, c.listener.err
	}
	return c.Conn.Write(b)
}

func TestWriteFailureClosesSessionWithoutRetry(t *testing.T) {
	for _, tc := range []struct {
		method string
		err    error
	}{
		{"emit", io.ErrClosedPipe},
		{"typedError", context.DeadlineExceeded},
	} {
		t.Run(tc.method, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			stopped := make(chan struct{})
			s := ephaptic.Server{Methods: map[string]ephaptic.Method{
				"emit": {Handle: func(c *ephaptic.Call) (any, error) {
					return nil, c.Emit("event", nil)
				}},
				"typedError": {Handle: func(*ephaptic.Call) (any, error) {
					return nil, &ephaptic.ServiceError{Code: "CUSTOM"}
				}},
			}}
			h := s.Handler(ctx)
			srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer close(stopped)
				h.ServeHTTP(w, r)
			}))
			listener := &failingListener{Listener: srv.Listener, err: tc.err}
			srv.Listener = listener
			srv.Start()
			defer srv.Close()
			conn, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(srv.URL, "http"), nil)
			if err != nil {
				t.Fatal(err)
			}
			defer conn.CloseNow()
			listener.fail.Store(true)
			p := &peer{t: t, ctx: ctx, conn: conn}
			p.send(frame{"type": "rpc", "id": 1, "name": tc.method})
			select {
			case <-stopped:
			case <-ctx.Done():
				t.Fatal("write failed but the session remained active")
			}
			if n := listener.writes.Load(); n != 1 {
				t.Fatalf("got %d writes after upgrade; want one", n)
			}
			if _, _, err := conn.Read(ctx); err == nil || ctx.Err() != nil {
				t.Fatal("expected immediate disconnection without an error frame")
			}
		})
	}
}
