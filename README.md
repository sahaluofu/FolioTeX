# FolioTeX

**FolioTeX** is an end-to-end scanned-PDF to publication-grade LaTeX reconstruction engine and optimization toolkit. It combines layout-aware OCR parsing, monochrome TikZ / LuaDraw vector diagram redrawing, automated style reverse-engineering (`.cls` + manual), multi-agent chapter conversion & verification, and a zero-dependency Python diagnostics & KV-cache stabilization suite.

---

## Key Features

- **Full-Book LaTeX Pipeline (Level 1 & Level 2)**
  - `split` → OCR parsing → `organize` → `images` (`classify` / `dedupe` / iterative TikZ vector redrawing with visual overlap & scale verification) → `style` (custom `.cls` class + usage manual) → `chapters` → concurrent `convert` + `checker` → `assemble` + `final-review` (`book.pdf` & `standalone.tex`).
- **Plateau Convergence & Figure Quality Guardrails**
  - Configurable soft-ink overlap (`min_overlap`), physical scale deviation (`max_scale_dev`), and plateau early-stopping (`plateau_rounds`, `plateau_tolerance`, `plateau_min_gain`) that automatically restores and accepts the session's historical best diagram once diminishing returns are detected.
- **Windows Portability Built In**
  - Automatic fallback from `os.Symlink` to NTFS directory junctions (`mklink /J`) and file hard links / copies (`os.Link` / `copyFile`) when Windows Developer Mode is unavailable.
  - Resolved `sourceDir` and bare-filename lookup so original-page mounts (`source:`) and `doc_search` / `list_source_pages` work reliably across single-file and multi-file runs.
  - Native Windows process memory snapshot monitoring (`memwatch`) and compile-tool concurrency slot pausing.
- **KV-Cache Prefix Stability**
  - Deterministic ordered JSON serialization for OpenAI-compatible and Anthropic API payloads plus optional quantized `max_tokens` budgeting to preserve prompt-cache prefixes.
- **Zero-Dependency Python Diagnostics Toolkit (`toolkit/`)**
  - `ftx_preflight_audit.py`: Pre-run configuration, concurrency, KV threshold, toolchain, `NO_PROXY`, and NTFS link audit.
  - `ftx_telemetry_analyzer.py`: Log, memory, and JSONL transcript analyzer for non-overlapping stage timing and prefix cache hit-rate reporting.
  - `ftx_cache_stabilizer_proxy.py`: Local HTTP/1.1 + SSE reverse proxy that normalizes JSON key order, quantizes `max_tokens`, and injects stable cache keys.
  - `ftx_tikz_precheck.py`: Static monochrome/compliance precheck and long-tail redraw prioritization for TikZ / LuaDraw diagrams.
- **Monochrome LuaDraw Vector Redraw Skill (`skills/luadraw-vector-redraw/`)**
  - Workflow and helper script (`inject_luadraw_tikz.py`) for compiling 3D/2D `luadraw` figures into pure black-line, `xelatex`-compatible `.tkz` TikZ code.

---

## Repository Layout

```text
FolioTeX/
├── go/                            # Go CLI & multi-agent LaTeX pipeline engine
│   ├── cmd/foliotex/              # CLI entry point
│   ├── internal/                  # Pipeline, config, session, compile, and verification packages
│   └── Makefile
├── web/                           # Read-only session preview Web UI assets
├── figure_compare/                # Figure visual overlap & scale comparison utilities
├── docs/                          # Configuration and pipeline documentation
├── configs/
│   ├── config.optimized.yaml      # Sanitized optimized configuration template
│   └── config_diff_rationale.md   # Parameter tuning & KV-cache boundary rationale
├── toolkit/                       # Pure Python 3 stdlib operational & diagnostic scripts
│   ├── ftx_preflight_audit.py
│   ├── ftx_telemetry_analyzer.py
│   ├── ftx_cache_stabilizer_proxy.py
│   └── ftx_tikz_precheck.py
├── skills/
│   └── luadraw-vector-redraw/     # Monochrome black-line LuaDraw -> pure TikZ skill & script
├── config.example.yaml            # Full annotated example configuration
└── LICENSE                        # MIT License
```

---

## Quick Start

### 1. Build the Go Binary

Requires Go 1.25+, XeLaTeX / LuaLaTeX (`latexmk`), and `pdftoppm` (Poppler):

```bash
cd go
go build -ldflags="-s -w -X main.Version=v1.5.0" -o ../foliotex ./cmd/foliotex/
```

On Windows (PowerShell):

```powershell
Set-Location .\go
go build -ldflags="-s -w -X main.Version=v1.5.0" -o ..\foliotex.exe .\cmd\foliotex\
```

### 2. Configure API Endpoints

Copy `configs/config.optimized.yaml` (or `config.example.yaml`) to `config.yaml` and fill in your own OCR token and LLM `base_url` / `api_key`:

```bash
cp configs/config.optimized.yaml config.yaml
```

> Never commit your populated `config.yaml` (it is ignored by `.gitignore`).

### 3. Run Preflight Audit & Pipeline

```bash
python3 toolkit/ftx_preflight_audit.py --config config.yaml --workspace .
./foliotex -c config.yaml latex your_book.pdf
```

### 4. Analyze Timing & Prefix Cache Hit Rates

```bash
python3 toolkit/ftx_telemetry_analyzer.py \
  --logs-dir ./logs \
  --project-dir ./latex_project/your_book \
  --md-out ./telemetry_report.md
```

---

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
