import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from api.training import (  # noqa: E402
    MAX_DETAIL_EVENTS,
    MAX_DETAIL_METRICS,
    _stream_state,
)
from models import (  # noqa: E402
    Admin,
    Algorithm,
    Dataset,
    TrainingEvent,
    TrainingJob,
    TrainingMetric,
)
from tortoise import Tortoise, connections  # noqa: E402


class TrainingPayloadLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["models"]})
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()
        await Admin.create(id=1, username="admin", password="x", role="管理员")
        await Algorithm.create(id=1, algorithm_no="1", name="PBAS", created_by_id=1)
        await Dataset.create(id=1, dataset_no="1", name="MVTec", created_by_id=1)
        self.job = await TrainingJob.create(
            job_no="payload-limit",
            owner_id=1,
            owner_role="管理员",
            algorithm_id=1,
            dataset_id=1,
            status="RUNNING",
            config_json={},
        )

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def test_stream_snapshot_bounds_metrics_and_events(self):
        await TrainingEvent.bulk_create([
            TrainingEvent(
                job_id=self.job.id,
                sequence=index,
                event_type="TEST",
                message=str(index),
            )
            for index in range(1, MAX_DETAIL_EVENTS + 11)
        ])
        await TrainingMetric.bulk_create([
            TrainingMetric(
                job_id=self.job.id,
                metric_name="loss",
                metric_value=float(index),
                epoch=index,
                metric_key=f"loss:{index}:-",
            )
            for index in range(1, MAX_DETAIL_METRICS + 11)
        ])

        snapshot = await _stream_state(self.job)

        self.assertEqual(len(snapshot["events"]), MAX_DETAIL_EVENTS)
        self.assertEqual(snapshot["events"][0]["sequence"], 11)
        self.assertEqual(len(snapshot["metrics"]), MAX_DETAIL_METRICS)
        self.assertEqual(snapshot["metrics"][0]["epoch"], 11)


if __name__ == "__main__":
    unittest.main()
