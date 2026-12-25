import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relay_pages import origin


class GatewayOriginTests(unittest.TestCase):
    def test_native_dsh_and_resident_agy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".runtime").mkdir()
            data = {
                "sessions": {
                    "a": {"cli": "agy"},
                    "b": {"cli": "dsh", "external_id": "native"},
                },
                "in_flight": {"a": {"bot_key": "one"}, "b": {"bot_key": "two"}},
            }
            (root / ".runtime/state.json").write_text(json.dumps(data))
            with patch.object(origin, "_ancestors", return_value=[["agy", "acp"]]):
                self.assertEqual(origin.detect(root), ("one", "AGY"))
            cmd = [
                "node",
                "/tools/@deepseek-ai/dsh/lib/bin.js",
                "--session-id",
                "native",
            ]
            with patch.object(origin, "_ancestors", return_value=[cmd]):
                self.assertEqual(origin.detect(root), ("two", "DSH"))
