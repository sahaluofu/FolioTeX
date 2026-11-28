package latex

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestStageBReadMemSnapshotOnWindows(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("Windows API 字段只在 Windows 平台验证")
	}
	s := readMemSnapshot()
	if s.TotalKiB <= 0 || s.AvailKiB <= 0 {
		t.Fatalf("Windows 物理内存字段无效：total=%dKiB available=%dKiB", s.TotalKiB, s.AvailKiB)
	}
	if s.RSSKiB <= 0 {
		t.Fatalf("真实进程 WorkingSet/RSS 应大于 0：%dKiB", s.RSSKiB)
	}
	if s.PeakRSSKiB < s.RSSKiB {
		t.Fatalf("进程峰值RSS小于当前RSS：peak=%dKiB rss=%dKiB", s.PeakRSSKiB, s.RSSKiB)
	}
	if s.CommitTotalKiB > 0 && (s.CommitFreeKiB <= 0 || s.CommitFreeKiB > s.CommitTotalKiB) {
		t.Fatalf("Windows commit 字段不合理：total=%dKiB available=%dKiB", s.CommitTotalKiB, s.CommitFreeKiB)
	}
	if s.SwapTotalKiB > 0 && (s.SwapFreeKiB < 0 || s.SwapFreeKiB > s.SwapTotalKiB) {
		t.Fatalf("Windows pagefile 字段不合理：total=%dKiB available=%dKiB", s.SwapTotalKiB, s.SwapFreeKiB)
	}
}

func TestWindowsPortabilityGrepNamespace(t *testing.T) {
	work, project := t.TempDir(), t.TempDir()
	file := filepath.Join(project, "nested", "note.md")
	if err := os.MkdirAll(filepath.Dir(file), 0o755); err != nil {
		t.Fatal(err)
	}
	content := `needle C:\keep\literal` + "\n"
	if err := os.WriteFile(file, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	tool := &GrepTool{Root: work, AltRoots: []AltRoot{{Label: "project", Dir: project}}}
	res, err := tool.Execute(`{"pattern":"needle"}`)
	if err != nil {
		t.Fatal(err)
	}
	if want := "project/nested/note.md:1:" + strings.TrimSuffix(content, "\n"); !strings.Contains(res.Text, want) {
		t.Fatalf("virtual path or literal file content changed: %q; want %q", res.Text, want)
	}
	if strings.Contains(res.Text, project) || strings.Contains(res.Text, filepath.ToSlash(project)) {
		t.Fatalf("host project prefix leaked into virtual grep path: %q", res.Text)
	}
}

func TestWindowsPortabilityBindDestinationPOSIX(t *testing.T) {
	source := t.TempDir()
	file := filepath.Join(source, "nested dir", "figure.tex")
	if err := os.MkdirAll(filepath.Dir(file), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte("fixture"), 0o600); err != nil {
		t.Fatal(err)
	}
	var args []string
	bindViewTree(&args, source, "/project/source", 6, map[string]bool{})
	found := false
	for i, arg := range args {
		if arg == "--ro-bind" && i+2 < len(args) && args[i+1] == file {
			found = true
			if args[i+2] != "/project/source/nested dir/figure.tex" {
				t.Fatalf("sandbox target must remain POSIX: %q", args[i+2])
			}
		}
	}
	if !found {
		t.Fatalf("file not bound: %v", args)
	}
}

func TestWindowsPortabilitySandboxExpandsDirJunction(t *testing.T) {
	root := t.TempDir()
	view := filepath.Join(root, "view")
	target := filepath.Join(root, "real target")
	if err := os.MkdirAll(filepath.Join(view, "source"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(target, 0o755); err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(target, "figure.tex")
	if err := os.WriteFile(file, []byte("junction fixture"), 0o600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(view, "source", "tikz")
	if err := linkAbs(target, link); err != nil {
		t.Fatal(err)
	}
	resolved, err := resolveViewLink(link)
	if err != nil || resolved != target || !isLinkOrJunction(link) {
		t.Fatalf("fixture must be a real resolvable directory link: resolved=%q err=%v", resolved, err)
	}
	st, err := os.Lstat(link)
	if err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS == "windows" && st.Mode()&os.ModeSymlink != 0 {
		t.Fatal("this Windows regression requires linkAbs's real NTFS junction fallback")
	}
	if !hasNestedLink(view, 6) {
		t.Fatal("nested directory junction was not detected")
	}
	tool := &WorkBashTool{Root: t.TempDir(), Mounts: []Mount{{Name: "project", Dir: view}}}
	args := tool.sandboxArgs("ls /project/source/tikz", false)
	foundDir, foundFile := false, false
	for i, arg := range args {
		if arg == "--dir" && i+1 < len(args) && args[i+1] == "/project/source/tikz" {
			foundDir = true
		}
		if arg == "--ro-bind" && i+2 < len(args) {
			if args[i+1] == view && args[i+2] == "/project" {
				t.Fatalf("view containing a junction must be expanded: %v", args)
			}
			if args[i+1] == file && args[i+2] == "/project/source/tikz/figure.tex" {
				foundFile = true
			}
		}
	}
	if !foundDir || !foundFile {
		t.Fatalf("junction must emit --dir and bind the real file to a POSIX destination: %v", args)
	}
	t.Logf("directory link mode=%s target=%s; expanded bind=%s -> /project/source/tikz/figure.tex", st.Mode(), resolved, file)
	// Diagnose file fallbacks separately: a hardlink has file identity but no
	// Readlink target. This is not evidence of file-symlink semantics.
	for _, name := range []string{"book.md", "a.jpg"} {
		original := filepath.Join(root, "original-"+name)
		linked := filepath.Join(view, "source", name)
		if err := os.WriteFile(original, []byte("file fallback fixture"), 0o600); err != nil {
			t.Fatal(err)
		}
		probe := linked + ".symlink-probe"
		symlinkErr := os.Symlink(original, probe)
		if symlinkErr == nil {
			if err := os.Remove(probe); err != nil {
				t.Fatal(err)
			}
		}
		if err := linkAbs(original, linked); err != nil {
			t.Fatal(err)
		}
		originInfo, err := os.Stat(original)
		if err != nil {
			t.Fatal(err)
		}
		linkInfo, err := os.Lstat(linked)
		if err != nil {
			t.Fatal(err)
		}
		readTarget, readErr := os.Readlink(linked)
		t.Logf("%s: symlink attempt=%v; linkAbs mode=%s SameFile=%v Readlink=%q error=%v isLinkOrJunction=%v",
			name, symlinkErr, linkInfo.Mode(), os.SameFile(originInfo, linkInfo), readTarget, readErr, isLinkOrJunction(linked))
	}
	// A junction pointing back to its own tree must remain depth-bounded.
	if err := linkAbs(target, filepath.Join(target, "loop")); err != nil {
		t.Fatal(err)
	}
	var loopArgs []string
	bindViewTree(&loopArgs, target, "/cycle", 2, map[string]bool{})
	if len(loopArgs) == 0 || len(loopArgs) > 30 {
		t.Fatalf("recursive junction traversal was not depth-bounded: %v", loopArgs)
	}
}
