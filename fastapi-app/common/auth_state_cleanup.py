"""定期删除已经失效的认证会话与限流窗口。"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from tortoise.expressions import Q

from models import AuthSession, LoginThrottle
from settings import (
    AUTH_STATE_CLEANUP_BATCH_SIZE,
    AUTH_STATE_CLEANUP_INTERVAL_SECONDS,
    LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    REGISTRATION_RATE_LIMIT_WINDOW_SECONDS,
)


logger = logging.getLogger(__name__)


async def purge_expired_auth_state(*, now: datetime | None = None) -> dict[str, int]:
    """删除一批过期数据；删除时重复时间条件，避免误删刚被更新的限流行。"""

    current = now or datetime.now(timezone.utc)
    batch_size = max(1, AUTH_STATE_CLEANUP_BATCH_SIZE)

    session_ids = await AuthSession.filter(expires_at__lte=current).limit(
        batch_size
    ).values_list("id", flat=True)
    deleted_sessions = 0
    if session_ids:
        deleted_sessions = await AuthSession.filter(
            id__in=session_ids,
            expires_at__lte=current,
        ).delete()

    # 登录和自主注册共用此表且 key 已做不可逆摘要，无法从 key 判断命名空间。
    # 使用两种窗口的较大值，避免清理器提前恢复注册额度。
    throttle_retention = max(
        LOGIN_RATE_LIMIT_WINDOW_SECONDS,
        REGISTRATION_RATE_LIMIT_WINDOW_SECONDS,
    )
    window_cutoff = current - timedelta(seconds=throttle_retention)
    expired_throttle = Q(
        window_started__lte=window_cutoff,
        locked_until__isnull=True,
    ) | Q(locked_until__lte=current)
    throttle_keys = await LoginThrottle.filter(expired_throttle).limit(
        batch_size
    ).values_list("key", flat=True)
    deleted_throttles = 0
    if throttle_keys:
        deleted_throttles = await LoginThrottle.filter(
            expired_throttle,
            key__in=throttle_keys,
        ).delete()

    return {
        "auth_sessions": deleted_sessions,
        "login_throttles": deleted_throttles,
    }


async def run_auth_state_cleanup() -> None:
    """应用生命周期内持续清理；单轮有上限，避免大表清理阻塞请求。"""

    interval = max(1, AUTH_STATE_CLEANUP_INTERVAL_SECONDS)
    while True:
        try:
            deleted = await purge_expired_auth_state()
            if any(deleted.values()):
                logger.info("认证状态过期清理完成: %s", deleted)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("认证状态过期清理失败，将在下一周期重试")
            await asyncio.sleep(interval)
            continue
        # 命中批量上限说明仍可能有积压，主动让出事件循环后继续清理；
        # 未命中上限才等待常规周期，确保清理吞吐不会被固定周期限制。
        if any(
            count >= max(1, AUTH_STATE_CLEANUP_BATCH_SIZE)
            for count in deleted.values()
        ):
            await asyncio.sleep(0)
            continue
        await asyncio.sleep(interval)
