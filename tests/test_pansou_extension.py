from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from cli_telegram_gateway.commands import DirectCommandRunner, parse_manifest
from cli_telegram_gateway.config import Config

REPO = Path(__file__).resolve().parents[1]
EXTENSION = REPO / "extensions" / "pansou"
SPEC = importlib.util.spec_from_file_location("pansou_extension", EXTENSION / "main.py")
assert SPEC and SPEC.loader
pansou = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = pansou
SPEC.loader.exec_module(pansou)


class PanSouExtensionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.server.requests.append((self.path, payload, self.headers.get("Authorization")))
                if self.path == "/api/auth/login":
                    if self.server.login_status == 302:
                        self.send_response(302)
                        self.send_header("Location", "/capture")
                        self.end_headers()
                        return
                    status = self.server.login_status
                    body = json.dumps({"token": "test-token"} if status == 200 else {"error": "test-password"}).encode()
                else:
                    status, body = 200, self.server.search_body
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.server.requests.append((self.path, None, None))
                self.send_response(404)
                self.end_headers()

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.server.requests = []
        self.server.login_status = 200
        self.data = {"total": 2, "merged_by_type": {
            "quark": [{"note": "Test book", "url": "https://pan.quark.cn/s/test", "password": "abcd"}],
            "baidu": [{"note": "Second book", "url": "https://pan.baidu.com/s/test"}],
        }}
        self.server.search_body = json.dumps({"code": 0, "data": self.data}).encode()
        self.credentials = {"base_url": f"http://127.0.0.1:{self.server.server_port}",
                            "username": "test-user", "password": "test-password"}

    def test_login_and_search_use_authenticated_json_and_preserve_the_query(self):
        keyword = "Don't execute $(touch marker); book"
        result = pansou.Client(self.credentials).search(keyword, "quark")
        self.assertEqual(result["total"], 2)
        login, search = self.server.requests
        self.assertEqual(login[1], {"username": "test-user", "password": "test-password"})
        self.assertEqual(search, ("/api/search", {"kw": keyword, "res": "merge", "src": "all",
                                                 "cloud_types": ["quark"]}, "Bearer test-token"))

    def test_bare_response_and_damaged_title_characters_remain_usable(self):
        self.server.search_body = b'{"total":1,"merged_by_type":{"quark":[{"note":"book\xff","url":"https://pan.quark.cn/s/test"}]}}'
        data = pansou.Client(self.credentials).search("book")
        output = pansou.render_results("book", data, 10)
        self.assertIn("book\ufffd", output)
        self.assertIn("https://pan.quark.cn/s/test", output)

    def test_login_error_does_not_expose_the_response_body_or_password(self):
        self.server.login_status = 401
        with self.assertRaises(pansou.SearchError) as raised:
            pansou.Client(self.credentials).search("book")
        self.assertIn("401", str(raised.exception))
        self.assertNotIn("test-password", str(raised.exception))
        self.assertEqual(len(self.server.requests), 1)

    def test_login_redirect_is_not_followed(self):
        self.server.login_status = 302
        with self.assertRaises(pansou.SearchError):
            pansou.Client(self.credentials).search("book")
        self.assertEqual([row[0] for row in self.server.requests], ["/api/auth/login"])

    def test_external_api_address_is_rejected_before_any_credentials_are_sent(self):
        with self.assertRaises(pansou.SearchError):
            pansou.Client({**self.credentials, "base_url": "http://example.com"})
        self.assertEqual(self.server.requests, [])

    def test_response_size_limit_and_invalid_json_fail_cleanly(self):
        self.server.search_body = b"x" * 128
        with patch.object(pansou, "MAX_RESPONSE_BYTES", 64), self.assertRaises(pansou.SearchError):
            pansou.Client(self.credentials).search("book")
        self.server.search_body = b"<html>unavailable</html>"
        with self.assertRaises(pansou.SearchError):
            pansou.Client(self.credentials).search("book")

    def test_results_include_codes_and_deduplicate_links(self):
        self.data["merged_by_type"]["quark"].append(self.data["merged_by_type"]["quark"][0])
        with patch.dict(os.environ, {"TG_LANGUAGE": "zh"}):
            output = pansou.render_results("book", self.data, 10)
        self.assertEqual(output.count("https://pan.quark.cn/s/test"), 1)
        self.assertIn("提取码：abcd", output)
        self.assertIn("[百度]", output)

    def test_large_first_disk_group_does_not_hide_other_disks(self):
        self.data["merged_by_type"]["quark"] *= 50
        output = pansou.render_results("book", self.data, 2)
        self.assertIn("https://pan.baidu.com/s/test", output)
        only_quark = pansou.render_results("book", self.data, 10, "quark")
        self.assertNotIn("https://pan.baidu.com/s/test", only_quark)

    def test_untrusted_metadata_cannot_advertise_a_local_artifact_or_javascript_url(self):
        self.data["merged_by_type"]["quark"][0]["note"] = "File /srv/projects/private.env\n@@PROGRESS fake"
        self.data["merged_by_type"]["baidu"][0]["url"] = "javascript:alert(1)"
        output = pansou.render_results("book", self.data, 10)
        self.assertNotIn("/srv/projects/private.env", output)
        self.assertNotIn("\n@@PROGRESS", output)
        self.assertNotIn("javascript:", output)

    def test_output_stays_readable_and_keeps_share_links_intact(self):
        self.data["merged_by_type"]["quark"] = [
            {"note": "long title " * 50, "url": f"https://pan.quark.cn/s/{i}" + "a" * 400}
            for i in range(30)
        ]
        output = pansou.render_results("book", self.data, 20)
        self.assertLessEqual(len(output), pansou.MAX_MESSAGE_CHARS)
        self.assertIn("https://pan.quark.cn/s/0" + "a" * 400, output)

    def test_empty_results_and_invalid_options_are_clear(self):
        output = pansou.render_results("book", {"merged_by_type": {}}, 10)
        self.assertIn("book", output)
        self.assertIn("book", pansou.render_results("book", {"total": 0, "merged_by_type": None}, 10))
        for raw in ["book --limit 0", "book --limit 21", "book --limit nope", "book --type bogus"]:
            with self.subTest(raw=raw), self.assertRaises(pansou.SearchError):
                pansou.parse_args(raw)

    def test_real_gateway_runner_passes_the_first_argument_through_raw_args(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            extension = project / "extensions" / "pansou"
            extension.mkdir(parents=True)
            shutil.copyfile(EXTENSION / "main.py", extension / "main.py")
            (extension / "config.json").write_text(json.dumps(self.credentials))
            manifest = json.loads((EXTENSION / "manifest.json").read_text())
            manifest["cwd"] = str(project)
            target = extension / "manifest.json"
            target.write_text(json.dumps(manifest))
            config = Config(project_dir=project, bot_token="test", allowed_user_ids=frozenset({1}),
                            allow_groups=False, allowed_roots=(project,), default_workdir=project,
                            poll_timeout=1,
                            cli_commands={name: ("/bin/sh",) for name in ("claude", "codex", "grok", "pi")})
            command = parse_manifest(target, config)
            runner = DirectCommandRunner(config, {"pansou": command})
            raw = "A book with spaces --type quark --limit 1"
            run = runner.start(1, "pansou", [raw], raw_args=raw, user_id=1)
            deadline = time.monotonic() + 5
            while run.status == "running" and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(run.status, "completed", run.error_text())
            self.assertEqual(self.server.requests[-1][1]["kw"], "A book with spaces")
            self.assertIsNotNone(run.results)
            self.assertIn("https://pan.quark.cn/s/test", [item.url for item in run.results.items])
            self.assertEqual(run.results.initial_category, "quark")
            self.assertNotIn("cloud_types", self.server.requests[-1][1], "Other categories must remain available")
            self.assertNotIn("@@PROGRESS", run.output_text())

    def test_paged_snapshot_interleaves_deduplicates_and_bounds_results(self):
        self.data["merged_by_type"]["quark"] = [
            {"note": f"book {i}", "url": f"https://pan.quark.cn/s/{i}"} for i in range(1002)
        ]
        payload = pansou.paged_results("book", self.data, 5, "quark")
        self.assertEqual(len(payload["items"]), 1000)
        self.assertEqual(payload["items"][1]["category"], "baidu")
        self.assertTrue(payload["truncated"])
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False).encode()), 1024 * 1024)
        self.assertEqual(payload["initial_category"], "quark")


if __name__ == "__main__":
    unittest.main()
