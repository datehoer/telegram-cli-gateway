from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from cli_telegram_gateway.attachments import Attachment
from cli_telegram_gateway.codex_backend import CodexAppServer


class CodexTurnInputTests(unittest.TestCase):
    def test_images_are_native_inputs_and_documents_are_named_paths(self) -> None:
        server = CodexAppServer(("codex",), lambda *_: None, lambda *_: None)
        captured: dict[str, object] = {}

        def fake_request(method: str, params: dict[str, object], timeout: float = 30) -> object:
            captured["method"] = method
            captured["params"] = params
            return {"turn": {"id": "turn-1"}}

        server.request = fake_request  # type: ignore[method-assign]
        image = Attachment(Path("/tmp/image.png"), "image.png", "image/png", True)
        document = Attachment(Path("/tmp/notes.txt"), "notes.txt", "text/plain", False)
        self.assertEqual(server.start_turn("thread-1", "inspect", (image, document)), "turn-1")
        self.assertEqual(captured["method"], "turn/start")
        inputs = captured["params"]["input"]  # type: ignore[index]
        self.assertIn({"type": "localImage", "path": "/tmp/image.png"}, inputs)
        self.assertIn("/tmp/notes.txt", inputs[-1]["text"])

    def test_start_turn_passes_model_and_effort(self) -> None:
        server = CodexAppServer(("codex",), lambda *_: None, lambda *_: None)
        captured: dict[str, object] = {}

        def fake_request(method: str, params: dict[str, object], timeout: float = 30) -> object:
            captured["method"] = method
            captured["params"] = params
            return {"turn": {"id": "turn-1"}}

        server.request = fake_request  # type: ignore[method-assign]
        server.start_turn("thread-1", "go", model="gpt-5.5", effort="low")
        self.assertEqual(captured["params"]["model"], "gpt-5.5")  # type: ignore[index]
        self.assertEqual(captured["params"]["effort"], "low")  # type: ignore[index]

    def test_start_turn_omits_unset_model_and_effort(self) -> None:
        server = CodexAppServer(("codex",), lambda *_: None, lambda *_: None)
        captured: dict[str, object] = {}

        def fake_request(method: str, params: dict[str, object], timeout: float = 30) -> object:
            captured["params"] = params
            return {"turn": {"id": "turn-1"}}

        server.request = fake_request  # type: ignore[method-assign]
        server.start_turn("thread-1", "go")
        self.assertNotIn("model", captured["params"])  # type: ignore[index]
        self.assertNotIn("effort", captured["params"])  # type: ignore[index]

    def test_start_thread_passes_model(self) -> None:
        server = CodexAppServer(("codex",), lambda *_: None, lambda *_: None)
        captured: dict[str, object] = {}

        def fake_request(method: str, params: dict[str, object], timeout: float = 30) -> object:
            captured["params"] = params
            return {"thread": {"id": "thread-1"}}

        server.request = fake_request  # type: ignore[method-assign]
        server.start_thread("/tmp", model="gpt-5.5")
        self.assertEqual(captured["params"]["model"], "gpt-5.5")  # type: ignore[index]

    def test_steer_targets_the_active_turn_and_reuses_input_builder(self) -> None:
        server = CodexAppServer(("codex",), lambda *_: None, lambda *_: None)
        captured: dict[str, object] = {}

        def fake_request(method: str, params: dict[str, object], timeout: float = 30) -> object:
            captured["method"] = method
            captured["params"] = params
            return {"turnId": "turn-active"}

        server.request = fake_request  # type: ignore[method-assign]
        self.assertEqual(
            server.steer_turn("thread-1", "turn-active", "new direction"),
            "turn-active",
        )
        self.assertEqual(captured["method"], "turn/steer")
        self.assertEqual(captured["params"]["expectedTurnId"], "turn-active")  # type: ignore[index]

    def test_goal_rpcs_send_expected_methods_and_user_origin(self) -> None:
        server = CodexAppServer(("codex",), lambda *_: None, lambda *_: None)
        calls: list[tuple[str, dict[str, object], float]] = []

        def fake_request(method: str, params: dict[str, object], timeout: float = 30) -> object:
            calls.append((method, params, timeout))
            if method == "thread/goal/get":
                return {"goal": {"threadId": "t1", "objective": "ship it", "status": "active"}}
            if method == "thread/goal/set":
                return {"goal": {"threadId": "t1", "objective": "ship it", "status": params.get("status", "active")}}
            if method == "thread/goal/clear":
                return {"cleared": True}
            raise AssertionError(method)

        server.request = fake_request  # type: ignore[method-assign]
        goal = server.get_goal("t1", timeout=5)
        self.assertEqual(goal, {"threadId": "t1", "objective": "ship it", "status": "active"})
        updated = server.set_goal("t1", objective="ship it", status="active")
        self.assertEqual(updated["status"], "active")
        paused = server.set_goal("t1", status="paused")
        self.assertEqual(paused["status"], "paused")
        self.assertTrue(server.clear_goal("t1"))

        self.assertEqual(
            calls,
            [
                ("thread/goal/get", {"threadId": "t1"}, 5),
                ("thread/goal/set", {"threadId": "t1", "origin": "user", "objective": "ship it", "status": "active"}, 30),
                ("thread/goal/set", {"threadId": "t1", "origin": "user", "status": "paused"}, 30),
                ("thread/goal/clear", {"threadId": "t1", "origin": "user"}, 30),
            ],
        )


@unittest.skipUnless(shutil.which("codex"), "Codex CLI is not installed")
class CodexAppServerIntegrationTests(unittest.TestCase):
    def test_initialize_and_start_ephemeral_thread(self) -> None:
        notifications: list[str] = []
        requests: list[str] = []
        server = CodexAppServer(
            (shutil.which("codex") or "codex",),
            lambda method, _params: notifications.append(method),
            lambda _request_id, method, _params: requests.append(method),
        )
        try:
            server.start()
            with tempfile.TemporaryDirectory() as temporary:
                thread_id = server.start_thread(temporary, ephemeral=True)
            self.assertTrue(thread_id)
            self.assertEqual(requests, [])
        finally:
            server.close()

    def test_cleared_thread_without_rollout_is_reinitialized_across_real_server_restart(self) -> None:
        from cli_telegram_gateway.app import GatewayApp, STATE_FAILED
        from cli_telegram_gateway.config import Config

        codex_bin = shutil.which("codex") or "codex"
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            config = Config(
                project_dir=project,
                bot_token="123:test",
                allowed_user_ids=frozenset({1}),
                allow_groups=False,
                allowed_roots=(project,),
                default_workdir=project,
                cli_commands={
                    "claude": ("claude",),
                    "codex": (codex_bin,),
                    "grok": ("grok",),
                    "pi": ("pi",),
                },
                enabled_clis=("codex",),
                poll_timeout=1,
            )
            app = GatewayApp(config)
            app._send = lambda *_a, **_kw: None  # type: ignore[method-assign]
            try:
                app.codex.start()
                initial_tid = app.codex.start_thread(str(project))
                session = app.sessions.create_virtual(
                    "codex", project, 1, "codex-app-server", initial_tid
                )
                app._clear_session_locked(1, session)
                cleared = app.sessions.get(session.session_id)
                assert cleared is not None and cleared.external_id is not None
                cleared_tid = cleared.external_id
                self.assertNotEqual(cleared_tid, initial_tid)

                # Restart the real codex app-server before any turn writes a rollout file.
                app.codex.close()
                app.codex.start()
                app._prepare_sessions()

                restarted = app.sessions.get(session.session_id)
                assert restarted is not None and restarted.external_id is not None
                self.assertNotEqual(restarted.external_id, cleared_tid)
                self.assertNotEqual(app._session_states.get(session.session_id), STATE_FAILED)
                # Verify the new thread is genuinely registered in the restarted codex app-server.
                self.assertIsNone(app.codex.get_goal(restarted.external_id, timeout=5))
            finally:
                app.codex.close()


if __name__ == "__main__":
    unittest.main()
