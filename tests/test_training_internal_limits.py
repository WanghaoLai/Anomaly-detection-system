import sys
import unittest
from pathlib import Path
from unittest import mock


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from api import training_internal  # noqa: E402
from models import (  # noqa: E402
    Admin,
    Algorithm,
    Dataset,
    TrainingArtifact,
    TrainingEvent,
    TrainingJob,
    TrainingMetric,
)
from tortoise import Tortoise, connections  # noqa: E402


class TrainingInternalLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["models"]})
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()
        await Admin.create(id=1, username="admin", password="x", role="管理员")
        await Algorithm.create(
            id=1, algorithm_no="1", name="PBAS", created_by_id=1
        )
        await Dataset.create(
            id=1, dataset_no="1", name="MVTec", created_by_id=1
        )
        self.job = await TrainingJob.create(
            job_no="internal-limit",
            owner_id=1,
            owner_role="管理员",
            algorithm_id=1,
            dataset_id=1,
            status="SUCCEEDED",
            config_json={},
        )
        for index in range(1, 4):
            await TrainingEvent.create(
                job_id=self.job.id,
                sequence=index,
                event_type="TEST",
                message=str(index),
            )
            await TrainingMetric.create(
                job_id=self.job.id,
                metric_name=f"metric-{index}",
                metric_value=float(index),
                epoch=index,
                step=index,
                metric_key=f"metric-{index}:{index}:{index}",
            )
            await TrainingArtifact.create(
                job_id=self.job.id,
                artifact_type="OTHER",
                artifact_role="OTHER",
                name=f"artifact-{index}",
                remote_path=f"/runs/artifact-{index}",
            )

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def test_detail_returns_latest_bounded_rows_in_chronological_order(self):
        with mock.patch.object(training_internal, "MAX_INTERNAL_EVENTS", 2), \
             mock.patch.object(training_internal, "MAX_INTERNAL_METRICS", 2), \
             mock.patch.object(training_internal, "MAX_INTERNAL_ARTIFACTS", 2):
            result = await training_internal.get_job(self.job.id, refresh=False)

        data = result.data
        self.assertEqual([item["sequence"] for item in data["events"]], [2, 3])
        self.assertEqual([item["step"] for item in data["metrics"]], [2, 3])
        self.assertEqual(
            [item["name"] for item in data["artifacts"]],
            ["artifact-2", "artifact-3"],
        )
        self.assertEqual(
            data["truncated"],
            {"events": True, "metrics": True, "artifacts": True},
        )


if __name__ == "__main__":
    unittest.main()
