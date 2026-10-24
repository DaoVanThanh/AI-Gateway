"""Deterministic OpenAI HTTP fixture. Never contacts external providers."""
import argparse
import json
import time
from uuid import uuid4
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # Request bodies and credentials never belong in test logs.

    def reply(self, status, value):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/health", "/v1/models"):
            self.reply(200, {"data": [{"id": "staging-worker", "object": "model"}]})
        else:
            self.reply(404, {"error": {"message": "Unknown mock endpoint"}})

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if self.path == "/v1/chat/completions":
            text = json.dumps(data.get("messages", []), ensure_ascii=False)
            if "fixture-private-error" in text:
                return self.reply(400, {"error": {"message": "privacy-sentinel-private-prompt private-tool-argument raw-user-label sk-private-credential https://provider.invalid/?key=sk-private-credential " + text, "type": "invalid_request_error"}})
            if data["model"] == "staging-worker" and "fallback-safe" in text:
                return self.reply(503, {"error": {"message": "fixture provider unavailable", "type": "server_error"}})
            if "fixture-fail-supervisor" in text and data["model"].startswith("staging-supervisor"):
                return self.reply(503, {"error": {"message": "fixture provider unavailable", "type": "server_error"}})
            for marker, status in (("fixture-auth-error", 401), ("fixture-parameter-error", 400)):
                if marker in text:
                    return self.reply(status, {"error": {"message": "fixture rejected", "type": "invalid_request_error"}})
            content = "Contact test.user@example.com"
            if "fixture-echo" in text:
                content = text  # The only way to see what actually reached a provider: this fixture keeps no log.
            if data.get("response_format") and data["model"] == "staging-gemini":
                if "fixture-classifier-error" in text:
                    return self.reply(503, {"error": {"message": "fixture classifier unavailable", "type": "server_error"}})
                if "fixture-classifier-slow" in text:
                    time.sleep(3)
                content = json.dumps({"tier": "REASONING" if "Chứng minh" in text else "SIMPLE"})
            if data.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"id": "fixture-" + uuid4().hex, "object": "chat.completion.chunk", "created": 1,
                    "model": data["model"], "choices": [{"index": 0, "delta": {"content": "private@example.com"}, "finish_reason": None}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.flush()
                if "fixture-stream-hold" in text:
                    time.sleep(3)
                if "fixture-stream-fail" not in text:
                    chunk["choices"][0].update(delta={}, finish_reason="stop")
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())
                return
            self.reply(200, {
                "id": "chatcmpl-" + uuid4().hex, "object": "chat.completion", "created": 1,
                "model": data["model"], "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
            })
        elif self.path == "/v1/embeddings":
            inputs = data.get("input", "")
            count = len(inputs) if isinstance(inputs, list) else 1
            dimensions = data.get("dimensions", 1536)
            self.reply(200, {"object": "list", "model": data["model"], "data": [
                {"object": "embedding", "index": i, "embedding": [0.125] * dimensions}
                for i in range(count)], "usage": {"prompt_tokens": count, "total_tokens": count}})
        else:
            self.reply(404, {"error": {"message": "Unknown mock endpoint"}})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()
