#!/usr/bin/env python3
"""exask - Extractive QA sidecar using a HuggingFace SQuAD model.

Serves a tiny HTTP API on localhost:8084.

Usage:
  exask.py serve [--host HOST] [--port PORT] [--model MODEL_NAME]

API:
  POST /query  {"question": "...", "context": "..."}
  -> {"answer": "...", "start": N, "end": N, "score": FLOAT}
"""

from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import torch
from transformers import AutoModelForQuestionAnswering, AutoTokenizer


class QAEngine:
    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self.tokenizer = AutoTokenizer.from_pretrained(model_name)
        self.model = AutoModelForQuestionAnswering.from_pretrained(model_name)
        self.model.eval()

    def answer(self, question: str, context: str) -> dict[str, object]:
        inputs = self.tokenizer(
            question,
            context,
            return_tensors="pt",
            truncation=True,
            max_length=1024,
        )
        with torch.no_grad():
            outputs = self.model(**inputs)
        start = int(torch.argmax(outputs.start_logits, dim=1)[0])
        end = int(torch.argmax(outputs.end_logits, dim=1)[0])
        if end < start:
            end = start
        tokens = inputs["input_ids"][0][start : end + 1]
        text = self.tokenizer.decode(tokens, skip_special_tokens=True)
        # Compute confidence score as sum of max start and end logits
        max_start_logit = float(torch.max(outputs.start_logits, dim=1)[0])
        max_end_logit = float(torch.max(outputs.end_logits, dim=1)[0])
        score = max_start_logit + max_end_logit
        return {"answer": text, "start": start, "end": end, "score": score}


class Handler(BaseHTTPRequestHandler):
    engine: QAEngine

    def log_message(self, format: str, *args: object) -> None:
        print(f"[exask] {format % args}", file=sys.stderr)

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        if self.path != "/query":
            self._send(404, {"error": "unknown path"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            request = json.loads(raw.decode("utf-8"))
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid JSON"})
            return

        question = request.get("question", "")
        context = request.get("context", "")
        if not question:
            self._send(400, {"error": "missing question"})
            return
        if not context:
            self._send(400, {"error": "missing context"})
            return

        try:
            result = self.engine.answer(question, context)
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": str(exc)})
            return
        self._send(200, result)


def serve(host: str, port: int, model_name: str) -> int:
    print(f"[exask] loading {model_name} ...", file=sys.stderr)
    Handler.engine = QAEngine(model_name)
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"[exask] listening on {host}:{port}", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("[exask] shutting down", file=sys.stderr)
    finally:
        httpd.server_close()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="exask QA sidecar")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the HTTP QA server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8084)
    p_serve.add_argument("--model", default="deepset/minilm-uncased-squad2")

    args = parser.parse_args()
    if args.command == "serve":
        raise SystemExit(serve(args.host, args.port, args.model))


if __name__ == "__main__":
    main()