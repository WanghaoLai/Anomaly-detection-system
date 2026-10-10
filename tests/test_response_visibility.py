import sys
import unittest
from pathlib import Path


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from common.response_visibility import admin_only_fields  # noqa: E402
from services.gpu_server_service import GpuServerService  # noqa: E402


class ResponseVisibilityTests(unittest.TestCase):
    def test_regular_user_cannot_receive_infrastructure_fields(self):
        payload = {
            "serverId": "primary",
            "serverHost": "10.0.0.8",
            "remoteRunDir": "/srv/jobs/42",
        }

        visible = admin_only_fields(
            payload,
            {"role": "用户"},
            {"serverHost", "remoteRunDir"},
        )

        self.assertEqual(visible, {"serverId": "primary"})
        self.assertIn("serverHost", payload)

    def test_admin_keeps_fields_needed_for_operations(self):
        payload = {"serverId": "primary", "serverHost": "10.0.0.8"}

        self.assertEqual(
            admin_only_fields(payload, {"role": "管理员"}, {"serverHost"}),
            payload,
        )

    def test_regular_user_server_summary_omits_host_and_other_accounts(self):
        service = GpuServerService()
        service.config = {
            **service.config,
            "account_map_json": '{"alice":"gpu-alice"}',
        }
        summary = {
            "host": "10.0.0.8",
            "processes": [
                {"pid": 1, "username": "gpu-alice"},
                {"pid": 2, "username": "gpu-bob"},
            ],
        }

        visible = service.summary_for_user(summary, "alice")

        self.assertNotIn("host", visible)
        self.assertEqual([item["pid"] for item in visible["processes"]], [1])


if __name__ == "__main__":
    unittest.main()
