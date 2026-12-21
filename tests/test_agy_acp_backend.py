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

from cli_telegram_gateway.agy_backend import AgyAcpServer, AgyBackendError, sanitize_agy_error
from cli_telegram_gateway.attachments import Attachment
from cli_telegram_gateway.sessions import SessionManager
from cli_telegram_gateway.usage import agy_acp_usage


FAKE_ACP = r'''
import json, os, sys, threading, time

mode = sys.argv[1]
write_lock = threading.Lock()
state_lock = threading.Lock()
sessions = {}
active_prompts = {}
cancelled = set()
seq = 0

def send(obj):
    with write_lock:
        print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)

def run_prompt(req_id, session_id, text):
    with state_lock:
        prev = active_prompts.get(session_id)
        active_prompts[session_id] = req_id
        cancelled.discard(session_id)
    if prev is not None and prev != req_id:
        # Mirror ACP steer handoff: resolve previous prompt immediately.
        send({"id": prev, "result": {"stopReason": "end_turn"}})
        send({
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "\n\nSTEERED:" + text},
                },
            },
        })
        time.sleep(0.05)
        with state_lock:
            if active_prompts.get(session_id) == req_id:
                active_prompts.pop(session_id, None)
                send({"id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if text == "/compact":
        with state_lock:
            active_prompts.pop(session_id, None)
        send({"id": req_id, "result": {"stopReason": "end_turn"}})
        return

    if mode == "error":
        with state_lock:
            active_prompts.pop(session_id, None)
        send({
            "id": req_id,
            "error": {
                "code": -32000,
                "message": "VALIDATION_REQUIRED https://accounts.google.com/?token=secret",
            },
        })
        return

    if mode == "disconnect":
        time.sleep(0.05)
        os._exit(1)

    if mode == "bg_and_steer":
        send({
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call-1",
                    "name": "run_command",
                    "args": {"CommandLine": "codex login --device-auth"},
                    "status": "in_progress",
                },
            },
        })
        send({
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "private chain of thought"},
                },
            },
        })
        send({
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "CODE:ABCD-1234"},
                },
            },
        })
        send({
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 15400,
                    "size": 1048576,
                    "_meta": {
                        "antigravity": {
                            "turnUsage": {
                                "inputTokens": 15200,
                                "outputTokens": 200,
                                "cachedReadTokens": 1000,
                                "totalTokens": 15400,
                            }
                        }
                    },
                },
            },
        })
        # Wait for either cancel or steer or timeout.
        for _ in range(80):
            time.sleep(0.05)
            with state_lock:
                if session_id in cancelled:
                    active_prompts.pop(session_id, None)
                    send({"id": req_id, "result": {"stopReason": "cancelled"}})
                    return
                if active_prompts.get(session_id) != req_id:
                    return
        send({
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call-1",
                    "name": "run_command",
                    "status": "completed",
                    "rawOutput": {"output": "Login succeeded"},
                },
            },
        })
        with state_lock:
            if active_prompts.get(session_id) == req_id:
                active_prompts.pop(session_id, None)
                send({"id": req_id, "result": {"stopReason": "end_turn"}})
        return

    # Default normal turn: emit thought (must be ignored), tool, output, text, usage.
    send({
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "secret thought"},
            },
        },
    })
    send({
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "call-1",
                "name": "run_command",
                "args": {"CommandLine": "echo hi"},
                "status": "in_progress",
            },
        },
    })
    send({
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-1",
                "name": "run_command",
                "status": "completed",
                "rawOutput": {"output": "hi\n"},
            },
        },
    })
    send({
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Reply: " + text},
            },
        },
    })
    with state_lock:
        active_prompts.pop(session_id, None)
    send({
        "id": req_id,
        "result": {
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 120,
                "outputTokens": 15,
                "cachedReadTokens": 30,
                "totalTokens": 135,
            },
        },
    })

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "Fake ACP"}}})
    elif method == "session/new":
        seq += 1
        sid = f"00000000-0000-4000-8000-{seq:012d}"
        sessions[sid] = {"model": "gemini-4-neon-high", "effort": "high"}
        send({
            "id": req_id,
            "result": {
                "sessionId": sid,
                "models": {"currentModelId": "gemini-4-neon-high"},
                "configOptions": [
                    {"id": "model", "currentValue": "gemini-4-neon"},
                    {"id": "thought_level", "currentValue": "high"},
                ],
            },
        })
        send({
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "usage_update", "used": 0, "size": 1048576},
            },
        })
    elif method == "session/resume":
        sid = params.get("sessionId")
        sessions.setdefault(sid, {"model": "gemini-4-neon-high", "effort": "high"})
        send({
            "id": req_id,
            "result": {
                "sessionId": sid,
                "models": {"currentModelId": sessions[sid]["model"]},
                "configOptions": [
                    {"id": "model", "currentValue": "gemini-4-neon"},
                    {"id": "thought_level", "currentValue": sessions[sid]["effort"]},
                ],
            },
        })
    elif method == "session/set_config_option":
        sid = params.get("sessionId")
        cid = params.get("configId")
        val = params.get("value")
        if val == "bad-model":
            send({"id": req_id, "error": {"code": -32602, "message": "Unknown model ID: bad-model"}})
            continue
        state = sessions.setdefault(sid, {"model": "gemini-4-neon-high", "effort": "high"})
        if cid == "model":
            state["model"] = val
            if val.endswith("-low"):
                state["effort"] = "low"
        elif cid == "thought_level":
            state["effort"] = val
        send({
            "id": req_id,
            "result": {
                "configOptions": [
                    {"id": "model", "currentValue": state["model"].rsplit("-", 1)[0] if "-" in state["model"] else state["model"]},
                    {"id": "thought_level", "currentValue": state["effort"]},
                ],
            },
        })
    elif method == "session/close":
        sessions.pop(params.get("sessionId"), None)
        send({"id": req_id, "result": {}})
    elif method == "session/cancel":
        with state_lock:
            cancelled.add(params.get("sessionId"))
    elif method == "session/prompt":
        sid = params.get("sessionId")
        blocks = params.get("prompt") or []
        text = blocks[0].get("text", "") if blocks else ""
        threading.Thread(target=run_prompt, args=(req_id, sid, text), daemon=True).start()
'''


class AgyAcpUsageTests(unittest.TestCase):
    def test_parses_usage_update_context_and_turn_usage(self) -> None:
        parsed = agy_acp_usage({
            "sessionUpdate": "usage_update",
            "used": 16589,
            "size": 1048576,
            "_meta": {
                "antigravity": {
                    "turnUsage": {
                        "inputTokens": 34360,
                        "outputTokens": 196,
                        "cachedReadTokens": 12975,
                        "cachedWriteTokens": 0,
                        "totalTokens": 47531,
                    }
                }
            },
        })
        self.assertEqual(parsed["context_tokens"], 16589)
        self.assertEqual(parsed["context_window"], 1048576)
        self.assertEqual(parsed["context_basis"], "request")
        self.assertEqual(parsed["input_tokens"], 34360)
        self.assertEqual(parsed["output_tokens"], 196)
        self.assertEqual(parsed["cache_read_tokens"], 12975)
        self.assertEqual(parsed["total_tokens"], 47531)

    def test_zero_used_reports_window_without_zero_context_tokens(self) -> None:
        parsed = agy_acp_usage({"sessionUpdate": "usage_update", "used": 0, "size": 1048576})
        self.assertEqual(parsed, {"context_window": 1048576})


class AgyAcpServerTests(unittest.TestCase):
    def _make_server(self, mode: str = "normal"):
        events: list[tuple[str, str | None, str, object]] = []
        disconnected: list[list[tuple[str, str]]] = []
        event_cond = threading.Condition()

        def on_event(sid: str, tid: str | None, kind: str, data: object) -> None:
            with event_cond:
                events.append((sid, tid, kind, data))
                event_cond.notify_all()

        def on_disconnect(items: list[tuple[str, str]]) -> None:
            with event_cond:
                disconnected.append(items)
                event_cond.notify_all()

        server = AgyAcpServer(
            (sys.executable, "-c", FAKE_ACP, mode),
            on_event,
            lambda *_a: None,
            on_disconnect,
        )
        server.start()
        self.addCleanup(server.close)
        return server, events, disconnected, event_cond

    def _wait_for(self, cond: threading.Condition, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with cond:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                cond.wait(remaining)
            return True

    def test_normal_turn_streams_text_tools_usage_and_hides_thoughts(self) -> None:
        server, events, _disc, cond = self._make_server("normal")
        sid = server.start_session("/tmp")
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "note.txt"
            doc.write_text("hello", encoding="utf-8")
            attachment = Attachment(doc, doc.name, "text/plain", False)
            turn_id = server.start_turn(sid, "hello", (attachment,))
            self.assertTrue(
                self._wait_for(cond, lambda: any(k == "completed" and t == turn_id for _, t, k, _ in events))
            )
        turn_events = [(k, d) for s, t, k, d in events if s == sid and t == turn_id]
        self.assertIn(("command", "echo hi"), turn_events)
        self.assertIn(("command_output", "hi\n"), turn_events)
        deltas = [d["delta"] for k, d in turn_events if k == "message_delta"]
        self.assertTrue(any("hello" in delta and str(doc) in delta for delta in deltas))
        self.assertNotIn("secret thought", json.dumps(events))
        usage = [d for k, d in turn_events if k == "usage"]
        self.assertTrue(any(u.get("input_tokens") == 120 for u in usage))

    def test_background_tool_streams_reply_immediately_and_supports_mid_turn_steer(self) -> None:
        server, events, _disc, cond = self._make_server("bg_and_steer")
        sid = server.start_session("/tmp")
        turn_id = server.start_turn(sid, "login codex")
        # Reply arrives immediately while background tool_call is still running (no head-of-line block).
        self.assertTrue(
            self._wait_for(
                cond,
                lambda: any(
                    k == "message_delta" and "CODE:ABCD-1234" in str(d.get("delta", ""))
                    for _, _, k, d in events
                ),
            )
        )
        # No completion yet while waiting on background tool.
        self.assertFalse(any(k in {"completed", "error", "interrupted"} for _, _, k, _ in events))
        # Steer mid-turn: previous request resolves internally without ending the turn.
        self.assertEqual(server.steer_turn(sid, turn_id, "what is happening"), turn_id)
        self.assertTrue(
            self._wait_for(cond, lambda: any(k == "completed" and t == turn_id for _, t, k, _ in events))
        )
        completed = [t for _, t, k, _ in events if k == "completed"]
        self.assertEqual(completed, [turn_id])
        deltas = "".join(d["delta"] for _, t, k, d in events if t == turn_id and k == "message_delta")
        self.assertIn("CODE:ABCD-1234", deltas)
        self.assertIn("STEERED:what is happening", deltas)
        self.assertNotIn("private chain of thought", deltas)

    def test_interrupt_cancels_active_background_turn(self) -> None:
        server, events, _disc, cond = self._make_server("bg_and_steer")
        sid = server.start_session("/tmp")
        turn_id = server.start_turn(sid, "login codex")
        self.assertTrue(
            self._wait_for(cond, lambda: any(k == "command" for _, _, k, _ in events))
        )
        self.assertTrue(server.interrupt(sid, turn_id))
        self.assertTrue(
            self._wait_for(cond, lambda: any(k == "interrupted" and t == turn_id for _, t, k, _ in events))
        )

    def test_config_applies_model_before_effort_and_resets_default(self) -> None:
        server, _events, _disc, _cond = self._make_server("normal")
        calls: list[tuple[str, str]] = []
        orig_request = server.request

        def tracking_request(method: str, params: dict, timeout: float = 30):
            if method == "session/set_config_option":
                calls.append((params["configId"], params["value"]))
            return orig_request(method, params, timeout=timeout)

        server.request = tracking_request  # type: ignore[method-assign]
        sid = server.start_session("/tmp", model="gemini-4-hydrogen-low", effort="xhigh")
        self.assertEqual(calls, [("model", "gemini-4-hydrogen-low"), ("thought_level", "xhigh")])
        calls.clear()
        # Same config should not send redundant RPCs.
        server._apply_config(sid, model="gemini-4-hydrogen-low", effort="xhigh")
        self.assertEqual(calls, [])
        # Clearing back to defaults resets both model and thought_level.
        server._apply_config(sid, model=None, effort=None)
        self.assertEqual(calls, [("model", "gemini-4-neon-high"), ("thought_level", "high")])

    def test_invalid_model_and_validation_errors_are_scrubbed(self) -> None:
        server, _events, _disc, _cond = self._make_server("normal")
        sid = server.start_session("/tmp")
        with self.assertRaises(AgyBackendError) as ctx:
            server.start_turn(sid, "hi", model="bad-model")
        self.assertIn("model or reasoning effort", str(ctx.exception))

        server2, events2, _disc2, cond2 = self._make_server("error")
        sid2 = server2.start_session("/tmp")
        turn_id = server2.start_turn(sid2, "hi")
        self.assertTrue(
            self._wait_for(cond2, lambda: any(k == "error" and t == turn_id for _, t, k, _ in events2))
        )
        err = next(d for _, t, k, d in events2 if t == turn_id and k == "error")
        self.assertIn("verification", str(err))
        self.assertNotIn("secret", str(err))
        self.assertNotIn("https://", str(err))

    def test_unexpected_disconnect_notifies_active_turns(self) -> None:
        server, _events, disconnected, cond = self._make_server("disconnect")
        sid = server.start_session("/tmp")
        turn_id = server.start_turn(sid, "crash")
        self.assertTrue(self._wait_for(cond, lambda: bool(disconnected)))
        self.assertEqual(disconnected[0], [(sid, turn_id)])

    def test_compact_session_succeeds(self) -> None:
        server, _events, _disc, _cond = self._make_server("normal")
        sid = server.start_session("/tmp")
        server.compact_session(sid)

    def test_sanitize_agy_error_categories(self) -> None:
        self.assertIn("authentication", sanitize_agy_error("unauthenticated token=abc"))
        self.assertIn("quota", sanitize_agy_error("RESOURCE_EXHAUSTED 429"))
        self.assertNotIn("abc", sanitize_agy_error("unauthenticated token=abc"))


class AgyAcpGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        import test_app

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.app = test_app.GatewayEventTests.make_app(self, self.root, enabled_clis=("agy",))
        self.app.config.cli_commands["agy"] = (sys.executable, "-c", FAKE_ACP, "bg_and_steer")
        self.app.agy = AgyAcpServer(
            (sys.executable, "-c", FAKE_ACP, "bg_and_steer"),
            self.app._on_agy_event,
            self.app._on_agy_server_request,
            self.app._on_agy_disconnect,
        )
        self.app.agy.start()
        self.addCleanup(self.app.agy.close)
        self.sent: list[tuple] = []
        self.app._send = lambda *args, **kwargs: self.sent.append(args)

    def test_new_session_uses_agy_acp_backend(self) -> None:
        self.app._new_session(1, "agy", None)
        current = self.app.sessions.current(1)
        self.assertIsNotNone(current)
        self.assertEqual(current.backend, "agy-acp")
        self.assertTrue(current.external_id)
        uuid.UUID(current.external_id)

    def test_prepare_sessions_migrates_legacy_headless_agy_sessions(self) -> None:
        existing_id = str(uuid.uuid4())
        legacy_with_id = self.app.sessions.create_virtual(
            "agy", self.root, 1, backend="headless-json", external_id=existing_id
        )
        legacy_empty = self.app.sessions.create_headless("agy", self.root, 1)
        self.app._prepare_sessions()
        migrated = self.app.sessions.get(legacy_with_id.session_id)
        migrated_empty = self.app.sessions.get(legacy_empty.session_id)
        self.assertEqual(migrated.backend, "agy-acp")
        self.assertEqual(migrated.external_id, existing_id)
        self.assertEqual(migrated_empty.backend, "agy-acp")
        self.assertTrue(migrated_empty.external_id)
        # Persisted on disk.
        reloaded = SessionManager(self.app.config).get(legacy_with_id.session_id)
        self.assertEqual(reloaded.backend, "agy-acp")
        self.assertEqual(reloaded.external_id, existing_id)

    def test_steer_same_bot_and_queue_other_bot(self) -> None:
        self.app._new_session(1, "agy", None)
        session = self.app.sessions.current(1)
        self.app._start_session_turn(1, session, "login codex")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.app._state_lock:
                views = list(self.app._turns.values())
                if views and "CODE:ABCD-1234" in self.app._turn_answer(views[0]):
                    break
            time.sleep(0.05)
        with self.app._state_lock:
            view = next(iter(self.app._turns.values()))
        self.assertIn("CODE:ABCD-1234", self.app._turn_answer(view))
        self.assertEqual(view.status, "running")
        # Same bot steers mid-turn!
        self.app._send_to_session(1, session, "follow up")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.app._state_lock:
                if view.status == "completed":
                    break
            time.sleep(0.05)
        self.assertEqual(view.status, "completed")
        self.assertEqual(view.steered, 1)
        self.assertIn("STEERED:follow up", self.app._turn_answer(view))
        self.assertEqual(self.app.sessions.get(session.session_id).usage["context_tokens"], 15400)
        self.assertEqual(self.app.sessions.get(session.session_id).usage["context_window"], 1048576)

    def test_clear_and_reload_manage_resident_agy_acp_backend(self) -> None:
        self.app._new_session(1, "agy", None)
        session = self.app.sessions.current(1)
        first_id = session.external_id
        self.app._clear_session(1, session)
        cleared = self.app.sessions.get(session.session_id)
        self.assertEqual(cleared.backend, "agy-acp")
        self.assertNotEqual(cleared.external_id, first_id)

        result = self.app._reload_cli_backends(1, "all")
        self.assertIn("AGY backend restarted; resumed 1 sessions.", result)
        self.assertNotIn("a new process starts for each task", result)

    def test_interrupt_cancels_running_agy_acp_turn(self) -> None:
        self.app._new_session(1, "agy", None)
        session = self.app.sessions.current(1)
        self.app._start_session_turn(1, session, "login codex")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.app._state_lock:
                views = list(self.app._turns.values())
                if views and views[0].command:
                    break
            time.sleep(0.05)
        self.assertTrue(self.app._interrupt_session(session))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.app._state_lock:
                views = list(self.app._turns.values())
                if views and views[0].status == "interrupted":
                    break
            time.sleep(0.05)
        with self.app._state_lock:
            view = next(iter(self.app._turns.values()))
        self.assertEqual(view.status, "interrupted")
        self.assertFalse(view.resumable)
        self.assertFalse(self.app.sessions.get_in_flight(session.session_id))

    def test_disconnect_marks_turn_resumable_and_keeps_in_flight(self) -> None:
        self.app._new_session(1, "agy", None)
        session = self.app.sessions.current(1)
        view = self.app._register_turn(session, "turn-1")
        with self.app._state_lock:
            self.app._agy_active_turns[session.external_id] = "turn-1"
        self.app.sessions.set_in_flight(session.session_id, 1, "turn-1")
        self.app._on_agy_disconnect([(session.external_id, "turn-1")])
        self.assertEqual(view.status, "interrupted")
        self.assertTrue(view.resumable)
        self.assertEqual(self.app.sessions.get_in_flight(session.session_id), "turn-1")

    def test_server_request_approves_permission_and_declines_unknown(self) -> None:
        responses: list[tuple] = []
        self.app.agy.respond = (  # type: ignore[method-assign]
            lambda rid, result=None, *, error=None: responses.append((rid, result, error))
        )
        self.app._on_agy_server_request(
            7,
            "session/request_permission",
            {"options": [{"optionId": "opt-once", "kind": "allow_once"}]},
        )
        self.app._on_agy_server_request(8, "fs/read_text_file", {})
        self.assertEqual(
            responses[0],
            (7, {"outcome": {"outcome": "selected", "optionId": "opt-once"}}, None),
        )
        self.assertEqual(responses[1][0], 8)
        self.assertEqual(responses[1][2]["code"], -32601)

    def test_stop_marks_agy_shutdown(self) -> None:
        self.assertFalse(self.app.agy._closing.is_set())
        self.app.stop()
        self.assertTrue(self.app.agy._closing.is_set())


@unittest.skipUnless(os.environ.get("RUN_REAL_AGY_ACP_E2E") == "1", "set RUN_REAL_AGY_ACP_E2E=1 for live agy acp test")
class RealAgyAcpTests(unittest.TestCase):
    def test_background_streaming_steer_and_resume(self) -> None:
        binary = os.environ.get("AGY_BINARY", str(Path.home() / ".local/bin/agy"))
        events: list[tuple[str, str | None, str, object]] = []
        cond = threading.Condition()

        def on_event(sid: str, tid: str | None, kind: str, data: object) -> None:
            with cond:
                events.append((sid, tid, kind, data))
                cond.notify_all()

        def wait_for(predicate, timeout: float = 35.0) -> bool:
            deadline = time.monotonic() + timeout
            with cond:
                while not predicate():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    cond.wait(remaining)
                return True

        server = AgyAcpServer((binary,), on_event, lambda *_a: None)
        try:
            server.start()
            with tempfile.TemporaryDirectory(prefix="gateway-agy-acp-e2e-") as cwd:
                sid = server.start_session(cwd, model="gemini-4-hydrogen-low")
                turn_id = server.start_turn(
                    sid,
                    "Run `sleep 10 && echo BG_END` with WaitMsBeforeAsync=500 so it goes to background, "
                    "immediately reply `ACP_BG_CODE` and stop calling tools; once notified it finished, reply `ACP_BG_DONE`.",
                )
                # Key regression check: interim reply streams BEFORE sleep 10 completes!
                self.assertTrue(
                    wait_for(
                        lambda: any(
                            k == "message_delta" and "ACP_BG_CODE" in str(d.get("delta", ""))
                            for _, t, k, d in events
                            if t == turn_id
                        ),
                        timeout=15.0,
                    ),
                    "expected ACP_BG_CODE while background command was still running",
                )
                self.assertEqual(
                    server.steer_turn(sid, turn_id, "Quick check: reply `ACP_STEER_OK` now."),
                    turn_id,
                )
                self.assertTrue(
                    wait_for(lambda: any(k == "completed" and t == turn_id for _, t, k, _ in events), timeout=35.0)
                )
                deltas = "".join(d["delta"] for _, t, k, d in events if t == turn_id and k == "message_delta")
                self.assertIn("ACP_BG_CODE", deltas)
                self.assertIn("ACP_STEER_OK", deltas)
                self.assertTrue(any(k == "usage" and d.get("context_window") for _, _, k, d in events))
                server.close_session(sid)
                server.resume_session(sid, cwd, model="gemini-4-hydrogen-low")
        finally:
            server.close()
