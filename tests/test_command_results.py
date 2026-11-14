from __future__ import annotations

import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from cli_telegram_gateway.app import GatewayApp
from cli_telegram_gateway.command_results import (
    CommandResults, MAX_RESULT_MESSAGE_UNITS, RESULT_VIEW_TTL,
)
from cli_telegram_gateway.commands import CommandManifestError, DirectCommandRun, parse_manifest
from cli_telegram_gateway.config import Config
from cli_telegram_gateway.i18n import set_language
from cli_telegram_gateway.telegram import TelegramError


def result_payload():
    return {"title": "Book search", "category_labels": {"quark": "Quark", "baidu": "Baidu"},
            "items": [{"category": name, "title": f"{name}-{i}",
                       "url": f"https://example.com/{name}/{i}", "password": "abcd"}
                      for name, count in [("quark", 12), ("baidu", 4)] for i in range(count)],
            "page_size": 5}


class ResultLayoutTests(unittest.TestCase):
    def tearDown(self):
        set_language("en")

    def test_category_counts_page_boundaries_and_callback_sizes(self):
        data = CommandResults.from_json(json.dumps(result_payload()))
        first, markup = data.render("a" * 32, 0, 0)
        second, _ = data.render("a" * 32, 0, 1)
        last, _ = data.render("a" * 32, 0, 3)
        self.assertIn("16 links · Page 1/4", first)
        self.assertIn("quark-0", first)
        self.assertNotIn("quark-5", first)
        self.assertIn("quark-5", second)
        self.assertIn("baidu-3", last)
        self.assertIn("Baidu (4)", str(markup))
        self.assertTrue(all(len(button["callback_data"].encode()) <= 64
                            for row in markup["inline_keyboard"] for button in row))
        category, _ = data.render("a" * 32, 2, 0)
        self.assertIn("Baidu · 4 links · Page 1/1", category)
        self.assertNotIn("quark-", category)

    def test_long_unicode_entries_remain_intact_across_shorter_pages(self):
        payload = result_payload()
        payload["items"] = [{"category": "quark", "title": "😀" * 120,
                             "url": f"https://example.com/{i}/" + "a" * 1400} for i in range(3)]
        payload["page_size"] = 20
        data = CommandResults.from_json(json.dumps(payload))
        for page in range(3):
            text, _ = data.render("a" * 32, 0, page)
            self.assertIn(f"https://example.com/{page}/" + "a" * 1400, text)
            self.assertLessEqual(len(text.encode("utf-16-le")) // 2, MAX_RESULT_MESSAGE_UNITS)

    def test_invalid_links_duplicate_urls_and_markdown_metadata_are_not_executed(self):
        payload = result_payload()
        payload["items"] = [
            {"category": "quark", "title": "[fake](file:///private)\n`text`", "url": "https://example.com/one"},
            {"category": "baidu", "url": "https://example.com/one"},
            {"category": "quark", "url": "file:///private"},
            {"category": "quark", "url": "javascript:alert(1)"},
        ]
        data = CommandResults.from_json(json.dumps(payload))
        text, _ = data.render("a" * 32, 0, 0)
        self.assertEqual(len(data.items), 1)
        self.assertNotIn("[fake]", text)
        self.assertNotIn("`text`", text)

    def test_empty_results_and_chinese_controls(self):
        empty = CommandResults.from_json('{"title":"book","items":[]}')
        text, markup = empty.render("a" * 32, 0, 0)
        self.assertIn("No results", text)
        self.assertIsNone(markup)
        set_language("zh")
        data = CommandResults.from_json(json.dumps(result_payload()))
        text, markup = data.render("a" * 32, 0, 0)
        self.assertIn("第 1/4 页", text)
        self.assertIn("提取码：abcd", text)
        self.assertIn("下一页", str(markup))

    def test_payload_limits_and_bad_indices_fail_without_rendering(self):
        payload = result_payload()
        with self.assertRaises(ValueError):
            CommandResults.from_json(json.dumps({**payload, "items": payload["items"] * 100}))
        with self.assertRaises(ValueError):
            CommandResults.from_json(json.dumps({**payload, "page_size": True}))
        with self.assertRaises(ValueError):
            CommandResults.from_json('x' * (1024 * 1024 + 1))
        data = CommandResults.from_json(json.dumps(payload))
        for category, page in [(-1, 0), (10, 0), (0, -1), (0, 4)]:
            with self.subTest(category=category, page=page), self.assertRaises(ValueError):
                data.render("a" * 32, category, page)


class ResultCardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name)
        self.extension = self.project / "extensions/demo"
        self.extension.mkdir(parents=True)
        self.manifest = {"schema_version": 1, "id": "demo", "command": "demo",
                         "exec": ["python3", "main.py"], "result_view": "paged"}
        self.manifest_path = self.extension / "manifest.json"
        self.manifest_path.write_text(json.dumps(self.manifest))
        self.payload = result_payload()
        self.script('print(' + repr('@@RESULTS ' + json.dumps(self.payload)) + ')')
        self.config = Config(
            project_dir=self.project, bot_token="test", bot_tokens=(("default", "test"), ("2", "test-two")),
            allowed_user_ids=frozenset({1, 2}), allow_groups=False, allowed_roots=(self.project,),
            default_workdir=self.project, poll_timeout=1, stream_update_interval=.01,
            cli_commands={name: ("/bin/sh",) for name in ("claude", "codex", "grok", "pi")},
        )
        self.app = GatewayApp(self.config)
        self.calls = []
        self.next_message_id = 100

        def call(bot, method, payload):
            self.calls.append((bot, method, json.loads(json.dumps(payload))))
            if method.startswith("send"):
                self.next_message_id += 1
            return {"message_id": payload.get("message_id", self.next_message_id)}

        for key, client in self.app._telegrams.items():
            client._call = lambda method, payload, bot=key: call(bot, method, payload)
        self.app._run_in_background = lambda _name, function, *args: function(*args)
        self.app._bot_local.user_id = 1
        self.addCleanup(set_language, "en")

    def script(self, text):
        (self.extension / "main.py").write_text(text + "\n")

    def start(self):
        self.app._handle_command(1, "demo", "book")
        run = self.app.direct_commands.runs()[0]
        deadline = time.monotonic() + 5
        while run.status == "running" and time.monotonic() < deadline:
            time.sleep(.01)
        self.app._pump_direct_commands(time.monotonic())
        return run

    def callback(self, run, category=0, page=1, *, user=1, chat=1, bot="default", message=None):
        with self.app._bot_scope(bot):
            self.app.handle_update({"callback_query": {
                "id": "callback", "from": {"id": user},
                "data": f"results:{run.turn_id}:{category}:{page}",
                "message": {"message_id": run.message_id if message is None else message,
                            "chat": {"id": chat, "type": "private"}},
            }})

    def edits(self):
        return [row for row in self.calls if row[1].startswith("edit")]

    def test_one_card_survives_runner_retirement_and_paging_starts_no_new_command(self):
        run = self.start()
        self.assertEqual(run.status, "completed")
        self.assertEqual(self.app.direct_commands.runs(), [])
        self.assertEqual(len([row for row in self.calls if row[1].startswith("send")]), 1)
        self.assertIn("inline_keyboard", str(self.calls))
        self.assertNotIn("@@RESULTS", str(self.calls))
        with patch.object(self.app.direct_commands, "start", side_effect=AssertionError("must not run again")), \
             patch.object(self.app.codex, "start_turn", side_effect=AssertionError("must not use AI")), \
             patch.object(self.app.headless, "start_turn", side_effect=AssertionError("must not use AI")):
            self.callback(run)
        view = self.app._command_result_views[run.turn_id]
        self.assertEqual(view.page, 1)
        self.assertEqual(self.edits()[-1][2]["message_id"], run.message_id)
        self.assertIn("quark-5", str(self.edits()[-1]))

    def test_category_buttons_reset_to_the_first_page_and_counts_match(self):
        run = self.start()
        self.callback(run, page=2)
        self.callback(run, category=2, page=0)
        view = self.app._command_result_views[run.turn_id]
        self.assertEqual((view.category, view.page), (2, 0))
        self.assertIn("Baidu · 4 links · Page 1/1", str(self.edits()[-1]))
        self.assertNotIn("quark-", str(self.edits()[-1]))

    def test_callbacks_require_original_user_chat_bot_and_message(self):
        run = self.start()
        for change in [{"user": 2}, {"chat": 2}, {"bot": "2"}, {"message": run.message_id + 1}]:
            with self.subTest(change=change):
                before = len(self.edits())
                self.callback(run, **change)
                self.assertEqual(len(self.edits()), before)
                self.assertIn("Only the person", str(self.calls[-1]))

    def test_another_bot_keeps_its_own_result_card_and_callback_route(self):
        with self.app._bot_scope("2"):
            self.app.handle_update({"message": {"from": {"id": 1},
                                               "chat": {"id": 1, "type": "private"},
                                               "text": "/demo book"}})
        run = self.app.direct_commands.runs()[0]
        deadline = time.monotonic() + 5
        while run.status == "running" and time.monotonic() < deadline:
            time.sleep(.01)
        self.app._pump_direct_commands(time.monotonic())
        self.assertEqual(run.user_id, 1)
        self.callback(run, bot="2")
        self.assertEqual(self.edits()[-1][0], "2")
        self.assertEqual(self.edits()[-1][2]["message_id"], run.message_id)
        self.assertEqual(self.app._command_result_views[run.turn_id].page, 1)

    def test_expired_or_out_of_range_buttons_never_start_a_search(self):
        run = self.start()
        before = len(self.edits())
        self.callback(run, page=999)
        self.assertEqual(len(self.edits()), before)
        self.assertIn("Unknown action", str(self.calls[-1]))
        self.app._command_result_views[run.turn_id].created_at -= RESULT_VIEW_TTL + 1
        self.callback(run)
        self.assertEqual(len(self.edits()), before)
        self.assertIn("expired", str(self.calls[-1]))
        self.assertNotIn(run.turn_id, self.app._command_result_views)

    def test_noop_page_indicator_does_not_edit_the_card(self):
        run = self.start()
        before = len(self.edits())
        self.callback(run, page=0)
        self.assertEqual(len(self.edits()), before)

    def test_callback_edit_is_offloaded_and_latest_selection_wins(self):
        run = self.start()
        work = []
        self.app._run_in_background = lambda _name, function, *args: work.append((function, args))
        before = len(self.edits())
        self.callback(run, page=1)
        self.callback(run, category=2, page=0)
        self.assertEqual(len(self.edits()), before)
        for function, args in reversed(work):
            function(*args)
        self.assertEqual(len(self.edits()), before + 1)
        self.assertEqual(self.app._command_result_views[run.turn_id].category, 2)

    def test_transient_edit_failure_keeps_cursor_and_allows_retry(self):
        run = self.start()
        client = self.app._telegrams["default"]
        with patch.object(client, "edit_rich_markdown", side_effect=TelegramError("rate limited", retry_after=1)):
            self.callback(run)
        view = self.app._command_result_views[run.turn_id]
        self.assertEqual(view.page, 0)
        self.assertFalse(view.pending)
        self.callback(run)
        self.assertEqual(view.page, 1)

    def test_html_fallback_keeps_buttons_and_the_original_message(self):
        run = self.start()
        client = self.app._telegrams["default"]
        with patch.object(client, "edit_rich_markdown", side_effect=TelegramError("unsupported")):
            self.callback(run)
        view = self.app._command_result_views[run.turn_id]
        self.assertFalse(view.rich_mode)
        self.assertIn("inline_keyboard", str(self.edits()[-1]))
        self.assertEqual(self.edits()[-1][2]["message_id"], run.message_id)

    def test_result_cache_is_bounded_and_restart_expires_old_controls(self):
        run = self.start()
        with patch("cli_telegram_gateway.app.MAX_RESULT_VIEWS", 2):
            for _ in range(2):
                other = DirectCommandRun(command=run.command, chat_id=1, bot_key="default", args=[],
                                         raw_args="", user_id=1, status="completed", results=run.results)
                self.app._render_direct_command(other, time.monotonic())
        self.assertEqual(len(self.app._command_result_views), 2)
        self.assertNotIn(run.turn_id, self.app._command_result_views)
        self.app._command_result_views.clear()
        self.callback(run)
        self.assertIn("expired", str(self.calls[-1]))

    def test_malformed_duplicate_and_nonopted_in_result_packets(self):
        self.script("print('@@RESULTS invalid-json')")
        run = self.start()
        self.assertEqual(run.status, "failed")
        self.assertIn("invalid result list", run.error_text())
        self.assertNotIn("invalid-json", str(self.calls))
        self.script("print(" + repr('@@RESULTS ' + json.dumps(self.payload)) + ")\n"
                    + "print(" + repr('@@RESULTS ' + json.dumps(self.payload)) + ")")
        self.assertEqual(self.start().status, "failed")
        self.app.direct_commands.commands["demo"] = replace(run.command, result_view="")
        self.script("print('@@RESULTS literal text')")
        plain = self.start()
        self.assertEqual(plain.status, "completed")
        self.assertIn("@@RESULTS literal text", plain.output_text())

    def test_unknown_result_view_manifest_is_rejected(self):
        self.manifest_path.write_text(json.dumps({**self.manifest, "result_view": "arbitrary_ui"}))
        with self.assertRaises(CommandManifestError):
            parse_manifest(self.manifest_path, self.config)


if __name__ == "__main__":
    unittest.main()
