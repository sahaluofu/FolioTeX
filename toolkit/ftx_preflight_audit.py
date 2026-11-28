#!/usr/bin/env python3
"""Read-only pre-flight and post-startup configuration/environment auditor for FolioTeX.

Zero external dependencies (pure Python 3 stdlib). Masks all secrets in every
report and refuses to write outside `逆向优化\\` or into its read-only `analysis_copy\\`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


SECRET_KEY_NAMES = {"api_key", "token", "secret", "password"}
SENSITIVE_STR_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]+)\b", re.IGNORECASE)


def mask_secret(val: str) -> str:
    s = str(val).strip()
    if not s:
        return ""
    if s.startswith("YOUR-") or s.startswith("sk-YOUR-"):
        return s
    if len(s) <= 4:
        return "****"
    if len(s) <= 6:
        return f"{s[:2]}****"
    if len(s) <= 12:
        return f"{s[:4]}****"
    return f"{s[:7]}****{s[-4:]}"


def sanitize_obj(obj: Any, key_hint: str = "") -> Any:
    if isinstance(obj, dict):
        return {k: sanitize_obj(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_obj(v, key_hint) for v in obj]
    if isinstance(obj, str):
        if key_hint.lower() in SECRET_KEY_NAMES:
            return mask_secret(obj)
        return SENSITIVE_STR_RE.sub(lambda m: mask_secret(m.group(1)), obj)
    return obj


# ---------------------------------------------------------------------------
# Lightweight indentation-aware YAML subset parser (stdlib only)
# ---------------------------------------------------------------------------

def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or line[i - 1].isspace():
                return line[:i].rstrip()
    return line.rstrip()


def _split_top_level_commas(s: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in s:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
                buf.append(ch)
            elif ch in "]}":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        else:
            buf.append(ch)
    if buf or parts:
        parts.append("".join(buf))
    return parts


def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if s in ("null", "Null", "NULL", "~", ""):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_top_level_commas(inner) if part.strip()]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for part in _split_top_level_commas(inner):
            if ":" in part:
                k, v = part.split(":", 1)
                out[k.strip().strip('"').strip("'")] = _parse_scalar(v)
        return out
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", s):
        return float(s)
    return s


_LIST_KV_RE = re.compile(r'^([A-Za-z0-9_.-]+|"[^"]+"|\'[^\']+\')\s*:(?:\s+(.*)|$)')


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse FolioTeX-style YAML (mappings, scalars, inline lists/maps, block lists & list-of-dicts)."""
    tokens: list[tuple[int, str]] = []
    for raw in text.splitlines():
        cleaned = _strip_yaml_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.strip()))

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(tokens):
            return {}, idx
        indent0, line0 = tokens[idx]
        if line0.startswith("- ") or line0 == "-":
            arr: list[Any] = []
            while idx < len(tokens):
                ind, ln = tokens[idx]
                if ind != indent0 or not (ln.startswith("- ") or ln == "-"):
                    break
                rest = ln[2:].strip() if ln.startswith("- ") else ""
                idx += 1
                if not rest:
                    if idx < len(tokens) and tokens[idx][0] > indent0:
                        child, idx = parse_block(idx, tokens[idx][0])
                        arr.append(child)
                    else:
                        arr.append(None)
                    continue
                kv_m = _LIST_KV_RE.match(rest)
                if kv_m:
                    k = kv_m.group(1).strip().strip('"').strip("'")
                    v_part = (kv_m.group(2) or "").strip()
                    item_dict: dict[str, Any] = {}
                    if v_part == "":
                        if idx < len(tokens) and tokens[idx][0] > indent0:
                            child, idx = parse_block(idx, tokens[idx][0])
                            item_dict[k] = child
                        else:
                            item_dict[k] = None
                    else:
                        item_dict[k] = _parse_scalar(v_part)
                    if idx < len(tokens) and tokens[idx][0] > indent0:
                        cont, idx = parse_block(idx, tokens[idx][0])
                        if isinstance(cont, dict):
                            item_dict.update(cont)
                    arr.append(item_dict)
                else:
                    arr.append(_parse_scalar(rest))
            return arr, idx

        mapping: dict[str, Any] = {}
        while idx < len(tokens):
            ind, ln = tokens[idx]
            if ind < min_indent:
                break
            if ind > indent0:
                # Unexpected extra indent; stop so caller handles
                break
            if ln.startswith("- ") or ln == "-":
                break
            if ":" not in ln:
                idx += 1
                continue
            k_raw, v_raw = ln.split(":", 1)
            key = k_raw.strip().strip('"').strip("'")
            v_str = v_raw.strip()
            idx += 1
            if v_str == "":
                if idx < len(tokens) and (
                    tokens[idx][0] > ind
                    or (tokens[idx][0] == ind and (tokens[idx][1].startswith("- ") or tokens[idx][1] == "-"))
                ):
                    child, idx = parse_block(idx, tokens[idx][0])
                    mapping[key] = child
                else:
                    mapping[key] = None
            else:
                mapping[key] = _parse_scalar(v_str)
        return mapping, idx

    root, _ = parse_block(0, 0)
    return root if isinstance(root, dict) else {}


# ---------------------------------------------------------------------------
# Model inheritance resolution (mirrors go/internal/config/merge.go + resolve.go)
# ---------------------------------------------------------------------------

def _deep_merge_present(
    base: dict[str, Any], ov: dict[str, Any], cleared: set[str] | None = None
) -> tuple[dict[str, Any], set[str]]:
    out = dict(base)
    clr = set(cleared or set())
    for k, v in ov.items():
        if v is None:
            out.pop(k, None)
            clr.add(k)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            sub_merged, _ = _deep_merge_present(out[k], v)
            out[k] = sub_merged
            clr.discard(k)
        else:
            out[k] = v
            clr.discard(k)
    return out, clr


def resolve_models(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    models = cfg.get("models") or {}
    if not isinstance(models, dict):
        return {}
    memo: dict[str, tuple[dict[str, Any], set[str]]] = {}

    def resolve_extends(name: str, stack: list[str]) -> tuple[dict[str, Any], set[str]]:
        if name in memo:
            m_cached, c_cached = memo[name]
            return dict(m_cached), set(c_cached)
        if name in stack:
            raise ValueError(f"Cyclic extends chain: {' -> '.join(stack + [name])}")
        entry = models.get(name)
        if not isinstance(entry, dict):
            return {}, set()
        ext = entry.get("extends")
        merged: dict[str, Any] = {}
        cleared: set[str] = set()
        if isinstance(ext, str) and ext:
            p_m, p_c = resolve_extends(ext, stack + [name])
            merged, cleared = _deep_merge_present(merged, p_m, cleared | p_c)
        elif isinstance(ext, list):
            for parent in ext:
                if isinstance(parent, str) and parent:
                    p_m, p_c = resolve_extends(parent, stack + [name])
                    merged, cleared = _deep_merge_present(merged, p_m, cleared | p_c)
        own = {k: v for k, v in entry.items() if k != "extends"}
        merged, cleared = _deep_merge_present(merged, own, cleared)
        memo[name] = (merged, cleared)
        return dict(merged), set(cleared)

    text_base, _ = resolve_extends("text", []) if "text" in models else ({}, set())
    resolved: dict[str, dict[str, Any]] = {}
    for name in models:
        m, cleared = resolve_extends(name, [])
        if name != "text":
            for k, tv in text_base.items():
                if k in cleared:
                    continue
                cur = m.get(k)
                if cur in (None, "", 0, False) and k not in ("stream",):
                    m[k] = tv
                elif k == "stream" and k not in m:
                    m[k] = tv
        resolved[name] = m
    return resolved


# ---------------------------------------------------------------------------
# Audit Checks
# ---------------------------------------------------------------------------

def output_budget_threshold(limit: int, max_out: int) -> int | None:
    if limit <= 0 or max_out <= 0:
        return None
    margin = max(limit // 50, 1024)
    return limit - margin - max_out


def check_ntfs_links_in_temp() -> dict[str, Any]:
    res: dict[str, Any] = {"symlink_ok": False, "junction_ok": False, "details": []}
    temp_root = Path(r"./workspace\.verification_runtime\tmp")
    _assert_safe_out_path(temp_root / "probe")
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dv_link_probe_", dir=temp_root) as tmp:
        root = Path(tmp)
        target_dir = root / "target_dir"
        target_dir.mkdir()
        (target_dir / "probe.txt").write_text("ok", encoding="utf-8")

        sym_path = root / "sym_dir"
        try:
            os.symlink(str(target_dir), str(sym_path), target_is_directory=True)
            res["symlink_ok"] = (sym_path / "probe.txt").exists()
        except OSError as e:
            res["details"].append(f"os.symlink failed (Developer Mode likely off): {e}")

        if os.name == "nt":
            junc_path = root / "junc_dir"
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_path), str(target_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            res["junction_ok"] = proc.returncode == 0 and (junc_path / "probe.txt").exists()
            if not res["junction_ok"]:
                res["details"].append(f"mklink /J failed: {proc.stdout.strip()}")
        else:
            res["junction_ok"] = res["symlink_ok"]
    return res


def probe_toolchain(cfg: dict[str, Any]) -> dict[str, Any]:
    tools_cfg = cfg.get("tools") or {}
    py_interp = ((tools_cfg.get("python") or {}).get("interpreter") or "").strip()
    cmds = {
        "xelatex": shutil.which("xelatex"),
        "lualatex": shutil.which("lualatex"),
        "pdftoppm": shutil.which("pdftoppm"),
        "mutool": shutil.which("mutool"),
        "dvisvgm": shutil.which("dvisvgm"),
        "mmdc": shutil.which("mmdc"),
        "bash": shutil.which("bash"),
        "bwrap": shutil.which("bwrap"),
        "python": py_interp if (py_interp and Path(py_interp).exists()) else shutil.which("python"),
    }
    return {k: (str(v) if v else None) for k, v in cmds.items()}


def check_log_startup(log_path: Path) -> dict[str, Any]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    has_pdfview = any("[pdfview] 原书 PDF 视图就绪" in ln for ln in lines)
    has_docindex = any("[docindex] 原始文档索引就绪" in ln for ln in lines)
    has_preview = any("[preview]" in ln and "8848" in ln for ln in lines)
    gate_no_source = sum(1 for ln in lines if "没有 source 挂载点" in ln)
    bwrap_warns = sum(1 for ln in lines if "bwrap 未安装" in ln)
    h2_proto_err = sum(1 for ln in lines if "PROTOCOL_ERROR" in ln)
    api_retries = sum(1 for ln in lines if "[APIRetry]" in ln)

    probe_shas: dict[str, set[str]] = {}
    probe_re = re.compile(r'\[cache-probe\].*?head_sha=([0-9a-f]+)\s+head="(.*?)"\s+tools=')
    for ln in lines:
        m = probe_re.search(ln)
        if m:
            sha, head = m.group(1), m.group(2)
            # Group by message prompt snippet after max_tokens if present
            idx = head.find('\\"messages\\":')
            key = head[idx : idx + 70] if idx >= 0 else head[:70]
            probe_shas.setdefault(key, set()).add(sha)

    churn_groups = {k: sorted(v) for k, v in probe_shas.items() if len(v) > 1}
    return {
        "log_file": str(log_path),
        "has_pdfview_ready": has_pdfview,
        "has_docindex_ready": has_docindex,
        "has_preview": has_preview,
        "gate_missing_source_count": gate_no_source,
        "bwrap_warning_count": bwrap_warns,
        "http2_protocol_error_count": h2_proto_err,
        "api_retry_count": api_retries,
        "cache_probe_groups": len(probe_shas),
        "cache_probe_churn_groups": len(churn_groups),
    }


def run_audit(
    config_path: Path,
    workspace_root: Path | None = None,
    check_log: Path | None = None,
) -> dict[str, Any]:
    raw_text = config_path.read_text(encoding="utf-8")
    cfg = parse_simple_yaml(raw_text)
    resolved = resolve_models(cfg)
    latex = cfg.get("latex") or {}
    sessions = latex.get("sessions") or {}
    fig_chk = latex.get("figure_check") or {}

    findings: list[dict[str, Any]] = []

    def add_finding(sev: str, code: str, title: str, detail: str, rec: str) -> None:
        findings.append(
            {
                "severity": sev,
                "code": code,
                "title": title,
                "detail": detail,
                "recommendation": rec,
            }
        )

    # 1. Config version
    cv = cfg.get("config_version")
    if cv != 25:
        add_finding("WARN", "CFG_VERSION", f"config_version={cv} != 25", "Upstream dev uses CurrentConfigVersion=25.", "Upgrade config_version to 25.")

    # 2. Concurrency contention check
    base_conc = int(latex.get("concurrency") or 3)
    conv_conc = int(latex.get("convert_concurrency") or 0) or base_conc
    chk_conc = int(latex.get("checker_concurrency") or 0) or base_conc
    conv_model_key = str(latex.get("convert_model") or "convert")
    chk_model_key = str(latex.get("checker_model") or "checker")
    conv_m = resolved.get(conv_model_key, resolved.get("text", {}))
    chk_m = resolved.get(chk_model_key, resolved.get("text", {}))
    conv_wire = str(conv_m.get("model") or "")
    chk_wire = str(chk_m.get("model") or "")
    conv_cap = int(conv_m.get("max_concurrency") or 0)
    chk_cap = int(chk_m.get("max_concurrency") or 0)

    if conv_wire and conv_wire == chk_wire and conv_cap > 0 and (conv_conc + chk_conc) > conv_cap:
        add_finding(
            "HIGH",
            "MODEL_SLOT_CONTENTION",
            f"convert({conv_conc}) + checker({chk_conc}) = {conv_conc + chk_conc} > {conv_wire} max_concurrency({conv_cap})",
            "In Go Session.Run(), acquireModelSlot holds the wire-model semaphore across local xelatex compiles, starving checker sessions.",
            f"Set latex.convert_concurrency: 3 and latex.checker_concurrency: 2 (sum <= {conv_cap}), or raise models.*.max_concurrency if gateway RPM allows.",
        )

    # 3. KV cache outputBudget() churn + injectRequestBody trigger check
    role_map = {
        "drawing": str(latex.get("drawing_model") or "drawing"),
        "style": str(latex.get("style_model") or "style"),
        "chapter": str(latex.get("chapter_model") or "chapter"),
        "convert": conv_model_key,
        "checker": chk_model_key,
    }
    kv_analysis: dict[str, Any] = {}
    for role, mkey in role_map.items():
        scfg = sessions.get(role) or {}
        mcfg = resolved.get(mkey, resolved.get("text", {}))
        s_limit = int(scfg.get("context_limit") or 0)
        m_limit = int(mcfg.get("context_limit") or 0)
        eff_limit = min([x for x in (s_limit, m_limit) if x > 0], default=0)
        s_max_tok = int(scfg.get("max_tokens") or 0)
        m_max_tok = int(mcfg.get("max_tokens") or 0)
        eff_max_tok = min([x for x in (s_max_tok, m_max_tok) if x > 0], default=0)
        thresh = output_budget_threshold(eff_limit, eff_max_tok) if (eff_limit and eff_max_tok) else None
        triggers = [
            k for k in ("reasoning_effort", "thinking", "request_body", "tool_stream")
            if mcfg.get(k) not in (None, "", False, {})
        ]
        kv_analysis[role] = {
            "effective_context_limit": eff_limit,
            "effective_max_tokens": eff_max_tok,
            "output_budget_churn_threshold": thresh,
            "inject_request_body_triggers": triggers,
        }
        if role == "drawing" and eff_limit > 0 and thresh is not None and thresh < 100000:
            add_finding(
                "HIGH",
                "KV_CACHE_OUTPUT_BUDGET_CHURN",
                f"drawing outputBudget() mutates max_tokens above {thresh:,} prompt tokens",
                f"With drawing.context_limit={eff_limit} and max_tokens={eff_max_tok}, plus injectRequestBody triggers={triggers}, Go json.Marshal(map) puts max_tokens at byte 1 and breaks prefix KV cache once prompt > {thresh:,}.",
                "Set latex.sessions.drawing.context_limit: 256000 and latex.sessions.drawing.max_tokens: 16384 (threshold -> 234,496), and use ftx_cache_stabilizer_proxy.py or patch 0001.",
            )
        elif triggers:
            add_finding(
                "INFO",
                "INJECT_REQUEST_BODY_ACTIVE",
                f"{role} enters injectRequestBody() due to {triggers}",
                "Go map[string]any marshaling sorts keys alphabetically, putting max_tokens before messages/model.",
                "Run ftx_cache_stabilizer_proxy.py or apply patch 0001-session-ordered-json-kv-cache.patch.",
            )

    # 4. Figure check & plateau
    min_ov = float(fig_chk.get("min_overlap") or 0.17)
    p_rounds = int(fig_chk.get("plateau_rounds") or 0)
    if min_ov < 0.12:
        add_finding("WARN", "LOW_MIN_OVERLAP", f"min_overlap={min_ov} < 0.12", "Early broken drafts often reach 7%-10.7%.", "Keep min_overlap >= 0.17 and rely on plateau_rounds=10.")
    if p_rounds <= 0:
        add_finding("INFO", "PLATEAU_DISABLED", "plateau_rounds=0", "Complex 3D figures may exhaust 128 tool rounds.", "Set plateau_rounds: 10 with -plateau build.")

    # 5. Windows bwrap & NO_PROXY & fonts
    bash_sandbox = bool(((cfg.get("tools") or {}).get("bash") or {}).get("sandbox", True))
    toolchain = probe_toolchain(cfg)
    if os.name == "nt" and bash_sandbox and not toolchain.get("bwrap"):
        add_finding(
            "MEDIUM",
            "WINDOWS_BWRAP_NOOP",
            "tools.bash.sandbox=true on Windows without bwrap",
            "bwrap is Linux-only; every session bash call falls back to plain shell and emits warning noise (40-46x/run).",
            "Set tools.bash.sandbox: false in Windows config to eliminate warning noise.",
        )

    http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    missing_np = [d for d in (".openxlab.org.cn", ".mineru.net") if d not in no_proxy]
    if http_proxy and missing_np:
        add_finding(
            "HIGH",
            "NO_PROXY_MISSING_MINERU",
            f"HTTP(S)_PROXY is set ({http_proxy}) but NO_PROXY misses {missing_np}",
            "MinerU CDN downloads frequently hit TLS EOF through local proxies.",
            'Export NO_PROXY="localhost,127.0.0.1,::1,.openxlab.org.cn,.mineru.net" before running foliotex.',
        )

    # Fonts directory check (read-only)
    ws = workspace_root or config_path.parent
    fonts_rel = str((cfg.get("paths") or {}).get("fonts") or "./fonts")
    fonts_dir = (ws / fonts_rel).resolve() if not Path(fonts_rel).is_absolute() else Path(fonts_rel)
    font_files = [p.name for p in fonts_dir.iterdir() if p.is_file() and p.suffix.lower() in (".ttf", ".otf", ".ttc")] if fonts_dir.exists() else []
    if not font_files:
        add_finding(
            "INFO",
            "FONTS_DIR_EMPTY",
            f"No custom .ttf/.otf/.ttc fonts in {fonts_dir}",
            "Relies on system/MiKTeX fonts (SimSun/SimHei/Fandol).",
            "Acceptable if MiKTeX CJK fonts exist; place custom publisher fonts here if style session requests them.",
        )

    # Missing external tools
    for req_tool in ("xelatex", "pdftoppm", "bash"):
        if not toolchain.get(req_tool):
            add_finding("HIGH", f"MISSING_{req_tool.upper()}", f"{req_tool} not found on PATH", "Required for FolioTeX level-1 pipeline.", f"Install {req_tool} and add to PATH.")
    for opt_tool in ("lualatex", "mutool", "dvisvgm", "mmdc"):
        if not toolchain.get(opt_tool):
            add_finding("INFO", f"OPTIONAL_MISSING_{opt_tool.upper()}", f"Optional tool {opt_tool} not on PATH", "Used for luadraw / fast PDF split / SVG / Mermaid.", f"Install {opt_tool} if needed.")

    ntfs_probe = check_ntfs_links_in_temp()
    if os.name == "nt" and not ntfs_probe["symlink_ok"]:
        add_finding(
            "INFO",
            "WINDOWS_SYMLINK_REQUIRES_WINLINK",
            "os.symlink() requires elevation/Developer Mode; mklink /J works=" + str(ntfs_probe["junction_ok"]),
            "Upstream 4ccb198 fails without -winlink junction fallback.",
            "Keep foliotex.exe built with -winlink (or patch 0002).",
        )

    log_report = check_log_startup(check_log) if check_log else None
    if log_report and (not log_report["has_pdfview_ready"] or not log_report["has_docindex_ready"]):
        add_finding(
            "HIGH",
            "LOG_MISSING_SOURCE_MOUNT",
            "Log lacks [pdfview] or [docindex] startup readiness",
            f"gate_missing_source={log_report['gate_missing_source_count']}, pdfview={log_report['has_pdfview_ready']}, docindex={log_report['has_docindex_ready']}.",
            "Ensure foliotex.exe includes -srcfix (RunBook passes sourceDir, not empty opts.SourceDir).",
        )

    return sanitize_obj(
        {
            "config_path": str(config_path),
            "config_version": cv,
            "workspace_root": str(ws),
            "masked_secrets": {
                "mineru_token": (cfg.get("mineru") or {}).get("token", ""),
                "models_text_api_key": (resolved.get("text") or {}).get("api_key", ""),
            },
            "concurrency": {
                "latex_concurrency": base_conc,
                "convert_concurrency": conv_conc,
                "checker_concurrency": chk_conc,
                "convert_wire_model": conv_wire,
                "checker_wire_model": chk_wire,
                "wire_max_concurrency": conv_cap,
            },
            "kv_cache_analysis": kv_analysis,
            "toolchain": toolchain,
            "ntfs_link_probe": ntfs_probe,
            "fonts_dir": str(fonts_dir),
            "custom_fonts_count": len(font_files),
            "env_proxy": {"http_or_https_proxy": http_proxy, "no_proxy": no_proxy},
            "log_check": log_report,
            "findings": findings,
        }
    )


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


def _assert_safe_out_path(out_path: Path) -> None:
    resolved_out = _normalize_guard_path(out_path)
    iso_root = _normalize_guard_path(Path(r"./workspace"))
    analysis_copy_root = _normalize_guard_path(Path(r"./workspace\analysis_copy"))
    in_iso = (iso_root in resolved_out.parents) and (
        resolved_out != analysis_copy_root and analysis_copy_root not in resolved_out.parents
    )
    if not in_iso:
        raise PermissionError(
            f"Refusing to write outside isolation directory {iso_root} (excluding analysis_copy): {resolved_out}"
        )


def emit_safe_optimized_yaml(src_config: Path, out_yaml: Path) -> None:
    """Emit masked optimized YAML only below 逆向优化, never below analysis_copy."""
    _assert_safe_out_path(out_yaml)
    lines = src_config.read_text(encoding="utf-8").splitlines()
    out_lines: list[str] = []
    section_stack: list[tuple[int, str]] = []
    for ln in lines:
        cleaned = _strip_yaml_comment(ln)
        stripped = cleaned.strip()
        indent_count = len(ln) - len(ln.lstrip(" "))
        indent_str = ln[:indent_count]

        path: list[str] = []
        val_str = ""
        key = ""
        if stripped and not stripped.startswith("- ") and stripped != "-" and ":" in stripped:
            while section_stack and section_stack[-1][0] >= indent_count:
                section_stack.pop()
            k_raw, v_raw = stripped.split(":", 1)
            key = k_raw.strip().strip('"').strip("'")
            val_str = v_raw.strip()
            path = [k for _, k in section_stack] + [key]
            if val_str == "":
                section_stack.append((indent_count, key))
        elif stripped.startswith("- ") or stripped == "-":
            while section_stack and section_stack[-1][0] > indent_count:
                section_stack.pop()

        # Mask secrets
        key_low = key.lower()
        if path and key_low == "token":
            ln = f'{indent_str}{key}: "YOUR-MINERU-TOKEN-HERE"'
        elif path and key_low == "api_key":
            ln = f'{indent_str}{key}: "sk-YOUR-API-KEY-HERE"'
        elif path and key_low in ("secret", "password"):
            ln = f'{indent_str}{key}: "YOUR-{key.upper()}-HERE"'
        # Apply optimizations dynamically across 2-space / 4-space YAML indentations
        elif path == ["latex", "convert_concurrency"]:
            ln = f"{indent_str}convert_concurrency: 3         # [optimized] decouple from checker on max_concurrency=5"
        elif path == ["latex", "checker_concurrency"]:
            ln = f"{indent_str}checker_concurrency: 2         # [optimized] 3 + 2 == 5"
        elif path == ["latex", "sessions", "drawing", "context_limit"]:
            ln = f"{indent_str}context_limit: 256000      # [optimized] prevent outputBudget jitter & premature compact"
        elif path == ["latex", "sessions", "drawing", "max_tokens"]:
            ln = f"{indent_str}max_tokens: 16384          # [optimized] 234K+ safe headroom before outputBudget clamps"
        elif path == ["tools", "bash", "sandbox"] and val_str.lower() == "true":
            ln = f"{indent_str}sandbox: false               # [optimized] Windows lacks Linux bwrap; silence 40+ warnings"

        # Scrub any sk-... tokens across all lines (request_body, comments, inline maps, etc.)
        ln = SENSITIVE_STR_RE.sub(lambda m: mask_secret(m.group(1)), ln)
        out_lines.append(ln)

    out_yaml.parent.mkdir(parents=True, exist_ok=True)
    out_yaml.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FolioTeX read-only pre-flight & config auditor")
    parser.add_argument("--config", required=True, type=Path, help="Path to config.yaml to audit")
    parser.add_argument("--workspace", type=Path, default=None, help="Workspace root for relative paths (default: config parent)")
    parser.add_argument("--check-log", type=Path, default=None, help="Optional latex_*.log to audit startup mounts & cache-probe")
    parser.add_argument("--emit-optimized", type=Path, default=None, help="Write masked optimized YAML to an isolated output path")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    report = run_audit(args.config, workspace_root=args.workspace, check_log=args.check_log)
    if args.emit_optimized:
        emit_safe_optimized_yaml(args.config, args.emit_optimized)
        report["emitted_optimized_yaml"] = str(args.emit_optimized)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"=== FolioTeX Pre-Flight Audit: {report['config_path']} ===")
        print(f"config_version: {report['config_version']} | mineru.token: {report['masked_secrets']['mineru_token']} | text.api_key: {report['masked_secrets']['models_text_api_key']}")
        c = report["concurrency"]
        print(f"Concurrency: convert={c['convert_concurrency']} + checker={c['checker_concurrency']} on wire={c['convert_wire_model']} (max_concurrency={c['wire_max_concurrency']})")
        for role, kv in report["kv_cache_analysis"].items():
            print(f"  KV[{role}]: limit={kv['effective_context_limit']} max_tokens={kv['effective_max_tokens']} churn_thresh={kv['output_budget_churn_threshold']} inject_triggers={kv['inject_request_body_triggers']}")
        print("Toolchain:", {k: ("OK" if v else "MISSING") for k, v in report["toolchain"].items()})
        print("NTFS link probe:", report["ntfs_link_probe"])
        if report["log_check"]:
            print("Log startup check:", report["log_check"])
        print(f"Findings ({len(report['findings'])}):")
        for f in report["findings"]:
            print(f"  [{f['severity']}] {f['code']}: {f['title']}")
            print(f"      Detail: {f['detail']}")
            print(f"      Fix:    {f['recommendation']}")
        if args.emit_optimized:
            print(f"Emitted masked optimized YAML -> {args.emit_optimized}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
