package ephaptic

import (
	"context"
	"sync"
	"testing"
)

// A canceled session is skipped by Broadcast even if it leaks in the registry.
// Check that concurrent registration and removal also reclaim the last key.
func TestBroadcastRegistryCleanup(t *testing.T) {
	var s Server
	var wg sync.WaitGroup
	for i := range 32 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			client := &session{ctx: ctx}
			remove := s.subscribe(client, i%2)
			if remove == nil {
				t.Error("active session was not registered")
				return
			}
			if n, err := s.Broadcast([]any{0, 1}, "update", nil); n < 1 || err != nil {
				t.Errorf("broadcast with an active session: (%d, %v)", n, err)
			}
			cancel()
			remove()
			if s.subscribe(client, i%2) != nil {
				t.Error("late identity result registered a canceled session")
			}
		}()
	}
	wg.Wait()
	if len(s.active) != 0 {
		t.Errorf("registry retained %d identities", len(s.active))
	}
}
