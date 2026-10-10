"""RAG 检索 Trace 的有界保留清理。"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from models import RagRetrievalTrace
from settings import AI_CONFIG


logger = logging.getLogger(__name__)


async def purge_expired_rag_traces(*, now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    retention_days = max(1, int(AI_CONFIG["rag_trace_retention_days"]))
    batch_size = max(1, int(AI_CONFIG["rag_trace_cleanup_batch_size"]))
    cutoff = current - timedelta(days=retention_days)
    trace_ids = await RagRetrievalTrace.filter(created_at__lt=cutoff).order_by(
        "created_at"
    ).limit(batch_size).values_list("id", flat=True)
    if not trace_ids:
        return 0
    return await RagRetrievalTrace.filter(
        id__in=trace_ids,
        created_at__lt=cutoff,
    ).delete()


async def run_rag_trace_cleanup() -> None:
    interval = max(1, int(AI_CONFIG["rag_trace_cleanup_interval_seconds"]))
    batch_size = max(1, int(AI_CONFIG["rag_trace_cleanup_batch_size"]))
    while True:
        try:
            deleted = await purge_expired_rag_traces()
            if deleted:
                logger.info("RAG Trace 过期清理完成: deleted=%s", deleted)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("RAG Trace 过期清理失败，将在下一周期重试")
            await asyncio.sleep(interval)
            continue
        await asyncio.sleep(0 if deleted >= batch_size else interval)


__all__ = ["purge_expired_rag_traces", "run_rag_trace_cleanup"]
