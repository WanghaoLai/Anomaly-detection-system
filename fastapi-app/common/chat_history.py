"""普通用户与管理员对话共用的有界历史查询。"""

from typing import Any
from datetime import datetime

from tortoise.expressions import Q


async def conversation_page(
    query,
    *,
    before_at: datetime | None,
    before_id: int | None,
    page_size: int,
) -> dict[str, Any]:
    """按最近活动时间和主键稳定分页，单次只读取有界数量。"""
    if before_at is not None:
        query = query.filter(
            Q(updated_at__lt=before_at)
            | Q(updated_at=before_at, id__lt=before_id)
        )
    fetched = await query.order_by("-updated_at", "-id").limit(page_size + 1)
    has_more = len(fetched) > page_size
    rows = fetched[:page_size]
    last = rows[-1] if has_more else None
    return {
        "items": rows,
        "hasMore": has_more,
        "nextBeforeAt": last.updated_at.isoformat() if last else None,
        "nextBeforeId": last.id if last else None,
    }


async def message_page(
    model,
    *,
    conversation_id: int,
    before_id: int | None,
    page_size: int,
) -> dict[str, Any]:
    query = model.filter(conversation_id=conversation_id)
    if before_id is not None:
        query = query.filter(id__lt=before_id)
    newest_first = await query.order_by("-id").limit(page_size + 1)
    has_more = len(newest_first) > page_size
    rows = list(reversed(newest_first[:page_size]))
    return {
        "items": rows,
        "hasMore": has_more,
        "nextBeforeId": rows[0].id if has_more and rows else None,
    }


async def recent_messages(
    model,
    *,
    conversation_id: int,
    history_limit: int,
    before_id: int,
) -> list:
    # 以当前用户消息的主键作为明确截止点。同一会话即使
    # 存在并发写入，也不会靠“最后一条就是当前消息”的假设截取。
    if history_limit <= 0:
        return []
    newest_first = await model.filter(
        conversation_id=conversation_id,
        id__lt=before_id,
    ).order_by("-id").limit(history_limit)
    return list(reversed(newest_first))
