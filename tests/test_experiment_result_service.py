import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from services.experiment_result_service import (  # noqa: E402
    ExperimentResultError,
    ExperimentResultService,
    _visualization_items,
)
from services.training_executor_service import training_executor_service  # noqa: E402
from models import (  # noqa: E402
    Admin,
    Algorithm,
    Dataset,
    InferenceJob,
    TrainingArtifact,
    TrainingJob,
)
from tortoise import Tortoise, connections  # noqa: E402


class _RemoteReader:
    def __init__(self, content):
        self.content = content
        self.offset = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def read(self, size=-1):
        if self.offset >= len(self.content):
            return b""
        if size < 0:
            size = len(self.content) - self.offset
        chunk = self.content[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


class _RemoteSftp:
    async def stat(self, _path):
        return SimpleNamespace(size=1)

    def open(self, _path, _mode):
        return _RemoteReader(b"abcd")


class _RemoteConnection:
    closed = False

    async def start_sftp_client(self):
        return _RemoteSftp()

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class ExperimentResultServiceTests(unittest.TestCase):
    def test_normalizes_legacy_and_structured_inference_images(self):
        legacy = SimpleNamespace(result_json={"visualizations": ["work/results/001.png"]})
        structured = SimpleNamespace(result_json={
            "visualizationItems": [
                {"path": "work/results/002.png", "sizeBytes": 128},
            ],
        })

        self.assertEqual(
            _visualization_items(legacy),
            [{"path": "work/results/001.png", "sizeBytes": 0}],
        )
        self.assertEqual(
            _visualization_items(structured),
            [{"path": "work/results/002.png", "sizeBytes": 128}],
        )

    def test_rejects_unsafe_manifest_paths(self):
        job = SimpleNamespace(result_json={
            "visualizations": ["../escape.png", "/etc/passwd", "safe/001.png"],
        })
        self.assertEqual(
            _visualization_items(job),
            [{"path": "safe/001.png", "sizeBytes": 0}],
        )


class ExperimentResultRemoteReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_bytes_cannot_exceed_declared_limit(self):
        connection = _RemoteConnection()
        service = ExperimentResultService()
        with mock.patch.object(
            training_executor_service,
            "_connect",
            new=mock.AsyncMock(return_value=connection),
        ):
            with self.assertRaises(ExperimentResultError):
                await service._read_remote_file("/runs/result.png", 3)
        self.assertTrue(connection.closed)


class ExperimentResultPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["models"]})
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()
        await Admin.create(id=1, username="admin", password="x", role="管理员")
        await Algorithm.create(
            id=1, algorithm_no="1", name="PBAS", created_by_id=1
        )
        await Dataset.create(id=1, dataset_no="1", name="MVTec", created_by_id=1)

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def test_list_runs_uses_bounded_page_and_relation_filters(self):
        finished = datetime.now(timezone.utc)
        training = await TrainingJob.create(
            job_no="training-result",
            owner_id=1,
            owner_role="管理员",
            algorithm_id=1,
            dataset_id=1,
            status="SUCCEEDED",
            config_json={},
            finished_at=finished,
        )
        await TrainingArtifact.create(
            job_id=training.id,
            artifact_type="IMAGE",
            artifact_role="EVALUATION_VISUALIZATION",
            name="result.png",
            remote_path="/runs/result.png",
        )
        await InferenceJob.create(
            job_no="inference-result",
            owner_id=1,
            owner_role="管理员",
            training_job_id=training.id,
            status="SUCCEEDED",
            config_json={},
            result_json={"visualizations": ["result.png"]},
            finished_at=finished,
        )
        service = ExperimentResultService()

        total, rows = await service.list_runs(
            {"user_id": 1, "role": "管理员"},
            source_type="",
            algorithm_id=1,
            dataset_id=1,
            page_num=1,
            page_size=12,
        )

        self.assertEqual(total, 2)
        self.assertEqual({row["sourceType"] for row in rows}, {"TRAINING", "INFERENCE"})

        foreign = await TrainingJob.create(
            job_no="foreign-training-result",
            owner_id=1,
            owner_role="管理员",
            server_id="unrouted-server",
            algorithm_id=1,
            dataset_id=1,
            status="SUCCEEDED",
            config_json={},
            finished_at=finished,
        )
        await TrainingArtifact.create(
            job_id=foreign.id,
            artifact_type="IMAGE",
            artifact_role="EVALUATION_VISUALIZATION",
            name="foreign.png",
            remote_path="/runs/foreign.png",
        )
        readable_total, _ = await service.list_runs(
            {"user_id": 1, "role": "管理员"},
            source_type="",
            algorithm_id=None,
            dataset_id=None,
            page_num=1,
            page_size=12,
        )
        self.assertEqual(readable_total, 2)
        with self.assertRaises(ExperimentResultError):
            await service.list_runs(
                {"user_id": 1, "role": "管理员"},
                source_type="",
                algorithm_id=None,
                dataset_id=None,
                page_num=201,
                page_size=50,
            )


if __name__ == "__main__":
    unittest.main()
