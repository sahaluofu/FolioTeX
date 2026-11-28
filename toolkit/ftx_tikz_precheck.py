#!/usr/bin/env python3
"""Read-only TikZ / LuaDraw pre-check & candidate prioritization tool for FolioTeX.

Complements `.agents/skills/luadraw-vector-redraw/scripts/inject_luadraw_tikz.py`
without duplicating its injection logic:
1. Scans `source/progress_items/`, `source/tikz/*.tex`, `work/chapters/*.tex`, and
   `source/sessions/vector_*.jsonl` (strictly read-only) to rank slow-converging /
   high-round / fallback / low-overlap / pixel-coord figures as `luadraw` `.tkz` candidates.
2. Performs static TikZ & TeX validation:
   - Missing `\\usetikzlibrary{...}` requirements (`arrows.meta`, `patterns`, etc.)
   - Monochrome black-line-only compliance (forbidden colors, gray fills, opacity/shading)
   - `\\luadrawLiteral` leak detection
   - Missing `bbox=false` in `luadraw` driver `.tex`
   - Relative `\\input{...}` / `\\includegraphics{...}` target existence checks
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


DEFAULT_TIKZ_LIBS = (
    "arrows.meta",
    "patterns",
    "patterns.meta",
    "plotmarks",
    "bending",
    "decorations.markings",
    "backgrounds",
)

FORBIDDEN_COLOR_NAMES = (
    "red", "blue", "green", "cyan", "magenta", "yellow", "orange", "purple",
    "violet", "brown", "pink", "teal", "olive", "lime", "gray", "grey",
    "darkgray", "lightgray", "darkgrey", "lightgrey",
    "aliceblue", "antiquewhite", "aqua", "aquamarine", "azure", "beige",
    "bisque", "blanchedalmond", "blueviolet", "burlywood", "cadetblue",
    "chartreuse", "chocolate", "coral", "cornflowerblue", "cornsilk",
    "crimson", "darkblue", "darkcyan", "darkgoldenrod", "darkgreen",
    "darkkhaki", "darkmagenta", "darkolivegreen", "darkorange", "darkorchid",
    "darkred", "darksalmon", "darkseagreen", "darkslateblue", "darkslategray",
    "darkturquoise", "darkviolet", "deeppink", "deepskyblue", "dimgray",
    "dodgerblue", "firebrick", "forestgreen", "fuchsia", "gainsboro", "gold",
    "goldenrod", "greenyellow", "honeydew", "hotpink", "indianred", "indigo",
    "ivory", "khaki", "lavender", "lawngreen", "lemonchiffon", "lightblue",
    "lightcoral", "lightcyan", "lightgreen", "lightpink", "lightsalmon",
    "lightseagreen", "lightskyblue", "lightslategray", "lightsteelblue",
    "lightyellow", "limegreen", "linen", "maroon", "mediumaquamarine",
    "mediumblue", "mediumorchid", "mediumpurple", "mediumseagreen",
    "mediumslateblue", "mediumspringgreen", "mediumturquoise",
    "mediumvioletred", "midnightblue", "mintcream", "mistyrose", "moccasin",
    "navajowhite", "navy", "oldlace", "olivedrab", "orangered", "orchid",
    "palegoldenrod", "palegreen", "paleturquoise", "palevioletred",
    "papayawhip", "peachpuff", "peru", "plum", "powderblue", "rosybrown",
    "royalblue", "saddlebrown", "salmon", "sandybrown", "seagreen", "seashell",
    "sienna", "silver", "skyblue", "slateblue", "slategray", "snow",
    "springgreen", "steelblue", "tan", "thistle", "tomato", "turquoise",
    "wheat", "whitesmoke", "yellowgreen",
)
_COLOR_PAT_PARTS = [r"(?<!\\)tan" if c == "tan" else c for c in FORBIDDEN_COLOR_NAMES]
FORBIDDEN_COLOR_RE = re.compile(r"\b(" + "|".join(_COLOR_PAT_PARTS) + r")\b", re.IGNORECASE)

ARROWS_META_RE = re.compile(
    r">=\s*(?:Stealth|Latex|Triangle|Straight Barb)\b|"
    r"-\s*\{?\s*(?:Stealth|Latex|Triangle|Straight Barb)\b|"
    r"(?:\[|,)\s*\{?\s*(?:Stealth|Latex|Triangle|Straight Barb)\b(?:\[[^\]]*\])?\s*\}?\s*-"
)

LIB_TRIGGERS: list[tuple[str, re.Pattern[str]]] = [
    ("arrows.meta", ARROWS_META_RE),
    ("patterns", re.compile(r"\bpattern\s*=")),
    ("patterns.meta", re.compile(r"\bpattern\s*=\s*\{")),
    ("plotmarks", re.compile(r"\bmark\s*=")),
    ("decorations.markings", re.compile(r"\bdecoration\s*=|\bpostaction\s*=.*markings")),
    ("backgrounds", re.compile(r"\bon background layer\b")),
]

PIXEL_COORD_RE = re.compile(r"\[[^\]]*\b(?:x|y)\s*=\s*-?0?\.\d+mm\b[^\]]*\]")
SHADE_KEY_RE = re.compile(r"\b(?:shading|left color|right color|top color|bottom color|fill opacity|draw opacity|opacity)\s*=", re.IGNORECASE)
INPUT_CMD_RE = re.compile(r"\\(?:input|include|includegraphics(?:\[[^\]]*\])?)\{([^}]+)\}")
COMPLEX_3D_KEYWORDS = (
    "3d", "surface", "solid", "revolution", "ellipsoid", "paraboloid", "hyperboloid",
    "cylinder", "cone", "sphere", "integral", "domain", "polar", "tangent plane",
    "曲面", "旋转体", "积分域", "极坐标", "椭球", "抛物面", "双曲面", "空间",
)


def validate_tikz_source(
    tex_text: str,
    *,
    source_name: str = "<memory>",
    base_dir: Path | None = None,
    strict_monochrome: bool = True,
) -> dict[str, Any]:
    """Run static TikZ/LuaDraw compliance checks without modifying files."""
    non_comments = "\n".join(re.sub(r"(?<!\\)((?:\\\\)*)%.*$", r"\1", ln) for ln in tex_text.splitlines())
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    # 1. luadraw driver checks
    if "\\begin{luadraw}" in non_comments:
        if "bbox=false" not in non_comments.replace(" ", ""):
            errors.append({"code": "LUADRAW_MISSING_BBOX_FALSE", "detail": "luadraw graph/graph3d must set bbox=false for standalone safety."})
    if "\\luadrawLiteral" in non_comments:
        errors.append({"code": "LUADRAW_LITERAL_LEAK", "detail": "\\luadrawLiteral breaks pure TikZ xelatex compatibility."})

    # 2. Monochrome black-line check (mirrors inject_luadraw_tikz.py)
    if strict_monochrome:
        colors = sorted(set(FORBIDDEN_COLOR_RE.findall(non_comments)))
        models = re.findall(r"\b(?:rgb|HTML|cmyk|hsb)\s*[:,]", non_comments, re.IGNORECASE)
        tints = re.findall(r"\b(?:black|white)\s*!\s*\d+", non_comments, re.IGNORECASE)
        shades = SHADE_KEY_RE.findall(non_comments)
        if colors or models or tints or shades:
            errors.append(
                {
                    "code": "NON_MONOCHROME_STYLE",
                    "detail": f"Forbidden color/tint/shading tokens found: colors={colors}, models={models}, tints={tints}, shades={shades}",
                }
            )

    # 3. Missing \usetikzlibrary check
    declared_libs: set[str] = set()
    for m in re.finditer(r"\\usetikzlibrary\{([^}]*)\}", non_comments):
        for lib in m.group(1).split(","):
            if lib.strip():
                declared_libs.add(lib.strip())

    # Note: if `\usepackage{luadraw}` is present, luadraw loads all 7 internally; pure tikz needs explicit declaration
    uses_luadraw_pkg = bool(re.search(r"\\usepackage(?:\[[^\]]*\])?\{luadraw\}", non_comments))
    if not uses_luadraw_pkg:
        for lib_name, pat in LIB_TRIGGERS:
            # Skip basic `->` / `<->` check unless explicit arrow tip syntax in option/arrow context is used
            if lib_name == "arrows.meta":
                if pat.search(non_comments) and "arrows.meta" not in declared_libs:
                    errors.append({"code": "MISSING_TIKZ_LIB", "detail": f"Uses {lib_name} tip syntax without \\usetikzlibrary{{{lib_name}}}."})
            elif pat.search(non_comments) and lib_name not in declared_libs:
                warnings.append({"code": "MISSING_TIKZ_LIB", "detail": f"Likely requires \\usetikzlibrary{{{lib_name}}}."})

    # 4. Pixel-coordinate tracing anti-pattern
    if PIXEL_COORD_RE.search(non_comments):
        warnings.append(
            {
                "code": "PIXEL_COORDINATE_TRACING",
                "detail": "Uses bitmap pixel scaling (e.g. [x=.155mm]); fragile under scaling and poor geometric precision.",
            }
        )

    # 5. Relative \input / \includegraphics existence check
    if base_dir is not None:
        for m in INPUT_CMD_RE.finditer(non_comments):
            rel = m.group(1).strip()
            if not rel or rel.startswith("/") or ":" in rel:
                continue
            cand = (base_dir / rel)
            cand_tex = (base_dir / (rel + ".tex")) if not rel.endswith(".tex") else cand
            if not cand.exists() and not cand_tex.exists():
                warnings.append(
                    {
                        "code": "MISSING_INPUT_TARGET",
                        "detail": f"Referenced path '{rel}' does not exist relative to {base_dir}.",
                    }
                )

    return {
        "source": source_name,
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "declared_libs": sorted(declared_libs),
        "char_len": len(tex_text),
    }


def _session_stats_by_hash(project_dir: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    sess_dir = project_dir / "source" / "sessions"
    if not sess_dir.exists():
        return out
    for p in sess_dir.glob("vector_*.jsonl"):
        # Extract 12-char hash prefix in filename e.g. vector_book__<hash>__label.jsonl or similar
        recs: list[dict[str, Any]] = []
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    recs.append(obj)
            except json.JSONDecodeError:
                continue
        usages = [r for r in recs if r.get("t") == "usage"]
        compacts = sum(1 for r in recs if r.get("kind") == "compact")
        pt = sum(int(u.get("prompt_tokens") or 0) for u in usages)
        wall_s = 0.0
        ts_recs = [r for r in recs if isinstance(r.get("ts"), str) and r.get("ts")]
        non_meta_ts = next((r["ts"] for r in ts_recs if r.get("t") != "meta"), None)
        start_s = non_meta_ts or (ts_recs[0]["ts"] if ts_recs else None)
        run_end = next((r for r in recs if r.get("kind") == "run_end"), None)
        end_s = (run_end.get("ts") if run_end else None) or (ts_recs[-1]["ts"] if ts_recs else None)
        if start_s and end_s:
            from datetime import datetime
            t0 = datetime.fromisoformat(start_s).timestamp()
            wall_s = max(0.0, datetime.fromisoformat(end_s).timestamp() - t0)
        # Key by both stem and any hex hash substring >= 12 chars
        info = {"reqs": len(usages), "compactions": compacts, "prompt_tokens": pt, "wall_s": round(wall_s, 2), "file": p.name}
        for hm in re.findall(r"[0-9a-f]{12,64}", p.name):
            out[hm[:12]] = info
    return out


def scan_project(project_dir: Path, strict_monochrome: bool = True) -> dict[str, Any]:
    pi_dir = project_dir / "source" / "progress_items"
    tikz_dir = project_dir / "source" / "tikz"
    chap_dir = project_dir / "work" / "chapters"
    sess_stats = _session_stats_by_hash(project_dir)

    candidates: list[dict[str, Any]] = []
    progress_validations: list[dict[str, Any]] = []

    if pi_dir.exists():
        for p in sorted(pi_dir.rglob("*.json")):
            d = json.loads(p.read_text(encoding="utf-8"))
            img = str(d.get("img") or "")
            h12 = Path(img).stem[:12]
            status = str(d.get("status") or "")
            cls = str(d.get("class") or "")
            label = str(d.get("label") or "")
            reason = str(d.get("class_reason") or "")
            ov = d.get("fig_best_overlap")
            sd = d.get("fig_scale_dev")
            tikz_code = str(d.get("tikz_code") or "")
            s_info = sess_stats.get(h12, {})

            score = 0
            reasons: list[str] = []
            if cls == "vector" and status != "done":
                score += 100
                reasons.append(f"status={status or 'pending'}")
            if ov is not None and float(ov) < 0.20:
                score += 30
                reasons.append(f"low_overlap={float(ov)*100:.2f}%")
            if sd is not None and float(sd) > 0.08:
                score += 20
                reasons.append(f"high_scale_dev={float(sd)*100:.2f}%")
            if s_info.get("reqs", 0) >= 15:
                score += 25
                reasons.append(f"high_rounds={s_info['reqs']}")
            if s_info.get("compactions", 0) > 0:
                score += 20
                reasons.append(f"compactions={s_info['compactions']}")
            if PIXEL_COORD_RE.search(tikz_code):
                score += 15
                reasons.append("pixel_coord_tracing")
            text_blob = f"{label} {reason}".lower()
            if any(kw in text_blob for kw in COMPLEX_3D_KEYWORDS):
                score += 20
                reasons.append("3d_or_domain_geometry")

            val = validate_tikz_source(tikz_code, source_name=p.name, strict_monochrome=strict_monochrome) if tikz_code else None
            if val:
                progress_validations.append(val)

            if cls == "vector" and score > 0:
                candidates.append(
                    {
                        "progress_file": p.name,
                        "hash12": h12,
                        "label": label,
                        "status": status,
                        "priority_score": score,
                        "reasons": reasons,
                        "overlap": ov,
                        "scale_dev": sd,
                        "session_reqs": s_info.get("reqs"),
                        "session_wall_s": s_info.get("wall_s"),
                    }
                )

    candidates.sort(key=lambda x: (-x["priority_score"], x["progress_file"]))

    tikz_files_val: list[dict[str, Any]] = []
    if tikz_dir.exists():
        for tf in sorted(tikz_dir.glob("*.tex")):
            tikz_files_val.append(
                validate_tikz_source(
                    tf.read_text(encoding="utf-8", errors="replace"),
                    source_name=str(tf),
                    base_dir=tf.parent,
                    strict_monochrome=strict_monochrome,
                )
            )

    chapter_files_val: list[dict[str, Any]] = []
    if chap_dir.exists():
        for cf in sorted(chap_dir.glob("*.tex")):
            chapter_files_val.append(
                validate_tikz_source(
                    cf.read_text(encoding="utf-8", errors="replace"),
                    source_name=str(cf),
                    base_dir=cf.parent,
                    strict_monochrome=False,  # chapter prose may use intentional formatting
                )
            )

    return {
        "project_dir": str(project_dir),
        "luadraw_candidates_count": len(candidates),
        "luadraw_candidates": candidates,
        "progress_tikz_checked": len(progress_validations),
        "progress_tikz_warnings": [v for v in progress_validations if v["errors"] or v["warnings"]],
        "tikz_files_checked": len(tikz_files_val),
        "tikz_files_issues": [v for v in tikz_files_val if v["errors"] or v["warnings"]],
        "chapter_files_checked": len(chapter_files_val),
        "chapter_files_issues": [v for v in chapter_files_val if v["errors"] or v["warnings"]],
    }


def _normalize_guard_path(p: Path) -> Path:
    raw = os.path.abspath(str(p))
    try:
        raw = str(Path(raw).resolve())
    except (OSError, RuntimeError) as exc:
        raise PermissionError("Refusing output whose canonical path cannot be resolved") from exc
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
        raw = raw[4:]
    return Path(os.path.normcase(os.path.normpath(raw)))


def _assert_safe_out(p: Path) -> None:
    resolved = _normalize_guard_path(p)
    iso_root = _normalize_guard_path(Path(r"./workspace"))
    analysis_copy_root = _normalize_guard_path(Path(r"./workspace\analysis_copy"))
    in_iso = (iso_root in resolved.parents) and (
        resolved != analysis_copy_root and analysis_copy_root not in resolved.parents
    )
    if not in_iso:
        raise PermissionError(
            f"Refusing to write outside isolation directory {iso_root} (excluding analysis_copy): {resolved}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only FolioTeX TikZ / LuaDraw precheck & candidate scanner")
    parser.add_argument("--project-dir", type=Path, default=None, help="FolioTeX latex_project/<book> directory")
    parser.add_argument("--tex", nargs="*", type=Path, default=[], help="Individual .tex/.tkz files to statically validate")
    parser.add_argument("--allow-color", action="store_true", help="Disable strict monochrome black-line check")
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output file path (safe dirs only)")
    args = parser.parse_args(argv)

    if not args.project_dir and not args.tex:
        parser.error("Provide --project-dir and/or --tex")

    strict_mono = not args.allow_color
    result: dict[str, Any] = {}
    if args.project_dir:
        result["project_scan"] = scan_project(args.project_dir, strict_monochrome=strict_mono)
    if args.tex:
        result["file_checks"] = [
            validate_tikz_source(
                p.read_text(encoding="utf-8", errors="replace"),
                source_name=str(p),
                base_dir=p.parent,
                strict_monochrome=strict_mono,
            )
            for p in args.tex
        ]

    if args.out:
        _assert_safe_out(args.out)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if "project_scan" in result:
            ps = result["project_scan"]
            print(f"=== TikZ Precheck Project Scan: {ps['project_dir']} ===")
            print(
                f"Candidates={ps['luadraw_candidates_count']} | "
                f"ProgressTikZ={ps['progress_tikz_checked']} (issues={len(ps['progress_tikz_warnings'])}) | "
                f"ChapterTeX={ps['chapter_files_checked']} (issues={len(ps['chapter_files_issues'])})"
            )
            for c in ps["luadraw_candidates"]:
                print(
                    f"  [Score {c['priority_score']:3d}] {c['hash12']} ({c['label']}) "
                    f"status={c['status']} reasons={c['reasons']}"
                )
        for fc in result.get("file_checks", []):
            status = "PASS" if fc["ok"] else "FAIL"
            print(f"[{status}] {fc['source']} | errors={len(fc['errors'])} warnings={len(fc['warnings'])}")
            for e in fc["errors"]:
                print(f"  ERROR   {e['code']}: {e['detail']}")
            for w in fc["warnings"]:
                print(f"  WARNING {w['code']}: {w['detail']}")
    # Exit non-zero if explicit --tex files had errors
    if any(not fc["ok"] for fc in result.get("file_checks", [])):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
