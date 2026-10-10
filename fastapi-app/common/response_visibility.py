"""按身份收缩 API 响应中的运维内部字段。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def is_admin(current_user: Mapping[str, Any] | None) -> bool:
    return bool(
        isinstance(current_user, Mapping)
        and current_user.get("role") == "管理员"
    )


def admin_only_fields(
    payload: Mapping[str, Any],
    current_user: Mapping[str, Any] | None,
    fields: Iterable[str],
) -> dict[str, Any]:
    """管理员保留完整响应，其他身份删除指定运维字段。"""
    result = dict(payload)
    if not is_admin(current_user):
        for field in fields:
            result.pop(field, None)
    return result
