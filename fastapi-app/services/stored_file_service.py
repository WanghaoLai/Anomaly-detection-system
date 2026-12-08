"""上传文件元数据撤销与提交后的磁盘清理。"""

from __future__ import annotations

import asyncio
import logging

from models import StoredFile
from settings import FILE_UPLOAD_DIR


logger = logging.getLogger(__name__)


async def detach_owned_files(
    owner_id: int,
    owner_role: str,
    *,
    connection,
) -> list[str]:
    """在账号事务内撤销文件访问权，并返回提交后需要清理的相对路径。"""
    query = StoredFile.filter(
        owner_id=owner_id,
        owner_role=owner_role,
    ).using_db(connection)
    relative_paths = list(await query.values_list("relative_path", flat=True))
    if relative_paths:
        await query.delete()
    return relative_paths


def _remove_paths(relative_paths: list[str]) -> None:
    root = FILE_UPLOAD_DIR.resolve()
    for relative_path in relative_paths:
        candidate = (root / relative_path).resolve()
        if root not in candidate.parents:
            logger.error("拒绝清理越界上传路径: %s", relative_path)
            continue
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            # 元数据已经随账号事务删除，残留文件不再可通过 API 访问。
            # 保留日志供运维离线清理，不能让已提交的账号删除伪装成失败。
            logger.exception("账号删除后的上传文件清理失败: %s", candidate)


async def remove_detached_files(relative_paths: list[str]) -> None:
    if relative_paths:
        await asyncio.to_thread(_remove_paths, relative_paths)


__all__ = ["detach_owned_files", "remove_detached_files"]
