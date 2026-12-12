#!/usr/bin/env python3
"""OpenAI-compatible embedding proxy for a local Ollama model.

The Stratum schema needs 1536 dimensions. Ollama's small embedding models return
fewer, so this proxy pads the vector with zeros and renormalizes it. Zero padding
does not change cosine similarity, and it lets both Stratum services use their
normal OpenAI adapter without a cloud key.

Run this before the evaluation stack. It is a local development tool only.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def ollama_embeddings(base_url: str, model: str, texts: list[str]) -> list[list[float]]:
    body = json.dumps({"model": model, "input": texts}).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/embed",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = json.loads(response.read())
    vectors = payload.get("embeddings")
    if not isinstance(vectors, list) or len(vectors) != len(texts):
        raise ValueError("Ollama returned an unexpected embedding payload")
    return vectors


def ollama_embedding_one(base_url: str, model: str, text: str) -> list[float]:
    body = json.dumps({"model": model, "prompt": text}).encode("utf-8")
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/embeddings",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        payload = json.loads(response.read())
    vector = payload.get("embedding")
    if not isinstance(vector, list):
        raise ValueError("Ollama returned no embedding")
    return vector


def pad(vector: list[float], dim: int) -> list[float]:
    if len(vector) > dim:
        raise ValueError(f"model returned {len(vector)} dimensions, expected at most {dim}")
    padded = [float(value) for value in vector] + [0.0] * (dim - len(vector))
    norm = math.sqrt(sum(value * value for value in padded))
    if norm == 0:
        padded[0] = 1.0
        return padded
    return [value / norm for value in padded]


def embed(texts: list[str], base_url: str, model: str, dim: int) -> list[list[float]]:
    try:
        vectors = ollama_embeddings(base_url, model, texts)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        vectors = [ollama_embedding_one(base_url, model, text) for text in texts]
    return [pad(vector, dim) for vector in vectors]


class Handler(BaseHTTPRequestHandler):
    server_version = "stratum-embedding-proxy/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] in ("/healthz", "/health"):
            self._json(200, {"status": "ok", "model": self.server.model})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path.split("?", 1)[0] not in ("/v1/embeddings", "/embeddings"):
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            raw_input = payload.get("input")
            texts = [raw_input] if isinstance(raw_input, str) else raw_input
            if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
                raise ValueError("input must be a string or a list of strings")
            vectors = embed(texts, self.server.ollama_url, self.server.model, self.server.dim)
            data = [
                {"object": "embedding", "index": index, "embedding": vector}
                for index, vector in enumerate(vectors)
            ]
            self._json(
                200,
                {
                    "object": "list",
                    "data": data,
                    "model": self.server.model,
                    "usage": {"prompt_tokens": 0, "total_tokens": 0},
                },
            )
        except Exception as exc:
            self._json(502, {"error": {"message": str(exc), "type": "embedding_proxy_error"}})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--model", default="nomic-embed-text")
    parser.add_argument("--dim", type=int, default=1536)
    args = parser.parse_args()
    if args.dim <= 0:
        print("--dim must be positive", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.ollama_url = args.ollama_url
    server.model = args.model
    server.dim = args.dim
    print(
        f"embedding proxy on http://{args.host}:{args.port}/v1 "
        f"(Ollama {args.ollama_url}, model {args.model}, dim {args.dim})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
