import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from services.knowledge_service import KnowledgeService  # noqa: E402
from services.rag.operations.sse import iter_until_disconnected  # noqa: E402
from services.rag.search.reranking import CrossEncoderReranker  # noqa: E402


class ResourceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_sse_disconnect_closes_upstream_generator(self):
        closed = asyncio.Event()

        async def upstream():
            try:
                await asyncio.Event().wait()
                yield {"type": "content", "content": "never"}
            finally:
                closed.set()

        async def disconnected():
            return True

        with self.assertRaises(asyncio.CancelledError):
            async for _ in iter_until_disconnected(
                upstream(), disconnected, poll_seconds=0.001
            ):
                pass
        self.assertTrue(closed.is_set())

    async def test_knowledge_service_closes_lazy_clients_without_creating_new_ones(self):
        service = object.__new__(KnowledgeService)
        qdrant = mock.Mock()
        chroma_stop = mock.Mock()
        chroma = mock.Mock(spec=[])
        chroma._system = mock.Mock(stop=chroma_stop)
        service._qdrant_client = qdrant
        service._qdrant_database = object()
        service._client = chroma
        service._collection = object()
        service._collection_name = "active"
        service._collection_provider = "qdrant"

        await service.aclose()

        qdrant.close.assert_called_once_with()
        chroma_stop.assert_called_once_with()
        self.assertIsNone(service._qdrant_client)
        self.assertIsNone(service._client)

    async def test_reranker_timeout_terminates_worker_process(self):
        class Connection:
            def __init__(self):
                self.sent = []
                self.closed = False

            def send(self, value):
                self.sent.append(value)

            def poll(self):
                return False

            def close(self):
                self.closed = True

        class Process:
            def __init__(self):
                self.alive = True
                self.terminated = False

            def is_alive(self):
                return self.alive

            def join(self, timeout=None):
                pass

            def terminate(self):
                self.terminated = True
                self.alive = False

        connection = Connection()
        process = Process()
        reranker = CrossEncoderReranker(
            model_name="local-test",
            enabled=True,
            timeout_seconds=0.01,
        )

        def ensure_worker():
            reranker._worker_connection = connection
            reranker._worker_process = process

        reranker._ensure_worker = ensure_worker
        results, stats = await reranker.rerank(
            "query", [{"node_id": "a", "content": "A"}], top_k=1
        )

        self.assertEqual(results[0]["node_id"], "a")
        self.assertEqual(stats["fallback_reason"], "timeout")
        self.assertTrue(process.terminated)
        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main()
