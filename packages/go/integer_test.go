package ephaptic

import "testing"

func TestReplyIntegerWidths(t *testing.T) {
	// Nonnegative integers use the smallest MessagePack type in the Python
	// and JS clients. A larger wire type can cross a receive-size boundary.
	for _, tc := range []struct {
		n     int64
		tag   byte
		width int
	}{
		{-129, 0xd1, 3}, {-128, 0xd0, 2}, {-33, 0xd0, 2}, {-32, 0xe0, 1}, {0, 0x00, 1},
		{127, 0x7f, 1}, {128, 0xcc, 2}, {255, 0xcc, 2}, {256, 0xcd, 3},
		{32768, 0xcd, 3}, {65535, 0xcd, 3}, {65536, 0xce, 5},
		{1 << 31, 0xce, 5}, {1<<32 - 1, 0xce, 5}, {1 << 32, 0xcf, 9}, {1<<63 - 1, 0xcf, 9},
	} {
		b, err := encode(frame{"n": tc.n})
		if err != nil || len(b) != 3+tc.width || b[3] != tc.tag {
			t.Errorf("noncanonical MessagePack width or type for %d", tc.n)
		}
	}
}
