#!/usr/bin/env python3
"""Read-only telemetry, KV-cache, multi-channel anomaly, and tool-waste analyzer for FolioTeX.

Analyzes `logs/latex_*.log`, `work/mem.log`, `source/progress_items/`, and `*.jsonl`
transcripts without mutating any source directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any


CACHE_PROBE_RE = re.compile(
    r'\[?(\d{2}:\d{2}:\d{2})\]?\s*\[(T\d+)\].*?\[cache-probe\]\s+body=(\d+)B\s+head_sha=([0-9a-f]+)\s+head="(.*?)"\s+tools=(\S+)\s+tool_choice=(\S+)\s+messages=(\d+)\s+user="([^"]*)"'
)
MAX_TOKENS_IN_HEAD_RE = re.compile(r'\\"max_tokens\\":(\d+)|"max_tokens":(\d+)')
LINE_TS_RE = re.compile(r"^(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}|(?:\d{2}:\d{2}:\d{2}))")


def _ts_epoch(s: str) -> float:
    return datetime.fromisoformat(s).timestamp()


def _union_seconds(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ivs = sorted(intervals)
    a0, b0 = ivs[0]
    total = 0.0
    for a, b in ivs[1:]:
        if a <= b0:
            if b > b0:
                b0 = b
        else:
            total += b0 - a0
            a0, b0 = a, b
    return total + (b0 - a0)


def _estimate_text_tokens(msg: dict[str, Any]) -> int:
    """Rough char-based local estimate matching session/estimate.go heuristic for channel detection."""
    chars = 0
    content = msg.get("content")
    if isinstance(content, str):
        chars += len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chars += len(part["text"])
    if msg.get("text"):
        chars += len(str(msg["text"]))
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        chars += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    return max(1, chars // 3)


def analyze_jsonl_session(path: Path) -> dict[str, Any] | None:
    lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    if not lines:
        return None
    recs: list[dict[str, Any]] = []
    corrupted_lines = 0
    for ln in lines:
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                recs.append(obj)
            else:
                corrupted_lines += 1
        except json.JSONDecodeError:
            corrupted_lines += 1
    if not recs:
        return None
    # Skip git checkpoint journals (journal-try1.jsonl)
    if recs and "sha" in recs[0] and "line" in recs[0]:
        return {"kind": "git_journal", "file": str(path), "entries": len(recs), "corrupted_lines": corrupted_lines}

    meta0 = recs[0] if recs[0].get("t") == "meta" else {}
    run_end = next((r for r in recs if r.get("kind") == "run_end"), None)
    usages = [r for r in recs if r.get("t") == "usage"]
    ts_recs = [r for r in recs if isinstance(r.get("ts"), str) and r.get("ts")]
    non_meta_ts = next((r["ts"] for r in ts_recs if r.get("t") != "meta"), None)
    start_ts = non_meta_ts or (ts_recs[0]["ts"] if ts_recs else None)
    end_ts = (run_end.get("ts") if run_end else None) or (ts_recs[-1]["ts"] if ts_recs else None)
    wall_s = max(0.0, _ts_epoch(end_ts) - _ts_epoch(start_ts)) if (start_ts and end_ts) else 0.0

    api_ivs: list[tuple[float, float]] = []
    for u in usages:
        if not isinstance(u.get("ts"), str):
            continue
        t1 = _ts_epoch(u["ts"])
        t0 = t1 - float(u.get("duration_ms", 0)) / 1000.0
        api_ivs.append((t0, t1))

    pending: dict[str, tuple[str, float, str]] = {}
    tool_ivs: list[tuple[float, float]] = []
    tool_counts: Counter[str] = Counter()
    wasted: Counter[str] = Counter()
    wasted_details: list[dict[str, Any]] = []

    # Approximate cumulative text & image counts up to each usage record
    cum_text_chars = len(str(meta0.get("system") or "")) + len(json.dumps(meta0.get("tools") or [], ensure_ascii=False))
    cum_images = 0
    channel_events: list[dict[str, Any]] = []
    usage_idx = 0

    for r in recs:
        if r.get("t") == "usage":
            pt = int(r.get("prompt_tokens") or 0)
            ct = int(r.get("cached_tokens") or 0)
            rec_txt = r.get("text_tokens")
            rec_img = r.get("image_count")
            est_txt = int(rec_txt) if (rec_txt is not None and int(rec_txt) > 0) else max(1, int(cum_text_chars / 3.5))
            img_cnt = int(rec_img) if rec_img is not None else cum_images
            ratio = pt / est_txt if img_cnt == 0 else None
            # Channel A baseline: pt/txt ~1.10-1.39 and images ~2,200-2,900 tok/img;
            # Channel B (~2.1-3.1x): pt/txt > 1.80 (img=0) or pt / (txt + img*2600) > 1.75 (img>0).
            est_ch_a = est_txt + img_cnt * 2600
            approx_mult = pt / max(1, est_ch_a)
            channel = "B" if ((ratio is not None and ratio > 1.80) or approx_mult > 1.75) else "A"
            channel_events.append(
                {
                    "round": usage_idx + 1,
                    "prompt_tokens": pt,
                    "cached_tokens": ct,
                    "text_tokens": est_txt,
                    "image_count": img_cnt,
                    "pt_txt_ratio": round(ratio, 2) if ratio is not None else None,
                    "approx_mult": round(approx_mult, 2),
                    "inferred_channel": channel,
                }
            )
            usage_idx += 1
            continue

        if r.get("t") in ("meta", "note"):
            continue

        content = r.get("content")
        if isinstance(content, str):
            cum_text_chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        cum_text_chars += len(str(part.get("text") or ""))
                    elif part.get("type") in ("image_url", "image"):
                        cum_images += 1
        if r.get("media"):
            cum_images += len(r.get("media") or [])
        if r.get("text"):
            cum_text_chars += len(str(r.get("text")))

        role = r.get("role")
        if role == "assistant" and "tool_calls" in r:
            for tc in r["tool_calls"]:
                fn = tc.get("function") or {}
                nm = str(fn.get("name") or "")
                args = str(fn.get("arguments") or "")
                cum_text_chars += len(nm) + len(args)
                tool_counts[nm] += 1
                if isinstance(r.get("ts"), str):
                    pending[tc["id"]] = (nm, _ts_epoch(r["ts"]), args)
        elif role == "tool":
            cid = r.get("tool_call_id")
            if cid in pending:
                nm, t0, args = pending.pop(cid)
                if isinstance(r.get("ts"), str):
                    t1 = _ts_epoch(r["ts"])
                    if t1 >= t0:
                        tool_ivs.append((t0, t1))
                txt = str(r.get("text") or "")
                cat = None
                if (
                    "未知挂载点" in txt
                    or ("文件不存在" in txt and ("source" in args or ".pdf" in args or "book.md" in args or "converted" in args))
                    or ("No such file" in txt and ("/project" in args or "/source" in args))
                ):
                    cat = "missing_source_or_mount_probe"
                elif "rg: command not found" in txt or "apply_patch: command not found" in txt or "Parameter format not correct" in txt:
                    cat = "sandbox_linux_vs_windows_cmd"
                elif txt.startswith("REJECTED:"):
                    cat = "submit_rejected"
                elif "COMPILE FAIL" in txt:
                    cat = "compile_failed"
                elif txt.startswith("NOT FOUND:") or ("exit error" in txt and nm == "bash"):
                    cat = "other_edit_or_bash_err"
                if cat:
                    wasted[cat] += 1
                    wasted_details.append({"tool": nm, "category": cat, "snippet": txt[:120]})

    pt_sum = sum(int(u.get("prompt_tokens") or 0) for u in usages)
    ct_sum = sum(int(u.get("cached_tokens") or 0) for u in usages)
    cp_sum = sum(int(u.get("completion_tokens") or 0) for u in usages)
    rs_sum = sum(int(u.get("reasoning_tokens") or 0) for u in usages)
    api_s = _union_seconds(api_ivs)
    tool_s = _union_seconds(tool_ivs)
    union_both = _union_seconds(api_ivs + tool_ivs)
    gap_s = max(0.0, wall_s - union_both)
    compacts = sum(1 for r in recs if r.get("kind") == "compact")

    channels_seen = sorted({e["inferred_channel"] for e in channel_events})
    return {
        "kind": "ai_session",
        "file": str(path),
        "name": path.name,
        "session_label": meta0.get("session_label"),
        "start_ts": start_ts,
        "end_ts": end_ts,
        "ok": run_end.get("ok") if run_end else None,
        "wall_s": round(wall_s, 2),
        "api_s": round(api_s, 2),
        "tool_union_s": round(tool_s, 2),
        "gap_retry_s": round(gap_s, 2),
        "reqs": len(usages),
        "prompt_tokens": pt_sum,
        "cached_tokens": ct_sum,
        "cache_hit_pct": round(100.0 * ct_sum / pt_sum, 2) if pt_sum else 0.0,
        "completion_tokens": cp_sum,
        "reasoning_tokens": rs_sum,
        "compactions": compacts,
        "tool_counts": dict(tool_counts),
        "wasted_tool_calls": dict(wasted),
        "wasted_total": sum(wasted.values()),
        "channels_seen": channels_seen,
        "mid_session_channel_hop": len(channels_seen) > 1,
        "channel_b_rounds": sum(1 for e in channel_events if e["inferred_channel"] == "B"),
        "channel_samples": channel_events,
        "corrupted_lines": corrupted_lines,
    }


def analyze_log_file(path: Path) -> dict[str, Any]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    probes: list[dict[str, Any]] = []
    head_shas: set[str] = set()
    max_tokens_vals: set[int] = set()
    by_prompt_prefix: dict[str, set[str]] = defaultdict(set)

    bwrap_warns = 0
    api_retries = 0
    conn_retries = 0
    h2_proto_err = 0
    gate_no_source = 0
    has_pdfview = False
    has_docindex = False
    has_preview = False
    mem_unknown = 0

    for idx, ln in enumerate(lines, start=1):
        if "bwrap 未安装" in ln:
            bwrap_warns += 1
        if "[APIRetry]" in ln:
            api_retries += 1
        if "[ConnRetry]" in ln:
            conn_retries += 1
        if "PROTOCOL_ERROR" in ln:
            h2_proto_err += 1
        if "没有 source 挂载点" in ln:
            gate_no_source += 1
        if "[pdfview] 原书 PDF 视图就绪" in ln:
            has_pdfview = True
        if "[docindex] 原始文档索引就绪" in ln:
            has_docindex = True
        if "[preview]" in ln and "8848" in ln:
            has_preview = True
        if "进程峰值 RSS ?" in ln:
            mem_unknown += 1

        m = CACHE_PROBE_RE.search(ln)
        if m:
            tm, tid, bbytes, sha, head, tools, tchoice, msgs, user = m.groups()
            head_shas.add(sha)
            mt_m = MAX_TOKENS_IN_HEAD_RE.search(head)
            mt_val = int(mt_m.group(1) or mt_m.group(2)) if mt_m else None
            if mt_val is not None:
                max_tokens_vals.add(mt_val)
            # Group by prompt content prefix (ignoring dynamic max_tokens)
            msg_pos = head.find('\\"messages\\":')
            grp = head[msg_pos : msg_pos + 70] if msg_pos >= 0 else head[:70]
            by_prompt_prefix[grp].add(sha)
            probes.append(
                {
                    "line": idx,
                    "time": tm,
                    "thread": tid,
                    "body_bytes": int(bbytes),
                    "head_sha": sha,
                    "max_tokens": mt_val,
                    "tools": tools,
                    "messages": int(msgs),
                    "user": user,
                }
            )

    return {
        "file": str(path),
        "name": path.name,
        "total_lines": len(lines),
        "cache_probes_count": len(probes),
        "distinct_head_sha": len(head_shas),
        "distinct_max_tokens": sorted(max_tokens_vals),
        "distinct_max_tokens_count": len(max_tokens_vals),
        "prompt_groups_with_churn": {k: sorted(v) for k, v in by_prompt_prefix.items() if len(v) > 1},
        "warnings_and_events": {
            "bwrap_missing": bwrap_warns,
            "api_retries": api_retries,
            "conn_retries": conn_retries,
            "http2_protocol_error": h2_proto_err,
            "gate_missing_source": gate_no_source,
            "mem_unknown_lines": mem_unknown,
            "has_pdfview_ready": has_pdfview,
            "has_docindex_ready": has_docindex,
            "has_preview_ready": has_preview,
        },
    }


def analyze_mem_log(path: Path) -> dict[str, Any]:
    lines = [ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    unknown = sum(1 for ln in lines if "进程峰值 RSS ?" in ln)
    return {"file": str(path), "samples": len(lines), "unknown_samples": unknown}


def analyze_progress_items(proj_dir: Path) -> list[dict[str, Any]]:
    pi_dir = proj_dir / "source" / "progress_items"
    items: list[dict[str, Any]] = []
    if not pi_dir.exists():
        return items
    for p in sorted(pi_dir.rglob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        items.append(
            {
                "file": p.name,
                "img": d.get("img"),
                "class": d.get("class"),
                "status": d.get("status"),
                "label": d.get("label"),
                "fig_best_overlap": d.get("fig_best_overlap"),
                "fig_scale_dev": d.get("fig_scale_dev"),
                "fig_accept_as_is": d.get("fig_accept_as_is", False),
                "tikz_len": len(d.get("tikz_code") or ""),
            }
        )
    return items


def analyze_workspace(
    logs_dir: Path,
    project_dir: Path,
) -> dict[str, Any]:
    log_reports = [analyze_log_file(p) for p in sorted(logs_dir.glob("latex_*.log")) if "_error_" not in p.name]
    mem_log = project_dir / "work" / "mem.log"
    mem_report = analyze_mem_log(mem_log) if mem_log.exists() else None

    ai_sessions: list[dict[str, Any]] = []
    git_journals: list[dict[str, Any]] = []
    for p in sorted(project_dir.rglob("*.jsonl")):
        res = analyze_jsonl_session(p)
        if not res:
            continue
        if res["kind"] == "git_journal":
            git_journals.append(res)
        else:
            ai_sessions.append(res)

    tot_reqs = sum(s["reqs"] for s in ai_sessions)
    tot_pt = sum(s["prompt_tokens"] for s in ai_sessions)
    tot_ct = sum(s["cached_tokens"] for s in ai_sessions)
    tot_cp = sum(s["completion_tokens"] for s in ai_sessions)
    tot_rs = sum(s["reasoning_tokens"] for s in ai_sessions)

    wasted_agg: Counter[str] = Counter()
    for s in ai_sessions:
        wasted_agg.update(s["wasted_tool_calls"])

    progress_items = analyze_progress_items(project_dir)

    return {
        "logs_dir": str(logs_dir),
        "project_dir": str(project_dir),
        "totals": {
            "ai_sessions_count": len(ai_sessions),
            "git_journals_count": len(git_journals),
            "reqs": tot_reqs,
            "prompt_tokens": tot_pt,
            "cached_tokens": tot_ct,
            "cache_hit_pct": round(100.0 * tot_ct / tot_pt, 2) if tot_pt else 0.0,
            "completion_tokens": tot_cp,
            "reasoning_tokens": tot_rs,
            "wasted_tool_calls_total": sum(wasted_agg.values()),
            "wasted_tool_calls_by_category": dict(wasted_agg),
            "corrupted_jsonl_lines": sum(s.get("corrupted_lines", 0) for s in ai_sessions),
        },
        "logs": log_reports,
        "mem_log": mem_report,
        "sessions": ai_sessions,
        "git_journals": git_journals,
        "progress_items": progress_items,
    }


def render_markdown(report: dict[str, Any]) -> str:
    t = report["totals"]
    lines = [
        "# FolioTeX Telemetry & KV-Cache Audit Report",
        "",
        f"- **Logs dir**: `{report['logs_dir']}`",
        f"- **Project dir**: `{report['project_dir']}`",
        f"- **AI Sessions**: `{t['ai_sessions_count']}` (plus `{t['git_journals_count']}` git journals)",
        f"- **Aggregate Tokens**: `{t['reqs']}` reqs | `{t['prompt_tokens']:,}` prompt | `{t['cached_tokens']:,}` cached (**`{t['cache_hit_pct']:.2f}%`**) | `{t['completion_tokens']:,}` completion (`{t['reasoning_tokens']:,}` reasoning)",
        f"- **Wasted / Errored Tool Calls**: `{t['wasted_tool_calls_total']}` `{t['wasted_tool_calls_by_category']}`",
        "",
        "## 1. Log Diagnostics",
        "",
        "| Log File | Lines | Cache Probes | Distinct `head_sha` | Distinct `max_tokens` | `bwrap` | `APIRetry` | `ConnRetry` | `H2_ERR` | `[pdfview]` | `[docindex]` |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for lg in report["logs"]:
        w = lg["warnings_and_events"]
        lines.append(
            f"| `{lg['name']}` | {lg['total_lines']} | {lg['cache_probes_count']} | {lg['distinct_head_sha']} | {lg['distinct_max_tokens_count']} | "
            f"{w['bwrap_missing']} | {w['api_retries']} | {w['conn_retries']} | {w['http2_protocol_error']} | "
            f"{w['has_pdfview_ready']} | {w['has_docindex_ready']} |"
        )

    if report["mem_log"]:
        ml = report["mem_log"]
        lines.append(f"\n- **`work/mem.log`**: `{ml['samples']}` samples, `{ml['unknown_samples']}` unknown (`?`) samples.")

    lines += [
        "",
        "## 2. Per-Session Breakdown",
        "",
        "| Session | Wall (s) | API (s) | Tool (s) | Gap (s) | Reqs | Prompt | Cached | Hit % | Channels | Wasted Tools |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for s in report["sessions"]:
        lines.append(
            f"| `{s['name']}` | {s['wall_s']:.2f} | {s['api_s']:.2f} | {s['tool_union_s']:.2f} | {s['gap_retry_s']:.2f} | "
            f"{s['reqs']} | {s['prompt_tokens']:,} | {s['cached_tokens']:,} | {s['cache_hit_pct']:.2f}% | "
            f"{','.join(s['channels_seen'])} | {s['wasted_total']} |"
        )

    if report["progress_items"]:
        lines += [
            "",
            "## 3. Vector Progress Items",
            "",
            "| File | Class | Status | Best Overlap | Scale Dev | TikZ Len |",
            "|---|---|---|---:|---:|---:|",
        ]
        for pi in report["progress_items"]:
            ov = f"{pi['fig_best_overlap']*100:.2f}%" if pi["fig_best_overlap"] is not None else "-"
            sd = f"{pi['fig_scale_dev']*100:.2f}%" if pi["fig_scale_dev"] is not None else "-"
            lines.append(f"| `{pi['file']}` | {pi['class']} | {pi['status']} | {ov} | {sd} | {pi['tikz_len']} |")

    return "\n".join(lines) + "\n"


def _normalize_guard_path(p: Path) -> Path:
    raw = os.path.abspath(str(p))
    try:
        raw = str(Path(raw).resolve())
    except OSError:
        pass
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
        raw = raw[4:]
    return Path(os.path.normcase(os.path.normpath(raw)))


def _assert_safe_out_path(p: Path) -> None:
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
    parser = argparse.ArgumentParser(description="Read-only FolioTeX telemetry & KV-cache analyzer")
    parser.add_argument("--logs-dir", required=True, type=Path, help="Path to logs/ directory")
    parser.add_argument("--project-dir", required=True, type=Path, help="Path to latex_project/<book> directory")
    parser.add_argument("--md-out", type=Path, default=None, help="Optional path to write Markdown report")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write JSON report")
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout summary")
    args = parser.parse_args(argv)

    report = analyze_workspace(args.logs_dir, args.project_dir)
    md_text = render_markdown(report)

    if args.md_out:
        _assert_safe_out_path(args.md_out)
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md_text, encoding="utf-8")
    if args.json_out:
        _assert_safe_out_path(args.json_out)
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        # Strip verbose per-round channel samples if compact? Keep full for objective audit
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.quiet:
        print(md_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
