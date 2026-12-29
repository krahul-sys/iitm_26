"""A stand-in for a language-model service. It speaks both API formats and does what the test tells it to.
It is not a model: it only proves that the connection, the limits and the rules around a model work."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class StandIn:
    """`script(turn, seen)` returns ("say", text) | ("look", name, arguments) | ("error", status, text)."""

    def __init__(self, script):
        self.script, self.requests, self.headers = script, [], []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                outer.headers.append(dict(self.headers))
                step = outer.script(len(outer.requests), body)
                status, extra = 200, {}
                if step[0] == "error":
                    status, data, extra = step[1], {"error": {"message": step[2]}}, {"retry-after": "0"}
                elif self.path.endswith("/v1/messages"):
                    block = {"type": "text", "text": step[1]} if step[0] == "say" else {"type": "tool_use", "id": f"t{len(outer.requests)}", "name": step[1], "input": step[2]}
                    data = {"content": [block], "usage": {"input_tokens": 100, "output_tokens": 10}}
                else:
                    message = {"role": "assistant", "content": step[1]} if step[0] == "say" else {"role": "assistant", "content": None, "extra_field": "keep me", "tool_calls": [
                        {"id": f"t{len(outer.requests)}", "type": "function", "function": {"name": step[1], "arguments": json.dumps(step[2])}}]}
                    data = {"choices": [{"message": message}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}
                payload = json.dumps(data).encode()
                self.send_response(status)
                for k, v in {"Content-Type": "application/json", "Content-Length": str(len(payload)), **extra}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
