// Package ephaptic serves Ephaptic RPCs over binary MessagePack WebSockets.
package ephaptic

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"reflect"
	"runtime/debug"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/coder/websocket"
	"github.com/ugorji/go/codec"
)

// Server is configured before serving and must not be copied after first use.
// Methods and LoadIdentity may be called concurrently. Identities must be
// strings, booleans or integers. A nil or unsupported identity or a loader
// error means anonymous access.
type Server struct {
	Methods        map[string]Method
	LoadIdentity   func(context.Context, any) (any, error)
	RequireLogin   bool // Deny anonymous RPCs before looking up the method name.
	Compression    bool // Negotiate permessage-deflate without retaining message history.
	BindingDetails bool // Name missing or duplicated declared parameters in public errors.

	// AllowedOrigins lists browser origins, such as "https://app.example.com",
	// that may connect besides the server's own host. "*" allows every origin.
	// Clients that send no Origin header are always accepted.
	AllowedOrigins []string

	// MaxConcurrentCalls limits how many handlers run at once for each
	// connection; further calls wait. Zero means 64. An open Stream does
	// not count towards the limit.
	MaxConcurrentCalls int

	// Logger receives errors hidden from clients. Nil means slog.Default().
	Logger *slog.Logger

	mu     sync.Mutex
	active map[string]map[*session]struct{}
}

type session struct {
	ctx    context.Context
	conn   *websocket.Conn
	close  func()
	events chan []byte
}

// Method lists parameters in positional order. A Defaults entry makes the
// corresponding parameter optional. Treat shared default values as immutable.
type Method struct {
	Params         []string
	Defaults       map[string]any
	RequiresLogin  bool
	KeywordDetails bool // With BindingDetails, name a single unexpected identifier on authenticated methods.
	Handle         func(*Call) (any, error)
}

// Call is valid through the end of the handler or its returned stream.
type Call struct {
	Context context.Context
	User    any
	Args    []any
	session *session
	release func() // lets a waiting call start
}

// Stream produces chunks synchronously. Stop on a yield error or cancellation.
type Stream func(yield func(any) error) error

// ServiceError exposes only the supplied public fields to the client. An empty
// Code or Message is sent as "ERROR" or "An error occurred.".
type ServiceError struct {
	Code    string `codec:"code"`
	Message string `codec:"message"`
	Data    any    `codec:"data"`
}

func (e *ServiceError) Error() string { return e.Message }

func (e *ServiceError) wire() *ServiceError {
	public := *e // handlers may share one error between calls
	if public.Code == "" {
		public.Code = "ERROR"
	}
	if public.Message == "" {
		public.Message = "An error occurred."
	}
	return &public
}

type frame = map[string]any

const (
	defaultMaxConcurrentCalls = 64
	pendingOverhead           = 1 << 10 // also bounds the number of tiny calls
)

// Unfinished calls on one connection may hold this many request bytes.
var maxPendingBytes int64 = 64 << 20 // lowered by tests

var msgpack = func() *codec.MsgpackHandle {
	h := &codec.MsgpackHandle{WriteExt: true} // distinguish binary from strings
	h.PositiveIntUnsigned = true              // Match Python/JS widths at client frame limits.
	h.MapType = reflect.TypeOf(frame{})
	h.MaxDepth = 64
	h.CheckCircularRef = true
	return h
}()

// codec.SignedInteger converts uint64 to int64 even when the value is out
// of range. Keep ordinary integers signed without aliasing large positive
// identifiers to negative ones. The decoder enforces the nesting limit.
func normalizeInts(v any) any {
	switch x := v.(type) {
	case uint64:
		if x <= math.MaxInt64 {
			return int64(x)
		}
	case []any:
		for i, item := range x {
			x[i] = normalizeInts(item)
		}
	case frame:
		for k, item := range x {
			x[k] = normalizeInts(item)
		}
	}
	return v
}

// Handler upgrades requests at the path chosen by the caller. Cancel ctx to
// close active WebSockets, which net/http leaves open during Shutdown.
func (s *Server) Handler(ctx context.Context) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var opts websocket.AcceptOptions
		if s.Compression {
			opts.CompressionMode = websocket.CompressionNoContextTakeover
		}
		// Match whole origins here: the library treats its patterns as globs.
		opts.InsecureSkipVerify = s.originAllowed(r.Header.Get("Origin"))
		conn, err := websocket.Accept(w, r, &opts)
		if err != nil {
			return
		}
		s.serve(ctx, conn)
	})
}

// originAllowed reports whether AllowedOrigins admits a cross-origin request.
func (s *Server) originAllowed(origin string) bool {
	return slices.ContainsFunc(s.AllowedOrigins, func(allowed string) bool {
		return allowed == "*" || strings.EqualFold(allowed, origin)
	})
}

func (s *Server) logger() *slog.Logger {
	if s.Logger != nil {
		return s.Logger
	}
	return slog.Default()
}

func (s *Server) serve(parent context.Context, conn *websocket.Conn) {
	ctx, cancel := context.WithCancel(parent)
	client := &session{
		ctx:  ctx,
		conn: conn,
		close: sync.OnceFunc(func() {
			cancel()
			conn.CloseNow()
		}),
	}
	var workers sync.WaitGroup
	defer workers.Wait()
	defer client.close()
	conn.SetReadLimit(1 << 20)
	limit := s.MaxConcurrentCalls
	if limit <= 0 {
		limit = defaultMaxConcurrentCalls
	}
	slots := make(chan struct{}, limit)
	var pending atomic.Int64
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
		normalizeInts(f)
		if first {
			first = false
			if f["type"] == "init" && s.LoadIdentity != nil {
				// Keep reading while the loader runs so a disconnect cancels it.
				// Register before releasing RPCs, then reuse this worker for events.
				workers.Add(1)
				go func(auth any) {
					defer workers.Done()
					user = s.identity(ctx, auth)
					unsubscribe := s.subscribe(client, user)
					close(ready)
					if unsubscribe != nil {
						defer unsubscribe()
						client.deliverEvents()
					}
				}(f["auth"])
				continue
			}
			close(ready)
		}
		id, ok := f["id"].(int64)
		if f["type"] != "rpc" || !ok {
			continue
		}
		size := int64(len(b)) + pendingOverhead
		if pending.Add(size) > maxPendingBytes {
			s.logger().Warn("ephaptic: closing a connection with too many pending calls")
			return // bound memory even when the loader or a handler stalls
		}
		workers.Add(1)
		go func() {
			defer workers.Done()
			defer pending.Add(-size)
			select {
			case <-ctx.Done():
				return
			case <-ready:
			}
			// Wait here, not in the read loop, which must notice a disconnect.
			select {
			case <-ctx.Done():
				return
			case slots <- struct{}{}:
			}
			release := sync.OnceFunc(func() { <-slots })
			defer release()
			if ctx.Err() != nil {
				return
			}
			callCtx, end := context.WithCancel(ctx)
			defer end()
			call := &Call{Context: callCtx, User: user, session: client, release: release}
			if err := s.invoke(call, id, f); err != nil && ctx.Err() == nil {
				s.sendError(call, id, f["name"], err)
			}
		}()
	}
}

// identity never logs the auth payload, which usually holds credentials.
func (s *Server) identity(ctx context.Context, auth any) (user any) {
	defer func() {
		if r := recover(); r != nil {
			s.logger().Error("ephaptic: identity loader panicked; treating the connection as anonymous",
				"panic", fmt.Sprint(r), "stack", string(debug.Stack()))
			user = nil
		}
	}()
	user, err := s.LoadIdentity(ctx, auth)
	if err != nil {
		if ctx.Err() == nil {
			s.logger().Error("ephaptic: identity loader failed; treating the connection as anonymous", "error", fmt.Sprint(err))
		}
		return nil
	}
	if user == nil {
		return nil
	}
	// This also keeps a typed nil or an empty map from granting access.
	if _, ok := identityKey(user); !ok {
		s.logger().Error("ephaptic: unsupported identity; treating the connection as anonymous. "+
			"Return a string, boolean or integer from LoadIdentity.", "type", fmt.Sprintf("%T", user))
		return nil
	}
	return user
}

var internalError = &ServiceError{Code: "INTERNAL", Message: "Internal server error."}

func (s *Server) sendError(c *Call, id int64, method any, err error) {
	var public *ServiceError
	if errors.As(err, &public) && public != nil {
		err = c.send(frame{"id": id, "error": public.wire()})
		if err == nil || c.Context.Err() != nil {
			return
		}
		// The public error couldn't be encoded. A failed write would have
		// cancelled the session, so only encoding failures reach this fallback.
	}
	// Sprint survives an Error method that panics, such as one on a nil pointer.
	s.logger().Error("ephaptic: unhandled error in a method", "method", method, "error", fmt.Sprint(err))
	c.send(frame{"id": id, "error": internalError})
}

func (s *Server) invoke(c *Call, id int64, f frame) (err error) {
	defer func() {
		if r := recover(); r != nil {
			err = fmt.Errorf("panic: %v\n%s", r, debug.Stack())
		}
	}()
	if s.RequireLogin && c.User == nil {
		return &ServiceError{Code: "UNAUTHORIZED", Message: "Unauthorized."}
	}
	name, valid := f["name"].(string)
	m, ok := s.Methods[name]
	if !valid {
		return &ServiceError{Code: "NOT_FOUND", Message: "Function not found."}
	}
	if !ok {
		return &ServiceError{Code: "NOT_FOUND", Message: "Function '" + name + "' not found."}
	}
	if m.RequiresLogin && c.User == nil {
		return &ServiceError{Code: "UNAUTHORIZED", Message: "Unauthorized."}
	}
	var issue string
	c.Args, issue = m.bind(f)
	if issue != "" {
		if !s.BindingDetails {
			issue = "Invalid arguments."
		}
		return &ServiceError{Code: "VALIDATION_ERROR", Message: issue}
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
		return errors.New("handler returned a nil Stream")
	}
	c.release() // a long-lived stream must not keep other calls waiting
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

func (m Method) bind(f frame) ([]any, string) {
	args, positional := f["args"].([]any)
	kwargs, named := f["kwargs"].(frame)
	if (!positional && f["args"] != nil) || (!named && f["kwargs"] != nil) {
		return nil, "Invalid arguments."
	}
	if len(args) > len(m.Params) {
		return nil, "too many positional arguments"
	}
	for _, name := range m.Params[:len(args)] {
		if _, exists := kwargs[name]; exists {
			return nil, "multiple values for argument '" + name + "'"
		}
	}
	used := 0
	for _, key := range m.Params[len(args):] {
		value, ok := kwargs[key]
		if ok {
			used++
		} else {
			value, ok = m.Defaults[key]
			if !ok {
				return nil, "missing a required argument: '" + key + "'"
			}
		}
		args = append(args, value)
	}
	// There is no deterministic first unknown keyword in a Go map. Keep
	// ambiguous, long or arbitrary strings out of diagnostics.
	if used != len(kwargs) {
		if m.RequiresLogin && m.KeywordDetails && len(kwargs) == used+1 {
			for k := range kwargs {
				if !slices.Contains(m.Params, k) && keywordIdentifier(k) {
					return nil, "got an unexpected keyword argument '" + k + "'"
				}
			}
		}
		return nil, "Invalid arguments."
	}
	return args, ""
}

func keywordIdentifier(name string) bool {
	if len(name) == 0 || len(name) > 64 {
		return false
	}
	for i, c := range name {
		if c != '_' && !(c >= 'a' && c <= 'z') && !(c >= 'A' && c <= 'Z') && !(i > 0 && c >= '0' && c <= '9') {
			return false
		}
	}
	return true
}

// Emit delivers a named event with keyword arguments to this caller only.
func (c *Call) Emit(name string, kwargs map[string]any) error {
	return c.EmitArgs(name, nil, kwargs)
}

// EmitArgs delivers positional and keyword arguments to this caller only.
func (c *Call) EmitArgs(name string, args []any, kwargs map[string]any) error {
	return c.send(eventFrame(name, args, kwargs))
}

func eventFrame(name string, args []any, kwargs map[string]any) frame {
	if args == nil {
		args = []any{}
	}
	if kwargs == nil {
		kwargs = frame{}
	}
	return frame{"type": "event", "name": name, "payload": frame{"args": args, "kwargs": kwargs}}
}

func encode(f frame) ([]byte, error) {
	var b []byte
	err := codec.NewEncoderBytes(&b, msgpack).Encode(f)
	return b, err
}

func (c *Call) send(f frame) error {
	if err := c.Context.Err(); err != nil {
		return err
	}
	b, err := encode(f)
	if err != nil {
		return err
	}
	return c.session.write(c.Context, b)
}

func (c *session) write(parent context.Context, b []byte) (err error) {
	if err := parent.Err(); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(parent, 10*time.Second)
	defer cancel()
	// The event worker runs outside the RPC handler's panic boundary. A
	// transport panic, like a write error, leaves the socket unsafe to reuse.
	defer func() {
		if recover() != nil {
			err = errors.New("ephaptic: websocket write panicked")
		}
		if err != nil {
			c.close()
		}
	}()
	// Interrupt a stuck write even if the transport doesn't honor the deadline.
	stop := context.AfterFunc(ctx, c.close)
	defer stop()
	return c.conn.Write(ctx, websocket.MessageBinary, b)
}
