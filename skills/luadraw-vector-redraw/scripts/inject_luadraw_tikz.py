#!/usr/bin/env python3
"""Compile a luadraw or pure-TikZ snippet, enforce monochrome black-line-only
rendering by default, verify pure xelatex + pdftoppm, and inject the artifacts
into a FolioTeX level-1 project.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

DEFAULT_TIKZ_LIBS = (
    "arrows.meta,patterns,patterns.meta,plotmarks,bending,"
    "decorations.markings,backgrounds"
)

STANDALONE_HEADER = """\\documentclass[border=6pt]{standalone}
\\usepackage{tikz}
\\usepackage{pgfplots}
\\pgfplotsset{compat=1.18}
\\usepackage{amsmath,amssymb}
\\usepackage{ctex}
"""

# Common TikZ / xcolor / SVG color names (case-insensitive) excluded in strict B&W mode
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

FORBIDDEN_COLOR_RE = re.compile(
    r"\b(" + "|".join(FORBIDDEN_COLOR_NAMES) + r")\b", re.IGNORECASE
)

SHADE_DROP_KEYS = {
    "shading",
    "left color",
    "right color",
    "top color",
    "bottom color",
    "inner color",
    "outer color",
    "middle color",
    "ball color",
    "fill opacity",
    "opacity",
    "draw opacity",
    "text opacity",
}


def run_cmd(cmd: list[str], cwd: Path) -> None:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stdout}"
        )


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth_brace = 0
    depth_bracket = 0
    for ch in text:
        if ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
        if ch == sep and depth_brace == 0 and depth_bracket == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf or parts:
        parts.append("".join(buf))
    return parts


def _is_color_expr(val: str) -> bool:
    v = val.strip().strip("{}").strip()
    if not v:
        return False
    low = v.lower()
    if low in ("black", "white", "none"):
        return False
    if "!" in low or "rgb:" in low or "rgb," in low or "html" in low or "cmyk" in low or "hsb" in low:
        return True
    if FORBIDDEN_COLOR_RE.search(low):
        return True
    return False


def _sanitize_option_list(opt_text: str, was_fill_cmd: bool = False) -> str:
    tokens = _split_top_level(opt_text, ",")
    out: list[str] = []
    has_draw = False

    for raw_tok in tokens:
        tok = raw_tok.strip()
        if not tok:
            continue

        if "=" in tok:
            k_raw, v_raw = tok.split("=", 1)
            key = k_raw.strip()
            key_low = key.lower()
            val = v_raw.strip()
            val_low = val.lower()

            if key_low in SHADE_DROP_KEYS:
                continue

            # Recursively sanitize nested brace option blocks (e.g. mark options={...})
            if val.startswith("{") and val.endswith("}") and (
                "options" in key_low or "style" in key_low
            ):
                inner = _sanitize_option_list(val[1:-1], was_fill_cmd=False)
                out.append(f"{key}={{{inner}}}")
                continue

            if key_low in ("draw", "color", "text"):
                if key_low == "draw":
                    has_draw = True
                if val_low == "none":
                    if was_fill_cmd and key_low == "draw":
                        out.append("draw=black")
                    else:
                        out.append(tok)
                elif val_low == "white":
                    out.append(tok)
                else:
                    out.append(f"{key}=black")
                continue

            if key_low == "pattern color":
                out.append("pattern color=black")
                continue

            if key_low == "fill":
                if val_low in ("white", "black", "none"):
                    out.append(tok)
                else:
                    # Drop colored or gray area fills -> wireframe/black lines only
                    continue
                continue

            # Other key=value pairs: scrub any embedded color tokens if present
            if _is_color_expr(val):
                out.append(f"{key}=black")
            else:
                out.append(tok)
        else:
            low = tok.lower()
            if low in ("black", "white"):
                out.append(tok)
            elif low == "draw":
                has_draw = True
                out.append(tok)
            elif _is_color_expr(tok):
                out.append("black")
            else:
                out.append(tok)

    if was_fill_cmd and not has_draw:
        out.insert(0, "draw=black")
    return ", ".join(out)


def _rewrite_tikz_brackets(code: str) -> str:
    """Rewrite TikZ commands & bracketed options to monochrome black-line-only."""
    # Remove custom \definecolor{...}{...}{...} and \colorlet{...}{...}
    code = re.sub(r"\\definecolor\s*\{[^}]*\}\s*\{[^}]*\}\s*\{[^}]*\}\s*%?\n?", "", code)
    code = re.sub(r"\\colorlet\s*\{[^}]*\}\s*\{[^}]*\}\s*%?\n?", "", code)
    # Strip \textcolor{col}{txt} -> txt and \color{col}
    code = re.sub(r"\\textcolor\s*\{[^}]*\}\s*\{([^}]*)\}", r"\1", code)
    code = re.sub(r"\\color\s*\{[^}]*\}", "", code)

    cmd_re = re.compile(
        r"(\\(?:filldraw|shadedraw|fill|shade|draw|path|node|begin\{scope\}|begin\{tikzpicture\}))\s*\["
    )
    out: list[str] = []
    pos = 0
    n = len(code)

    while pos < n:
        m = cmd_re.search(code, pos)
        if not m:
            out.append(code[pos:])
            break

        out.append(code[pos : m.start()])
        cmd = m.group(1)
        was_fill = cmd in ("\\fill", "\\filldraw", "\\shade", "\\shadedraw")
        new_cmd = "\\draw" if was_fill else cmd

        # Find matching closing ']' respecting nested braces and brackets
        i = m.end()
        depth_br = 1
        depth_curly = 0
        while i < n and depth_br > 0:
            ch = code[i]
            if ch == "{":
                depth_curly += 1
            elif ch == "}":
                depth_curly = max(0, depth_curly - 1)
            elif depth_curly == 0:
                if ch == "[":
                    depth_br += 1
                elif ch == "]":
                    depth_br -= 1
            i += 1

        opt_inner = code[m.end() : i - 1]
        sanitized_opt = _sanitize_option_list(opt_inner, was_fill_cmd=was_fill)
        out.append(f"{new_cmd}[{sanitized_opt}]")
        pos = i

    result = "".join(out)
    # Also convert bare \fill / \shade without [...] to \draw
    result = re.sub(r"\\(?:filldraw|shadedraw|fill|shade)(?=\s*[\(\{])", r"\\draw", result)
    return result


def enforce_black_lines_only(raw_tikz: str) -> str:
    """Convert colored/shaded TikZ/luadraw output into pure black-line monochrome
    and assert zero stray color or gray tokens remain.
    """
    cleaned = _rewrite_tikz_brackets(raw_tikz)

    # Strip TeX comments before validating colors
    non_comment_lines = [
        re.sub(r"(?<!\\)%.*$", "", ln) for ln in cleaned.splitlines()
    ]
    check_text = "\n".join(non_comment_lines)

    leftover_names = sorted(set(FORBIDDEN_COLOR_RE.findall(check_text)))
    leftover_models = re.findall(r"\b(?:rgb|HTML|cmyk|hsb)\s*[:,]", check_text, re.IGNORECASE)
    leftover_bang = re.findall(r"\b(?:black|white)\s*!\s*\d+", check_text, re.IGNORECASE)
    if leftover_names or leftover_models or leftover_bang:
        raise ValueError(
            "Monochrome black-line check failed; remaining color/gray tokens: "
            f"names={leftover_names}, models={leftover_models}, tints={leftover_bang}"
        )
    return cleaned


def export_tkz_from_luadraw(luadraw_tex: Path, tmp_dir: Path) -> str:
    src = luadraw_tex.read_text(encoding="utf-8")
    m = re.search(r"\\begin\{luadraw\}\{([^}]*)\}", src)
    if not m:
        raise ValueError(f"No \\begin{{luadraw}}{{...}} found in {luadraw_tex}")
    opts = m.group(1)
    name_m = re.search(r"name\s*=\s*([^,\s}]+)", opts)
    if not name_m:
        raise ValueError(f"luadraw block must specify name=<stem>: {opts}")
    if "bbox=false" not in src.replace(" ", ""):
        raise ValueError(
            "luadraw graph/graph3d constructor must specify bbox=false for standalone safety"
        )
    stem = name_m.group(1)

    driver = tmp_dir / luadraw_tex.name
    driver.write_text(src, encoding="utf-8")
    run_cmd(["lualatex", "-interaction=nonstopmode", driver.name], tmp_dir)

    tkz_path = tmp_dir / "_luadraw" / f"{stem}.tkz"
    if not tkz_path.exists():
        raise FileNotFoundError(f"Expected exported .tkz not found: {tkz_path}")
    tkz = tkz_path.read_text(encoding="utf-8").strip()
    if "\\luadrawLiteral" in tkz:
        raise ValueError("Exported .tkz contains \\luadrawLiteral; avoid pdfliteral APIs")
    return tkz


def split_tikz_code(raw_code: str, libs: str) -> tuple[str, str]:
    """Return (preamble_lines, body) suitable for FolioTeX tikz_code."""
    text = raw_code.strip()
    if "\\begin{document}" in text and "\\end{document}" in text:
        pre, rest = text.split("\\begin{document}", 1)
        body = rest.split("\\end{document}", 1)[0].strip()
        extra_pre = []
        for line in pre.splitlines():
            s = line.strip()
            if (
                s.startswith("\\usetikzlibrary")
                or s.startswith("\\usepackage{tikz-3dplot}")
                or s.startswith("\\tdplotsetmaincoords")
                or s.startswith("\\pgfplotsset")
            ):
                extra_pre.append(s)
        preamble = "\n".join(extra_pre)
    else:
        lines = text.splitlines()
        extra_pre = []
        body_lines = []
        for line in lines:
            s = line.strip()
            if (
                s.startswith("\\usetikzlibrary")
                or s.startswith("\\usepackage{")
                or s.startswith("\\tdplotsetmaincoords")
            ):
                extra_pre.append(s)
            else:
                body_lines.append(line)
        preamble = "\n".join(extra_pre)
        body = "\n".join(body_lines).strip()

    if libs and "\\usetikzlibrary" not in preamble:
        lib_line = f"\\usetikzlibrary{{{libs}}}"
        preamble = f"{lib_line}\n{preamble}".strip()
    return preamble, body


def sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", label.strip())
    return cleaned.strip("_") or "figure"


def find_progress_json(project_dir: Path, hash_query: str) -> Path:
    pi_root = project_dir / "source" / "progress_items"
    matches: list[Path] = []
    for p in pi_root.rglob("*.json"):
        data = json.loads(p.read_text(encoding="utf-8"))
        img = data.get("img", "")
        if hash_query in img or hash_query in p.name:
            matches.append(p)
    if len(matches) != 1:
        raise FileNotFoundError(
            f"Expected 1 progress_item matching '{hash_query}', found {len(matches)}: {matches}"
        )
    return matches[0]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compile, enforce monochrome black-line TikZ, & inject into FolioTeX"
    )
    parser.add_argument("--project-dir", required=True, type=Path)
    parser.add_argument("--hash", required=True, help="Full or prefix SHA256 of target image")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--luadraw-tex", type=Path, help="lualatex .tex using luadraw")
    group.add_argument("--tikz-file", type=Path, help="Pure TikZ snippet or standalone .tex")
    parser.add_argument("--libs", default=DEFAULT_TIKZ_LIBS, help="TikZ libraries to ensure")
    parser.add_argument("--dpi", type=int, default=220)
    parser.add_argument(
        "--allow-color",
        action="store_true",
        help="Disable strict monochrome black-line-only enforcement",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compile & rasterize without modifying project",
    )
    args = parser.parse_args()

    json_path = find_progress_json(args.project_dir, args.hash)
    item = json.loads(json_path.read_text(encoding="utf-8"))
    img_rel = item["img"]
    img_hash = Path(img_rel).stem
    book_name = Path(item["md"]).stem
    stem = f"{book_name}__{img_hash}__{sanitize_label(item.get('label', 'figure'))}"

    with tempfile.TemporaryDirectory(prefix="luadraw_inj_") as tmp:
        tmp_dir = Path(tmp)
        if args.luadraw_tex:
            raw_tikz = export_tkz_from_luadraw(args.luadraw_tex, tmp_dir)
        else:
            raw_tikz = args.tikz_file.read_text(encoding="utf-8")

        if not args.allow_color:
            raw_tikz = enforce_black_lines_only(raw_tikz)

        preamble, body = split_tikz_code(raw_tikz, args.libs)
        tikz_code = f"{preamble}\n{body}".strip() if preamble else body

        standalone_tex = (
            STANDALONE_HEADER
            + (f"{preamble}\n" if preamble else "")
            + "\\begin{document}\n"
            + body
            + "\n\\end{document}\n"
        )

        verify_dir = tmp_dir / "verify_xelatex"
        verify_dir.mkdir(parents=True, exist_ok=True)
        tex_file = verify_dir / f"{stem}.tex"
        tex_file.write_text(standalone_tex, encoding="utf-8")

        run_cmd(["xelatex", "-interaction=nonstopmode", tex_file.name], verify_dir)
        pdf_file = verify_dir / f"{stem}.pdf"
        if not pdf_file.exists():
            raise FileNotFoundError(f"xelatex produced no PDF: {pdf_file}")

        png_prefix = verify_dir / stem
        run_cmd(
            ["pdftoppm", "-png", "-r", str(args.dpi), "-singlefile", pdf_file.name, png_prefix.name],
            verify_dir,
        )
        png_file = verify_dir / f"{stem}.png"
        if not png_file.exists():
            raise FileNotFoundError(f"pdftoppm produced no PNG: {png_file}")

        mode_tag = "COLOR" if args.allow_color else "MONOCHROME-BLACK-LINES"
        if args.dry_run:
            print(
                f"[DRY-RUN OK | {mode_tag}] stem={stem} "
                f"pdf={pdf_file.stat().st_size}B png={png_file.stat().st_size}B"
            )
            return

        tikz_dir = args.project_dir / "source" / "tikz"
        fig_dir = args.project_dir / "source" / "figures"
        tikz_dir.mkdir(parents=True, exist_ok=True)
        fig_dir.mkdir(parents=True, exist_ok=True)

        dest_tex = tikz_dir / f"{stem}.tex"
        dest_pdf = fig_dir / f"{stem}.pdf"
        dest_png = fig_dir / f"{stem}.png"
        dest_tex.write_text(standalone_tex, encoding="utf-8")
        shutil.copy2(pdf_file, dest_pdf)
        shutil.copy2(png_file, dest_png)

        item["status"] = "done"
        item["tikz_code"] = tikz_code
        item["figure_pdf"] = f"figures/{stem}.pdf"
        item["figure_png"] = f"figures/{stem}.png"
        item["fig_accept_as_is"] = True
        item["fig_accept_note"] = "luadraw/TikZ verified monochrome redraw"
        for stale_key in ("original_kept", "error", "fallback_reason"):
            item.pop(stale_key, None)

        tmp_json = json_path.with_suffix(".json.tmp")
        tmp_json.write_text(json.dumps(item, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_json, json_path)

        print(f"[INJECTED | {mode_tag}] {json_path.name}")
        print(f"  tex: {dest_tex}")
        print(f"  pdf: {dest_pdf}")
        print(f"  png: {dest_png}")


if __name__ == "__main__":
    main()
