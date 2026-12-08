import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from services.training_executor_service import (  # noqa: E402
    TrainingExecutorError,
    TrainingExecutorService,
)


class _Connection:
    def __init__(self):
        self.sftp = object()
        self.closed = False

    async def start_sftp_client(self):
        return self.sftp

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class TrainingArtifactCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_corrupt_manifest_becomes_controlled_executor_error(self):
        service = TrainingExecutorService()
        connection = _Connection()
        service._connect = AsyncMock(return_value=connection)
        service._read_text = AsyncMock(return_value='{ "status":')
        service._collect_terminal_data = AsyncMock()
        job = SimpleNamespace(
            id=7,
            cleanup_status="RETAINED",
            remote_run_dir="/runs/job-7",
        )
        artifact_query = Mock()
        artifact_query.exists = AsyncMock(return_value=False)

        with patch(
            "services.training_executor_service.TrainingArtifact.filter",
            return_value=artifact_query,
        ):
            with self.assertRaisesRegex(TrainingExecutorError, "manifest.json"):
                await service.ensure_artifact_catalog(job)

        service._collect_terminal_data.assert_not_awaited()
        self.assertTrue(connection.closed)

    async def test_non_object_manifest_is_rejected(self):
        service = TrainingExecutorService()
        connection = _Connection()
        service._connect = AsyncMock(return_value=connection)
        service._read_text = AsyncMock(return_value='["not", "an", "object"]')
        job = SimpleNamespace(
            id=8,
            cleanup_status="RETAINED",
            remote_run_dir="/runs/job-8",
        )
        artifact_query = Mock()
        artifact_query.exists = AsyncMock(return_value=False)

        with patch(
            "services.training_executor_service.TrainingArtifact.filter",
            return_value=artifact_query,
        ):
            with self.assertRaises(TrainingExecutorError):
                await service.ensure_artifact_catalog(job)

        self.assertTrue(connection.closed)
