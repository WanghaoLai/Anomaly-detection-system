"""Phase 5 RAG 只读观测接口（仅管理员）。"""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query

from common.auth import get_current_admin
from common.result import Result
from models import RagRetrievalTrace
from settings import AI_CONFIG
from services.rag.operations.metrics import TERMINAL_STATUSES, aggregate_trace_metrics


router = APIRouter(
    prefix="/admin/rag-observability",
    dependencies=[Depends(get_current_admin)],
)


@router.get("/metrics")
async def rag_observability_metrics(
    days: int = Query(default=7, ge=1, le=90),
):
    return Result.success(await collect_rag_observability_metrics(days))


async def collect_rag_observability_metrics(
    days: int,
    *,
    max_rows: int | None = None,
) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    row_limit = max(
        1,
        int(
            AI_CONFIG["rag_observability_max_rows"]
            if max_rows is None else max_rows
        ),
    )
    window_query = RagRetrievalTrace.filter(created_at__gte=since)
    window_valid_requests = await window_query.filter(
        status__in=TERMINAL_STATUSES
    ).count()
    rows = await window_query.order_by(
        "-created_at"
    ).limit(row_limit + 1).values(
        "status",
        "error_code",
        "mode",
        "retrieval_config",
        "candidate_counts",
        "stage_durations_ms",
        "token_usage",
    )
    truncated = len(rows) > row_limit
    metrics = aggregate_trace_metrics(rows[:row_limit], window_days=days)
    sampled_valid_requests = metrics["valid_requests"]
    metrics["sampled_valid_requests"] = sampled_valid_requests
    metrics["valid_requests"] = window_valid_requests
    metrics["throughput"] = {
        "average_requests_per_day": round(window_valid_requests / days, 2),
        "average_qps": round(window_valid_requests / (days * 86400), 6),
    }
    readiness = metrics["hard_slo_review_readiness"]
    readiness["volume_satisfied"] = window_valid_requests >= int(
        readiness["required_valid_requests"]
    )
    readiness["ready_for_human_review"] = bool(
        readiness["window_satisfied"] and readiness["volume_satisfied"]
    )
    metrics["sample"] = {
        "truncated": truncated,
        "row_limit": row_limit,
        "included_rows": min(len(rows), row_limit),
        "valid_rows": sampled_valid_requests,
        "selection": "most_recent",
        "statistics_scope": "sample",
    }
    return metrics


__all__ = [
    "collect_rag_observability_metrics",
    "rag_observability_metrics",
    "router",
]
