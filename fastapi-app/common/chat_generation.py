"""用数据库租约串行化单会话生成，适用于多 worker 部署。"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from fastapi import HTTPException
from tortoise.transactions import in_transaction

from settings import CHAT_GENERATION_LEASE_SECONDS


class GenerationLeaseLostError(RuntimeError):
    """当前生成已不再拥有会话租约。"""


class GenerationLeaseHeartbeat:
    """在容量排队和流式等待期间持续续租，并中止失去所有权的操作。"""

    def __init__(
        self,
        conversation_model,
        conversation_id: int,
        token: str,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self.conversation_model = conversation_model
        self.conversation_id = conversation_id
        self.token = token
        self.interval_seconds = interval_seconds or max(
            1.0,
            float(CHAT_GENERATION_LEASE_SECONDS) / 3,
        )
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval_seconds)
            if not await touch_generation(
                self.conversation_model,
                self.conversation_id,
                self.token,
            ):
                raise GenerationLeaseLostError("会话生成租约已失效，请重新发送消息")

    async def wait(self, awaitable):
        """等待一个操作；心跳先失败时取消操作并传播租约错误。"""
        self.start()
        operation = asyncio.ensure_future(awaitable)
        assert self._task is not None
        try:
            done, _ = await asyncio.wait(
                {operation, self._task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            # 两者在同一事件循环轮次完成时先交还操作结果。调用方会据此
            # 记录已取得的容量 permit，并在下一次守卫检查租约，从而保证
            # permit 一定进入 finally 释放路径。
            if operation in done:
                return await operation
            if self._task in done:
                if not operation.done():
                    operation.cancel()
                    with suppress(asyncio.CancelledError):
                        await operation
                error = self._task.exception()
                if error is not None:
                    raise error
                raise GenerationLeaseLostError("会话生成租约心跳意外结束")
            return await operation
        except BaseException:
            if not operation.done():
                operation.cancel()
                with suppress(asyncio.CancelledError):
                    await operation
            raise

    async def iterate(self, async_iterable):
        iterator = async_iterable.__aiter__()
        while True:
            try:
                item = await self.wait(anext(iterator))
            except StopAsyncIteration:
                return
            yield item

    async def close(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError, GenerationLeaseLostError):
            await self._task
        self._task = None


def _is_live(started_at: datetime | None, now: datetime) -> bool:
    if started_at is None:
        return False
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    return started_at > now - timedelta(seconds=CHAT_GENERATION_LEASE_SECONDS)


async def begin_generation(
    conversation_model,
    message_model,
    *,
    conversation_id: int,
    owner_field: str,
    owner_id: int,
    token: str,
    content: str,
):
    now = datetime.now(UTC)
    owner_filter = {f"{owner_field}_id": owner_id}
    async with in_transaction() as connection:
        conversation = await conversation_model.filter(
            id=conversation_id,
            **owner_filter,
        ).using_db(connection).select_for_update().first()
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        if conversation.generation_token and _is_live(
            conversation.generation_started_at, now
        ):
            raise HTTPException(status_code=409, detail="该会话正在生成回答")
        await conversation_model.filter(id=conversation.id).using_db(
            connection
        ).update(
            generation_token=token,
            generation_started_at=now,
            updated_at=now,
        )
        user_message = await message_model.create(
            using_db=connection,
            conversation_id=conversation.id,
            role="user",
            content=content,
        )
    return conversation, user_message


async def touch_generation(conversation_model, conversation_id: int, token: str) -> bool:
    updated = await conversation_model.filter(
        id=conversation_id,
        generation_token=token,
    ).update(generation_started_at=datetime.now(UTC))
    return updated == 1


async def finish_generation(conversation_model, conversation_id: int, token: str) -> None:
    await conversation_model.filter(
        id=conversation_id,
        generation_token=token,
    ).update(generation_token=None, generation_started_at=None)


async def delete_conversation(
    conversation_model,
    message_model,
    *,
    conversation_id: int,
    owner_field: str,
    owner_id: int,
) -> None:
    now = datetime.now(UTC)
    owner_filter = {f"{owner_field}_id": owner_id}
    async with in_transaction() as connection:
        conversation = await conversation_model.filter(
            id=conversation_id,
            **owner_filter,
        ).using_db(connection).select_for_update().first()
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        if conversation.generation_token and _is_live(
            conversation.generation_started_at, now
        ):
            raise HTTPException(status_code=409, detail="会话正在生成回答，暂不能删除")
        await message_model.filter(conversation_id=conversation.id).using_db(
            connection
        ).delete()
        deleted = await conversation_model.filter(
            id=conversation.id,
            **owner_filter,
        ).using_db(connection).delete()
        if deleted != 1:
            raise HTTPException(status_code=409, detail="会话状态已变化，请重试")


__all__ = [
    "GenerationLeaseHeartbeat",
    "GenerationLeaseLostError",
    "begin_generation",
    "delete_conversation",
    "finish_generation",
    "touch_generation",
]
