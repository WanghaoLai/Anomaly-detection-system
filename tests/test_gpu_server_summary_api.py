import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from api.server import get_account_files, get_server_summary, get_servers  # noqa: E402


class GpuServerSummaryApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_regular_server_options_hide_host(self):
        with patch(
            "api.server.gpu_server_registry.public_options",
            return_value=[{"id": "primary", "name": "GPU", "host": "10.0.0.8"}],
        ):
            result = await get_servers(current_user={"role": "用户"})

        self.assertEqual(result.data, [{"id": "primary", "name": "GPU"}])

    async def test_regular_file_listing_hides_absolute_path(self):
        service = Mock()
        service.get_files = AsyncMock(return_value={
            "path": "results",
            "absolutePath": "/home/gpu-alice/results",
            "items": [],
        })
        with patch("api.server._selected_service", return_value=service):
            result = await get_account_files(
                root_id="0",
                path="results",
                page=1,
                page_size=20,
                server_id="primary",
                current_user={"username": "alice", "role": "用户"},
            )

        self.assertNotIn("absolutePath", result.data)
        self.assertEqual(result.data["path"], "results")

    async def test_regular_user_cannot_force_remote_refresh(self):
        with self.assertRaises(HTTPException) as captured:
            await get_server_summary(
                refresh=True,
                server_id="",
                current_user={"user_id": 2, "role": "用户"},
            )
        self.assertEqual(captured.exception.status_code, 403)

    async def test_admin_can_force_remote_refresh(self):
        service = Mock()
        service.get_summary = AsyncMock(return_value={"online": True})
        with patch("api.server._selected_service", return_value=service):
            result = await get_server_summary(
                refresh=True,
                server_id="primary",
                current_user={"user_id": 1, "role": "管理员"},
            )

        service.get_summary.assert_awaited_once_with(force=True)
        self.assertEqual(result.data, {"online": True})


if __name__ == "__main__":
    unittest.main()
