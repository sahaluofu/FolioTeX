package latex

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
)

const pythonEnvShimMode = "FOLIOTEX_TEST_PYTHONENV_SHIM"

type pythonEnvShimConfig struct {
	Kind string
	Log  string
	Base string
	Envs []string
}

// 只在显式启用且可执行副本旁有专属配置时分派；不运行测试、shell 或真实 Python。
func init() {
	if os.Getenv(pythonEnvShimMode) != "native-v1" {
		return
	}
	name := strings.TrimSuffix(filepath.Base(os.Args[0]), ".exe")
	if name != "python3" && name != "python" && name != "conda" {
		return
	}
	exe, err := os.Executable()
	if err != nil {
		os.Exit(2)
	}
	data, err := os.ReadFile(exe + ".shim.json")
	if err != nil {
		os.Exit(2)
	}
	var cfg pythonEnvShimConfig
	if json.Unmarshal(data, &cfg) != nil {
		os.Exit(2)
	}
	os.Exit(runPythonEnvShim(cfg, os.Args[1:]))
}

func runPythonEnvShim(cfg pythonEnvShimConfig, args []string) int {
	if cfg.Log != "" {
		f, err := os.OpenFile(cfg.Log, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			return 2
		}
		_, err = fmt.Fprintln(f, strings.Join(args, " "))
		closeErr := f.Close()
		if err != nil || closeErr != nil {
			return 2
		}
	}
	if cfg.Kind == "conda" {
		switch {
		case slices.Equal(args, []string{"info", "--base"}):
			fmt.Println(cfg.Base)
			return 0
		case slices.Equal(args, []string{"env", "list", "--json"}):
			data, _ := json.Marshal(map[string]any{"envs": cfg.Envs})
			fmt.Println(string(data))
			return 0
		default:
			return 2
		}
	}
	if cfg.Kind != "success" && cfg.Kind != "failure" && cfg.Kind != "pep668" {
		return 2
	}
	if len(args) == 2 && args[0] == "-c" && strings.HasPrefix(args[1], "import ") {
		return 1
	}
	if len(args) < 4 || !slices.Equal(args[:3], []string{"-m", "pip", "install"}) {
		return 2
	}
	if cfg.Kind == "failure" {
		fmt.Fprintln(os.Stderr, "ERROR: no network")
		return 1
	}
	if cfg.Kind == "pep668" && !slices.Contains(args[3:], "--break-system-packages") {
		fmt.Fprintln(os.Stderr, "error: externally-managed-environment")
		return 1
	}
	return 0
}

func newPythonEnvShim(t *testing.T, path string, cfg pythonEnvShimConfig) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		path += ".exe"
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	src, err := os.Open(exe)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	dst, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o755)
	if err != nil {
		t.Fatal(err)
	}
	_, copyErr := io.Copy(dst, src)
	closeErr := dst.Close()
	if copyErr != nil || closeErr != nil {
		t.Fatalf("复制原生测试 shim 失败: %v %v", copyErr, closeErr)
	}
	data, err := json.Marshal(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path+".shim.json", data, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(pythonEnvShimMode, "native-v1")
	return path
}

func pythonEnvTestInterpreter(prefix, mode string) string {
	if runtime.GOOS == "windows" {
		if mode == "conda" {
			return filepath.Join(prefix, "python.exe")
		}
		return filepath.Join(prefix, "Scripts", "python.exe")
	}
	return filepath.Join(prefix, "bin", "python3")
}

func pythonEnvTestConda(prefix string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(prefix, "Scripts", "conda.exe")
	}
	return filepath.Join(prefix, "bin", "conda")
}

func newPythonEnvTestInterpreter(t *testing.T, prefix, mode string) string {
	t.Helper()
	path := pythonEnvTestInterpreter(prefix, mode)
	return newPythonEnvShim(t, strings.TrimSuffix(path, ".exe"), pythonEnvShimConfig{Kind: "success"})
}
