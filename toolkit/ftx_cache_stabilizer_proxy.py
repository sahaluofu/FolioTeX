#!/usr/bin/env python3
"""Local HTTP/1.1 reverse proxy to stabilize FolioTeX LLM request prefixes & mitigate HTTP/2 drops.

Features:
1. Canonicalizes JSON key order so `model`, `tools`, `tool_choice`, `system`,
   `instructions`, `messages`, `input` ALWAYS precede `max_tokens`,
   `max_output_tokens`, `temperature`, `stream`, `reasoning_effort`, `thinking`.
   (Neutralizes Go `injectRequestBody` alphabetical map-key sorting that places
   `max_tokens` at byte 1.)
2. Optional `--pin-max-tokens <N>` or `--quantize-max-tokens <STEP>` to eliminate
   per-round dynamic `outputBudget()` jitter in `head_sha`.
3. Optional `--inject-prompt-cache-key` (deterministic per-session/prefix key +
   `x-session-id` header) to assist sticky routing on compatible gateways.
4. Enforces HTTP/1.1 upstream transport (avoiding HTTP/2 `PROTOCOL_ERROR` stream
   resets) with keep-alive / retry on transient connection drop before response.
5. Exposes `GET /__proxy_stats` JSON metrics (secrets never logged/exposed).
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import signal
import ssl
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse


PRIORITY_KEYS = (
    "model",
    "tools",
    "tool_choice",
    "system",
    "instructions",
    "messages",
    "input",
)

TRAILING_KEYS = (
    "max_tokens",
    "max_output_tokens",
    "temperature",
    "top_p",
    "stream",
    "stream_options",
    "reasoning_effort",
    "thinking",
    "output_config",
    "response_format",
    "tool_stream",
    "prompt_cache_key",
    "user",
)


def canonicalize_payload(
    raw_bytes: bytes,
    *,
    pin_max_tokens: int = 0,
    quantize_step: int = 0,
    inject_cache_key: bool = False,
    endpoint: str = "",
) -> tuple[bytes, dict[str, Any]]:
    """Reorder top-level JSON keys and optionally stabilize max_tokens / prompt_cache_key."""
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        return raw_bytes, {"reordered": False, "stabilized_max_tokens": False}

    orig_keys = list(data.keys())
    stabilized = False

    for mt_key in ("max_tokens", "max_output_tokens"):
        val = data.get(mt_key)
        if mt_key in data and isinstance(val, int) and not isinstance(val, bool) and val > 0:
            orig_mt = val
            new_mt = orig_mt
            if pin_max_tokens > 0:
                new_mt = pin_max_tokens
            elif quantize_step > 0:
                # Quantize downward to coarse multiple (floor, min quantize_step or orig_mt)
                q = (orig_mt // quantize_step) * quantize_step
                new_mt = q if q >= 512 else orig_mt
            if new_mt != orig_mt:
                data[mt_key] = new_mt
                stabilized = True

    is_anthropic = endpoint.split("?", 1)[0].endswith("/messages")
    cache_key_val = None
    if inject_cache_key:
        if isinstance(data.get("user"), str) and data["user"]:
            seed = data["user"]
        else:
            msgs = data.get("messages")
            first_msg = msgs[0] if (isinstance(msgs, list) and msgs) else (msgs if not isinstance(msgs, list) else None)
            inp = data.get("input")
            first_input = inp[0] if (isinstance(inp, list) and inp) else (inp if not isinstance(inp, list) else None)
            prefix_obj = {
                "model": data.get("model"),
                "tools": data.get("tools"),
                "system": data.get("system"),
                "instructions": data.get("instructions"),
                "first_msg": first_msg,
                "first_input": first_input,
            }
            seed = json.dumps(prefix_obj, sort_keys=True, ensure_ascii=False)
        cache_key_val = "dv-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
        if not is_anthropic and "prompt_cache_key" not in data:
            data["prompt_cache_key"] = cache_key_val

    ordered: OrderedDict[str, Any] = OrderedDict()
    for k in PRIORITY_KEYS:
        if k in data:
            ordered[k] = data[k]
    for k in data:
        if k not in ordered and k not in TRAILING_KEYS:
            ordered[k] = data[k]
    for k in TRAILING_KEYS:
        if k in data and k not in ordered:
            ordered[k] = data[k]

    out_bytes = json.dumps(ordered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    head_sha = hashlib.sha256(out_bytes[:512]).hexdigest()[:16]
    reordered = list(ordered.keys()) != orig_keys
    return out_bytes, {
        "reordered": reordered,
        "stabilized_max_tokens": stabilized,
        "head_sha": head_sha,
        "cache_key": cache_key_val,
        "new_keys": list(ordered.keys()),
    }


class ProxyStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = time.time()
        self.requests_total = 0
        self.reordered_requests = 0
        self.stabilized_max_tokens = 0
        self.injected_cache_keys = 0
        self.streaming_requests = 0
        self.retries = 0
        self.upstream_errors = 0
        self.head_shas: set[str] = set()
        self.last_head_sha = ""
        self.prompt_tokens = 0
        self.cached_tokens = 0

    def record_req(self, meta: dict[str, Any], is_stream: bool) -> None:
        with self._lock:
            self.requests_total += 1
            if meta.get("reordered"):
                self.reordered_requests += 1
            if meta.get("stabilized_max_tokens"):
                self.stabilized_max_tokens += 1
            if meta.get("cache_key"):
                self.injected_cache_keys += 1
            if is_stream:
                self.streaming_requests += 1
            sha = meta.get("head_sha") or ""
            if sha:
                self.head_shas.add(sha)
                self.last_head_sha = sha

    def record_retry(self) -> None:
        with self._lock:
            self.retries += 1

    def record_error(self) -> None:
        with self._lock:
            self.upstream_errors += 1

    def record_usage(self, prompt_tok: int, cached_tok: int) -> None:
        with self._lock:
            self.prompt_tokens += max(0, prompt_tok)
            self.cached_tokens += max(0, cached_tok)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            hit = (100.0 * self.cached_tokens / self.prompt_tokens) if self.prompt_tokens else 0.0
            return {
                "uptime_s": round(time.time() - self.started_at, 2),
                "requests_total": self.requests_total,
                "reordered_requests": self.reordered_requests,
                "stabilized_max_tokens": self.stabilized_max_tokens,
                "injected_cache_keys": self.injected_cache_keys,
                "streaming_requests": self.streaming_requests,
                "distinct_head_sha": len(self.head_shas),
                "last_head_sha": self.last_head_sha,
                "retries": self.retries,
                "upstream_errors": self.upstream_errors,
                "prompt_tokens": self.prompt_tokens,
                "cached_tokens": self.cached_tokens,
                "cache_hit_pct": round(hit, 2),
            }


def _extract_usage_from_json(obj: Any) -> tuple[int, int]:
    if not isinstance(obj, dict):
        return 0, 0
    u = obj.get("usage")
    if not isinstance(u, dict) and isinstance(obj.get("response"), dict):
        u = obj["response"].get("usage")
    if not isinstance(u, dict) and isinstance(obj.get("message"), dict):
        u = obj["message"].get("usage")
    if not isinstance(u, dict):
        return 0, 0
    pt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    ct = 0
    details = u.get("prompt_tokens_details") or u.get("input_tokens_details")
    if isinstance(details, dict):
        ct = int(details.get("cached_tokens") or 0)
    if not ct and "cache_read_input_tokens" in u:
        ct = int(u.get("cache_read_input_tokens") or 0)
    return pt, ct


class StabilizerProxyServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        upstream_url: str,
        pin_max_tokens: int = 0,
        quantize_step: int = 0,
        inject_cache_key: bool = False,
        upstream_retries: int = 2,
        timeout: float = 120.0,
    ) -> None:
        self.upstream = urlparse(upstream_url.rstrip("/"))
        self.upstream_base_path = self.upstream.path.rstrip("/")
        self.pin_max_tokens = pin_max_tokens
        self.quantize_step = quantize_step
        self.inject_cache_key = inject_cache_key
        self.upstream_retries = max(0, upstream_retries)
        self.timeout = timeout
        self.stats = ProxyStats()
        self.ssl_ctx = ssl.create_default_context() if self.upstream.scheme == "https" else None
        super().__init__(server_address, StabilizerRequestHandler)


class StabilizerRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Quiet default stderr logging; metrics available via /__proxy_stats
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] == "/__proxy_stats":
            body = json.dumps(self.server.stats.snapshot(), ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._forward("GET", b"")

    def _read_chunked_body(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            size_line = self.rfile.readline(65536)
            if not size_line:
                break
            size_str = size_line.split(b";", 1)[0].strip()
            if not size_str:
                continue
            chunk_size = int(size_str, 16)
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            chunks.append(self.rfile.read(chunk_size))
            crlf = self.rfile.readline(65536)
            if not crlf:
                break
        return b"".join(chunks)

    def do_POST(self) -> None:  # noqa: N802
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            body = self._read_chunked_body()
        else:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
        self._forward("POST", body)

    def _open_upstream(self) -> http.client.HTTPConnection:
        u = self.server.upstream
        host = u.hostname or "127.0.0.1"
        if u.scheme == "https":
            port = u.port or 443
            return http.client.HTTPSConnection(host, port, timeout=self.server.timeout, context=self.server.ssl_ctx)
        port = u.port or 80
        return http.client.HTTPConnection(host, port, timeout=self.server.timeout)

    def _forward(self, method: str, body: bytes) -> None:
        srv: StabilizerProxyServer = self.server  # type: ignore[assignment]
        req_path = self.path
        # Avoid double /v1 if upstream base already ends with /v1 and client also sends /v1/...
        if srv.upstream_base_path and req_path.startswith(srv.upstream_base_path + "/"):
            target_path = req_path
        else:
            target_path = srv.upstream_base_path + req_path

        out_body = body
        extra_headers: dict[str, str] = {}
        is_stream = False

        ct = (self.headers.get("Content-Type") or "").lower()
        is_llm_endpoint = any(
            req_path.split("?", 1)[0].endswith(ep)
            for ep in ("/chat/completions", "/messages", "/responses")
        )
        if method == "POST" and body and ("json" in ct or is_llm_endpoint):
            try:
                parsed = json.loads(body.decode("utf-8"))
                is_stream = bool(parsed.get("stream"))
                out_body, meta = canonicalize_payload(
                    body,
                    pin_max_tokens=srv.pin_max_tokens,
                    quantize_step=srv.quantize_step,
                    inject_cache_key=srv.inject_cache_key,
                    endpoint=req_path,
                )
                srv.stats.record_req(meta, is_stream)
                if meta.get("cache_key") and "x-session-id" not in {k.lower() for k in self.headers.keys()}:
                    extra_headers["x-session-id"] = str(meta["cache_key"])
            except Exception:
                out_body = body

        fwd_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ("host", "content-length", "connection", "transfer-encoding", "accept-encoding"):
                continue
            fwd_headers[k] = v
        fwd_headers["Host"] = srv.upstream.netloc
        fwd_headers["Connection"] = "keep-alive"
        if out_body or method == "POST":
            fwd_headers["Content-Length"] = str(len(out_body))
        fwd_headers.update(extra_headers)

        last_err: Exception | None = None
        resp: http.client.HTTPResponse | None = None
        conn: http.client.HTTPConnection | None = None

        for attempt in range(srv.upstream_retries + 1):
            try:
                conn = self._open_upstream()
                conn.request(method, target_path, body=out_body if method == "POST" else None, headers=fwd_headers)
                resp = conn.getresponse()
                break
            except (http.client.HTTPException, OSError, TimeoutError) as e:
                last_err = e
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if attempt < srv.upstream_retries:
                    srv.stats.record_retry()
                    time.sleep(0.2 * (attempt + 1))

        if resp is None:
            srv.stats.record_error()
            err_msg = json.dumps({"error": f"upstream proxy error: {last_err}"}).encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err_msg)))
            self.end_headers()
            self.wfile.write(err_msg)
            return

        try:
            resp_ct = resp.getheader("Content-Type", "")
            is_sse = "text/event-stream" in resp_ct.lower()
            self.send_response(resp.status, resp.reason)
            hop_by_hop = {"transfer-encoding", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "upgrade"}

            if is_sse:
                for k, v in resp.getheaders():
                    if k.lower() not in hop_by_hop and k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                sse_data_lines: list[bytes] = []

                def _flush_sse_event() -> None:
                    if not sse_data_lines:
                        return
                    payload_bytes = b"\n".join(sse_data_lines).strip()
                    sse_data_lines.clear()
                    if not payload_bytes or payload_bytes == b"[DONE]":
                        return
                    try:
                        obj = json.loads(payload_bytes.decode("utf-8"))
                        pt, ct_tok = _extract_usage_from_json(obj)
                        if pt or ct_tok:
                            srv.stats.record_usage(pt, ct_tok)
                    except Exception:
                        pass

                while True:
                    line = resp.readline()
                    if not line:
                        _flush_sse_event()
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
                    stripped = line.rstrip(b"\r\n")
                    if stripped == b"":
                        _flush_sse_event()
                    elif stripped.startswith(b"data:"):
                        val = stripped[5:]
                        if val.startswith(b" "):
                            val = val[1:]
                        sse_data_lines.append(val)
            else:
                raw_resp = resp.read()
                for k, v in resp.getheaders():
                    if k.lower() not in hop_by_hop and k.lower() != "content-length":
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw_resp)))
                self.end_headers()
                self.wfile.write(raw_resp)
                self.wfile.flush()
                if "json" in resp_ct.lower():
                    try:
                        obj = json.loads(raw_resp.decode("utf-8"))
                        pt, ct_tok = _extract_usage_from_json(obj)
                        if pt or ct_tok:
                            srv.stats.record_usage(pt, ct_tok)
                    except Exception:
                        pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FolioTeX KV-cache prefix stabilizer reverse proxy")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=8899)
    parser.add_argument("--upstream", required=True, help="Upstream base URL, e.g. https://api.example.com/v1")
    parser.add_argument("--pin-max-tokens", type=int, default=0, help="Pin max_tokens/max_output_tokens to fixed N")
    parser.add_argument("--quantize-max-tokens", type=int, default=0, help="Quantize max_tokens down to multiples of STEP")
    parser.add_argument("--inject-prompt-cache-key", action="store_true", help="Inject deterministic prompt_cache_key & x-session-id")
    parser.add_argument("--retries", type=int, default=2, help="Upstream HTTP/1.1 connection retry count")
    parser.add_argument("--timeout", type=float, default=400.0, help="Upstream request timeout in seconds")
    args = parser.parse_args(argv)

    srv = StabilizerProxyServer(
        (args.listen_host, args.listen_port),
        args.upstream,
        pin_max_tokens=args.pin_max_tokens,
        quantize_step=args.quantize_max_tokens,
        inject_cache_key=args.inject_prompt_cache_key,
        upstream_retries=args.retries,
        timeout=args.timeout,
    )
    print(
        f"[dv_cache_stabilizer_proxy] listening on http://{args.listen_host}:{srv.server_port} -> {args.upstream} "
        f"(pin={args.pin_max_tokens}, quantize={args.quantize_max_tokens}, cache_key={args.inject_prompt_cache_key})",
        flush=True,
    )

    def _stop(_sig: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
