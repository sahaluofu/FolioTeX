# Luadraw Math & Calculus Diagram Patterns (`luadraw` v3.7 — Monochrome Black-Line Edition)

Reference manual in workspace: `luadraw-doc-en.pdf`.

> **Mandatory Style Rule**: All figures MUST be **pure black-and-white drawn with black lines only**. Never emit colored strokes, colored/gray 3D facet shading, gradients, or `gray!...` fills.

## 1. Driver Skeleton (`lualatex` -> `_luadraw/<stem>.tkz`)
Always pass `bbox=false` inside `luadraw.graph:new{...}` / `luadraw.graph3d:new{...}` and set default line color to `"black"` with `"none"` fill:
```latex
\documentclass{standalone}
\usepackage{amsmath,amssymb}
\usepackage{ctex}
\usepackage[3d]{luadraw}
\begin{document}
\begin{luadraw}{name=my_fig}
local Z = luadraw.cpx.Z
local function M(x, y, z) return luadraw.pt3d:new(x, y, z) end
local g = luadraw.graph:new{window={-3, 3, -3, 3}, size={8, 8}, bbox=false}
g:Lineoptions("solid", "black", 6, "-")
g:Filloptions("none", "white", 1)
-- pure black line drawing commands here
g:Show()
\end{luadraw}
\end{document}
```

## 2. 3D Scene & Axes (`Dscene3d` — Black Wireframe / Hidden-Line Only)
```lua
local function M(x, y, z) return luadraw.pt3d:new(x, y, z) end
local g = luadraw.graph3d:new{window={-3, 3, -3, 3}, viewdir={25, 65}, size={8, 8}, bbox=false}
g:Dscene3d(
    g:addAxes(M(0,0,0), {color="black", arrows=1, labels={"$x$","$y$","$z$"}})
)
```
- When using `Dscene3d` with `addPoly` / `addPolyline` / `addLine` for hidden-line visibility, ALWAYS keep edges pure black: `color="black"`, `edgecolor="black"`, `hidden=true`, `hiddenstyle="dashed"`.
- **Do NOT use colored/gray surface shading** (no `addFacet` with `color="LightBlue"` / `contrast=...` / `opacity=...`). If a solid occludes back lines during hidden-line removal, set facet fill to pure white (`color="white"`, `contrast=0`, `opacity=1`) with black edges (`edge=true`, `edgecolor="black"`), OR draw explicit visible solid black curves + hidden dashed black curves.

## 3. Surfaces & Solids of Revolution (`rotcurve` / Explicit Silhouettes)
- For textbook-style monochrome line drawings (compact 1–5 KB `.tkz`), draw the outer silhouette/envelope and key cross-section ellipses (front solid `black` arc + back `dashed` `black` arc) using explicit curve projection (`g:Dpolyline(...)` / `g:Dpolyline3d(...)` / `g:Dparametric3d(...)`), avoiding colored mesh facets entirely.

## 4. Integration Domains & Polar Curves (Black Hatching Only)
- For shaded/hatched integration domains (`Ddomain1`..`Ddomain3` or closed `Dpolyline`), NEVER use colored or gray fills. Use pure black line hatching:
  ```lua
  g:Dpolyline(region_pts, true, "pattern=north east lines, pattern color=black, draw=black, line width=0.6pt")
  ```
- For polar curves $r = f(\theta)$, use `Dpolar(f, t1, t2, ...)` or sampled `Dpolyline` with `"draw=black, line width=0.8pt"`.

## 5. Dots & Crossings
- Solid point: `g:Dcircle(pt, 0.05, "fill=black, draw=black, line width=0.6pt")`
- Open point: `g:Dcircle(pt, 0.045, "fill=white, draw=black, line width=0.6pt")`
- Line-crossing break: draw a narrow `white` knockout stroke under the foreground `black` line.

## 6. Pure TikZ & Monochrome Checklist
- Do NOT call `pdfliteral`-dependent functions (`luadraw_pdfliteral.lua`).
- Ensure ZERO non-black/white color tokens remain (`inject_luadraw_tikz.py` strips/converts any stray color/gray directives and fails if any remain).
- Always verify the exported `_luadraw/<name>.tkz` compiles cleanly under **pure `xelatex`** without `\usepackage{luadraw}`.
