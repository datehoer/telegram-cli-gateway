from __future__ import annotations

import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_app

from cli_telegram_gateway.agy_backend import AgyBackendError
from cli_telegram_gateway.app import GatewayApp, PendingInput, RESUME_PROMPT
from cli_telegram_gateway.codex_backend import CodexBackendError
from cli_telegram_gateway.diagnostics import agy_quota, dsh_model, safe_preview
from cli_telegram_gateway.telegram import TelegramError
from cli_telegram_gateway.usage import headless_usage


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.app = self.restart()
        self.s = self.app.sessions.create_headless("pi", self.root, 1)
        self.sid = self.s.session_id

    def restart(self):
        app = test_app.GatewayEventTests().make_app(
            self.root,
            auto_resume=True,
            bot_tokens=(("default", "21:x"), ("other", "22:x")),
        )
        for client in app._telegrams.values():
            client._call = Mock(return_value={"message_id": 30})
        app.headless.start_turn = Mock(return_value="t1")
        app.codex.start_turn = Mock(return_value="c1")
        app._send = Mock()
        return app

    def message(self, text, **extra):
        self.app._dispatch_update("default", test_app.text_update(41, 1, text, **extra))

    def finish(self):
        self.message("first")
        self.app._on_headless_event(self.sid, "t1", "delta", "final answer")
        self.app._on_headless_event(self.sid, "t1", "completed", None)
        return self.app._turns[self.sid, "t1"]

    def test_dispatch_exception_keeps_receipt_and_does_not_repeat(self):
        def crash(*args):
            self.app.stop_event.set()
            raise RuntimeError()

        self.app.telegram.get_updates = Mock(
            return_value=[test_app.text_update(41, 1, "first")]
        )
        self.app._dispatch_update = crash
        with self.assertLogs(level="ERROR"):
            self.app._poll_bot("default")
        app = self.restart()
        self.assertEqual(app.sessions.get_telegram_offset(), 42)
        self.assertIn("default", app.sessions.receipts())
        app._recover_saved_work()
        app._send.assert_called_once()
        self.assertFalse(app.sessions.receipts())
        app.headless.start_turn.assert_not_called()

    def test_queue_is_saved_paused_and_drained_once_on_original_bot(self):
        self.message("first")
        self.app.sessions.switch(1, self.sid, "other")
        self.app._dispatch_update("other", test_app.text_update(2, 2, "second"))
        app = self.restart()
        app._recover_saved_work()
        app._recover_interrupted_turns()
        app.headless.start_turn.assert_not_called()
        self.assertEqual(app._queues[self.sid][0].text, "second")
        app._handle_command(1, "drain", "")
        app.headless.start_turn.assert_not_called()
        app._handle_command(1, "cancel", "")
        app._handle_command(1, "drain", "")
        self.assertEqual(app.headless.start_turn.call_args.args[1], "second")
        self.assertEqual(app.sessions.unfinished_route(self.sid), "other")
        self.assertFalse(self.restart()._queues)

    def test_native_goal_wins_during_recovery_without_queue_or_replay(self):
        session = self.app.sessions.create_virtual(
            "codex", self.root, 1, "codex-app-server", "thread", "other"
        )
        sid = session.session_id
        for phase in ("notice", "typing", "completed", "manual"):
            with self.subTest(phase=phase):
                app = self.restart()
                app.sessions.set_in_flight(sid, 1, "old", "other")
                app.codex.get_goal = Mock(return_value=None)

                def native_start(*args, **kwargs):
                    app._on_codex_notification("turn/started", {
                        "threadId": "thread", "turn": {"id": phase}
                    })
                    if phase == "completed":
                        app._on_codex_notification("turn/completed", {
                            "threadId": "thread", "turn": {"id": phase, "status": "completed"}
                        })

                if phase == "typing":
                    app._telegrams["other"].send_action = native_start
                else:
                    app._send.side_effect = native_start
                if phase == "manual":
                    app._dispatch_update("other", test_app.text_update(42, 1, "/resume"))
                else:
                    app._recover_interrupted_turns()
                app.codex.start_turn.assert_not_called()
                self.assertNotIn(sid, app._queues)
                self.assertNotIn(sid, app._turn_claims)
                if phase != "completed":
                    self.assertEqual(app.sessions.get_in_flight(sid), phase)
                    app.codex.steer_turn = Mock(return_value=phase)
                    app._dispatch_update("other", test_app.text_update(43, 2, "follow up"))
                    app.codex.steer_turn.assert_called_once_with("thread", phase, "follow up", ())
                else:
                    self.assertFalse(app._session_is_busy(session))
                self.assertNotIn(sid, self.restart()._queues)

    def test_auto_recovery_waits_for_active_goal_or_unknown_goal_state(self):
        session = self.app.sessions.create_virtual(
            "codex", self.root, 1, "codex-app-server", "thread", "other"
        )
        self.app.sessions.set_in_flight(session.session_id, 1, "old", "other")
        self.app.codex.get_goal = Mock(side_effect=[
            {"status": "active"}, CodexBackendError("unknown"), None,
        ])
        for _ in range(2):
            self.app._recover_interrupted_turns()
            self.app.codex.start_turn.assert_not_called()
            self.assertIn("/goal", self.app._send.call_args.args[1])
            self.assertEqual(self.app.sessions.get_in_flight(session.session_id), "old")
        self.app._recover_interrupted_turns()
        self.app.codex.start_turn.assert_called_once()
        self.assertEqual(self.app.sessions.get_in_flight(session.session_id), "c1")

    def test_only_legacy_recovery_leaves_no_paused_queue(self):
        self.app.sessions.save_queue(self.sid, [PendingInput(1, RESUME_PROMPT).saved()])
        app = self.restart()
        app._recover_saved_work()
        self.assertNotIn(self.sid, app._queues)
        self.assertNotIn(self.sid, app._paused_queues)
        self.assertNotIn(self.sid, self.restart()._queues)
        app.headless.start_turn.assert_not_called()

    def test_restart_drops_only_legacy_recovery_then_drains_real_messages(self):
        saved = [PendingInput(1, text, bot_key="other", user_id=1)
                 for text in ("first", RESUME_PROMPT)]
        self.app.sessions.save_queue(self.sid, [
            PendingInput(1, RESUME_PROMPT, bot_key="other").saved(),
            *(item.saved() for item in saved),
        ])
        app = self.restart()
        app._recover_saved_work()
        self.assertEqual(app.sessions.pending_inputs()[self.sid], [i.saved() for i in saved])
        app = self.restart()
        app._recover_saved_work()
        app._recover_interrupted_turns()
        self.assertIn(self.sid, app._paused_queues)
        app.headless.start_turn.assert_not_called()
        app.headless.start_turn.side_effect = ["first-turn", "second-turn"]
        app._handle_command(1, "drain", self.sid)
        self.assertEqual(app.sessions.unfinished_route(self.sid), "other")
        app._on_headless_event(self.sid, "first-turn", "completed", None)
        self.assertEqual([c.args[1] for c in app.headless.start_turn.call_args_list],
                         ["first", RESUME_PROMPT])
        self.assertNotIn(self.sid, self.restart()._queues)

    def test_drain_reports_blocker_and_preserves_all_inputs(self):
        self.message("/drain")
        self.assertIn("empty", self.app._send.call_args.args[1])
        for item, reason in [
            (PendingInput(1, "unknown sender"), "sender"),
            (PendingInput(1, RESUME_PROMPT, media=({"photo": []},)), "sender"),
            (PendingInput(1, "unknown bot", bot_key="missing", user_id=1), "Bot"),
            (PendingInput(2, "different chat", user_id=1), "chat"),
        ]:
            records = [PendingInput(1, "valid", user_id=1).saved(), item.saved()]
            self.app.sessions.save_queue(self.sid, records)
            app = self.restart()
            app._recover_saved_work()
            app._handle_command(1, "drain", self.sid)
            notice = app._send.call_args.args[1]
            self.assertIn(reason, notice)
            self.assertIn("#2", notice)
            self.assertNotIn("/resume", notice)
            self.assertEqual(app.sessions.pending_inputs()[self.sid], records)
            self.assertIn(self.sid, app._paused_queues)
            app.headless.start_turn.assert_not_called()

    def test_saved_answer_recovered_without_cli(self):
        self.finish()
        app = self.restart()
        self.assertFalse(app.sessions.stale_in_flight())
        app._recover_saved_work()
        app._publish_updates()
        self.assertIn("final answer", str(app.telegram._call.call_args))
        app.headless.start_turn.assert_not_called()
        self.assertFalse(self.restart().sessions.deliveries())

    def test_unconfirmed_send_waits_for_right_bot(self):
        view = self.finish()
        self.app.telegram._call.side_effect = TelegramError(
            "ambiguous", uncertain=True, fallback_allowed=False
        )
        self.app._publish_updates()
        app = self.restart()
        app._recover_saved_work()
        self.assertFalse(app._turns)
        with app._bot_scope("other"):
            app._handle_command(1, "resend", view.delivery_key)
        self.assertFalse(app._turns)
        app._handle_command(1, "resend", view.delivery_key)
        app._publish_updates()
        self.assertFalse(app.sessions.deliveries())
        app.headless.start_turn.assert_not_called()
        self.assertIn("final answer", str(app.telegram._call.call_args))

    def test_partial_result_keeps_first_confirmed_id(self):
        self.message("start")
        self.app._on_headless_event(self.sid, "t1", "delta", "x" * 40000)
        self.app._on_headless_event(self.sid, "t1", "completed", None)
        self.app.telegram._call.side_effect = [
            {"message_id": 99},
            TelegramError("limited", retry_after=1),
        ]
        with self.assertLogs(level="WARNING"):
            self.app._publish_updates()
        app = self.restart()
        app._recover_saved_work()
        self.assertEqual(app._turns[self.sid, "t1"].message_ids, [99])
        app._publish_updates()
        self.assertEqual(
            app.telegram._call.call_args_list[0].args[0], "editMessageText"
        )
        self.assertFalse(app.sessions.deliveries())

    def test_late_start_route_and_no_automatic_replay(self):
        s = self.app.sessions.create_virtual(
            "codex", self.root, 1, "codex-app-server", "thread", "other"
        )
        self.app.codex.start_turn.side_effect = CodexBackendError(
            "timeout", ambiguous=True
        )
        self.app._dispatch_update("other", test_app.text_update(41, 1, "original"))
        app = self.restart()
        app._recover_interrupted_turns()
        app.codex.start_turn.assert_not_called()
        self.app._on_codex_notification(
            "turn/started", {"threadId": "thread", "turn": {"id": "late"}}
        )
        self.assertEqual(self.app._turns[s.session_id, "late"].bot_key, "other")
        self.assertEqual(self.app.sessions.unfinished_route(s.session_id), "other")

    def test_invalid_reply_does_not_target_current(self):
        self.app.sessions.bind_message(1, 11, self.sid)
        self.app.sessions.set_archived(self.sid, True)
        self.app.sessions.create_headless("pi", self.root, 1)
        self.message("old", reply_to_message={"message_id": 11})
        self.app.sessions.stop(self.s)
        self.message("deleted", reply_to_message={"message_id": 11})
        self.message(
            "expired",
            reply_to_message={"message_id": 12, "from": {"id": 21, "is_bot": True}},
        )
        self.app.headless.start_turn.assert_not_called()
        self.message("ordinary", reply_to_message={"message_id": 13, "from": {"id": 1}})
        self.app.headless.start_turn.assert_called_once()

    def test_incoming_file_does_not_block_other_bot_and_keeps_order(self):
        started, release, done = threading.Event(), threading.Event(), threading.Event()

        def download(*args):
            started.set()
            release.wait(3)

        self.app._run_in_background = GatewayApp._run_in_background.__get__(self.app)
        self.app.telegram.download_file = download
        self.app.sessions.create_headless("pi", self.root, 1, "other")
        self.app.headless.start_turn.side_effect = lambda *args: done.set() or "first"
        self.message(
            "", document={"file_id": "fake", "file_name": "file.txt"}, caption="group"
        )
        try:
            self.assertTrue(started.wait(1))
            self.app._dispatch_update("other", test_app.text_update(2, 2, "/interrupt"))
            self.assertIn("No task", self.app._send.call_args.args[1])
            self.message("later")
            self.app.headless.start_turn.assert_not_called()
        finally:
            release.set()
        self.assertTrue(done.wait(2))
        with self.app._dispatch_lock:
            self.assertEqual(self.app.headless.start_turn.call_args.args[1], "group")
            self.assertEqual(self.app._queues[self.sid][0].text, "later")

    def test_stop_is_a_confirmation(self):
        self.message("/stop")
        self.assertIsNotNone(self.app.sessions.get(self.sid))
        self.assertIn("delete!:", str(self.app.telegram._call.call_args))

    def test_command_interruption_count(self):
        self.app.direct_commands.interrupt_chat = Mock(return_value=2)
        self.message("/interrupt")
        self.assertIn("2 direct commands", self.app._send.call_args.args[1])

    def test_publisher_survives_disk_error(self):
        self.finish()
        self.app.stop_event.wait = Mock(side_effect=[False, False, False, True])
        with (
            patch.object(
                self.app.sessions, "bind_message", side_effect=[OSError(), None]
            ),
            self.assertLogs(level="ERROR"),
        ):
            self.app._status_loop()
        self.assertEqual(self.app._pump_errors, 1)
        self.assertEqual(self.app.telegram._call.call_args.args[0], "editMessageText")
        self.assertFalse(self.app.sessions.deliveries())

    def test_native_codex_settings_reroute_and_usage(self):
        self.app.codex.request = Mock(
            return_value={
                "thread": {"id": "th"},
                "model": "native",
                "reasoningEffort": "high",
            }
        )
        th = self.app.codex.start_thread(str(self.root))
        s = self.app.sessions.create_virtual(
            "codex", self.root, 1, "codex-app-server", th
        )
        self.assertIn("native", self.app._model_display(s))
        self.message("go")
        self.app._on_codex_notification(
            "model/rerouted", {"threadId": th, "turnId": "c1", "toModel": "actual"}
        )
        view = self.app._turns[s.session_id, "c1"]
        self.assertEqual((view.model_label, view.effort_label), ("actual", "high"))
        self.assertEqual(self.app.sessions.get(s.session_id).usage["model"], "actual")
        self.assertIsNone(self.app.sessions.get(s.session_id).model)

    def test_agy_restore_and_errors(self):
        app = self.app
        app.config = app.sessions.config = replace(
            app.config,
            enabled_clis=("agy",),
            cli_commands=dict(app.config.cli_commands, agy=("agy",)),
        )
        s = app.sessions.create_virtual("agy", self.root, 1, "agy-acp", "native")
        app.sessions.set_archived(s.session_id, True)
        app.agy.resume_session = Mock()
        app._handle_callback_query(
            {
                "id": "q",
                "from": {"id": 1},
                "message": {"chat": {"id": 1, "type": "private"}},
                "data": "restore:" + s.session_id,
            }
        )
        app.agy.resume_session.assert_called_once()
        app.sessions.switch(1, s.session_id)
        app._agy_active_turns["native"] = "turn"
        app.agy.interrupt = Mock(side_effect=AgyBackendError("offline"))
        self.message("/interrupt")
        self.assertIn("Could not interrupt", app._send.call_args.args[1])

    def test_native_headless_and_quota(self):
        self.message("work")
        self.app._on_headless_event(
            self.sid,
            "t1",
            "usage",
            {"model": "p/new", "external_id": self.s.external_id},
        )
        self.assertEqual(self.app._turns[self.sid, "t1"].model_label, "p/new")
        self.assertIn(
            "last reported: p/new",
            self.app._model_display(self.app.sessions.get(self.sid)),
        )
        self.assertEqual(
            headless_usage(
                "grok",
                {
                    "type": "stream_event",
                    "event": {
                        "type": "message_start",
                        "message": {"model": "test-model"},
                    },
                },
            ),
            {"model": "test-model"},
        )
        group = {
            "name": "group",
            "buckets": [{"name": "fast", "remaining_fraction": 0.25}],
        }
        with patch(
            "cli_telegram_gateway.diagnostics._read",
            return_value=json.dumps({"command": {"data": {"groups": [group]}}}),
        ):
            self.assertIn("25%", agy_quota(("agy",))[0])
        with patch(
            "cli_telegram_gateway.diagnostics._read",
            return_value="    model: native-test\n    other: private",
        ):
            self.assertEqual(dsh_model(("dsh",)), "native-test")
        self.assertNotIn("example", safe_preview("AUTH_TOKEN=example"))

    def test_native_health_and_release_build(self):
        (self.app.config.project_dir / "RELEASE_COMMIT").write_text("1234567890abcdef")
        self.finish()
        self.app._publish_updates()
        self.message("/health")
        self.assertIn("1234567890ab", self.app._send.call_args.args[1])
        self.assertIsNotNone(self.app._last_delivery_delay)
        with patch(
            "cli_telegram_gateway.diagnostics._read", return_value="tool 12.34.56"
        ):
            self.message("/versions")
        self.assertIn("12.34.56", self.app._send.call_args.args[1])

    def test_pause_requires_all_pollers_and_no_workers(self):
        import os

        marker = self.app.config.runtime_dir / "polling-paused"
        self.app._waiting_bots.add("default")
        self.app._maintenance_ready()
        self.assertFalse(marker.exists())
        self.app._waiting_bots.add("other")
        self.app._background_count = 1
        self.app._maintenance_ready()
        self.assertFalse(marker.exists())
        self.app._background_count = 0
        self.app._maintenance_ready()
        self.assertEqual(marker.read_text(), str(os.getpid()))

    def test_missing_message_id_is_uncertain(self):
        from cli_telegram_gateway.telegram import TelegramClient

        with patch("urllib.request.urlopen") as request:
            request.return_value.__enter__.return_value.read.return_value = (
                b'{"ok":true,"result":{}}'
            )
            with self.assertRaises(TelegramError) as error:
                TelegramClient("test")._call(
                    "sendMessage", {"chat_id": 1, "text": "ok"}
                )
            self.assertTrue(error.exception.uncertain)
            self.assertFalse(error.exception.fallback_allowed)

    def test_idle_requires_readable_empty_work_records(self):
        import runpy

        idle_records = runpy.run_path(
            str(Path(__file__).resolve().parents[1] / "scripts/activate_gateway.py")
        )["idle_records"]
        state = self.root / "state.json"
        self.assertFalse(idle_records(self.root))
        for invalid in ("{", "{}", "[]", '{"in_flight":null}'):
            state.write_text(invalid)
            self.assertFalse(idle_records(self.root))
        for field in ("queues", "receipts", "deliveries", "in_flight"):
            state.write_text(json.dumps({"in_flight": {}, field: {"s": {}}}))
            self.assertFalse(idle_records(self.root))
        state.write_text('{"in_flight":{}}')
        self.assertTrue(idle_records(self.root))

    def test_default_profile_and_runtime_have_different_labels(self):
        with patch(
            "cli_telegram_gateway.models._run_listing",
            return_value="Default model: grok-x\n * grok-x (default)",
        ):
            session = self.app.sessions.create_headless("grok", self.root, 1)
            self.assertIn(
                "Native profile model: grok-x", self.app._model_view(session)[0]
            )
            self.assertIn(
                "Native profile model: grok-x",
                self.app._session_diagnostics_text(session, full=True),
            )
        with patch.dict("os.environ", {"PI_CODING_AGENT_DIR": str(self.root)}):
            (self.root / "settings.json").write_text(
                '{"defaultProvider":"p","defaultModel":"m"}'
            )
            self.assertEqual(self.app._profile_model(self.s), "p/m")
        event = {
            "type": "message_start",
            "message": {
                "role": "assistant",
                "model": "live",
                "provider": "p",
                "usage": {"input": 0},
            },
        }
        self.assertEqual(headless_usage("pi", event), {"model": "p/live"})

    def test_cross_runtime_duplicate_bot_lock(self):
        with patch.dict("os.environ", {"HOME": str(self.root)}):
            first = self.app
            other = test_app.GatewayEventTests().make_app(
                self.root / "other", bot_tokens=(("default", "21:x"),)
            )
            first._acquire_singleton_lock()
            try:
                with self.assertRaisesRegex(RuntimeError, "another|Another"):
                    other._acquire_singleton_lock()
            finally:
                first._lock_handle.close()
                for handle in first._entrance_locks:
                    handle.close()

    def test_failed_terminal_save_is_flushed_before_publication(self):
        self.message("start")
        self.app._on_headless_event(self.sid, "t1", "delta", "answer")
        with (
            patch.object(Path, "replace", side_effect=OSError()),
            self.assertLogs(level="ERROR"),
        ):
            self.app._on_headless_event(self.sid, "t1", "completed", None)
        self.assertTrue(self.restart().sessions.get_in_flight(self.sid))
        self.app.sessions.flush()
        recovered = self.restart()
        self.assertFalse(recovered.sessions.get_in_flight(self.sid))
        self.assertEqual(len(recovered.sessions.deliveries()), 1)
        recovered._recover_saved_work()
        recovered._publish_updates()
        self.assertFalse(recovered.sessions.deliveries())
        recovered.headless.start_turn.assert_not_called()

    def test_preflight_checks_executable_permission(self):
        import contextlib
        import io

        from cli_telegram_gateway.__main__ import check_config

        path = self.root / "cli"
        path.write_text("#!/bin/sh\nexit 0\n")
        config = replace(
            self.app.config, enabled_clis=("pi",), cli_commands={"pi": (str(path),)}
        )
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(check_config(config), 1)
            path.chmod(0o700)
            self.assertEqual(check_config(config), 0)

    def test_sigterm_delivered_to_worker_thread_exits_run_promptly(self):
        import signal
        import time

        app = self.app
        app._acquire_singleton_lock = lambda: None
        app._prepare_sessions = lambda: None
        app._recover_saved_work = lambda: None
        app._recover_interrupted_turns = lambda: None
        app.codex.start = Mock()
        app.codex.close = Mock()
        app.agy.start = Mock()
        app.agy.close = Mock()
        app.direct_commands.shutdown = Mock()
        for client in app._telegrams.values():
            client.set_commands = Mock()
            client.get_updates = lambda *_a, **_kw: (app.stop_event.wait(0.05), [])[1]

        worker_tid: list[int] = []
        ready = threading.Event()
        sent = threading.Event()

        def worker():
            worker_tid.append(threading.get_ident())
            ready.set()
            app.stop_event.wait(5)

        def trigger():
            ready.wait(2)
            # Wait until run() has started its pollers and entered the main wait loop.
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if (app.config.runtime_dir / "pollers-ready").is_file():
                    break
                time.sleep(0.02)
            signal.pthread_kill(worker_tid[0], signal.SIGTERM)
            sent.set()

        old_term = signal.getsignal(signal.SIGTERM)
        old_int = signal.getsignal(signal.SIGINT)
        t_worker = threading.Thread(target=worker, daemon=True)
        t_trigger = threading.Thread(target=trigger, daemon=True)
        t_worker.start()
        t_trigger.start()
        started = time.monotonic()
        try:
            app.run()
        finally:
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGINT, old_int)
        elapsed = time.monotonic() - started
        self.assertTrue(sent.is_set())
        self.assertLess(elapsed, 3.0)
        self.assertTrue(app.stop_event.is_set())
        self.assertTrue(app.codex._closing.is_set())
        self.assertTrue(app.agy._closing.is_set())
        app.direct_commands.shutdown.assert_called_once()

    def test_poller_leaves_updates_unacknowledged_when_stopped_during_get_updates(self):
        dispatched: list[dict] = []

        def fake_get_updates(_offset, _timeout):
            self.app._on_signal()
            return [test_app.text_update(500, 1, "should wait for new gateway")]

        self.app._telegram("default").get_updates = fake_get_updates
        self.app._dispatch_update = lambda _bot, upd: dispatched.append(upd)

        self.app._poll_bot("default")

        self.assertEqual(dispatched, [])
        self.assertEqual(self.app.sessions.receipts(), {})
        self.assertIsNone(self.app.sessions.get_telegram_offset("default"))

    def test_poller_stops_mid_batch_leaving_remaining_updates_unacknowledged(self):
        dispatched: list[int] = []
        batches = [
            [
                test_app.text_update(501, 1, "first"),
                test_app.text_update(502, 1, "second"),
            ]
        ]

        self.app._telegram("default").get_updates = lambda _o, _t: batches.pop(0) if batches else []

        def fake_dispatch(_bot, upd):
            dispatched.append(upd["update_id"])
            self.app._on_signal()

        self.app._dispatch_update = fake_dispatch

        self.app._poll_bot("default")

        self.assertEqual(dispatched, [501])
        self.assertEqual(self.app.sessions.receipts(), {})
        self.assertEqual(self.app.sessions.get_telegram_offset("default"), 502)
