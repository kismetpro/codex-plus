"""Exercise a compiled Codex Plus against an isolated, loopback Responses service."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

CLI = Path(sys.argv.pop(1)).resolve()
MAIN = "gpt-5.1"
COMPACTOR = "gpt-5-mini"
SUMMARY = "summary-probe-771"
ANSWER = "continuation-probe-482"


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if not self.path.endswith("/responses"):
            self.send_error(404)
            return
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(req)
        seq = len(self.server.requests)
        result = self.server.replies.pop(0) if self.server.replies else 409
        status = result if isinstance(result, int) else 200
        if status != 200:
            mime = "application/json"
            body = json.dumps({"error": {"code": self.server.error_code,
                                         "message": "Simulated provider rejection"}})
        else:
            mime = "text/event-stream"
            rid = f"resp_{seq}"
            item = {"type": "message", "role": "assistant", "id": f"msg_{seq}",
                    "content": [{"type": "output_text", "text": result}]}
            usage = {"input_tokens": 80, "output_tokens": 4, "total_tokens": 84}
            events = [
                {"type": "response.created", "response": {"id": rid}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": rid, "usage": usage}},
            ]
            body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                           for event in events)
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Smoke(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.project = self.home / "workspace"
        self.project.mkdir()
        self.plus = self.home / ".codex-plus"
        self.plus.mkdir()
        self.official = self.home / ".codex"
        self.official.mkdir()
        self.trap = self.official / "config.toml"
        self.trap.write_text("intentionally invalid TOML")
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
                    "CODEX_HOME": str(self.official), "LANG": "C.UTF-8", "TERM": "xterm-256color"}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Responses)
        self.server.requests = []
        self.server.error_code = "invalid_request_error"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def configure(self, replies, override=True, extra=""):
        self.server.replies = replies
        model = f'compact_model = "{COMPACTOR}"' if override else ""
        (self.plus / "config.toml").write_text(f"""
model = "{MAIN}"
model_provider = "mock"
check_for_update_on_startup = false
compact_prompt = "Write summary-probe now."
{model}
{extra}
[projects."{self.project}"]
trust_level = "trusted"
[model_providers.mock]
name = "Loopback"
base_url = "http://127.0.0.1:{self.server.server_port}/v1"
wire_api = "responses"
supports_websockets = false
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
""")

    def run_exec(self, success):
        proc = subprocess.run([CLI, "exec", "--skip-git-repo-check", "--json", "probe"],
                              cwd=self.project, env=self.env, capture_output=True,
                              text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.log = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode == 0, success, self.log)
        events = [json.loads(line) for line in proc.stdout.splitlines()]
        self.ids = [e["thread_id"] for e in events if e["type"] == "thread.started"]
        self.assertEqual(list(self.official.iterdir()), [self.trap])
        self.assertEqual(self.trap.read_text(), "intentionally invalid TOML")

    def models(self):
        return [r["model"] for r in self.server.requests]

    def check_recovery(self):
        self.assertEqual(self.models(), [MAIN, COMPACTOR, MAIN], self.log)
        self.assertIn("Write summary-probe now.", json.dumps(self.server.requests[1]))
        inputs = self.server.requests[2]["input"]
        self.assertIn(SUMMARY, json.dumps(inputs))
        self.assertEqual(inputs[-1]["content"][-1]["text"], "continue")

    def test_recovery(self):
        self.configure([400, SUMMARY, ANSWER])
        self.run_exec(True)
        self.check_recovery()
        self.assertEqual(len(set(self.ids)), 2, self.log)
        self.assertIn(ANSWER, self.log)

    def test_context_overflow(self):
        self.server.error_code = "context_length_exceeded"
        self.test_recovery()

    def test_fallback_model(self):
        self.configure([400, SUMMARY, ANSWER], override=False)
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN, MAIN, MAIN], self.log)

    def test_compact_failure(self):
        self.configure([400, 400])
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN, COMPACTOR], self.log)
        self.assertEqual(len(self.ids), 1)

    def test_continuation_failure(self):
        self.configure([400, SUMMARY, 400])
        self.run_exec(False)
        self.check_recovery()
        self.assertEqual(len(self.ids), 2)

    def test_disabled(self):
        self.configure([400], extra="auto_recover_400 = false")
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN], self.log)

    def test_unrelated_error(self):
        self.configure([403])
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN], self.log)

    def test_success(self):
        self.configure([ANSWER])
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN], self.log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
