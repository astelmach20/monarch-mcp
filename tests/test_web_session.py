import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from tools import client as c
from tools.web_session import WebSession


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                MONARCH_EMAIL="fixture",
                MONARCH_PASSWORD="pw-fixture",
                MONARCH_TOTP_SECRET="",
            )
        )
        self.enterContext(
            patch.multiple(
                c,
                _cache=None,
                _state={"token": "legacy"},
                _generation=0,
                _auth_until=0,
                _last_manual_login=0,
                _retry_until=0,
                _auth_lock=asyncio.Lock(),
            )
        )
        self.save = self.enterContext(patch.object(c, "write_env_values"))

    def test_round_trip_and_redaction(self):
        session = WebSession("session-fixture", "csrf-fixture", 100)
        self.assertTrue(session.expired)
        self.assertEqual(WebSession.decode(session.encode()), session)
        self.assertNotIn("fixture", repr(session))
        for invalid in ("old-token", "web-v1.!!", "web-v1.e30="):
            self.assertIsNone(WebSession.decode(invalid))
        for invalid in ("", "bad; name=val", "bad\r\n", "bad\\", "☁", "bad,other"):
            with self.assertRaises(ValueError):
                WebSession(invalid, "csrf")

    async def test_first_login_refresh_and_restart(self):
        requests = []

        def handle(request):
            requests.append(request)
            self.assertNotIn("authorization", request.headers)
            if request.url.path == "/auth/csrf/":
                self.assertEqual(request.method, "GET")
                self.assertNotIn("cookie", request.headers)
                return httpx.Response(
                    200,
                    headers={
                        "Set-Cookie": "csrftoken=initial; Domain=.monarch.com; Path=/; Secure"
                    },
                )
            if request.url.path == "/auth/web/login/":
                body = json.loads(request.content)
                self.assertTrue(body["web_stay_signed_in"])
                if "totp" not in body:
                    self.assertEqual(request.headers["x-csrftoken"], "initial")
                    return httpx.Response(
                        403,
                        json={"detail": "MFA is required to proceed."},
                        headers={
                            "Set-Cookie": "csrftoken=updated; Domain=.monarch.com; Path=/; Secure"
                        },
                    )
                self.assertEqual(request.headers["x-csrftoken"], "updated")
                self.assertIn("csrftoken=updated", request.headers["cookie"])
                self.assertEqual(body["totp"], "000000")
                return httpx.Response(
                    200,
                    headers=[
                        (
                            "set-cookie",
                            "session_id=fixture; Secure; HttpOnly; Path=/; Max-Age=3600",
                        ),
                        (
                            "set-cookie",
                            "csrftoken=after; Domain=.monarch.com; Path=/; Secure",
                        ),
                    ],
                )
            self.assertEqual(request.url.path, "/graphql")
            self.assertEqual(request.headers["x-csrftoken"], "after")
            self.assertEqual(
                request.headers["cookie"], "session_id=fixture; csrftoken=after"
            )
            return httpx.Response(200, json={"data": {"ok": True}})

        cls = httpx.AsyncClient
        with (
            patch.object(
                c.httpx,
                "AsyncClient",
                side_effect=lambda: cls(transport=httpx.MockTransport(handle)),
            ),
            patch.object(c, "_totp", return_value="000000"),
            self.assertLogs(c.log, level="INFO") as logs,
        ):
            await c.query("X", "query X { ok }")
            c._state["token"] = self.save.call_args.args[0]["MONARCH_TOKEN"]
            await c.query("X", "query X { ok }")
        self.assertEqual(len(requests), 5)
        for secret in ("fixture", "000000", c._state["token"]):
            self.assertNotIn(secret, str(logs.output))

    async def test_missing_csrf_stops_before_password(self):
        with (
            patch.object(
                httpx.AsyncClient,
                "get",
                return_value=httpx.Response(
                    200, request=httpx.Request("GET", c.CSRF_URL)
                ),
            ),
            patch.object(httpx.AsyncClient, "post") as post,
        ):
            with self.assertRaisesRegex(c.MonarchError, "CSRF"):
                await c.login_with_stored_credentials()
            post.assert_not_called()
        self.save.assert_not_called()
