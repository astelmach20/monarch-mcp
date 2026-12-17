import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jiter

from tools.output import ensure_context_safe_response, save_json_response


class OutputTests(unittest.TestCase):
    def test_save_json_response_writes_valid_indented_json_with_fallback(self) -> None:
        class CustomValue:
            def __str__(self) -> str:
                return "custom-value"

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"MONARCH_MCP_OUTPUT_DIR": tmpdir}):
                saved_path = save_json_response(
                    {"ok": True, "custom": CustomValue()},
                    prefix="test-prefix",
                )

            path = Path(saved_path)
            self.assertTrue(path.is_file())
            raw = path.read_bytes()
            self.assertIn(b"\n", raw)
            self.assertEqual(
                jiter.from_json(raw),
                {"ok": True, "custom": "custom-value"},
            )

    def test_ensure_context_safe_response_returns_payload_when_under_limit(self) -> None:
        payload = {"items": [1, 2, 3]}
        result = ensure_context_safe_response(
            payload,
            fallback={"summary": "truncated"},
            prefix="test-prefix",
            max_bytes=1024,
        )
        self.assertEqual(result, payload)

    def test_ensure_context_safe_response_saves_oversized_payload(self) -> None:
        payload = {"data": "x" * 200}
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"MONARCH_MCP_OUTPUT_DIR": tmpdir}):
                result = ensure_context_safe_response(
                    payload,
                    fallback={"summary": "truncated"},
                    prefix="test-prefix",
                    max_bytes=50,
                )

            self.assertTrue(result["saved_due_to_size"])
            self.assertEqual(result["summary"], "truncated")
            self.assertGreater(result["omitted_response_bytes"], 50)
            saved_path = Path(result["full_response_path"])
            self.assertEqual(jiter.from_json(saved_path.read_bytes()), payload)


if __name__ == "__main__":
    unittest.main()
