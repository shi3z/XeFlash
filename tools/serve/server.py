#!/usr/bin/env python3
"""OpenAI-compatible HTTP API for XeFlash (greedy decoding).

  GET  /health, /v1/models
  POST /v1/chat/completions     messages, max_tokens, stream, stop
  POST /v1/completions          prompt (string or token ids)
  POST /generate                {"prompt": "...", "max_new_tokens": N}

The model stays resident in a child `xf-serve` process, which owns the GPU and
streams tokens back over stdout; this script renders the Qwen3.8 chat template,
tokenises, and proxies. No sampler exists, so temperature/top_p are accepted but
ignored. There is no authentication: bind to a trusted interface only.

Run through ./run.sh, which holds the GPU lock and sets up the environment.
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from tokenizers import Tokenizer

MODEL_ID = "qwen3.8-27b-s4"
IM_END = "<|im_end|>"
END_OF_TEXT = "<|endoftext|>"
# The template's thinking markers, assembled from char codes so the literals
# never appear in this file (they get eaten by markup sanitising).
_TAG = "think" + chr(62)
THINK_OPEN = chr(60) + _TAG
THINK_CLOSE = chr(60) + "/" + _TAG
MAX_NEW_CAP = 4096
# The Qwen3.8 chat template injects this system message when thinking is on.
THINKING_SYSTEM = (
    "Reasoning effort is set to xhigh. Please think carefully through the task, "
    "validate key assumptions, consider plausible alternatives, and prioritize "
    "correctness, consistency, and clarity in the final answer."
)


def content_text(content) -> str:
    """The template's render_content: strings, or text items of a list."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    parts = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict) and ("text" in item or item.get("type") == "text"):
            parts.append(str(item.get("text", "")))
    return "".join(parts).strip()


def render_chat(messages, enable_thinking: bool = False) -> str:
    """chat_template.jinja of Qwen3.8-27B, text only (thinking off by default)."""
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    out = []
    rest = messages
    if messages[0].get("role") == "system":
        text = content_text(messages[0].get("content"))
        if text or enable_thinking:
            sysmsg = text
            if enable_thinking:
                sysmsg = f"{THINKING_SYSTEM}\n\n{text}" if text else THINKING_SYSTEM
            out.append(f"<|im_start|>system\n{sysmsg}<|im_end|>\n")
        rest = messages[1:]
    elif enable_thinking:
        out.append(f"<|im_start|>system\n{THINKING_SYSTEM}<|im_end|>\n")
    for m in rest:
        role = m.get("role")
        text = content_text(m.get("content"))
        if role == "system":
            raise ValueError("system message must be the first message")
        if role == "user":
            out.append(f"<|im_start|>user\n{text}<|im_end|>\n")
        elif role == "assistant":
            reasoning = content_text(m.get("reasoning_content", ""))
            out.append(
                f"<|im_start|>assistant\n{THINK_OPEN}\n{reasoning}\n{THINK_CLOSE}\n\n{text}<|im_end|>\n"
            )
        elif role == "tool":
            out.append(f"<|im_start|>user\n<tool_response>\n{text}\n</tool_response><|im_end|>\n")
        else:
            raise ValueError(f"unsupported message role {role!r}")
    gen = THINK_OPEN + "\n" if enable_thinking else f"{THINK_OPEN}\n\n{THINK_CLOSE}\n\n"
    out.append(f"<|im_start|>assistant\n{gen}")
    return "".join(out)


def first_stop(text: str, stops) -> int:
    """Earliest offset of any stop string, -1 if none."""
    best = -1
    for s in stops:
        i = text.find(s)
        if i >= 0 and (best < 0 or i < best):
            best = i
    return best


class StreamDecoder:
    """Incremental decoding: emits only text that is already complete."""

    def __init__(self, tok: Tokenizer):
        self.tok = tok
        self.ids: list[int] = []
        self.text = ""

    def _decode(self) -> str:
        full = self.tok.decode(self.ids, skip_special_tokens=True)
        while full.endswith("\ufffd"):  # incomplete UTF-8: hold it back
            full = full[:-1]
        return full

    def add(self, token: int) -> str:
        self.ids.append(token)
        full = self._decode()
        delta = full[len(self.text) :] if full.startswith(self.text) else full
        self.text = full
        return delta

    def finish(self) -> str:
        full = self.tok.decode(self.ids, skip_special_tokens=True)
        delta = full[len(self.text) :] if full.startswith(self.text) else full
        self.text = full
        return delta


class Engine:
    """The resident xf-serve process; one request at a time."""

    def __init__(self, argv, env):
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1, env=env
        )
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("xf-serve exited while loading the model (see its log above)")
        self.ready = json.loads(line)
        if not self.ready.get("ready"):
            raise RuntimeError(f"xf-serve did not report ready: {self.ready}")
        self._lock = threading.Lock()
        self._id = 0

    def generate(self, ids, max_new, stop_ids, on_token=None) -> dict:
        with self._lock:
            self._id += 1
            rid = self._id
            self.proc.stdin.write(json.dumps({"id": rid, "ids": ids, "max_new": max_new, "stop": stop_ids}) + "\n")
            self.proc.stdin.flush()
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise RuntimeError("xf-serve died during generation")
                msg = json.loads(line)
                if msg.get("id") != rid:
                    continue
                if msg.get("error"):
                    raise RuntimeError(msg["error"])
                if msg.get("done"):
                    return msg
                if on_token is not None and "token" in msg:
                    on_token(int(msg["token"]))

    def close(self):
        p = self.proc
        if p.poll() is not None:
            return
        try:
            p.stdin.close()
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            p.kill()


def local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "XeFlash/0.1"
    engine: Engine | None = None
    tok: Tokenizer | None = None
    model_id = MODEL_ID
    ctx = 8192

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/health", "/healthz"):
            self._json(200, {"status": "ok", "model": self.model_id, "context": self.ctx})
        elif path in ("/v1/models", "/models"):
            self._json(
                200,
                {"object": "list", "data": [{"id": self.model_id, "object": "model", "owned_by": "xeflash"}]},
            )
        else:
            self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception as exc:
            self._json(400, {"error": {"message": f"invalid JSON: {exc}", "type": "invalid_request_error"}})
            return
        path = urlparse(self.path).path
        try:
            if path in ("/v1/chat/completions", "/chat/completions"):
                self._chat(body)
            elif path in ("/v1/completions", "/completions"):
                self._completion(body)
            elif path in ("/generate", "/v1/generate"):
                self._generate(body)
            else:
                self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
        except Exception as exc:
            sys.stderr.write(f"request failed: {exc}\n")
            try:
                self._json(500, {"error": {"message": str(exc), "type": "server_error"}})
            except Exception:
                pass

    # --- request plumbing -------------------------------------------------

    def _stop_ids(self) -> list[int]:
        ids = []
        for special in (IM_END, END_OF_TEXT):
            i = self.tok.token_to_id(special)
            if i is not None:
                ids.append(i)
        return ids

    def _limit(self, prompt_len: int, max_new) -> int:
        room = self.ctx - prompt_len - 16
        if room <= 0:
            raise ValueError(f"prompt ({prompt_len} tokens) leaves no room in the {self.ctx}-token context")
        return max(1, min(int(max_new), room, MAX_NEW_CAP))

    def _str_stops(self, stop) -> list[str]:
        if stop is None:
            return []
        if isinstance(stop, str):
            return [stop] if stop else []
        return [s for s in stop if isinstance(s, str) and s]

    def _start_sse(self):
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.close_connection = True

    def _raw_chunk(self, data: bytes):
        try:
            self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # client disconnected; keep draining the engine

    def _sse(self, obj):
        self._raw_chunk(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode())

    def _end_sse(self):
        self._raw_chunk(b"data: [DONE]\n\n")
        self._raw_chunk(b"")

    def _chat_chunk(self, cid, created, delta=None, finish=None):
        d = {"content": delta} if delta is not None else {}
        return {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": self.model_id,
            "choices": [{"index": 0, "delta": d, "finish_reason": finish}],
        }

    def _timing(self, final) -> dict:
        return {
            "prefill_ms": final.get("prefill_ms"),
            "decode_ms": final.get("decode_ms"),
            "prefill_tok_s": final.get("prefill_tok_s"),
            "decode_tok_s": final.get("decode_tok_s"),
            "passes": final.get("passes"),
        }

    # --- endpoints --------------------------------------------------------

    def _chat(self, body):
        prompt = render_chat(body.get("messages"), bool(body.get("enable_thinking", False)))
        ids = self.tok.encode(prompt, add_special_tokens=False).ids
        max_new = self._limit(len(ids), body.get("max_tokens") or body.get("max_completion_tokens") or 256)
        stops = self._str_stops(body.get("stop"))
        stop_ids = self._stop_ids()
        created = int(time.time())
        cid = "chatcmpl-" + os.urandom(8).hex()

        if body.get("stream"):
            self._start_sse()
            self._sse(self._chat_chunk(cid, created, delta=""))
            dec = StreamDecoder(self.tok)
            state = {"emitted": "", "cut": False}

            def on_token(token: int):
                if state["cut"]:
                    return
                full = state["emitted"] + dec.add(token)
                cut = first_stop(full, stops)
                if cut >= 0:
                    delta = full[:cut][len(state["emitted"]) :]
                    state["cut"] = True
                    full = full[:cut]
                else:
                    delta = full[len(state["emitted"]) :]
                state["emitted"] = full
                if delta:
                    self._sse(self._chat_chunk(cid, created, delta=delta))

            try:
                final = self.engine.generate(ids, max_new, stop_ids, on_token)
            except Exception as exc:
                self._sse({"error": {"message": str(exc), "type": "server_error"}})
                self._end_sse()
                return
            if not state["cut"]:
                tail = dec.finish()
                if tail:
                    self._sse(self._chat_chunk(cid, created, delta=tail))
            tokens = final["tokens"]
            reason = "stop" if state["cut"] or (tokens and tokens[-1] in stop_ids) else "length"
            self._sse(self._chat_chunk(cid, created, finish=reason))
            self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": self.model_id, "choices": []})
            self._end_sse()
            return

        tokens: list[int] = []
        final = self.engine.generate(ids, max_new, stop_ids, tokens.append)
        text = self.tok.decode(tokens, skip_special_tokens=True)
        cut = first_stop(text, stops)
        if cut >= 0:
            text = text[:cut]
        reason = "stop" if cut >= 0 or (tokens and tokens[-1] in stop_ids) else "length"
        usage = {
            "prompt_tokens": len(ids),
            "completion_tokens": len(tokens),
            "total_tokens": len(ids) + len(tokens),
        }
        self._json(
            200,
            {
                "id": cid,
                "object": "chat.completion",
                "created": created,
                "model": self.model_id,
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": reason}
                ],
                "usage": usage,
                "xeflash": self._timing(final),
            },
        )

    def _prompt_ids(self, body):
        prompt = body.get("prompt", body.get("input", ""))
        if isinstance(prompt, list):
            if prompt and all(isinstance(x, int) for x in prompt):
                return list(prompt)
            prompt = prompt[0] if prompt else ""
        if not isinstance(prompt, str):
            raise ValueError("prompt must be a string or a list of token ids")
        return self.tok.encode(prompt, add_special_tokens=False).ids

    def _completion(self, body):
        ids = self._prompt_ids(body)
        max_new = self._limit(len(ids), body.get("max_tokens") or 256)
        stops = self._str_stops(body.get("stop"))
        stop_ids = self._stop_ids()
        created = int(time.time())
        cid = "cmpl-" + os.urandom(8).hex()

        if body.get("stream"):
            self._start_sse()
            dec = StreamDecoder(self.tok)
            state = {"emitted": "", "cut": False}

            def on_token(token: int):
                if state["cut"]:
                    return
                full = state["emitted"] + dec.add(token)
                cut = first_stop(full, stops)
                if cut >= 0:
                    delta = full[:cut][len(state["emitted"]) :]
                    state["cut"] = True
                    full = full[:cut]
                else:
                    delta = full[len(state["emitted"]) :]
                state["emitted"] = full
                if delta:
                    self._sse({"id": cid, "object": "text_completion", "created": created, "model": self.model_id,
                               "choices": [{"index": 0, "text": delta, "finish_reason": None}]})

            try:
                final = self.engine.generate(ids, max_new, stop_ids, on_token)
            except Exception as exc:
                self._sse({"error": {"message": str(exc), "type": "server_error"}})
                self._end_sse()
                return
            if not state["cut"]:
                tail = dec.finish()
                if tail:
                    self._sse({"id": cid, "object": "text_completion", "created": created, "model": self.model_id,
                               "choices": [{"index": 0, "text": tail, "finish_reason": None}]})
            tokens = final["tokens"]
            reason = "stop" if state["cut"] or (tokens and tokens[-1] in stop_ids) else "length"
            self._sse({"id": cid, "object": "text_completion", "created": created, "model": self.model_id,
                       "choices": [{"index": 0, "text": "", "finish_reason": reason}]})
            self._end_sse()
            return

        tokens: list[int] = []
        final = self.engine.generate(ids, max_new, stop_ids, tokens.append)
        text = self.tok.decode(tokens, skip_special_tokens=True)
        cut = first_stop(text, stops)
        if cut >= 0:
            text = text[:cut]
        reason = "stop" if cut >= 0 or (tokens and tokens[-1] in stop_ids) else "length"
        self._json(
            200,
            {
                "id": cid,
                "object": "text_completion",
                "created": created,
                "model": self.model_id,
                "choices": [{"index": 0, "text": text, "finish_reason": reason}],
                "usage": {
                    "prompt_tokens": len(ids),
                    "completion_tokens": len(tokens),
                    "total_tokens": len(ids) + len(tokens),
                },
                "xeflash": self._timing(final),
            },
        )

    def _generate(self, body):
        ids = self._prompt_ids(body)
        max_new = self._limit(len(ids), body.get("max_new_tokens") or body.get("max_tokens") or 128)
        stop_ids = self._stop_ids()
        tokens: list[int] = []
        final = self.engine.generate(ids, max_new, stop_ids, tokens.append)
        self._json(
            200,
            {
                "text": self.tok.decode(tokens, skip_special_tokens=True),
                "tokens": tokens,
                "n_prompt": len(ids),
                "n_new": len(tokens),
                "max_new": max_new,
                **self._timing(final),
            },
        )


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="OpenAI-compatible HTTP server for XeFlash")
    ap.add_argument("--model", default=os.environ.get("MODEL", "/home/maxious/models/qwen38-27b-s4.xfm"))
    ap.add_argument("--engine", default=os.path.join(here, "..", "..", "target", "release", "xf-serve"))
    ap.add_argument("--tokenizer", default=os.environ.get("TOKENIZER", "/home/maxious/models/Qwen3.8-27B/tokenizer.json"))
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    ap.add_argument("--ctx", type=int, default=int(os.environ.get("CTX", "8192")))
    ap.add_argument("--mtp", type=int, default=int(os.environ.get("MTP", "6")))
    ap.add_argument("--model-id", default=os.environ.get("MODEL_ID", MODEL_ID))
    args = ap.parse_args()

    engine_bin = os.path.abspath(args.engine)
    if not os.path.exists(engine_bin):
        raise SystemExit(f"engine binary not found: {engine_bin} (cargo build --release -p xf-serve)")
    if not os.path.exists(args.tokenizer):
        raise SystemExit(f"tokenizer not found: {args.tokenizer}")

    tok = Tokenizer.from_file(args.tokenizer)
    env = os.environ.copy()
    env.setdefault("ZES_ENABLE_SYSMAN", "1")
    env.setdefault("ONEAPI_DEVICE_SELECTOR", "level_zero:gpu")
    print(f"loading {args.model} ...", flush=True)
    engine = Engine([engine_bin, args.model, "--ctx", str(args.ctx), "--mtp", str(args.mtp)], env)
    atexit.register(engine.close)

    Handler.engine = engine
    Handler.tok = tok
    Handler.model_id = args.model_id
    Handler.ctx = args.ctx

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    ip = local_ip()
    shown = ip if args.host in ("0.0.0.0", "::") else args.host
    print(
        f"XeFlash listening on http://{shown}:{args.port} (LAN: http://{ip}:{args.port})\n"
        f"  model {args.model_id}, ctx {args.ctx}, mtp {engine.ready.get('mtp')}",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        engine.close()


if __name__ == "__main__":
    main()
