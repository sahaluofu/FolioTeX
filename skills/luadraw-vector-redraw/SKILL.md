---
name: luadraw-vector-redraw
description: >-
  Use when optimizing slow FolioTeX level-1 TikZ vector redrawing, tuning
  foliotex config.yaml drawing parameters, or generating monochrome black-line
  pure TikZ (.tkz) diagrams with luadraw (especially 3D surfaces, solids of
  revolution, integration domains, and polar plots) to inject into FolioTeX
  source/progress_items/*.json for resume.
---

# Luadraw + FolioTeX Vector Redraw Optimization

## 1. FolioTeX `config.yaml` Tuning Baseline
Before running `foliotex latex` (level 1), verify these keys:
- `models.text.model`: `"gpt-6.2-sol"` (or current gateway model)
- **Concurrency cap (max 5)**:
  - `latex.concurrency: 5`
  - `models.text.max_concurrency: 5` (mandatory so concurrent `convert` + `checker` + `fix` sessions sharing the same model never exceed 5 in-flight requests)
- `models.text.reasoning_effort`: keep `"low"` as the global baseline (`validReasoningEfforts`: `max | xhigh | high | medium | low | minimal | none` — never `"extra high"`). Setting `xhigh` globally severely slows 150+ short tool-call rounds and risks `finish=length` truncation (`convert`/`checker`/`final-review` cap at `16384` `max_tokens`) or `api_connect_timeout: 60` `ResponseHeaderTimeout` failures. Only raise to `medium`/`high` on specific roles (`style`, `drawing`, `stylefix-style`, `final-review`) after raising their session `max_tokens` (`65536`–`131072`), `api_connect_timeout` (`180`–`300`), and `api_timeout` (`900`).
- `latex.sessions.drawing.context_limit: 98304` (or `131072`; must be `> 0` so `keep_images: 3` and `prune_tool_chars: 4096` zero-cost local compaction stay active, while preventing multi-channel prompt-token spikes from prematurely triggering `compact()` and wiping KV prefix cache).
- `latex.figure_check` (note: `min_overlap`, `max_scale_dev`, and `accept_min_submits` enforce `submit` gating even when `enabled: false`):
  - Keep original strict defaults (`min_overlap: 0.17`, `max_scale_dev: 0.10`, `accept_min_submits: 8`) to protect drawing fidelity; do NOT drop `min_overlap` below `0.10` (early rough/broken drafts often reach `7%–10.7%`).
  - Use plateau convergence in the patched `foliotex.exe` (`plateau_rounds: 10`, `plateau_tolerance: 0.03`, `plateau_min_gain: 0.005`): after 10 consecutive newly-compiled versions with `< 0.5%` gain, it automatically restores and accepts the session's historical best version if its overlap is `>= 14%` (`min_overlap - plateau_tolerance`).
  - When injecting via `luadraw`, always set `"fig_accept_as_is": true` and `"fig_accept_note": "luadraw/TikZ verified monochrome redraw"` in `progress_items/*.json` so `requeueBelowThreshold` never wipes injected diagrams on resume.

## 2. Monochrome Black-Line-Only Policy (Mandatory for `luadraw`)
All diagrams generated via `luadraw` MUST be **pure black-and-white drawn with black lines only** (matching printed math textbooks):
- **Strictly NO colors or gray fills**: forbid colored strokes (`red`, `blue`, etc.), colored/gray 3D facet shading (`addFacet` with color/contrast/opacity), gradients, and `gray!...` fills.
- **Line-only conventions**:
  - Visible edges/curves/axes: solid `black` lines (`line width=0.6pt`–`0.9pt`).
  - Hidden 3D edges/back arcs: `dashed` or `dotted` `black` lines.
  - Integration domains / shaded regions: pure black line hatching (`pattern=north east lines, pattern color=black`) or boundary lines only — never gray or colored area fills.
  - Marked points: `fill=black, draw=black` (solid dot) or `fill=white, draw=black` (open dot). `white` is allowed strictly for open dots and tiny line-crossing knockout breaks.
- [inject_luadraw_tikz.py](./scripts/inject_luadraw_tikz.py) enforces monochrome black-line sanitization and validation by default (strips/converts stray `luadraw` color/fill directives to pure black lines and rejects any remaining color tokens).

## 3. Luadraw -> Pure TikZ (`.tkz`) Workflow
Use `luadraw` via `lualatex` for 3D surfaces (`Dscene3d`, `rotcurve`, `Intersection3d`), hatched integration domains (`Ddomain1`..`Ddomain3`), and polar/implicit curves, then verify pure `xelatex` compatibility:

1. **Write a `lualatex` driver `.tex`** loading `\usepackage[3d]{luadraw}` (or `\usepackage{luadraw}` for 2D only, plus `\usepackage{ctex}` if CJK labels are present) and wrap the drawing in `\begin{luadraw}{name=<stem>} ... \end{luadraw}`.
   - Always pass `bbox=false` inside `luadraw.graph:new{..., bbox=false}` / `luadraw.graph3d:new{..., bbox=false}` so `luadraw` does not emit rigid `\clip`/`\useasboundingbox` that conflict with `standalone[border=6pt]` or chapter scaling.
   - Avoid `pdfliteral`-based calls (`luadraw_pdfliteral.lua`) so the exported `.tkz` stays 100% pure TikZ.
   - Use pure black wireframe/hidden-line/contour output (no colored faceted mesh fills) so `.tkz` stays compact (typically 1–5 KB) and strictly monochrome.
2. **Export `.tkz` via `lualatex`**:
   - Outputs `_luadraw/<stem>.tkz` containing pure `\begin{tikzpicture}...\end{tikzpicture}`.
3. **Sanitize to black-line-only & verify pure `xelatex` standalone compilation** (WITHOUT `\usepackage{luadraw}`):
   - Add required TikZ libraries (`\usetikzlibrary{arrows.meta,patterns,patterns.meta,plotmarks,bending,decorations.markings,backgrounds}` as needed) in a `standalone` wrapper, compile with `xelatex`, and rasterize with `pdftoppm -png -r 220` to visually compare against the original image.
4. **Inject into FolioTeX project**:
   - See [FolioTeX Progress Schema](./references/foliotex-progress-schema.md) and [Luadraw Math Patterns](./references/luadraw-math-patterns.md).
   - Run [inject_luadraw_tikz.py](./scripts/inject_luadraw_tikz.py) to compile, enforce monochrome black-line-only TikZ, verify with pure `xelatex`, rasterize, and atomically update `source/progress_items/.../*.json`, `source/tikz/*.tex`, and `source/figures/*.pdf|png`.
5. **Resume `foliotex latex`**:
   - FolioTeX skips any item with `status: "done"` and reuses `tikz_code` during `convert` and `assemble`.

## 4. Windows, Proxy & Cache Monitoring Guardrails
- **MinerU CDN Proxy Bypass**: When `HTTP_PROXY` / `HTTPS_PROXY` is set locally (e.g. `127.0.0.1:7890`), always export `NO_PROXY="localhost,127.0.0.1,::1,.openxlab.org.cn,.mineru.net"` before running `foliotex latex` / `mineru` so MinerU result downloads bypass the proxy (avoiding TLS EOF) while LLM gateway traffic keeps using the proxy.
- **Windows Symlink Fallback**: Use `foliotex.exe` built with NTFS junction (`mklink /J`) + hardlink/copy fallback in `pdfview.go` and `checker.go` when Windows Developer Mode is off.
- **Prefix Cache Hit-Rate Check (Next 3 Tasks/Tests)**:
  - Because the user cannot modify relay gateway settings (`api.example.com`), for the next 3 FolioTeX runs/tests explicitly measure and report overall and per-session `cached / prompt` hit rates from `logs/latex_*.log` (watching for multi-channel `prompt_tokens` baseline jumps vs steady `distinct_head_sha = 1`).
- **`source:` Mount & `doc_index` Diagnostics**:
  - Verify `logs/latex_*.log` prints both `[pdfview] 原书 PDF 视图就绪` and `[docindex] 原始文档索引就绪` at startup; if missing, verify `RunBook` passes resolved `sourceDir` (not empty `opts.SourceDir`) into `buildPDFViewQuiet` / `buildDocIndexQuiet`.
