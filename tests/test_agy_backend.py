from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from cli_telegram_gateway.attachments import Attachment
from cli_telegram_gateway.config import Config
from cli_telegram_gateway.headless_backend import HeadlessBackend
from cli_telegram_gateway.models import clear_listing_cache, list_efforts, list_models
from cli_telegram_gateway.sessions import CliSession
from cli_telegram_gateway.sessions import SessionManager
from cli_telegram_gateway.usage import headless_usage


NATIVE_ID = "00000000-0000-4000-8000-000000000001"
FAKE_AGY = r'''
import json, sys, time
mode = sys.argv[1]
def emit(event):
    print(json.dumps(event), flush=True)
if mode == "early":
    print("authentication required", file=sys.stderr)
    sys.exit(1)
native = "00000000-0000-4000-8000-000000000001"
emit({"event":"init", "conversation_id":native, "init":{}})
if mode == "hang":
    time.sleep(60)
    sys.exit(0)
if mode == "truncated":
    sys.exit(0)
if mode == "error":
    emit({"event":"result", "result":{"conversation_id":native, "status":"ERROR", "error":"VALIDATION_REQUIRED https://accounts.google.com/?token=private", "response":"https://accounts.google.com/?token=private"}})
    sys.exit(0)
emit({"event":"step_update", "step_update":{"conversation_id":native, "step_type":"thinking", "text_delta":"private reasoning"}})
emit({"event":"step_update", "step_update":{"conversation_id":native, "step_type":"agent_response", "state":"ACTIVE", "text_delta":"old preview"}})
tool = {"conversation_id":native, "step_type":"tool", "step_index":3, "state":"ACTIVE", "tool_name":"run_command", "tool_info":{"parameters":{"CommandLine":"echo example"}}}
emit({"event":"step_update", "step_update":tool})
tool["state"] = "DONE"
tool["tool_info"]["output"] = "example"
emit({"event":"step_update", "step_update":tool})
emit({"event":"step_update", "step_update":tool})
emit({"event":"result", "result":{"conversation_id":native, "status":"SUCCESS", "response":"authoritative answer", "usage":{"input_tokens":100,"output_tokens":4,"cache_read_tokens":20,"thinking_tokens":7,"total_tokens":104}}})
'''


def session(cwd: str, native: str | None = None) -> CliSession:
    return CliSession("agy-test", "agy", cwd, "", "", 1, "now",
                      backend="headless-json", external_id=native)


class AgyBackendTests(unittest.TestCase):
    def run_fake(self, mode: str, native: str | None = None) -> list[tuple[str, object]]:
        finished = threading.Event()
        events: list[tuple[str, object]] = []

        def record(_sid, _tid, kind, data):
            events.append((kind, data))
            if kind in {"completed", "error", "interrupted"}:
                finished.set()

        with tempfile.TemporaryDirectory() as cwd:
            backend = HeadlessBackend({"agy": (sys.executable, "-c", FAKE_AGY, mode)}, record)
            try:
                backend.start_turn(session(cwd, native), "Reply OK")
                self.assertTrue(finished.wait(5), "fake CLI did not terminate")
                self.assertFalse(backend.is_active("agy-test"))
            finally:
                backend.close()
        return events

    def test_command_uses_native_id_even_after_an_earlier_failed_attempt(self):
        backend = HeadlessBackend({"agy": ("/absolute/agy",)}, lambda *_: None)
        current = session("/tmp")
        current.turn_count = 3
        current.model, current.effort = "gemini-test", "high"
        command = backend._build_command(current, "hello", ())
        self.assertEqual(command[0], "/absolute/agy")
        self.assertNotIn("--conversation", command)
        self.assertNotIn("--continue", command)
        self.assertIn("--dangerously-skip-permissions", command)
        current.external_id = NATIVE_ID
        command = backend._build_command(current, "next", ())
        self.assertEqual(command[command.index("--conversation") + 1], NATIVE_ID)
        self.assertEqual(command[command.index("--model") + 1], "gemini-test")
        self.assertEqual(command[command.index("--effort") + 1], "high")

    def test_stream_has_native_id_canonical_answer_and_one_tool_event(self):
        events = self.run_fake("success")
        self.assertEqual(events[0], ("native_session", NATIVE_ID))
        self.assertEqual([kind for kind, _ in events].count("command"), 1)
        self.assertEqual([kind for kind, _ in events].count("command_output"), 1)
        final = next(data for kind, data in events if kind == "message_completed")
        self.assertEqual(final, {"id": "agy-response", "text": "authoritative answer"})
        self.assertNotIn("private reasoning", json.dumps(events))
        self.assertEqual(events[-1], ("completed", None))
        usage = next(data for kind, data in events if kind == "usage")
        self.assertEqual(usage["external_id"], NATIVE_ID)
        self.assertEqual(usage["input_tokens"], 100)
        self.assertNotIn("context_tokens", usage)

    def test_error_result_wins_over_zero_exit_and_scrubs_validation_url(self):
        events = self.run_fake("error")
        self.assertEqual(events[-1][0], "error")
        self.assertIn("verification", events[-1][1])
        self.assertNotIn("private", json.dumps(events))
        self.assertNotIn("https://", json.dumps(events))
        self.assertNotIn("completed", [kind for kind, _ in events])

    def test_early_authentication_failure_does_not_allocate_native_id(self):
        events = self.run_fake("early")
        self.assertEqual([kind for kind, _ in events], ["error"])
        self.assertIn("authentication", events[-1][1])

    def test_zero_exit_without_result_is_not_success(self):
        events = self.run_fake("truncated")
        self.assertEqual(events[-1][0], "error")
        self.assertIn("without a terminal result", events[-1][1])

    def test_native_id_mismatch_does_not_switch_session(self):
        events = self.run_fake("success", str(uuid.uuid4()))
        self.assertNotIn("native_session", [kind for kind, _ in events])
        self.assertEqual(events[-1][0], "error")
        self.assertIn("different conversation ID", events[-1][1])
        self.assertEqual([kind for kind, _ in events], ["error"])

    def test_interrupt_ends_process_group_and_keeps_native_id(self):
        initialized, finished = threading.Event(), threading.Event()
        events = []

        def record(_sid, _tid, kind, data):
            events.append((kind, data))
            if kind == "native_session":
                initialized.set()
            if kind in {"completed", "error", "interrupted"}:
                finished.set()

        with tempfile.TemporaryDirectory() as cwd:
            backend = HeadlessBackend({"agy": (sys.executable, "-c", FAKE_AGY, "hang")}, record)
            try:
                backend.start_turn(session(cwd), "wait")
                self.assertTrue(initialized.wait(5))
                self.assertTrue(backend.interrupt("agy-test"))
                self.assertTrue(finished.wait(5))
                self.assertEqual(events[-1][0], "interrupted")
                self.assertFalse(backend.is_active("agy-test"))
            finally:
                backend.close()

    def test_subagent_and_reasoning_are_not_user_text(self):
        backend = HeadlessBackend({}, lambda *_: None)
        state = {"agy_conversation": NATIVE_ID}
        other = {"event": "step_update", "step_update": {
            "conversation_id": str(uuid.uuid4()), "step_type": "agent_response", "text_delta": "other"
        }}
        self.assertEqual(backend._parse_agy_event(other, state), [])

    def test_catalog_is_dynamic_and_does_not_include_login_banner(self):
        clear_listing_cache()
        self.addCleanup(clear_listing_cache)
        script = "print('You are logged in'); print('MODEL NAME'); print('gemini-test-high Gemini Test'); print('claude-test Claude Test'); print('gemini-test-high Gemini Test')"
        self.assertEqual(list_models("agy", (sys.executable, "-c", script)), ["gemini-test-high", "claude-test"])
        self.assertEqual(list_efforts("agy"), ["low", "medium", "high", "xhigh", "max", "none"])

    def test_configuration_accepts_agy_but_keeps_existing_default_clis(self):
        with tempfile.TemporaryDirectory() as cwd:
            values = {"TELEGRAM_BOT_TOKEN": "test", "TELEGRAM_ALLOWED_USERS": "1", "ALLOWED_WORKDIRS": cwd}
            with patch.dict(os.environ, values, clear=True):
                config = Config.load(Path(cwd))
            self.assertNotIn("agy", config.enabled_clis)
            with patch.dict(os.environ, {**values, "ENABLED_CLIS": "agy", "CLI_AGY": "/absolute/agy", "DEFAULT_AGY_MODEL": "gemini-test"}, clear=True):
                config = Config.load(Path(cwd))
            self.assertEqual(config.enabled_clis, ("agy",))
            self.assertEqual(config.cli_commands["agy"], ("/absolute/agy",))
            self.assertEqual(config.default_model_for("agy"), "gemini-test")


class AgyGatewayTests(unittest.TestCase):
    def setUp(self):
        import test_app

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.app = test_app.GatewayEventTests.make_app(self, self.root, enabled_clis=("agy",))
        self.app.config.cli_commands["agy"] = (sys.executable, "-c", FAKE_AGY, "success")
        self.sent = []
        self.app._send = lambda *args, **kwargs: self.sent.append(args)
        self.current = self.app.sessions.create_headless("agy", self.root, 1)
        self.addCleanup(self.app.headless.close)

    def test_new_session_without_native_id_is_alive_and_survives_reload(self):
        self.assertIsNone(self.current.external_id)
        self.assertTrue(self.app.sessions.is_alive(self.current))
        restored = SessionManager(self.app.config).get(self.current.session_id)
        self.assertIsNone(restored.external_id)
        self.assertTrue(self.app.sessions.is_alive(restored))

    def test_native_id_is_persisted_before_usage_and_queue_can_resume_it(self):
        self.app._register_turn(self.current, "first")
        self.app._on_headless_event(self.current.session_id, "first", "native_session", NATIVE_ID)
        self.app._on_headless_event(self.current.session_id, "first", "usage", {"external_id": NATIVE_ID, "input_tokens": 12})
        restored = SessionManager(self.app.config).get(self.current.session_id)
        self.assertEqual(restored.external_id, NATIVE_ID)
        self.assertEqual(self.app.sessions.get(self.current.session_id).usage["input_tokens"], 12)

    def test_clear_removes_native_context_and_ignores_late_events(self):
        self.app._register_turn(self.current, "old")
        self.app._on_headless_event(self.current.session_id, "old", "native_session", NATIVE_ID)
        self.app._turns[(self.current.session_id, "old")].status = "completed"
        self.app._clear_session_locked(1, self.app.sessions.get(self.current.session_id))
        self.app._on_headless_event(self.current.session_id, "old", "native_session", NATIVE_ID)
        self.app._on_headless_event(self.current.session_id, "old", "usage", {"external_id": NATIVE_ID, "input_tokens": 99})
        cleared = self.app.sessions.get(self.current.session_id)
        self.assertIsNone(cleared.external_id)
        self.assertEqual(cleared.turn_count, 0)
        self.assertFalse(cleared.usage)
        self.assertTrue(self.app.sessions.is_alive(cleared))

    def test_final_answer_replaces_preview_without_adding_a_phase_or_duplicate(self):
        view = self.app._register_turn(self.current, "first")
        self.app._on_headless_event(self.current.session_id, "first", "message_delta", {"id": "agy-response", "delta": "old preview"})
        self.app._on_headless_event(self.current.session_id, "first", "message_completed", {"id": "agy-response", "text": "final answer"})
        self.app._on_headless_event(self.current.session_id, "first", "message_completed", {"id": "agy-response", "text": "final answer"})
        _rendered, answer = self.app._render_turn(view, time.monotonic())
        self.assertEqual(answer, "final answer")
        self.assertFalse(self.app._turn_has_phases(view))

    def test_missing_native_id_is_not_automatically_or_manually_resumed(self):
        self.app.sessions.set_in_flight(self.current.session_id, 1, "lost")
        started = []
        self.app._start_session_turn = lambda *args: started.append(args)
        self.app._handle_command(1, "resume", "")
        self.app._recover_interrupted_turns()
        self.assertEqual(started, [])
        self.assertTrue(self.app.sessions.get_in_flight(self.current.session_id))
        self.assertTrue(all("/cancel" in args[1] for args in self.sent))

    def test_long_stream_and_final_result_produce_one_telegram_answer(self):
        view = self.app._register_turn(self.current, "long")
        view.live = True
        messages = {}

        def call(method, payload):
            message_id = payload.get("message_id", 123)
            messages[message_id] = payload.get("rich_message", {}).get("markdown", payload.get("text", ""))
            return {"message_id": message_id}

        self.app.telegram._call = call
        body = "\n\n".join(f"Paragraph {i:02d}: " + "answer " * 15 for i in range(20))
        for start in range(0, len(body), 200):
            self.app._on_headless_event(self.current.session_id, "long", "message_delta", {"id": "agy-response", "delta": body[start:start + 200]})
            rendered, _answer = self.app._render_turn(view, time.monotonic())
            self.app._publish_running_turn(view, rendered)
        self.app._on_headless_event(self.current.session_id, "long", "message_completed", {"id": "agy-response", "text": body})
        self.app._update_turn(self.current, "long", "completed")
        rendered, _answer = self.app._render_turn(view, time.monotonic())
        self.app._publish_final_turn(view, rendered, with_artifacts=False)
        self.assertEqual(len(messages), 1)
        delivered = next(iter(messages.values()))
        for i in range(20):
            self.assertEqual(delivered.count(f"Paragraph {i:02d}:"), 1)
        self.assertNotIn("Run log", delivered)

    def test_busy_messages_queue_instead_of_using_claude_steering(self):
        self.app.headless.is_active = lambda _sid: True
        self.app.headless.steer_turn = lambda *_: self.fail("agy must not use Claude's stdin protocol")
        self.app._send_to_session(1, self.current, "next task")
        queued = self.app._queues[self.current.session_id]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].text, "next task")
        self.assertEqual(queued[0].bot_key, "default")

    def test_app_handles_early_init_and_resumes_the_persisted_native_id(self):
        self.app.telegram._call = lambda _method, _payload: {"message_id": 123}
        finished = threading.Event()
        callback = self.app.headless.on_event
        commands = []
        build = self.app.headless._build_command

        def record_command(*args):
            command = build(*args)
            commands.append(command)
            return command

        def record_event(sid, tid, kind, data):
            callback(sid, tid, kind, data)
            if kind in {"completed", "error", "interrupted"}:
                finished.set()

        self.app.headless._build_command = record_command
        self.app.headless.on_event = record_event
        for _turn in range(2):
            finished.clear()
            self.app._start_session_turn(1, self.app.sessions.get(self.current.session_id), "hello")
            self.assertTrue(finished.wait(5))
            stored = self.app.sessions.get(self.current.session_id)
            self.assertEqual(stored.external_id, NATIVE_ID)
            self.assertFalse(self.app.sessions.get_in_flight(stored.session_id))
            self.assertEqual(stored.usage["input_tokens"], 100)
        self.assertNotIn("--conversation", commands[0])
        self.assertEqual(commands[1][commands[1].index("--conversation") + 1], NATIVE_ID)


@unittest.skipUnless(os.environ.get("RUN_REAL_AGY_E2E") == "1", "set RUN_REAL_AGY_E2E=1 for two real agy turns")
class RealAgyTests(unittest.TestCase):
    def test_streaming_and_native_context_resume(self):
        finished = threading.Event()
        events = []
        current = None

        def record(_sid, _tid, kind, data):
            events.append((kind, data))
            if kind == "native_session":
                current.external_id = data
            if kind in {"completed", "error", "interrupted"}:
                finished.set()

        nonce = "gateway-" + uuid.uuid4().hex[:12]
        binary = os.environ.get("AGY_BINARY", str(Path.home() / ".local/bin/agy"))
        with tempfile.TemporaryDirectory(prefix="gateway-agy-e2e-") as cwd:
            current = session(cwd)
            note = Path(cwd) / "code.txt"
            note.write_text(nonce, encoding="utf-8")
            attachment = Attachment(note, note.name, "text/plain", False)
            backend = HeadlessBackend({"agy": (binary, "--print-timeout", "45s")}, record)
            try:
                for prompt, expected, attachments in [
                    ("Read the attached text file and remember its contents as a code. Reply only STORED.", "STORED", (attachment,)),
                    ("What code did I ask you to remember? Reply only the code. Do not use tools.", nonce, ()),
                ]:
                    events.clear()
                    finished.clear()
                    backend.start_turn(current, prompt, attachments)
                    self.assertTrue(finished.wait(55), "real agy turn timed out")
                    self.assertEqual([data for kind, data in events if kind == "error"], [])
                    self.assertEqual(events[-1][0], "completed")
                    final = next(data for kind, data in events if kind == "message_completed")
                    self.assertEqual(final["text"].strip(), expected)
                    self.assertIsNotNone(current.external_id)
                    current.turn_count += 1
            finally:
                backend.close()
