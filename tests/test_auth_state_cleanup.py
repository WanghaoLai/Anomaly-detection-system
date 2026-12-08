import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from common.auth_state_cleanup import purge_expired_auth_state  # noqa: E402
from models import AuthSession, LoginThrottle  # noqa: E402
from tortoise import Tortoise, connections  # noqa: E402


class AuthStateCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(
            db_url="sqlite://:memory:",
            modules={"models": ["models"]},
        )
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def test_cleanup_deletes_only_expired_auth_state(self):
        now = datetime.now(timezone.utc)
        await AuthSession.create(
            id="expired-session",
            user_id=1,
            role="用户",
            refresh_jti="expired-jti",
            expires_at=now - timedelta(seconds=1),
        )
        await AuthSession.create(
            id="active-session",
            user_id=1,
            role="用户",
            refresh_jti="active-jti",
            expires_at=now + timedelta(days=1),
        )
        await LoginThrottle.create(
            key="expired-window",
            failures=1,
            window_started=now - timedelta(days=1),
        )
        await LoginThrottle.create(
            key="active-window",
            failures=1,
            window_started=now,
        )
        await LoginThrottle.create(
            key="registration-window-still-active",
            failures=1,
            window_started=now - timedelta(minutes=10),
        )
        await LoginThrottle.create(
            key="expired-lock",
            failures=10,
            window_started=now,
            locked_until=now - timedelta(seconds=1),
        )
        await LoginThrottle.create(
            key="active-lock",
            failures=10,
            window_started=now - timedelta(days=1),
            locked_until=now + timedelta(minutes=10),
        )

        deleted = await purge_expired_auth_state(now=now)

        self.assertEqual(deleted, {"auth_sessions": 1, "login_throttles": 2})
        self.assertEqual(
            set(await AuthSession.all().values_list("id", flat=True)),
            {"active-session"},
        )
        self.assertEqual(
            set(await LoginThrottle.all().values_list("key", flat=True)),
            {
                "active-window",
                "registration-window-still-active",
                "active-lock",
            },
        )
