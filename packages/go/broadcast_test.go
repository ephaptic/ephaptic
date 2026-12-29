package ephaptic_test

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/ephaptic/ephaptic/packages/go"
	"github.com/ugorji/go/codec"
)

func eventServer() *ephaptic.Server {
	return &ephaptic.Server{
		LoadIdentity: func(_ context.Context, auth any) (any, error) { return auth, nil },
		Methods: map[string]ephaptic.Method{
			"who": {Handle: func(c *ephaptic.Call) (any, error) { return c.User, nil }},
			"private": {RequiresLogin: true, Handle: func(c *ephaptic.Call) (any, error) {
				return true, c.Emit("private", nil)
			}},
		},
	}
}

// The reply is a barrier: init itself has no acknowledgment.
func (p *peer) login(auth, user any) {
	p.t.Helper()
	p.send(frame{"type": "init", "auth": auth})
	p.who(user)
}

func (p *peer) who(user any) {
	p.t.Helper()
	p.send(frame{"type": "rpc", "id": 1, "name": "who"})
	p.want(frame{"id": int64(1), "result": user})
}

func event(name string, kwargs frame) frame {
	return frame{"type": "event", "name": name, "payload": frame{"args": []any{}, "kwargs": kwargs}}
}

func broadcast(t *testing.T, s *ephaptic.Server, users []any, name string, kwargs frame, want int) {
	t.Helper()
	if n, err := s.Broadcast(users, name, kwargs); n != want || err != nil {
		t.Fatalf("Broadcast(%v, %q) = (%d, %v), want (%d, nil)", users, name, n, err, want)
	}
}

func TestBroadcastTargetsAllAndOnlyMatchingConnections(t *testing.T) {
	type userID uint32
	s := eventServer()
	s.LoadIdentity = func(_ context.Context, auth any) (any, error) {
		if auth == "alias" {
			return userID(0), nil
		}
		return auth, nil
	}
	open := servePeers(t, s)
	first, second, text, boolean, empty, prefixed := open(), open(), open(), open(), open(), open()
	first.login(0, int64(0))
	second.login("alias", int64(0))
	second.send(frame{"type": "init", "auth": "0"})
	text.login("0", "0")
	boolean.login(false, false)
	empty.login("", "")
	prefixed.login("i:0", "i:0")
	other := dial(t, eventServer())
	other.login(0, int64(0))

	first.send(frame{"type": "rpc", "id": 2, "name": "private"})
	first.want(event("private", frame{}))
	first.want(frame{"id": int64(2), "result": true})
	second.who(int64(0))

	broadcast(t, s, nil, "nobody", nil, 0)
	broadcast(t, s, []any{}, "nobody", nil, 0)
	broadcast(t, s, []any{"alias", "absent", true, 1}, "nobody", nil, 0)
	kwargs := frame{"ok": false, "nested": []any{nil, "value"}}
	broadcast(t, s, []any{0, int64(0), userID(0), "", ""}, "numeric and empty", kwargs, 3)
	broadcast(t, s, []any{false, false}, "boolean", nil, 1)
	broadcast(t, s, []any{"0"}, "string", nil, 1)
	// A final event on each queue catches duplicate or misrouted frames without sleeps.
	broadcast(t, s, []any{0, "", "0", false, "i:0"}, "end", nil, 6)
	for _, p := range []*peer{first, second, empty} {
		p.want(event("numeric and empty", kwargs))
	}
	boolean.want(event("boolean", frame{}))
	text.want(event("string", frame{}))
	for _, p := range []*peer{first, second, text, boolean, empty, prefixed} {
		p.want(event("end", frame{}))
	}
	other.who(int64(0))
}

func TestBroadcastPositionalIsIndependentAndIsolated(t *testing.T) {
	s := eventServer()
	open := servePeers(t, s)
	a, b := open(), open()
	a.login("a", "a")
	b.login("b", "b")
	args := []any{frame{"id": int64(7)}, nil, false}
	if n, err := s.BroadcastArgs([]any{"a", "a"}, "Request", args, nil); err != nil || n != 1 {
		t.Fatalf("queued=%d err=%v", n, err)
	}
	args[0] = nil
	broadcast(t, s, []any{"a", "b"}, "barrier", nil, 2)
	a.want(frame{"type": "event", "name": "Request", "payload": frame{"args": []any{frame{"id": int64(7)}, nil, false}, "kwargs": frame{}}})
	a.want(event("barrier", frame{}))
	b.want(event("barrier", frame{}))
}

func TestBroadcastRejectsInvalidTargetsWithoutChangingLogin(t *testing.T) {
	s := eventServer()
	s.LoadIdentity = func(_ context.Context, auth any) (any, error) {
		switch auth {
		case "panic":
			panic("private")
		case "error":
			return "ok", errors.New("denied")
		case "nil":
			return (*string)(nil), nil
		}
		return auth, nil
	}
	open := servePeers(t, s)
	user := open()
	user.login("ok", "ok")
	anon := open()
	anon.who(nil)
	anon.send(frame{"type": "init", "auth": "ok"})
	for _, auth := range []any{nil, "panic", "error", "nil"} {
		open().login(auth, nil)
	}
	// Identities that can't be broadcast targets don't grant access either,
	// matching the Python and TS servers.
	for _, auth := range []any{frame{"id": "ok"}, frame{}, []any{}, []byte("ok"), 1.5} {
		p := open()
		p.login(auth, nil)
		p.send(frame{"type": "rpc", "id": 2, "name": "private"})
		p.want(frame{"id": int64(2), "error": frame{"code": "UNAUTHORIZED", "message": "Unauthorized.", "data": nil}})
	}
	for _, target := range []any{nil, (*string)(nil), frame{"id": "ok"}, []byte("ok"), 0.0} {
		if n, err := s.Broadcast([]any{"ok", target}, "invalid", nil); err == nil || n != 0 {
			t.Fatalf("invalid %T target: got (%d, %v)", target, n, err)
		}
	}
	broadcast(t, s, []any{"ok", "", 0, false}, "valid", nil, 1)
	user.want(event("valid", frame{}))
	anon.who(nil)
}

type panicEncoder struct{}

func (panicEncoder) CodecEncodeSelf(*codec.Encoder) { panic("private") }
func (panicEncoder) CodecDecodeSelf(*codec.Decoder) {}

func TestBroadcastEncodingFailureLeavesConnectionsUsable(t *testing.T) {
	s := eventServer()
	open := servePeers(t, s)
	a, b := open(), open()
	a.login("a", "a")
	b.login("b", "b")
	users := []any{"a", "b"}
	for _, value := range []any{complex(1, 2), panicEncoder{}} {
		if n, err := s.Broadcast(users, "broken", frame{"bad": value}); n != 0 || err == nil {
			t.Fatalf("encoding %T: got (%d, %v)", value, n, err)
		}
	}
	broadcast(t, s, users, "works", nil, 2)
	a.want(event("works", frame{}))
	b.want(event("works", frame{}))
}

func TestConcurrentBroadcastsAndRPCs(t *testing.T) {
	s := eventServer()
	s.Methods["publish"] = ephaptic.Method{Params: []string{"n"}, Handle: func(c *ephaptic.Call) (any, error) {
		_, err := s.Broadcast([]any{c.User}, "update", frame{"n": c.Args[0]})
		return c.Args[0], err
	}}
	open := servePeers(t, s)
	a, b := open(), open()
	a.login("shared", "shared")
	b.login("shared", "shared")
	const calls = 16
	var wg sync.WaitGroup
	for i := range calls {
		wg.Add(1)
		go func() {
			defer wg.Done()
			n, err := s.Broadcast([]any{"shared"}, "update", frame{"n": i + calls})
			if n != 2 || err != nil {
				t.Errorf("concurrent broadcast: (%d, %v)", n, err)
			}
		}()
		a.send(frame{"type": "rpc", "id": i, "name": "publish", "args": []any{i}})
	}
	wg.Wait()
	for _, p := range []*peer{a, b} {
		pending := make(map[int64]bool)
		updates := make(map[int64]bool)
		for i := range int64(2 * calls) {
			updates[i] = true
			if p == a && i < calls {
				pending[i] = true
			}
		}
		for len(pending)+len(updates) > 0 {
			f := p.read()
			if id, ok := f["id"].(int64); ok && pending[id] && f["result"] == id {
				delete(pending, id)
				continue
			}
			payload, _ := f["payload"].(frame)
			kwargs, _ := payload["kwargs"].(frame)
			n, ok := kwargs["n"].(int64)
			if f["name"] != "update" || !ok || !updates[n] {
				t.Fatalf("unexpected or duplicate frame: %#v", f)
			}
			delete(updates, n)
		}
	}
}

func TestBroadcastBoundsSlowWritersAndRemovesOnlyTheClosedSession(t *testing.T) {
	for _, reason := range []string{"disconnect", "shutdown", "write failure", "panic"} {
		t.Run(reason, func(t *testing.T) {
			s := eventServer()
			remaining := dial(t, s)
			remaining.login("shared", "shared")
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			serverCtx, shutdown := context.WithCancel(ctx)
			defer shutdown()
			stopped := make(chan struct{})
			h := s.Handler(serverCtx)
			srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				defer close(stopped)
				h.ServeHTTP(w, r)
			}))
			listener := &failingListener{Listener: srv.Listener, err: io.ErrClosedPipe}
			if reason == "panic" {
				listener.panics = true
			} else if reason != "write failure" {
				listener.stuck = make(chan struct{})
			}
			srv.Listener = listener
			srv.Start()
			defer srv.Close()
			p := connectPeer(t, ctx, shutdown, srv.URL)
			p.login("shared", "shared")
			listener.fail.Store(true)
			broadcast(t, s, []any{"shared"}, "before", nil, 2)
			remaining.want(event("before", frame{}))
			if listener.stuck != nil {
				select {
				case <-listener.stuck:
				case <-ctx.Done():
					t.Fatal("expected a blocked write")
				}
				for range 64 {
					broadcast(t, s, []any{"shared"}, "queued", nil, 2)
					remaining.want(event("queued", frame{}))
				}
				n, err := s.Broadcast([]any{"shared"}, "overflow", nil)
				if n != 1 || !errors.Is(err, ephaptic.ErrBroadcastQueueFull) {
					t.Fatalf("overflow: got (%d, %v)", n, err)
				}
				remaining.want(event("overflow", frame{}))
				if reason == "shutdown" {
					shutdown()
				} else {
					p.conn.CloseNow()
				}
			}
			select {
			case <-stopped:
			case <-ctx.Done():
				t.Fatal("connection workers did not stop")
			}
			if n := listener.writes.Load(); n != 1 {
				t.Fatalf("got %d writes, want one", n)
			}
			broadcast(t, s, []any{"shared"}, "after", nil, 1)
			remaining.want(event("after", frame{}))
		})
	}
}
