# FolioTeX `source/progress_items` Schema & Contract

## 1. JSON File Location & Naming
- Directory: `<latex_project>/<book>/source/progress_items/<book>.md/`
- Filename: `images_<book>_<hash_prefix>.json` (note: the filename uses a 48-char prefix of the 64-char SHA256 hash; match items reliably by inspecting `data["img"]` or globbing `*<hash_prefix>*.json`).

## 2. Required Fields for `status: "done"` (Vector TikZ Item)
```json
{
  "key": "sample_book.md::images/sample_book/<hash>.jpg",
  "md": "sample_book.md",
  "img": "images/sample_book/<hash>.jpg",
  "class": "vector",
  "label": "Ellipsoid geometric diagram",
  "class_reason": "...",
  "status": "done",
  "tikz_code": "\\usetikzlibrary{arrows.meta,patterns,patterns.meta,plotmarks,bending,decorations.markings,backgrounds}\n\\begin{tikzpicture}[...]\n...\n\\end{tikzpicture}",
  "figure_pdf": "figures/<book>__<hash>__<sanitized_label>.pdf",
  "figure_png": "figures/<book>__<hash>__<sanitized_label>.png",
  "fig_accept_as_is": true,
  "fig_accept_note": "luadraw/TikZ verified monochrome redraw",
  "dedupe_source_hash": "...",
  "dedupe_version": "visual-motif-v5"
}
```
When replacing a `fallback` item, remove stale failure fields (`original_kept`, `error`, `fallback_reason`).

## 3. Standalone `.tex` & Companion Files
- `source/tikz/<book>__<hash>__<sanitized_label>.tex`:
  ```latex
  \documentclass[border=6pt]{standalone}
  \usepackage{tikz}
  \usepackage{pgfplots}
  \pgfplotsset{compat=1.18}
  \usepackage{amsmath,amssymb}
  \usepackage{ctex}
  % Preamble lines from tikz_code (e.g. \usetikzlibrary{...})
  \begin{document}
  % Body from tikz_code (\begin{tikzpicture}...\end{tikzpicture})
  \end{document}
  ```
- `source/figures/<book>__<hash>__<sanitized_label>.pdf`: compiled via pure `xelatex` (NO `\usepackage{luadraw}`).
- `source/figures/<book>__<hash>__<sanitized_label>.png`: rasterized via `pdftoppm -png -r 220 -singlefile`.

## 4. `luadraw.sty` Auto-Loaded TikZ Libraries
`luadraw.sty` loads these TikZ libraries internally when generating `.tkz`:
- `patterns`
- `patterns.meta`
- `plotmarks`
- `arrows.meta`
- `bending`
- `decorations.markings`
- `backgrounds`

Always include the used subset (or all 7) via `\usetikzlibrary{...}` at the top of `tikz_code` so pure `xelatex` compilation in `standalone` and full-book `convert`/`assemble` never fails with missing library errors. Avoid `luadraw_pdfliteral.lua` calls so `\luadrawLiteral` never appears in `.tkz`.

## 5. Monochrome Black-Line-Only Constraint
All injected `luadraw` figures must contain **black lines only** (no colored strokes, no colored/gray shading or fills; `white` allowed only for open-circle markers and minimal crossing breaks). Use [inject_luadraw_tikz.py](../scripts/inject_luadraw_tikz.py) with its default monochrome enforcement enabled.
