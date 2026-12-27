// Package ephaptic serves Ephaptic RPCs over binary MessagePack WebSockets.
package ephaptic

import (
	"context"
	"errors"
	"net/http"
	"reflect"
	"sync"
	"time"

	"github.com/coder/websocket"
	"github.com/ugorji/go/codec"
)

// Server is configured before serving. Methods and LoadIdentity may be called
// concurrently. A nil identity or a loader error means anonymous access.
type Server struct {
	Methods      map[string]Method
	LoadIdentity func(context.Context, any) (any, error)
}

// Method lists the required parameters in positional order.
type Method struct {
	Params        []string
	RequiresLogin bool
	Handle        func(*Call) (any, error)
}

// Call is valid through the end of the handler or its returned stream.
type Call struct {
	Context      context.Context
	User         any
	Args         []any
	conn         *websocket.Conn
	closeSession func()
}

// Stream produces chunks synchronously. Stop on a yield error or cancellation.
type Stream func(yield func(any) error) error

// ServiceError exposes only the supplied public fields to the client.
type ServiceError struct {
	Code    string `codec:"code"`
	Message string `codec:"message"`
	Data    any    `codec:"data"`
}

func (e *ServiceError) Error() string { return e.Message }

type frame = map[string]any

var msgpack = func() *codec.MsgpackHandle {
	h := &codec.MsgpackHandle{WriteExt: true} // distinguish binary from strings
	h.MapType = reflect.TypeOf(frame{})
	h.SignedInteger = true
	h.MaxDepth = 64
	h.CheckCircularRef = true
	return h
}()

// Handler upgrades requests at the path chosen by the caller. Cancel ctx to
// close active WebSockets, which net/http leaves open during Shutdown.
func (s *Server) Handler(ctx context.Context) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		s.serve(ctx, conn)
	})
}

func (s *Server) serve(parent context.Context, conn *websocket.Conn) {
	ctx, cancel := context.WithCancel(parent)
	closeSession := sync.OnceFunc(func() {
		cancel()
		conn.CloseNow()
	})
	var workers sync.WaitGroup
	defer workers.Wait()
	defer closeSession()
	conn.SetReadLimit(1 << 20)
	slots := make(chan struct{}, 64)
	var user any
	ready := make(chan struct{})
	first := true
	for {
		kind, b, err := conn.Read(ctx)
		if err != nil {
			return
		}
		var value any
		d := codec.NewDecoderBytes(b, msgpack)
		if kind != websocket.MessageBinary || d.Decode(&value) != nil || d.NumBytesRead() != len(b) {
			continue
		}
		f, ok := value.(frame)
		if !ok {
			continue
		}
		if first {
			first = false
			if f["type"] == "init" && s.LoadIdentity != nil {
				// Keep reading while the loader runs so a disconnect cancels it.
				workers.Add(1)
				go func() {
					defer workers.Done()
					defer close(ready)
					user = s.identity(ctx, f["auth"])
				}()
				continue
			}
			close(ready)
		}
		id, ok := f["id"].(int64)
		if f["type"] != "rpc" || !ok {
			continue
		}
		select {
		case slots <- struct{}{}:
		default:
			return // bound pending calls even when the loader or a stream stalls
		}
		workers.Add(1)
		go func() {
			defer workers.Done()
			defer func() { <-slots }()
			select {
			case <-ctx.Done():
				return
			case <-ready:
			}
			if ctx.Err() != nil {
				return
			}
			callCtx, end := context.WithCancel(ctx)
			defer end()
			call := &Call{Context: callCtx, User: user, conn: conn, closeSession: closeSession}
			if err := s.invoke(call, id, f); err != nil && ctx.Err() == nil {
				call.sendError(id, err)
			}
		}()
	}
}

func (s *Server) identity(ctx context.Context, auth any) (user any) {
	defer func() {
		if recover() != nil {
			user = nil
		}
	}()
	user, err := s.LoadIdentity(ctx, auth)
	if err != nil {
		return nil
	}
	// A typed nil in an interface must not grant access to protected methods.
	v := reflect.ValueOf(user)
	switch v.Kind() {
	case reflect.Pointer, reflect.Map, reflect.Slice, reflect.Chan, reflect.Func:
		if v.IsNil() {
			return nil
		}
	}
	return user
}

var internalError = &ServiceError{Code: "INTERNAL", Message: "Internal server error."}

func (c *Call) sendError(id int64, err error) {
	var public *ServiceError
	if errors.As(err, &public) && public != nil {
		if c.send(frame{"id": id, "error": public}) == nil || c.Context.Err() != nil {
			return
		}
		// The public error couldn't be encoded. A failed write would have
		// cancelled the session, so only encoding failures reach this fallback.
	}
	c.send(frame{"id": id, "error": internalError})
}

func (s *Server) invoke(c *Call, id int64, f frame) (err error) {
	defer func() {
		if recover() != nil {
			err = internalError
		}
	}()
	name, valid := f["name"].(string)
	m, ok := s.Methods[name]
	if !valid || !ok {
		return &ServiceError{Code: "NOT_FOUND", Message: "Function not found."}
	}
	if m.RequiresLogin && c.User == nil {
		return &ServiceError{Code: "UNAUTHORIZED", Message: "Unauthorized."}
	}
	c.Args, ok = m.bind(f)
	if !ok {
		return &ServiceError{Code: "VALIDATION_ERROR", Message: "Invalid arguments."}
	}
	result, err := m.Handle(c)
	if err != nil {
		return err
	}
	stream, ok := result.(Stream)
	if !ok {
		return c.send(frame{"id": id, "result": result})
	}
	if stream == nil {
		return internalError
	}
	if err := c.send(frame{"id": id, "stream": true}); err != nil {
		return err
	}
	if err := stream(func(value any) error {
		return c.send(frame{"id": id, "chunk": value})
	}); err != nil {
		return err
	}
	return c.send(frame{"id": id, "done": true})
}

func (m Method) bind(f frame) ([]any, bool) {
	args, positional := f["args"].([]any)
	kwargs, named := f["kwargs"].(frame)
	if (!positional && f["args"] != nil) || (!named && f["kwargs"] != nil) {
		return nil, false
	}
	if len(args)+len(kwargs) != len(m.Params) {
		return nil, false
	}
	for _, key := range m.Params[len(args):] {
		value, ok := kwargs[key]
		if !ok {
			return nil, false
		}
		args = append(args, value)
	}
	return args, true
}

// Emit delivers a named event with keyword arguments to this caller only.
func (c *Call) Emit(name string, kwargs map[string]any) error {
	if kwargs == nil {
		kwargs = frame{}
	}
	return c.send(frame{"type": "event", "name": name, "payload": frame{"args": []any{}, "kwargs": kwargs}})
}

func (c *Call) send(f frame) error {
	if err := c.Context.Err(); err != nil {
		return err
	}
	var b []byte
	if err := codec.NewEncoderBytes(&b, msgpack).Encode(f); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(c.Context, 10*time.Second)
	defer cancel()
	// Interrupt a stuck write even if the transport doesn't honor the deadline.
	stop := context.AfterFunc(ctx, c.closeSession)
	defer stop()
	if err := c.conn.Write(ctx, websocket.MessageBinary, b); err != nil {
		c.closeSession()
		return err
	}
	return nil
}
