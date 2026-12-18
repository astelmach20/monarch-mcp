import asyncio
import os
import unittest
from email.utils import formatdate
from unittest.mock import AsyncMock, patch

import httpx

from tools import client as c
from tools.auth import login


def response(status, data=None, **headers):
    return httpx.Response(status, json=data or {}, headers=headers)


def session(value):
    return c.WebSession(value, "csrf").encode()


def signed_in(value):
    return httpx.Response(
        200,
        request=httpx.Request("POST", c.LOGIN_URL),
        headers={"set-cookie": f"session_id={value}; Path=/; Secure; HttpOnly"},
    )


async def read():
    return await c.query("X", "query X { x }")


class AuthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                MONARCH_EMAIL="fixture",
                MONARCH_PASSWORD="fake-secret",
                MONARCH_TOTP_SECRET="",
            )
        )
        self.enterContext(
            patch.multiple(
                c,
                _cache=None,
                _state={"token": session("old")},
                _generation=0,
                _last_manual_login=0,
                _auth_lock=asyncio.Lock(),
                _auth_until=0,
                _retry_until=0,
            )
        )
        self.bootstrap = self.enterContext(
            patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock)
        )
        self.bootstrap.return_value = httpx.Response(
            200,
            request=httpx.Request("GET", c.CSRF_URL),
            headers={"set-cookie": "csrftoken=csrf; Path=/; Secure"},
        )
        self.save = self.enterContext(patch.object(c, "write_env_values"))
        self.post = self.enterContext(
            patch.object(httpx.AsyncClient, "post", new_callable=AsyncMock)
        )
        self.now = 100
        clock = self.enterContext(patch.object(c, "time"))
        clock.monotonic.side_effect = lambda: self.now
        clock.time.side_effect = lambda: self.now

        async def advance(delay):
            self.now += delay

        self.sleep = self.enterContext(
            patch.object(c.asyncio, "sleep", side_effect=advance)
        )

    async def burst(self, rejected, result):
        barrier = asyncio.Barrier(4)
        self.logins = 0

        async def post(url, headers, **kwargs):
            if url == c.LOGIN_URL:
                self.logins += 1
                await asyncio.get_running_loop().run_in_executor(None, lambda: None)
                return result
            if (
                headers["cookie"].startswith("session_id=old;")
                and self.post.await_count <= 4
            ):
                await barrier.wait()
                return rejected
            return response(200, {"data": {"x": 1}})

        self.post.side_effect = post
        return await asyncio.wait_for(
            asyncio.gather(*(read() for _ in range(4)), return_exceptions=True), 5
        )

    async def test_plain_forbidden(self):
        results = await self.burst(response(403), None)
        self.assertEqual(self.logins, 0)
        self.assertTrue(all("access denied" in str(r) for r in results))

    async def test_single_flight(self):
        results = await self.burst(response(401), signed_in("new"))
        self.assertEqual(results, [{"data": {"x": 1}}] * 4)
        self.assertEqual(self.logins, 1)
        self.save.assert_called_once_with({"MONARCH_TOKEN": session("new")})
        self.assertEqual(os.environ["MONARCH_TOKEN"], session("new"))

    async def test_same_token_generation(self):
        await self.burst(response(403, {"code": "TOKEN_EXPIRED"}), signed_in("old"))
        self.assertEqual(self.logins, 1)

    async def test_failure_shared_and_expires(self):
        results = await self.burst(
            response(401), response(403, {"detail": "fake-secret"})
        )
        self.assertEqual(self.logins, 1)
        self.assertTrue(
            all(
                isinstance(r, c.MonarchError) and "fake-secret" not in str(r)
                for r in results
            )
        )
        with self.assertRaisesRegex(c.MonarchError, "cooldown"):
            await c.login_with_stored_credentials()
        self.now += 61
        self.post.side_effect = [signed_in("new")]
        self.assertEqual(await c.login_with_stored_credentials(), session("new"))

    async def test_rejected_refresh(self):
        self.post.side_effect = [
            response(401),
            signed_in("new"),
            response(401),
        ]
        with self.assertRaises(c.ExpiredToken):
            await read()
        with self.assertRaisesRegex(c.MonarchError, "cooldown"):
            await c.login_with_stored_credentials()

    async def test_explicit_mfa(self):
        self.post.side_effect = [
            response(403, {"detail": "Multi-factor authentication required."}),
            signed_in("fake-secret-token"),
        ]
        with patch.object(c, "_totp", return_value="000000"):
            result = await login("fixture", "fake-secret")
        self.assertTrue(result["success"])
        self.assertNotIn("fake-secret", str(result))
        assert self.post.await_args is not None
        self.assertEqual(self.post.await_args.kwargs["json"]["totp"], "000000")

    async def test_mfa_required_to_proceed(self):
        challenge = response(403, {"detail": "MFA is required to proceed."})
        self.post.side_effect = [challenge, signed_in("fresh")]
        with patch.object(c, "_totp", return_value="000000") as totp:
            self.assertEqual(await c.login_with_stored_credentials(), session("fresh"))
        totp.assert_called_once_with()
        self.assertEqual(self.post.await_count, 2)
        first, second = self.post.await_args_list
        self.assertNotIn("totp", first.kwargs["json"])
        self.assertEqual(second.kwargs["json"]["totp"], "000000")

    async def test_repeated_mfa_challenge_stops(self):
        self.post.return_value = response(
            403, {"detail": "MFA is required to proceed."}
        )
        with (
            patch.object(c, "_totp", return_value="000000"),
            self.assertRaises(c.MFARequired),
        ):
            await c.login_with_stored_credentials()
        self.assertEqual(self.post.await_count, 2)

    async def test_missing_mfa(self):
        self.post.return_value = response(403, {"code": "MFA_REQUIRED"})
        with self.assertRaises(c.MFARequired):
            await c.login_with_stored_credentials()
        self.assertEqual(self.post.await_count, 1)

    async def test_login_forbidden_no_totp(self):
        self.post.return_value = response(403)
        with (
            patch.object(c, "_totp") as totp,
            self.assertRaisesRegex(c.MonarchError, "access denied"),
        ):
            await c.login_with_stored_credentials()
        totp.assert_not_called()

    async def test_no_response_echo(self):
        self.post.return_value = response(200, {"debug": "fake-secret"})
        with self.assertLogs(c.log, level="INFO") as logs:
            result = await login("fixture", "fake-secret")
        self.assertNotIn("fake-secret", str(logs.output))
        self.assertIn("monarch.auth_failed", str(logs.output))
        self.assertFalse(result["success"])
        self.assertNotIn("fake-secret", str(result))
        self.save.assert_not_called()

    async def test_retry_after_and_backoff(self):
        self.post.side_effect = [
            response(429, **{"Retry-After": "3"}),
            response(503),
            response(200),
        ]
        await read()
        self.assertEqual(self.now, 105)
        self.assertEqual(self.post.await_count, 3)

    async def test_long_wait_is_shared(self):
        self.post.return_value = response(
            429, **{"Retry-After": formatdate(220, usegmt=True)}
        )
        with self.assertRaisesRegex(c.MonarchError, "rate limited"):
            await read()
        self.now += 90
        with self.assertRaisesRegex(c.MonarchError, "Retry-After"):
            await read()
        self.assertEqual(self.post.await_count, 1)

    async def test_login_throttle(self):
        self.post.return_value = response(429, **{"Retry-After": "120"})
        with self.assertRaisesRegex(c.MonarchError, "rate limited"):
            await c.login_with_stored_credentials()
        self.now += 80
        with self.assertRaisesRegex(c.MonarchError, "cooldown"):
            await c.login_with_stored_credentials()
        self.assertEqual(self.post.await_count, 1)

    async def test_bounded_transient(self):
        self.post.side_effect = [
            httpx.ReadTimeout("fake-secret"),
            response(502),
            response(503),
        ]
        with self.assertRaisesRegex(c.MonarchError, "temporary"):
            await read()
        self.assertEqual(self.post.await_count, 3)

    async def test_no_mutation_replay(self):
        self.post.return_value = response(503)
        with self.assertRaises(c.MonarchError):
            await c.query("X", "mutation X { x }")
        self.assertEqual(self.post.await_count, 1)

    async def test_missing_token_only_one_login(self):
        c._state["token"] = ""
        self.post.side_effect = [signed_in("new"), response(401)]
        with self.assertRaises(c.ExpiredToken):
            await read()
        self.assertEqual(self.post.await_count, 2)

    async def test_graphql_error_code(self):
        self.post.side_effect = [
            response(200, {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}]}),
            signed_in("new"),
            response(200, {"data": {"x": 1}}),
        ]
        self.assertEqual(await read(), {"data": {"x": 1}})

    async def test_manual_login_stops_inflight_mutation(self):
        async def switch(url, **kwargs):
            if url == c.LOGIN_URL:
                return signed_in("other")
            await c.login_with_stored_credentials(credentials=("other", "dummy"))
            return response(401)

        self.post.side_effect = switch
        with self.assertRaisesRegex(c.MonarchError, "account changed"):
            await c.query("X", "mutation X { x }")
        self.assertEqual(self.post.await_count, 2)

    async def test_missing_password_allows_immediate_manual_login(self):
        os.environ["MONARCH_PASSWORD"] = ""
        self.post.side_effect = [response(401), signed_in("new")]
        with self.assertRaisesRegex(c.MonarchError, "credentials missing"):
            await read()
        self.assertTrue((await login("fixture", "dummy"))["success"])

    async def test_partial_mutation(self):
        data = {"data": {"save": {"id": 1}}, "errors": [{"code": "RATE_LIMITED"}]}
        self.post.return_value = response(200, data)
        self.assertEqual(await c.query("Save", "mutation Save { save { id } }"), data)
        self.assertEqual(self.post.await_count, 1)

    async def test_local_wait_does_not_extend_auth_cooldown(self):
        c._retry_until = self.now + 3
        with self.assertRaises(c.RetryCooldown):
            await c.login_with_stored_credentials()
        self.now += 3
        self.post.return_value = signed_in("new")
        self.assertEqual(await c.login_with_stored_credentials(), session("new"))

    async def test_switch_during_backoff(self):
        self.post.side_effect = [response(503), signed_in("other")]

        async def switch(delay):
            await c.login_with_stored_credentials(credentials=("other", "dummy"))

        self.sleep.side_effect = switch
        with self.assertRaisesRegex(c.MonarchError, "account changed"):
            await read()
        self.assertEqual(self.post.await_count, 2)

    async def test_switch_before_success(self):
        async def switch(url, **kwargs):
            if url == c.LOGIN_URL:
                return signed_in("other")
            await c.login_with_stored_credentials(credentials=("other", "dummy"))
            return response(200, {"data": {"x": 1}})

        self.post.side_effect = switch
        with self.assertRaisesRegex(c.MonarchError, "account changed"):
            await read()

    async def test_partial_read_recovers(self):
        self.post.side_effect = [
            response(200, {"data": {"x": None}, "errors": [{"code": "RATE_LIMITED"}]}),
            response(
                200, {"data": {"x": None}, "errors": [{"code": "UNAUTHENTICATED"}]}
            ),
            signed_in("new"),
            response(200, {"data": {"x": 1}}),
        ]
        self.assertEqual(await read(), {"data": {"x": 1}})

    async def test_multi_factor_auth_required(self):
        self.post.side_effect = [
            response(403, {"detail": "Multi-Factor Auth Required"}),
            signed_in("new"),
        ]
        with patch.object(c, "_totp", return_value="000000"):
            self.assertEqual(await c.login_with_stored_credentials(), session("new"))

    async def test_partial_401_never_replays_write(self):
        data = {"data": {"save": {"id": 1}}}
        self.post.return_value = response(401, data)
        with self.assertRaisesRegex(c.MonarchError, "outcome unknown"):
            await c.query("Save", "mutation Save { save { id } }")
        self.assertEqual(self.post.await_count, 1)

    async def test_failed_null_write(self):
        self.post.return_value = response(503, {"data": {"save": None}})
        with self.assertRaisesRegex(c.MonarchError, "temporary"):
            await c.query("Save", "mutation Save { save { id } }")
        self.assertEqual(self.post.await_count, 1)

    async def test_null_401_write_is_ambiguous(self):
        self.post.return_value = response(401, {"data": {"save": None}})
        with self.assertRaisesRegex(c.MonarchError, "outcome unknown"):
            await c.query("Save", "mutation Save { save { id } }")
        self.assertEqual(self.post.await_count, 1)

    async def test_invalid_token(self):
        self.post.return_value = response(200, {"token": " padded "})
        with self.assertRaises(c.MonarchError):
            await c.login_with_stored_credentials()
        self.save.assert_not_called()

    async def test_503_mutation_errors(self):
        self.post.return_value = response(
            503, {"data": {"save": {"errors": ["failed"]}}}
        )
        with self.assertRaisesRegex(c.MonarchError, "temporary"):
            await c.query("Save", "mutation Save { save { id } }")
        self.assertEqual(self.post.await_count, 1)

    async def test_created_id_survives_followup_cooldown(self):
        from tools.transactions import create_transaction

        data = {
            "data": {"createTransaction": {"transaction": {"id": "created"}}},
            "errors": [{"code": "RATE_LIMITED"}],
        }
        self.post.return_value = response(200, data, **{"Retry-After": "30"})
        result = await create_transaction(
            "a", 1, "2026-01-01", "fixture", category_id="c", tag_ids=["t"]
        )
        self.assertEqual(result["data"], data["data"])
        self.assertIn("followup_error", result)
        self.assertEqual(self.post.await_count, 1)

    async def test_verification_throttle_preserves_goal_result(self):
        from tools.goal_allocations import link_goal_to_account

        data = {"data": {"createGoalAccountAllocation": {"id": "linked"}}}
        self.post.side_effect = [
            response(200, data),
            response(429, **{"Retry-After": "30"}),
        ]
        result = await link_goal_to_account("g", "a")
        self.assertEqual(result["data"], data["data"])
        self.assertIn("verificationError", result)
        self.assertEqual(self.post.await_count, 2)

    async def test_decode_failure_does_not_replay(self):
        self.post.side_effect = httpx.DecodingError("fake-secret")
        with self.assertRaisesRegex(c.MonarchError, "transport failure"):
            await c.query("Save", "mutation Save { save { id } }")
        self.assertEqual(self.post.await_count, 1)


class LocalStorageTests(unittest.TestCase):
    def test_restart_env_precedence(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from dotenv import load_dotenv

        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, MONARCH_TOKEN="injected"),
        ):
            path = Path(directory) / ".env"
            path.write_text("MONARCH_TOKEN=old\nOTHER=kept")
            with patch.object(
                c, "__file__", str(Path(directory) / "tools" / "client.py")
            ):
                with self.assertRaises(c.MonarchError):
                    c.write_env_values({"MONARCH_PASSWORD": "$" + "{EXAMPLE}"})
                password = "dummy" + chr(92)
                c.write_env_values(
                    {
                        "MONARCH_TOKEN": "initial",
                        "MONARCH_EMAIL": "fixture",
                        "MONARCH_PASSWORD": password,
                    }
                )
                c.write_env_values({"MONARCH_TOKEN": "refreshed"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            os.environ.pop("MONARCH_PASSWORD", None)
            load_dotenv(path)
            self.assertEqual(os.environ["MONARCH_PASSWORD"], password)
            self.assertEqual(os.environ["MONARCH_TOKEN"], "injected")
            del os.environ["MONARCH_TOKEN"]
            load_dotenv(path)
            self.assertEqual(os.environ["MONARCH_TOKEN"], "refreshed")
