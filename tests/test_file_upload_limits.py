import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from api import files as files_api  # noqa: E402
from common.request_body_limit import RequestBodyLimitMiddleware  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from models import Admin, FileUploadThrottle, StoredFile, User  # noqa: E402
from tortoise import Tortoise, connections  # noqa: E402


class RequestBodyLimitTests(unittest.TestCase):
    def test_declared_body_over_limit_is_rejected_before_endpoint(self):
        app = FastAPI()
        app.add_middleware(RequestBodyLimitMiddleware, max_bytes=4)

        @app.post("/body")
        async def body():
            return {"unexpected": True}

        response = TestClient(app).post("/body", content=b"12345")
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["code"], "413")


class FileUploadPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["models"]})
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()
        await User.create(id=7, username="upload-user", password="x", role="用户")
        await Admin.create(id=1, username="upload-admin", password="x", role="管理员")

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def _persist(self, root: Path, *, owner_id=7, owner_role="用户", file_id="new"):
        temp_path = root / f"{file_id}.png.uploading"
        file_path = root / f"{file_id}.png"
        temp_path.write_bytes(b"png")
        await files_api._persist_file_record(
            file_id=file_id,
            category="avatar",
            relative_path=f"avatars/{file_id}.png",
            original_name=f"{file_id}.png",
            owner_id=owner_id,
            owner_role=owner_role,
            access_scope="AUTHENTICATED",
            size_bytes=3,
            media_type="image/png",
            temp_path=temp_path,
            file_path=file_path,
        )
        return file_path

    async def test_account_is_revalidated_under_lock_before_file_create(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(HTTPException) as raised:
                await self._persist(Path(directory), owner_id=999)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(await StoredFile.all().count(), 0)

    async def test_owner_file_count_quota_is_enforced(self):
        await StoredFile.create(
            id="existing",
            category="avatar",
            relative_path="avatars/existing.png",
            original_name="existing.png",
            owner_id=7,
            owner_role="用户",
            access_scope="AUTHENTICATED",
            size_bytes=3,
            media_type="image/png",
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            files_api, "FILE_UPLOAD_MAX_FILES_PER_OWNER", 1
        ):
            with self.assertRaises(HTTPException) as raised:
                await self._persist(Path(directory))
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(await StoredFile.all().count(), 1)

    async def test_rate_limit_is_shared_in_database(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            files_api, "FILE_UPLOAD_RATE_LIMIT_ATTEMPTS", 1
        ):
            await self._persist(Path(directory), file_id="first")
            with self.assertRaises(HTTPException) as raised:
                await self._persist(Path(directory), file_id="second")
        self.assertEqual(raised.exception.status_code, 429)
        throttle = await FileUploadThrottle.get(key="用户:7")
        self.assertEqual(throttle.attempts, 1)

