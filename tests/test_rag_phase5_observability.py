import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from tortoise import Tortoise


BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from services.chat_service import ChatService  # noqa: E402
from api.rag_observability import collect_rag_observability_metrics  # noqa: E402
from common.rag_trace_cleanup import purge_expired_rag_traces  # noqa: E402
from settings import AI_CONFIG  # noqa: E402
from services.rag.operations import (  # noqa: E402
    RagAuditRecorder,
    RagRequestDeadlineExceeded,
    aggregate_trace_metrics,
)


class Phase5DeadlineTests(unittest.TestCase):
    def test_total_deadline_has_stable_error_and_publishes_no_content(self):
        service = ChatService(Mock(), Mock())
        service.audit_recorder = RagAuditRecorder(enabled=False)
        service.rag_request_deadline_seconds = 0.01

        async def slow_resolution(_message, _history):
            await asyncio.sleep(0.05)

        service._aresolve_query = slow_resolution

        async def consume():
            events = []
            with self.assertRaises(RagRequestDeadlineExceeded) as captured:
                async for event in service.process_message_events("问题", []):
                    events.append(event)
            return events, captured.exception

        events, error = asyncio.run(consume())

        self.assertEqual(error.code, "request_deadline_exceeded")
        self.assertFalse(any(item.get("type") == "content" for item in events))


class Phase5MetricsTests(unittest.TestCase):
    def test_metrics_are_observe_only_and_require_time_and_volume(self):
        records = [
            {
                "status": "completed",
                "mode": "knowledge_base",
                "retrieval_config": {"selection_mode": "bm25_fallback"},
                "stage_durations_ms": {"request_total": 120.0, "dense": 5.0},
            },
            {
                "status": "failed",
                "error_code": "request_deadline_exceeded",
                "mode": "knowledge_base",
                "retrieval_config": {"selection_mode": "retrieval_unavailable"},
                "stage_durations_ms": {"request_total": 75000.0},
            },
            {"status": "started", "mode": "pending"},
        ]

        metrics = aggregate_trace_metrics(records, window_days=7)

        self.assertEqual(metrics["policy"], "observe_only")
        self.assertEqual(metrics["valid_requests"], 2)
        self.assertEqual(metrics["rates"]["failure"], 0.5)
        self.assertEqual(metrics["rates"]["deadline_exceeded"], 0.5)
        self.assertEqual(metrics["degradation_counts"]["bm25_fallback"], 1)
        self.assertEqual(metrics["latency"]["request_total"]["p95_ms"], 75000.0)
        self.assertFalse(
            metrics["hard_slo_review_readiness"]["ready_for_human_review"]
        )


class Phase5AuditMergeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(
            db_url="sqlite://:memory:",
            modules={"models": ["models"]},
        )
        await Tortoise.generate_schemas()

    async def asyncTearDown(self):
        await Tortoise.close_connections()
        await Tortoise._reset_apps()

    async def test_same_trace_merges_stage_durations(self):
        from models import RagRetrievalTrace

        recorder = RagAuditRecorder(enabled=True)
        trace_id = "00000000-0000-0000-0000-000000000005"
        await recorder.record({
            "id": trace_id,
            "query_hash": "a" * 64,
            "mode": "pending",
            "status": "started",
            "stage_durations_ms": {"router": 1.0},
        })
        await recorder.record({
            "id": trace_id,
            "query_hash": "a" * 64,
            "mode": "knowledge_base",
            "status": "completed",
            "stage_durations_ms": {"dense": 2.0},
        })

        row = await RagRetrievalTrace.get(id=trace_id)
        self.assertEqual(
            row.stage_durations_ms,
            {"router": 1.0, "dense": 2.0},
        )

    async def test_trace_cleanup_is_retention_bound_and_batched(self):
        from models import RagRetrievalTrace

        now = datetime.now(timezone.utc)
        for index in range(3):
            trace = await RagRetrievalTrace.create(
                id=f"cleanup-{index}",
                query_hash=str(index) * 64,
                status="completed",
            )
            created_at = now - timedelta(days=40 if index < 2 else 1)
            await RagRetrievalTrace.filter(id=trace.id).update(created_at=created_at)

        with patch.dict(
            AI_CONFIG,
            {"rag_trace_retention_days": 30, "rag_trace_cleanup_batch_size": 1},
        ):
            self.assertEqual(await purge_expired_rag_traces(now=now), 1)
            self.assertEqual(await purge_expired_rag_traces(now=now), 1)
            self.assertEqual(await purge_expired_rag_traces(now=now), 0)

        self.assertEqual(
            await RagRetrievalTrace.all().values_list("id", flat=True),
            ["cleanup-2"],
        )

    async def test_observability_query_reports_hard_row_limit(self):
        from models import RagRetrievalTrace

        for index in range(3):
            await RagRetrievalTrace.create(
                id=f"metric-{index}",
                query_hash=str(index) * 64,
                status="completed",
                mode="knowledge_base",
                stage_durations_ms={"request_total": float(index)},
            )

        metrics = await collect_rag_observability_metrics(7, max_rows=2)

        self.assertEqual(metrics["valid_requests"], 3)
        self.assertEqual(metrics["sampled_valid_requests"], 2)
        self.assertEqual(metrics["sample"]["included_rows"], 2)
        self.assertTrue(metrics["sample"]["truncated"])


if __name__ == "__main__":
    unittest.main()
