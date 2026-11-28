//go:build windows

package latex

import (
	"syscall"
	"unsafe"
)

var (
	kernel32DLL              = syscall.NewLazyDLL("kernel32.dll")
	procGlobalMemoryStatusEx = kernel32DLL.NewProc("GlobalMemoryStatusEx")
	procGetCurrentProcess    = kernel32DLL.NewProc("GetCurrentProcess")
	procK32GetProcMemInfo    = kernel32DLL.NewProc("K32GetProcessMemoryInfo")
)

type winMemoryStatusEx struct {
	Length               uint32
	MemoryLoad           uint32
	TotalPhys            uint64
	AvailPhys            uint64
	TotalPageFile        uint64
	AvailPageFile        uint64
	TotalVirtual         uint64
	AvailVirtual         uint64
	AvailExtendedVirtual uint64
}

type winProcessMemoryCounters struct {
	CB                         uint32
	PageFaultCount             uint32
	PeakWorkingSetSize         uintptr
	WorkingSetSize             uintptr
	QuotaPeakPagedPoolUsage    uintptr
	QuotaPagedPoolUsage        uintptr
	QuotaPeakNonPagedPoolUsage uintptr
	QuotaNonPagedPoolUsage     uintptr
	PagefileUsage              uintptr
	PeakPagefileUsage          uintptr
}

// readMemSnapshot samples Windows physical/commit memory and current process
// working set via kernel32.dll (zero CGO/external deps).
func readMemSnapshot() memSnapshot {
	var s memSnapshot
	var ms winMemoryStatusEx
	ms.Length = uint32(unsafe.Sizeof(ms))
	if ret, _, _ := procGlobalMemoryStatusEx.Call(uintptr(unsafe.Pointer(&ms))); ret != 0 {
		s.TotalKiB = int(ms.TotalPhys / 1024)
		s.AvailKiB = int(ms.AvailPhys / 1024)
		// Windows TotalPageFile/AvailPageFile represent the system commit limit
		// (RAM + pagefile), not swap-only. Derive pagefile capacity and overcommit
		// beyond physical RAM so healthy hosts do not false-trigger swap pressure.
		if ms.TotalPageFile > 0 {
			s.CommitTotalKiB = int(ms.TotalPageFile / 1024)
			s.CommitFreeKiB = int(ms.AvailPageFile / 1024)
		}
		if ms.TotalPageFile > ms.TotalPhys && ms.TotalPageFile >= ms.AvailPageFile {
			pagefileKiB := int((ms.TotalPageFile - ms.TotalPhys) / 1024)
			committedKiB := int((ms.TotalPageFile - ms.AvailPageFile) / 1024)
			overcommitKiB := committedKiB - s.TotalKiB
			if overcommitKiB < 0 {
				overcommitKiB = 0
			}
			if overcommitKiB > pagefileKiB {
				overcommitKiB = pagefileKiB
			}
			s.SwapTotalKiB = pagefileKiB
			s.SwapFreeKiB = pagefileKiB - overcommitKiB
		}
	}
	hProc, _, _ := procGetCurrentProcess.Call()
	var pmc winProcessMemoryCounters
	pmc.CB = uint32(unsafe.Sizeof(pmc))
	if hProc != 0 {
		if ret, _, _ := procK32GetProcMemInfo.Call(hProc, uintptr(unsafe.Pointer(&pmc)), uintptr(pmc.CB)); ret != 0 {
			s.RSSKiB = int(pmc.WorkingSetSize / 1024)
			s.PeakRSSKiB = int(pmc.PeakWorkingSetSize / 1024)
		}
	}
	return s
}
