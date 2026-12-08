import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from tortoise import Tortoise, connections

BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from common.auth import (  # noqa: E402
    authenticate_token,
    create_token_pair,
    hash_password,
    verify_password,
)
from main import app  # noqa: E402
from models import AuthSession, User  # noqa: E402
from settings import (  # noqa: E402
    ACCESS_COOKIE_NAME,
    CSRF_COOKIE_NAME,
    JWT_REFRESH_EXPIRE_DAYS,
    REFRESH_COOKIE_NAME,
)


class RefreshTokenReuseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["models"]})
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()
        self.user = await User.create(
            username="refresh-user",
            password=hash_password("old-password"),
            role="用户",
        )
        self.session_id = "11111111-1111-4111-8111-111111111111"
        self.access_token, self.refresh_token, refresh_jti = create_token_pair(
            self.user,
            "用户",
            self.session_id,
        )
        await AuthSession.create(
            id=self.session_id,
            user_id=self.user.id,
            role="用户",
            refresh_jti=refresh_jti,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )
        self.csrf = "csrf-token"

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def _refresh(self, token):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            client.cookies.set(REFRESH_COOKIE_NAME, token)
            client.cookies.set(CSRF_COOKIE_NAME, self.csrf)
            return await client.post(
                "/api/refresh",
                headers={"X-CSRF-Token": self.csrf},
            )

    async def test_replayed_rotated_token_revokes_the_whole_session(self):
        first = await self._refresh(self.refresh_token)
        self.assertEqual(first.status_code, 200)
        new_refresh_token = first.cookies.get(REFRESH_COOKIE_NAME)
        self.assertTrue(new_refresh_token)
        await authenticate_token(new_refresh_token, "refresh")

        replay = await self._refresh(self.refresh_token)
        self.assertEqual(replay.status_code, 401)
        session = await AuthSession.get(id=self.session_id)
        self.assertIsNotNone(session.revoked_at)

        with self.assertRaises(HTTPException):
            await authenticate_token(new_refresh_token, "refresh")

    async def test_successful_refresh_extends_database_session_expiry(self):
        before = (await AuthSession.get(id=self.session_id)).expires_at

        response = await self._refresh(self.refresh_token)

        self.assertEqual(response.status_code, 200)
        session = await AuthSession.get(id=self.session_id)
        self.assertGreater(session.expires_at, before)
        expected = datetime.now(timezone.utc) + timedelta(
            days=JWT_REFRESH_EXPIRE_DAYS
        )
        self.assertLess(abs((session.expires_at - expected).total_seconds()), 5)

    async def test_concurrent_duplicate_refresh_cannot_leave_session_active(self):
        responses = await asyncio.gather(
            self._refresh(self.refresh_token),
            self._refresh(self.refresh_token),
        )

        self.assertIn(200, {response.status_code for response in responses})
        self.assertIn(401, {response.status_code for response in responses})
        session = await AuthSession.get(id=self.session_id)
        self.assertIsNotNone(session.revoked_at)

    async def test_logout_revokes_session_and_clears_auth_cookies(self):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            client.cookies.set(ACCESS_COOKIE_NAME, self.access_token)
            client.cookies.set(CSRF_COOKIE_NAME, self.csrf)
            response = await client.post(
                "/api/logout",
                headers={"X-CSRF-Token": self.csrf},
            )

        self.assertEqual(response.status_code, 200)
        session = await AuthSession.get(id=self.session_id)
        self.assertIsNotNone(session.revoked_at)
        set_cookie = "\n".join(response.headers.get_list("set-cookie"))
        for cookie_name in (
            ACCESS_COOKIE_NAME,
            REFRESH_COOKIE_NAME,
            CSRF_COOKIE_NAME,
        ):
            self.assertIn(f"{cookie_name}=", set_cookie)
            self.assertIn("Max-Age=0", set_cookie)
        with self.assertRaises(HTTPException):
            await authenticate_token(self.access_token, "access")

    async def test_password_update_revokes_all_sessions_and_token_versions(self):
        second_session_id = "22222222-2222-4222-8222-222222222222"
        second_access, _, second_jti = create_token_pair(
            self.user,
            "用户",
            second_session_id,
        )
        await AuthSession.create(
            id=second_session_id,
            user_id=self.user.id,
            role="用户",
            refresh_jti=second_jti,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            client.cookies.set(ACCESS_COOKIE_NAME, self.access_token)
            client.cookies.set(CSRF_COOKIE_NAME, self.csrf)
            response = await client.put(
                "/api/updatePassword",
                headers={"X-CSRF-Token": self.csrf},
                json={
                    "password": "old-password",
                    "newPassword": "new-password",
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        await self.user.refresh_from_db()
        self.assertEqual(self.user.token_version, 1)
        self.assertTrue(verify_password("new-password", self.user.password)[0])
        sessions = await AuthSession.filter(user_id=self.user.id)
        self.assertEqual(len(sessions), 2)
        self.assertTrue(all(item.revoked_at is not None for item in sessions))
        for token in (self.access_token, second_access):
            with self.assertRaises(HTTPException):
                await authenticate_token(token, "access")


if __name__ == "__main__":
    unittest.main()
