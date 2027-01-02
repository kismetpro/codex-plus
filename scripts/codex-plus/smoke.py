"""Exercise a compiled Codex Plus against an isolated, loopback Responses service."""
from contextlib import closing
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

CLI = Path(sys.argv.pop(1)).absolute()
MAIN = "gpt-5.1"
COMPACTOR = "gpt-5-mini"
SUMMARY = "summary-probe-771"
ANSWER = "continuation-probe-482"
LIMIT_MESSAGE = (
    "GPT New: 当前会话已达 100 轮上限，请新开会话继续。上限按历史助手轮数计算，工具调用也可能增加轮数。"
    "本次请求不计分，已有记录仍按会话质量判定。 (HTTP 400, invalid_request_error)"
)
API_LIMIT_MESSAGE = (
    "GPT New: GPT 本会话累计 API 调用次数已达 100 次上限。多子代理并发、工具调用或重试都会分别计次，"
    "不同于助手回复轮数。跨日不清零。请新开会话继续，已有合格记录不受影响。"
    " (HTTP 400, invalid_request_error) (busy: you can retry your request)"
)


class Progress(str):
    """A successful model response that asks for another step in the same turn."""


class StreamFailure:
    """A terminal error delivered over an HTTP 200 event stream."""

    def __init__(self, code="invalid_prompt", message=API_LIMIT_MESSAGE, event="response.failed"):
        self.code = code
        self.message = message
        self.event = event


class PendingResponse:
    """Hold a model request open until a manual interruption has been sent."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()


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
        if isinstance(result, PendingResponse):
            result.entered.set()
            result.release.wait(timeout=30)
            result = ANSWER
        status = result if isinstance(result, int) else 200
        if status != 200:
            mime = "application/json"
            message = self.server.error_message.replace("{seq}", str(seq))
            body = json.dumps({"error": {"code": self.server.error_code, "message": message,
                                         "type": "invalid_request_error"}},
                              ensure_ascii=self.server.escape_unicode)
        elif isinstance(result, StreamFailure):
            mime = "text/event-stream"
            error = {"code": result.code, "message": result.message, "type": "invalid_request_error"}
            event = {"type": result.event}
            if result.event == "error":
                event["error"] = error
            else:
                event["response"] = {"id": f"resp_{seq}", "status": "failed", "error": error}
            body = f"event: {result.event}\ndata: {json.dumps(event)}\n\n"
        else:
            mime = "text/event-stream"
            rid = f"resp_{seq}"
            item = result if isinstance(result, dict) else {
                "type": "message", "role": "assistant", "id": f"msg_{seq}",
                "content": [{"type": "output_text", "text": result}],
            }
            tokens = self.server.first_input_tokens if seq == 1 else 80
            usage = {"input_tokens": tokens, "output_tokens": 4, "total_tokens": tokens + 4}
            events = [
                {"type": "response.created", "response": {"id": rid}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": rid, "usage": usage}},
            ]
            if isinstance(result, Progress):
                item["phase"] = "commentary"
                events[-1]["response"]["end_turn"] = False
            body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
                           for event in events)
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        if status != 200 and self.server.retry_after is not None:
            self.send_header("Retry-After", str(self.server.retry_after))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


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
                    "CODEX_HOME": str(self.official), "CODEX_SQLITE_HOME": str(self.official),
                    "LANG": "C.UTF-8", "TERM": "xterm-256color"}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Responses)
        self.server.requests = []
        self.server.first_input_tokens = 80
        self.server.error_code = "invalid_request_error"
        self.server.error_message = LIMIT_MESSAGE
        self.server.escape_unicode = False
        self.server.retry_after = None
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
# Avoid a background marketplace Git checkout racing temporary home cleanup.
features.plugins = false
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

    def run_exec(self, success, *flags):
        proc = subprocess.run([CLI, "--strict-config", "exec", "--skip-git-repo-check", "--json", *flags, "probe"],
                              cwd=self.project, env=self.env, capture_output=True,
                              text=True, timeout=300, stdin=subprocess.DEVNULL)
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

    def check_workspace(self, expected_threads=2):
        with closing(sqlite3.connect(next(self.plus.glob("state_*.sqlite")))) as db:
            rows = db.execute("select id, cwd from threads where archived = 0").fetchall()
        self.assertEqual(len(rows), expected_threads, rows)
        self.assertEqual({cwd for _, cwd in rows}, {str(self.project)})

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", str(self.home / "socket"), "-f", "/dev/null", *args],
                              cwd=self.project, env=self.env, capture_output=True,
                              text=True, timeout=10).stdout

    def wait_screen(self, expected):
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            self.log = self.tmux("capture-pane", "-p", "-S", "-100")
            if expected in self.log:
                return
            time.sleep(0.25)
        self.fail(f"Missing {expected!r}, requests {self.models()}\n{self.log}")

    def start_tui(self, *flags):
        self.addCleanup(self.tmux, "kill-server")
        self.tmux("new-session", "-d", "-x", "128", "-y", "36",
                  str(CLI), "--no-alt-screen", *flags, "probe")

    def submit(self, message):
        # A burst of keystrokes followed immediately by Enter is treated as a paste.
        self.tmux("send-keys", "-l", message)
        time.sleep(0.3)
        self.tmux("send-keys", "Enter")

    def test_code_mode_host(self):
        # The host must execute JavaScript, even when the entry point is a symlink.
        call = {"type": "custom_tool_call", "name": "exec", "call_id": "host-probe",
                "input": 'text("host-result-" + (63 * 71))'}
        self.configure([call, ANSWER])
        self.run_exec(True, "--model", "gpt-6.3-astra")
        self.assertEqual(len(self.server.requests), 2, self.log)
        outputs = [item["output"] for item in self.server.requests[1]["input"]
                   if item.get("type") == "custom_tool_call_output"
                   and item.get("call_id") == "host-probe"]
        self.assertIn("host-result-4473", json.dumps(outputs), self.log)

    def test_interactive(self):
        self.configure([400, SUMMARY, ANSWER])
        self.start_tui()
        self.wait_screen(ANSWER)
        self.check_recovery()
        self.check_workspace()
        self.assertFalse((self.plus / "app-server-daemon").exists())

    def stream_failure_recovery(self, interactive=False, event="response.failed"):
        self.configure([StreamFailure(event=event), SUMMARY, ANSWER])
        if interactive:
            self.start_tui()
            self.wait_screen(ANSWER)
        else:
            self.run_exec(True)
        self.check_recovery()
        self.check_workspace()

    def test_streamed_invalid_prompt_recovery(self):
        self.stream_failure_recovery()

    def test_interactive_streamed_invalid_prompt_recovery(self):
        self.stream_failure_recovery(interactive=True)

    def test_streamed_error_event_recovery(self):
        self.stream_failure_recovery(event="error")

    def test_interactive_streamed_error_event_recovery(self):
        self.stream_failure_recovery(interactive=True, event="error")

    def test_mixed_failures_recover_repeatedly(self):
        self.configure([403, "summary-forbidden", Progress("step-one"),
                        StreamFailure(), "summary-stream", Progress("step-two"),
                        500, "summary-server", ANSWER])
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, MAIN] * 3, self.log)
        self.assertEqual(len(set(self.ids)), 4, self.log)
        self.assertEqual(self.server.requests[-1]["input"][-1]["content"][-1]["text"], "continue")
        self.check_workspace(4)

    def test_interactive_manual_stop_during_request(self):
        pending = PendingResponse()
        self.addCleanup(pending.release.set)
        self.configure([pending, "must-not-be-sent"])
        self.start_tui()
        self.assertTrue(pending.entered.wait(timeout=30), self.models())
        self.tmux("send-keys", "Escape")
        time.sleep(1)
        pending.release.set()
        time.sleep(1)
        self.log = self.tmux("capture-pane", "-p", "-S", "-100")
        self.assertEqual(self.models(), [MAIN], self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])
        self.check_workspace(1)

    def repeated_limits(self, interactive):
        # There is no user input after the initial prompt. Every fork must use
        # its immediate parent's summary, then submit exactly one "continue".
        self.configure([400, "summary-first", Progress("step-one"),
                        400, "summary-second", Progress("step-two"),
                        400, "summary-third", ANSWER])
        if interactive:
            self.start_tui()
            self.wait_screen(ANSWER)
        else:
            self.run_exec(True)
            self.assertEqual(len(set(self.ids)), 4, self.log)
            self.assertIn(ANSWER, self.log)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, MAIN] * 3, self.log)
        for idx, summary in enumerate(["summary-first", "summary-second", "summary-third"]):
            inputs = self.server.requests[3 * idx + 2]["input"]
            self.assertIn(summary, json.dumps(inputs))
            self.assertEqual(inputs[-1]["content"][-1]["text"], "continue")
        self.check_workspace(4)

    def test_repeated_exec_recovery(self):
        self.repeated_limits(interactive=False)

    def test_repeated_interactive_recovery(self):
        self.repeated_limits(interactive=True)

    def test_tool_step_then_recovery_then_immediate_rejection(self):
        call = {"type": "custom_tool_call", "name": "exec", "call_id": "progress-probe",
                "input": 'text("progress-" + (63 * 71))'}
        self.configure([400, SUMMARY, call, 400, "summary-next", 400, "summary-last", ANSWER])
        self.run_exec(True, "--model", "gpt-6.3-astra")
        self.assertEqual(self.models(), ["gpt-6.3-astra", COMPACTOR, "gpt-6.3-astra"] * 2
                         + [COMPACTOR, "gpt-6.3-astra"], self.log)
        self.assertIn("progress-4473", json.dumps(self.server.requests[3]["input"]))
        self.assertIn("summary-next", json.dumps(self.server.requests[5]["input"]))
        self.assertEqual(len(set(self.ids)), 4, self.log)
        self.assertIn(ANSWER, self.log)
        self.check_workspace(4)

    def test_mid_session_recovery_retries_immediate_rejection(self):
        self.server.error_message = "Simulated provider rejection {seq}"
        self.configure(["first-reply", 400, SUMMARY, 400, "summary-next", ANSWER])
        self.start_tui()
        self.wait_screen("first-reply")
        self.submit("trigger-400")
        self.wait_screen(ANSWER)
        self.assertEqual(self.models(), [MAIN, MAIN, COMPACTOR, MAIN, COMPACTOR, MAIN], self.log)
        self.assertEqual(self.server.requests[3]["input"][-1]["content"][-1]["text"], "continue")
        self.assertIn("trigger-400", json.dumps(self.server.requests[2]["input"]))
        self.check_workspace(3)

    def immediate_failure_limit(self, interactive):
        self.server.error_message = "arbitrary provider rejection"
        self.configure([400] + [SUMMARY, 400] * 10 + ["must-not-be-sent"])
        if interactive:
            self.start_tui()
            self.wait_screen("Automatic recovery stopped after 10")
            # Keep the UI idle long enough to expose an unwanted extra cycle.
            time.sleep(1)
        else:
            self.run_exec(False)
            self.assertEqual(len(set(self.ids)), 11, self.log)
            self.assertIn("turn.failed", self.log)
        self.assertIn("Automatic recovery stopped after 10", self.log)
        self.assertEqual(self.models(), [MAIN] + [COMPACTOR, MAIN] * 10, self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])
        for index in range(2, 21, 2):
            self.assertEqual(self.server.requests[index]["input"][-1]["content"][-1]["text"], "continue")
        self.check_workspace(11)

    def test_exec_stops_after_ten_immediate_failures(self):
        self.immediate_failure_limit(interactive=False)

    def test_interactive_stops_after_ten_immediate_failures(self):
        self.immediate_failure_limit(interactive=True)
        self.server.replies = ["after-manual"]
        self.submit("manual follow-up")
        self.wait_screen("after-manual")
        self.assertEqual(self.models(), [MAIN] + [COMPACTOR, MAIN] * 10 + [MAIN], self.log)

    def progress_resets_failure_limit(self, interactive, tool=False):
        progress = {"type": "custom_tool_call", "name": "exec", "call_id": "reset-probe",
                    "input": 'text("counter-reset-proof")'} if tool else Progress("reset-proof")
        self.configure([400] + [SUMMARY, 400] * 9
                       + [SUMMARY, progress, 400] + [SUMMARY, 400] * 9 + [SUMMARY, ANSWER])
        flags = ["--model", "gpt-6.3-astra"] if tool else []
        if interactive:
            self.start_tui(*flags)
            self.wait_screen(ANSWER)
        else:
            self.run_exec(True, *flags)
            self.assertEqual(len(set(self.ids)), 21, self.log)
        main = "gpt-6.3-astra" if tool else MAIN
        self.assertEqual(self.models(), [main] + [COMPACTOR, main] * 10
                         + [main] + [COMPACTOR, main] * 10, self.log)
        self.assertNotIn("Automatic recovery stopped after 10", self.log)
        self.assertFalse(self.server.replies)
        if tool:
            self.assertIn("counter-reset-proof", json.dumps(self.server.requests[21]["input"]))
        self.check_workspace(21)

    def test_exec_progress_resets_failure_limit(self):
        self.progress_resets_failure_limit(interactive=False)

    def test_interactive_progress_resets_failure_limit(self):
        self.progress_resets_failure_limit(interactive=True)

    def test_tool_progress_resets_failure_limit(self):
        self.progress_resets_failure_limit(interactive=False, tool=True)

    def test_interactive_tool_progress_resets_failure_limit(self):
        self.progress_resets_failure_limit(interactive=True, tool=True)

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
        self.configure([400] + [" "] * 11 + ["must-not-be-sent"])
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN] + [COMPACTOR] * 11, self.log)
        self.assertIn("Context compaction failed after 10 retries (11 attempts)", self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])
        self.assertEqual(len(self.ids), 1)

    def test_recovery(self):
        self.configure([400, SUMMARY, ANSWER])
        self.run_exec(True)
        self.check_recovery()
        self.assertEqual(len(set(self.ids)), 2, self.log)
        self.check_workspace()
        self.assertIn(ANSWER, self.log)

    def test_fuzzy_message(self):
        self.server.error_code = "another_code"
        self.server.error_message = "当前对话轮数已达到上限（ 100 ），请开启新会话。"
        self.server.escape_unicode = True
        self.test_recovery()

    def test_remote_compaction_override(self):
        self.configure([400, SUMMARY, ANSWER])
        with (self.plus / "config.toml").open("a") as f:
            f.write('capabilities.remote_compaction = "v2"\n')
        self.run_exec(True)
        self.check_recovery()

    def test_custom_home(self):
        self.plus = self.home / "plus-custom"
        self.plus.mkdir()
        self.env["CODEX_PLUS_HOME"] = str(self.plus)
        self.test_recovery()

    def test_unrelated_400(self):
        self.server.error_message = "Bad request (HTTP 400, invalid_request_error)"
        self.test_recovery()

    def test_other_turn_limit(self):
        self.server.error_message = "会话轮数上限为 1100 轮。"
        self.test_recovery()

    def test_token_limit(self):
        self.server.error_message = "本轮消息的 token 上限为 100。"
        self.test_recovery()

    def test_context_overflow(self):
        self.server.error_code = "context_length_exceeded"
        self.server.error_message = "Context length exceeded"
        self.test_recovery()

    def test_budget_reached(self):
        self.server.error_code = "budget_reached"
        self.test_recovery()

    def test_model_not_found(self):
        self.server.error_code = "model_not_found"
        self.test_recovery()

    def test_invalid_audio(self):
        self.server.error_code = "invalid_audio"
        self.test_recovery()

    def test_invalid_image(self):
        self.server.error_message = "The image data you provided does not represent a valid image"
        self.test_recovery()

    def test_content_policy_400(self):
        self.server.error_code = "content_policy_violation"
        self.test_recovery()

    def test_misalignment_400(self):
        self.server.error_code = "misalignment_policy_violation"
        self.test_recovery()

    def test_interactive_unrelated_400(self):
        self.server.error_message = "Unrelated provider rejection"
        self.test_interactive()

    def test_interactive_misalignment_400(self):
        self.server.error_code = "misalignment_policy_violation"
        self.test_interactive()

    def test_ephemeral(self):
        self.configure([400])
        self.run_exec(False, "--ephemeral")
        self.assertEqual(self.models(), [MAIN], self.log)

    def test_fallback_model(self):
        self.configure([400, SUMMARY, ANSWER], override=False)
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN, MAIN, MAIN], self.log)

    def test_compact_failure(self):
        self.configure([400] + [400] * 11 + ["must-not-be-sent"])
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN] + [COMPACTOR] * 11, self.log)
        self.assertIn("Context compaction failed after 10 retries (11 attempts)", self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])
        self.assertEqual(len(self.ids), 1)
        self.check_workspace(1)

    def test_continuation_failure(self):
        self.configure([400, SUMMARY, 400] + [400] * 11 + ["must-not-be-sent"])
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, MAIN] + [COMPACTOR] * 11, self.log)
        self.assertIn("Context compaction failed after 10 retries (11 attempts)", self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])
        self.assertEqual(len(self.ids), 2)
        self.check_workspace(2)

    def test_compaction_recovers_after_provider_errors(self):
        self.configure([400, 400, 500, 429, SUMMARY, ANSWER])
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN] + [COMPACTOR] * 4 + [MAIN], self.log)
        self.assertEqual(len(set(self.ids)), 2, self.log)
        self.assertIn("Retrying 3/10", self.log)
        self.assertEqual(self.server.requests[-1]["input"][-1]["content"][-1]["text"], "continue")
        self.check_workspace()

    def test_compaction_retries_empty_summary_then_recovers(self):
        self.configure([400, " ", SUMMARY, ANSWER])
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, COMPACTOR, MAIN], self.log)
        self.assertIn("Retrying 1/10", self.log)
        self.assertEqual(len(set(self.ids)), 2, self.log)
        self.check_workspace()

    def test_interactive_compaction_retries(self):
        self.configure([400, 500, 400, SUMMARY, ANSWER])
        self.start_tui()
        self.wait_screen(ANSWER)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, COMPACTOR, COMPACTOR, MAIN], self.log)
        self.assertEqual(self.server.requests[-1]["input"][-1]["content"][-1]["text"], "continue")
        self.check_workspace()

    def test_automatic_compaction_retries(self):
        self.server.first_input_tokens = 140_000
        self.configure(["first-reply", 400, 500, SUMMARY, ANSWER],
                       extra="model_auto_compact_token_limit = 100000")
        self.start_tui()
        self.wait_screen("first-reply")
        self.submit("follow-up")
        self.wait_screen(ANSWER)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, COMPACTOR, COMPACTOR, MAIN], self.log)
        self.check_workspace(1)

    def test_manual_compaction_retries(self):
        self.configure(["first-reply", 400, 500, SUMMARY, ANSWER])
        self.start_tui()
        self.wait_screen("first-reply")
        self.submit("/compact")
        self.wait_screen("Context compacted")
        self.submit("follow-up")
        self.wait_screen(ANSWER)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, COMPACTOR, COMPACTOR, MAIN], self.log)
        self.check_workspace(1)

    def test_post_turn_compaction_retries_empty_summary(self):
        self.server.first_input_tokens = 140_000
        self.configure([ANSWER, " ", SUMMARY], extra="""
model_auto_compact_token_limit = 100000
model_post_turn_compact_threshold_percent = 50
""")
        self.start_tui()
        self.wait_screen("Context compacted")
        self.assertEqual(self.models(), [MAIN, COMPACTOR, COMPACTOR], self.log)
        self.assertFalse(self.server.replies)
        self.check_workspace(1)

    def test_compaction_retry_budget_resets_for_next_recovery(self):
        self.configure([400, 400, SUMMARY, Progress("step-one"),
                        400, 400, "summary-next", ANSWER])
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN, COMPACTOR, COMPACTOR, MAIN] * 2, self.log)
        self.assertEqual(self.log.count("Retrying 1/10"), 2, self.log)
        self.assertNotIn("Retrying 2/10", self.log)
        self.assertEqual(len(set(self.ids)), 3, self.log)
        self.check_workspace(3)

    def test_interactive_compaction_retry_can_be_interrupted(self):
        self.server.retry_after = 2
        self.configure([400, 400, SUMMARY, ANSWER])
        self.start_tui()
        self.wait_screen("Retrying 1/10")
        self.tmux("send-keys", "Escape")
        time.sleep(3)
        self.assertEqual(self.models(), [MAIN, COMPACTOR], self.log)
        self.assertEqual(self.server.replies, [SUMMARY, ANSWER])
        self.check_workspace(1)

    def test_disabled(self):
        self.configure([400], extra="auto_recover_400 = false")
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN], self.log)

    def test_unrelated_error(self):
        self.configure([403, SUMMARY, ANSWER])
        self.run_exec(True)
        self.check_recovery()
        self.check_workspace()

    def test_server_error(self):
        self.configure([500, SUMMARY, ANSWER])
        self.run_exec(True)
        self.check_recovery()
        self.check_workspace()

    def test_rate_limit_error(self):
        self.configure([429, SUMMARY, ANSWER])
        self.run_exec(True)
        self.check_recovery()
        self.check_workspace()

    def test_disabled_streamed_error(self):
        self.configure([StreamFailure(), "must-not-be-sent"], extra="auto_recover_400 = false")
        self.run_exec(False)
        self.assertEqual(self.models(), [MAIN], self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])

    def test_success(self):
        self.configure([ANSWER])
        self.run_exec(True)
        self.assertEqual(self.models(), [MAIN], self.log)

    def test_interactive_success_stays_stopped(self):
        self.configure([ANSWER, "must-not-be-sent"])
        self.start_tui()
        self.wait_screen(ANSWER)
        time.sleep(1)
        self.assertEqual(self.models(), [MAIN], self.log)
        self.assertEqual(self.server.replies, ["must-not-be-sent"])
        self.check_workspace(1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
