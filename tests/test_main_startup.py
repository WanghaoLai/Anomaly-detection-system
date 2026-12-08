import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

import main  # noqa: E402


class RagStartupValidationTests(unittest.TestCase):
    def test_vector_store_outage_does_not_abort_application_startup(self):
        with (
            patch.object(
                main.knowledge_service,
                "validate_embedding_config",
                side_effect=RuntimeError("Qdrant temporarily unavailable"),
            ),
            patch.object(main.logger, "exception") as log_exception,
        ):
            main._validate_rag_startup_state()

        log_exception.assert_called_once()

    def test_inconsistent_embedding_contract_is_logged_as_warning(self):
        with (
            patch.object(
                main.knowledge_service,
                "validate_embedding_config",
                return_value={
                    "consistent": False,
                    "issues": ["embedding dimension mismatch"],
                },
            ),
            patch.object(main.logger, "warning") as log_warning,
        ):
            main._validate_rag_startup_state()

        log_warning.assert_called_once()


class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    def test_openapi_uses_release_version(self):
        self.assertEqual(main.app.version, "1.0.0")
        self.assertEqual(main.app.openapi()["info"]["version"], "1.0.0")

    async def test_readiness_reports_required_local_dependencies(self):
        database = AsyncMock()
        main.app.state.schema_current = True
        with (
            patch.object(main.connections, "get", return_value=database),
            patch.object(main, "_path_is_writable", return_value=(True, "writable")),
            patch.object(
                type(main.training_executor_service),
                "enabled",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch.object(
                type(main.inference_executor_service),
                "enabled",
                new_callable=PropertyMock,
                return_value=False,
            ),
        ):
            report = await main._readiness_report(main.app)

        self.assertTrue(report["ready"])
        self.assertEqual(report["checks"]["database"]["status"], "available")
        self.assertEqual(report["checks"]["persistence"]["ready"], True)
        database.execute_query.assert_awaited_once_with("SELECT 1")

    async def test_database_outage_makes_readiness_fail(self):
        database = AsyncMock()
        database.execute_query.side_effect = RuntimeError("database unavailable")
        main.app.state.schema_current = True
        with (
            patch.object(main.connections, "get", return_value=database),
            patch.object(main, "_path_is_writable", return_value=(True, "writable")),
            patch.object(
                type(main.training_executor_service),
                "enabled",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch.object(
                type(main.inference_executor_service),
                "enabled",
                new_callable=PropertyMock,
                return_value=False,
            ),
        ):
            report = await main._readiness_report(main.app)

        self.assertFalse(report["ready"])
        self.assertIn("RuntimeError", report["checks"]["database"]["status"])

    def test_enabled_monitor_must_be_running(self):
        service = unittest.mock.Mock()
        service.enabled = True
        service._monitor_task = None

        self.assertEqual(
            main._monitor_readiness(service),
            {"ready": False, "status": "not_started"},
        )


if __name__ == "__main__":
    unittest.main()
