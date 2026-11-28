//go:build !windows

package latex

import "os"

// readMemSnapshot samples /proc/meminfo and /proc/self/status on Linux/Unix.
func readMemSnapshot() memSnapshot {
	var s memSnapshot
	if f, err := os.Open("/proc/meminfo"); err == nil {
		s.TotalKiB, s.AvailKiB, _ = parseMemInfo(f)
		f.Close()
	}
	if f, err := os.Open("/proc/meminfo"); err == nil {
		s.SwapTotalKiB, s.SwapFreeKiB = parseSwap(f)
		f.Close()
	}
	if f, err := os.Open("/proc/self/status"); err == nil {
		s.RSSKiB = parseRSS(f)
		s.PeakRSSKiB = parsePeakRSS(f)
		f.Close()
	}
	return s
}
