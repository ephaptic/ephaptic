package ephaptic

import (
	"errors"
	"reflect"
	"strconv"
)

// ErrBroadcastQueueFull means at least one connection could not accept the
// event. Other connections may already have it, so retrying can duplicate it.
var ErrBroadcastQueueFull = errors.New("ephaptic: broadcast queue full")

// Broadcast queues an event once per active connection for the specified users
// on this Server. It returns the number of queues that accepted the event.
// Delivery is asynchronous and stops when the receiving session ends.
//
// Strings, booleans and integers are distinct. Integer widths and signedness
// do not affect matching. An empty list is a no-op; a nil or unsupported user
// rejects the entire list. A full queue skips just that connection and causes
// Broadcast to return ErrBroadcastQueueFull.
func (s *Server) Broadcast(users []any, name string, kwargs map[string]any) (int, error) {
	return s.BroadcastArgs(users, name, nil, kwargs)
}

// BroadcastArgs accepts positional and keyword arguments in the Python
// event format. The payload is encoded once, before delivery can begin.
func (s *Server) BroadcastArgs(users []any, name string, args []any, kwargs map[string]any) (int, error) {
	if len(users) == 0 {
		return 0, nil
	}
	keys := make(map[string]struct{}, len(users))
	for _, user := range users {
		key, ok := identityKey(user)
		if !ok {
			return 0, errors.New("ephaptic: broadcast targets must be strings, booleans or integers")
		}
		keys[key] = struct{}{}
	}
	b, err := encode(eventFrame(name, args, kwargs))
	if err != nil {
		return 0, err
	}

	// Only nonblocking queue operations run under the registry lock. The
	// session workers share the immutable bytes and handle all socket I/O.
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for key := range keys {
		for client := range s.active[key] {
			if client.ctx.Err() != nil {
				continue
			}
			select {
			case client.events <- b:
				n++
			default:
				err = ErrBroadcastQueueFull
			}
		}
	}
	return n, err
}

// Use the same typed keys for loader results and targets. Never stringify an
// arbitrary Go value or change what the handler sees in Call.User.
func identityKey(user any) (string, bool) {
	v := reflect.ValueOf(user)
	switch v.Kind() {
	case reflect.String:
		return "s:" + v.String(), true
	case reflect.Bool:
		if v.Bool() {
			return "b:1", true
		}
		return "b:0", true
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		return "i:" + strconv.FormatInt(v.Int(), 10), true
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		return "i:" + strconv.FormatUint(v.Uint(), 10), true
	}
	return "", false
}

func (s *Server) subscribe(client *session, user any) func() {
	key, ok := identityKey(user)
	if !ok {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if client.ctx.Err() != nil {
		return nil
	}
	if s.active == nil {
		s.active = make(map[string]map[*session]struct{})
	}
	if s.active[key] == nil {
		s.active[key] = make(map[*session]struct{})
	}
	client.events = make(chan []byte, 64)
	s.active[key][client] = struct{}{}
	return func() {
		s.mu.Lock()
		defer s.mu.Unlock()
		delete(s.active[key], client)
		client.events = nil // release queued messages even if RPCs are still winding down
		if len(s.active[key]) == 0 {
			delete(s.active, key)
		}
	}
}

func (c *session) deliverEvents() {
	for {
		select {
		case <-c.ctx.Done():
			return
		case b := <-c.events:
			if c.write(c.ctx, b) != nil {
				return
			}
		}
	}
}
