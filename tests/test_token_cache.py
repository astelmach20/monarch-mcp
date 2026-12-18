import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import client
from tools.token_cache import TokenCache


@unittest.skipUnless(os.name == "posix", "Managed cache requires POSIX permissions")
class CacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_reject_insecure_cache(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "session"
            cache = TokenCache(str(path), "fixture", "")
            cache.save("fresh")
            path.write_text("other configuration")
            with self.assertRaises(PermissionError):
                cache.save("other")
            self.assertEqual(path.read_text(),"other configuration")
            path.unlink()
            cache.save("fresh")
            path.chmod(0o644)
            self.assertEqual(cache.load("fallback"), "fallback")
            path.chmod(0o600)
            link = Path(d) / "symlink"
            link.symlink_to(path)
            self.assertEqual(
                TokenCache(str(link), "fixture", "").load("fallback"), "fallback"
            )
            with patch("tools.token_cache.os.geteuid", return_value=os.getuid() + 1):
                self.assertEqual(cache.load("fallback"), "fallback")
            Path(d).chmod(0o777)
            self.assertEqual(cache.load("fallback"), "fallback")
            with self.assertRaises(PermissionError):
                cache.save("other")

    async def test_refresh_survives_restart_and_respects_rotation(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "private" / "session"
            cache = TokenCache(str(path), "fixture", "old")
            self.assertEqual(cache.load("old"), "old")
            with (
                patch.object(client, "_cache", cache),
                patch.object(client, "_state", {"token": "old"}),
                patch.object(client, "_generation", 0),
                patch.object(client, "_auth_until", 0),
                patch.dict(
                    os.environ,
                    MONARCH_EMAIL="fixture",
                    MONARCH_PASSWORD="dummy-password",
                ),
                patch.object(client, "_login", return_value="fresh"),
                patch.object(client, "write_env_values") as save_env,
            ):
                await client.login_with_stored_credentials()
                save_env.assert_not_called()
                with (
                    patch.object(
                        cache, "save", side_effect=PermissionError("private-fixture")
                    ),
                    patch.object(client, "_login", return_value="memory"),
                    self.assertLogs(client.log, level="WARNING") as logs,
                ):
                    await client.login_with_stored_credentials()
                self.assertEqual(client._state["token"], "memory")
                self.assertEqual(client._auth_until, 0)
                self.assertIn("cache_write_failed", str(logs.output))
                self.assertNotIn("private-fixture", str(logs.output))
                with self.assertRaises(client.MonarchError):
                    await client.login_with_stored_credentials(
                        credentials=("different", "dummy-password")
                    )
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("dummy-password", path.read_text())
            self.assertEqual(
                TokenCache(str(path), "fixture", "old").load("old"), "fresh"
            )
            self.assertEqual(
                TokenCache(str(path), "fixture", "rotated").load("rotated"), "rotated"
            )
            self.assertEqual(TokenCache(str(path), "other", "old").load("old"), "old")
            path.write_text("corrupt")
            with self.assertLogs("tools.token_cache", level="WARNING"):
                self.assertEqual(cache.load("old"), "old")
