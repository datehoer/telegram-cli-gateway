from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cli_telegram_gateway.attachments import Attachment
from cli_telegram_gateway.app import GatewayApp
from cli_telegram_gateway.config import Config
from cli_telegram_gateway.headless_backend import HeadlessBackend, HeadlessBackendError
from cli_telegram_gateway.models import list_efforts, list_models
from cli_telegram_gateway.sessions import CliSession, SessionManager
from cli_telegram_gateway.usage import headless_usage


NATIVE_ID = "session-00000000-0000-4000-8000-000000000001"
FAKE_DSH = r'''
import json, sys
def emit(value):
    print(json.dumps(value), flush=True)
args = sys.argv[1:]
native = args[args.index("--session-id") + 1] if "--session-id" in args else "session-00000000-0000-4000-8000-000000000001"
mode = "error" if "FAIL_DSH" in args[-1] else "success"
emit({"type":"session", "sessionId":native, "cwd":"/tmp"})
if mode == "error":
    emit({"type":"error", "message":"authentication required: https://private.example/?token=secret"})
    sys.exit(1)
emit({"type":"status", "phase":"turn_start", "turn":1})
emit({"type":"thinking", "text":"working"})
emit({"type":"tool_call", "callId":"call-1", "tool":"bash", "input":{"command":"printf example"}})
emit({"type":"tool_result", "callId":"call-1", "status":"completed", "result":"example"})
emit({"type":"text", "text":"draft"})
emit({"type":"status", "phase":"step_end", "turn":1, "step":1, "usage":{"inputTokens":100,"outputTokens":4,"cacheReadTokens":20,"cacheWriteTokens":3,"totalTokens":127}})
emit({"type":"status", "phase":"turn_end", "turn":1, "reason":{"kind":"completed"}})
emit({"type":"final", "sessionId":native, "reason":{"kind":"completed"}, "text":"authoritative answer"})
'''


def dsh_session(cwd: str, native_id: str | None = None) -> CliSession:
    return CliSession(
        "dsh-test", "dsh", cwd, "", "", 1, "now",
        backend="headless-json", external_id=native_id,
    )


class DshBackendTests(unittest.TestCase):
    def test_command_uses_native_headless_protocol_and_resumes_session(self) -> None:
        backend = HeadlessBackend({"dsh": ("/absolute/dsh",)}, lambda *_args: None)
        current = dsh_session("/tmp")
        attachment = Attachment(Path("/tmp/note.txt"), "note.txt", "text/plain", False)

        command = backend._build_command(current, "read it", (attachment,))
        self.assertEqual(command[0], "/absolute/dsh")
        self.assertIn(("--profile", "headless"), zip(command, command[1:]))
        self.assertIn("--json", command)
        self.assertIn(("--permission-mode", "danger-full-access"), zip(command, command[1:]))
        self.assertIn(("--approval-policy", "never"), zip(command, command[1:]))
        self.assertNotIn("--session-id", command)
        self.assertIn("/tmp/note.txt", command[-1])

        current.external_id = NATIVE_ID
        resumed = backend._build_command(current, "continue", ())
        self.assertEqual(resumed[resumed.index("--session-id") + 1], NATIVE_ID)

    def test_dsh_rejects_gateway_owned_model_or_effort_overrides(self) -> None:
        backend = HeadlessBackend({"dsh": ("dsh",)}, lambda *_args: None)
        current = dsh_session("/tmp")
        current.model = "deepseek-v4-pro"
        with self.assertRaises(HeadlessBackendError):
            backend._build_command(current, "hello", ())

    def test_stream_persists_native_id_usage_tools_and_authoritative_answer(self) -> None:
        finished = threading.Event()
        events: list[tuple[str, object]] = []

        def record(_session_id: str, _turn_id: str, kind: str, data: object) -> None:
            events.append((kind, data))
            if kind in {"completed", "error", "interrupted"}:
                finished.set()

        with tempfile.TemporaryDirectory() as cwd:
            backend = HeadlessBackend({"dsh": (sys.executable, "-c", FAKE_DSH)}, record)
            try:
                backend.start_turn(dsh_session(cwd), "hello")
                self.assertTrue(finished.wait(5))
            finally:
                backend.close()

        self.assertEqual(events[0], ("native_session", NATIVE_ID))
        self.assertEqual([kind for kind, _data in events].count("command"), 1)
        self.assertEqual([kind for kind, _data in events].count("command_output"), 1)
        self.assertIn(("thinking", "working"), events)
        self.assertIn(("message_delta", {"id": "dsh-response", "delta": "draft"}), events)
        self.assertIn(("message_completed", {"id": "dsh-response", "text": "authoritative answer"}), events)
        usage = next(data for kind, data in events if kind == "usage")
        self.assertEqual(usage["external_id"], NATIVE_ID)
        self.assertEqual(usage["context_tokens"], 123)
        self.assertEqual(events[-1], ("completed", None))

    def test_structured_error_is_categorized_without_forwarding_url(self) -> None:
        finished = threading.Event()
        events: list[tuple[str, object]] = []

        def record(_session_id: str, _turn_id: str, kind: str, data: object) -> None:
            events.append((kind, data))
            if kind in {"completed", "error", "interrupted"}:
                finished.set()

        with tempfile.TemporaryDirectory() as cwd:
            backend = HeadlessBackend({"dsh": (sys.executable, "-c", FAKE_DSH)}, record)
            try:
                backend.start_turn(dsh_session(cwd), "FAIL_DSH")
                self.assertTrue(finished.wait(5))
            finally:
                backend.close()
        self.assertEqual(events[-1][0], "error")
        self.assertIn("authentication", str(events[-1][1]))
        self.assertNotIn("https://", json.dumps(events))
        self.assertNotIn("secret", json.dumps(events))

    def test_catalog_does_not_pretend_headless_can_switch_models(self) -> None:
        self.assertEqual(list_models("dsh", ("/no/such/dsh",)), [])
        self.assertEqual(list_efforts("dsh"), [])

    def test_usage_maps_dsh_step_totals(self) -> None:
        usage = headless_usage("dsh", {
            "type": "status", "phase": "step_end",
            "usage": {"inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 5, "totalTokens": 17},
        })
        self.assertEqual(usage["context_tokens"], 15)
        self.assertEqual(usage["total_tokens"], 17)


class DshGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        config = Config(
            project_dir=root,
            bot_token="test",
            allowed_user_ids=frozenset({1}),
            allow_groups=False,
            allowed_roots=(root,),
            default_workdir=root,
            cli_commands={name: ("/bin/sh",) for name in ("claude", "codex", "grok", "pi", "dsh")},
            poll_timeout=1,
            enabled_clis=("dsh",),
        )
        self.app = GatewayApp(config)
        self.addCleanup(self.app.headless.close)
        self.current = self.app.sessions.create_headless("dsh", root, 1)

    def test_new_dsh_session_is_alive_before_native_id_and_survives_reload(self) -> None:
        self.assertIsNone(self.current.external_id)
        self.assertTrue(self.app.sessions.is_alive(self.current))
        restored = SessionManager(self.app.config).get(self.current.session_id)
        self.assertIsNone(restored.external_id)
        self.assertTrue(self.app.sessions.is_alive(restored))

    def test_native_id_is_persisted_and_final_replaces_preview_without_duplication(self) -> None:
        view = self.app._register_turn(self.current, "turn")
        self.app._on_headless_event(self.current.session_id, "turn", "native_session", NATIVE_ID)
        self.app._on_headless_event(self.current.session_id, "turn", "message_delta", {"id": "dsh-response", "delta": "draft"})
        self.app._on_headless_event(self.current.session_id, "turn", "message_completed", {"id": "dsh-response", "text": "final answer"})
        self.app._on_headless_event(self.current.session_id, "turn", "message_completed", {"id": "dsh-response", "text": "final answer"})
        _rendered, answer = self.app._render_turn(view, time.monotonic())
        self.assertEqual(answer, "final answer")
        self.assertFalse(self.app._turn_has_phases(view))
        self.assertEqual(self.app.sessions.get(self.current.session_id).external_id, NATIVE_ID)

    def test_model_and_effort_commands_report_native_profile_ownership(self) -> None:
        sent: list[str] = []
        self.app._send = lambda _chat_id, text, *args, **kwargs: sent.append(text)  # type: ignore[method-assign]
        self.app._handle_command(1, "model", "deepseek-v4-pro")
        self.app._handle_command(1, "effort", "high")
        stored = self.app.sessions.get(self.current.session_id)
        self.assertIsNone(stored.model)
        self.assertIsNone(stored.effort)
        self.assertIn("native profile", sent[0])
        self.assertIn("native profile", sent[1])


class DshConfigTests(unittest.TestCase):
    def test_default_config_enables_dsh_and_accepts_an_absolute_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as cwd:
            values = {
                "TELEGRAM_BOT_TOKEN": "test",
                "TELEGRAM_ALLOWED_USERS": "1",
                "ALLOWED_WORKDIRS": cwd,
                "CLI_DSH": "/absolute/dsh",
            }
            with patch.dict(os.environ, values, clear=True):
                config = Config.load(Path(cwd))
        self.assertIn("dsh", config.enabled_clis)
        self.assertEqual(config.cli_commands["dsh"], ("/absolute/dsh",))


if __name__ == "__main__":
    unittest.main()
