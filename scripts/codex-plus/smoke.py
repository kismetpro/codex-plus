"""Exercise a compiled Codex Plus against an isolated, loopback Responses service."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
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
        # The interactive UI also starts an independent task title request.
        if "Generate a concise, single-line task title" in json.dumps(req.get("input", [])):
            seq, result = "title", "Test recovery"
        else:
            self.server.requests.append(req)
            seq = len(self.server.requests)
            result = self.server.replies.pop(0) if self.server.replies else 409
        status = result if isinstance(result, int) else 200
        if status != 200:
            mime = "application/json"
            body = json.dumps({"error": {"code": self.server.error_code,
                                         "message": f"Simulated provider rejection {seq}"}})
        else:
            mime = "text/event-stream"
            rid = f"resp_{seq}"
            item = {"type": "message", "role": "assistant", "id": f"msg_{seq}",
                    "content": [{"type": "output_text", "text": result}]}
            tokens = self.server.first_input_tokens if seq == 1 else 80
            usage = {"input_tokens": tokens, "output_tokens": 4, "total_tokens": tokens + 4}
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
        self.server.first_input_tokens = 80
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

    def check_workspace(self):
        with sqlite3.connect(next(self.plus.glob("state_*.sqlite"))) as db:
            rows = db.execute("select id, cwd from threads where archived = 0").fetchall()
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual({cwd for _, cwd in rows}, {str(self.project)})

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", str(self.home / "socket"), "-f", "/dev/null", *args],
                              cwd=self.project, env=self.env, capture_output=True,
                              text=True, timeout=10).stdout

    def wait_screen(self, expected):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            self.log = self.tmux("capture-pane", "-p", "-S", "-100")
            if expected in self.log:
                return
            time.sleep(0.25)
        self.fail(f"Missing {expected!r}, requests {self.models()}\n{self.log}")

    def start_tui(self):
        self.addCleanup(self.tmux, "kill-server")
        self.tmux("new-session", "-d", "-x", "128", "-y", "36",
                  str(CLI), "--no-alt-screen", "probe")

    def submit(self, message):
        # A burst of keystrokes followed immediately by Enter is treated as a paste.
        self.tmux("send-keys", "-l", message)
        time.sleep(0.3)
        self.tmux("send-keys", "Enter")

    def test_interactive(self):
        self.configure([400, SUMMARY, ANSWER])
        self.start_tui()
        self.wait_screen(ANSWER)
        self.check_recovery()
        self.check_workspace()
        self.assertFalse((self.plus / "app-server-daemon").exists())

    def test_mid_session_recovery_stops_after_one_attempt(self):
        self.configure(["first-reply", 400, SUMMARY, 400, "after-manual"])
        self.start_tui()
        self.wait_screen("first-reply")
        self.submit("trigger-400")
        self.wait_screen("Simulated provider rejection 4")
        self.submit("manual follow-up")
        self.wait_screen("after-manual")
        self.assertEqual(self.models(), [MAIN, MAIN, COMPACTOR, MAIN, MAIN], self.log)
        self.assertEqual(self.server.requests[3]["input"][-1]["content"][-1]["text"], "continue")
        self.assertIn("trigger-400", json.dumps(self.server.requests[2]["input"]))
        self.check_workspace()

    def test_manual_compact(self):
        self.configure(["first-reply", SUMMARY, ANSWER])
        self.start_tui()
        self.wait_screen("first-reply")
        self.submit("/compact")
        self.wait_screen("Context compacted")
        self.submit("follow-up")
        self.wait_screen(ANSWER)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, MAIN], self.log)
        self.assertIn(SUMMARY, json.dumps(self.server.requests[2]["input"]))

    def test_automatic_compact(self):
        self.server.first_input_tokens = 140_000
        self.configure(["first-reply", SUMMARY, ANSWER], extra="model_auto_compact_token_limit = 100000")
        self.start_tui()
        self.wait_screen("first-reply")
        self.submit("follow-up")
        self.wait_screen(ANSWER)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, MAIN], self.log)
        self.assertIn(SUMMARY, json.dumps(self.server.requests[2]["input"]))

    def test_home_is_not_an_official_project(self):
        self.project = self.home
        self.test_success()

    def test_empty_summary(self):
        self.configure([400, " "])
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN, COMPACTOR], self.log)
        self.assertEqual(len(self.ids), 1)

    def test_recovery(self):
        self.configure([400, SUMMARY, ANSWER])
        self.run_exec(True)
        self.check_recovery()
        self.assertEqual(len(set(self.ids)), 2, self.log)
        self.check_workspace()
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
