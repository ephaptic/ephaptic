package ephaptic

import "testing"

func SetMaxPendingBytes(t *testing.T, n int64) {
	old := maxPendingBytes
	maxPendingBytes = n
	t.Cleanup(func() { maxPendingBytes = old })
}
