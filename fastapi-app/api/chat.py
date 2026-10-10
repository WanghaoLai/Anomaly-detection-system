import asyncio
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from common.auth import get_current_user
from common.chat_generation import (
    GenerationLeaseHeartbeat,
    GenerationLeaseLostError,
    begin_generation,
    delete_conversation as delete_conversation_with_lock,
    finish_generation,
)
from common.resource_limits import llm_capacity_limiter
from common.result import Result
from common.chat_history import conversation_page, message_page, recent_messages
from models import Conversation, Message
from services import LLMService, ChatService
from services.knowledge_service import knowledge_service
from services.rag.operations import (
    PUBLIC_FAILURE_MESSAGES,
    encode_sse,
    iter_until_disconnected,
)
from settings import AI_CONFIG


async def get_current_chat_user(
    current_user: dict = Depends(get_current_user),
) -> dict:
    # Conversation.user_id 外键指向 User 表。Admin 与 User 的数字 ID
    # 可能重复，因此管理员不能仅凭相同 ID 被视为会话所有者。
    if current_user.get("role") != "用户":
        raise HTTPException(status_code=403, detail="当前账号不能使用用户会话")
    return current_user


router = APIRouter(
    prefix="/chat",
    dependencies=[Depends(get_current_chat_user)],
)

llm_service = LLMService(
    api_key=AI_CONFIG["dashscope_api_key"],
    model=AI_CONFIG["model"]
)
chat_service = ChatService(llm_service, knowledge_service)
logger = logging.getLogger(__name__)


class ConversationCreate(BaseModel):
    title: str = Field(default="新对话", min_length=1, max_length=255)

    @field_validator("title", mode="before")
    @classmethod
    def normalize_title(cls, value):
        return value.strip() if isinstance(value, str) else value


class MessageRequest(BaseModel):
    # 超长消息会直写数据库并进入 LLM 上下文，必须在入口拦截。
    conversation_id: int = Field(ge=1)
    message: str = Field(min_length=1, max_length=8000)

    @field_validator("message", mode="before")
    @classmethod
    def normalize_message(cls, value):
        return value.strip() if isinstance(value, str) else value


async def _get_owned_conversation(conversation_id: int, user_id: int) -> Conversation:
    """只返回属于当前用户的会话，避免泄露其他用户的会话是否存在。"""
    conversation = await Conversation.get_or_none(
        id=conversation_id,
        user_id=user_id,
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return conversation


@router.post("/conversation")
async def create_conversation(
    data: ConversationCreate,
    current_user: dict = Depends(get_current_chat_user),
):
    conversation = await Conversation.create(
        user_id=current_user["user_id"],
        title=data.title
    )
    return Result.success({"id": conversation.id, "title": conversation.title})


@router.get("/conversations")
async def get_conversations(
    before_at: datetime | None = Query(default=None, alias="beforeAt"),
    before_id: int | None = Query(default=None, alias="beforeId", gt=0),
    page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=100),
    current_user: dict = Depends(get_current_chat_user),
):
    if (before_at is None) != (before_id is None):
        raise HTTPException(status_code=422, detail="会话分页游标不完整")
    page = await conversation_page(
        Conversation.filter(user_id=current_user["user_id"]),
        before_at=before_at,
        before_id=before_id,
        page_size=page_size or 50,
    )
    page["items"] = [
        {
            "id": conv.id,
            "title": conv.title,
            "created_at": conv.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": conv.updated_at.strftime("%Y-%m-%d %H:%M:%S")
        }
        for conv in page["items"]
    ]
    # 未传分页参数的旧客户端仍收到数组；服务器对其读取量也限制为 50。
    return Result.success(page if page_size is not None or before_at is not None else page["items"])


@router.get("/messages/{conversation_id}")
async def get_messages(
    conversation_id: int,
    before_id: int | None = Query(default=None, alias="beforeId", gt=0),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=100),
    current_user: dict = Depends(get_current_chat_user),
):
    conversation = await _get_owned_conversation(
        conversation_id,
        current_user["user_id"],
    )
    page = await message_page(
        Message,
        conversation_id=conversation.id,
        before_id=before_id,
        page_size=page_size,
    )
    page["items"] = [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "created_at": msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        }
        for msg in page["items"]
    ]
    return Result.success(page)


@router.post("/send")
async def send_message(
    data: MessageRequest,
    request: Request,
    current_user: dict = Depends(get_current_chat_user),
):
    conversation = await _get_owned_conversation(
        data.conversation_id,
        current_user["user_id"],
    )

    request_id = str(uuid.uuid4())

    async def generate():
        full_response = ""
        terminal = False
        capacity_acquired = False
        generation_started = False
        heartbeat = None
        user_message = None
        try:
            active_conversation, user_message = await begin_generation(
                Conversation,
                Message,
                conversation_id=conversation.id,
                owner_field="user",
                owner_id=current_user["user_id"],
                token=request_id,
                content=data.message,
            )
            generation_started = True
            heartbeat = GenerationLeaseHeartbeat(
                Conversation,
                conversation.id,
                request_id,
            )
            heartbeat.start()
            # 容量门在流生成器真正开始时才获取：如果客户端
            # 根本没有迭代 StreamingResponse，不会泄漏 permit。
            await heartbeat.wait(llm_capacity_limiter.acquire())
            capacity_acquired = True
            history = await heartbeat.wait(recent_messages(
                Message,
                conversation_id=conversation.id,
                history_limit=int(AI_CONFIG["max_history"]),
                before_id=user_message.id,
            ))
            history_list = [
                {"role": msg.role, "content": msg.content} for msg in history
            ]
            events = chat_service.process_message_events(
                data.message,
                history_list,
                current_user["user_id"],
                principal=current_user,
                audit_context={
                    "_trace_id": request_id,
                    "conversation_type": "user",
                    "conversation_id": conversation.id,
                    "message_id": user_message.id,
                },
            )
            async for event in heartbeat.iterate(iter_until_disconnected(
                events, request.is_disconnected
            )):
                if event.get("type") == "content":
                    chunk = str(event.get("content") or "")
                    full_response += chunk
                    yield encode_sse({"content": chunk}, event="content")
                else:
                    yield encode_sse(event, event="status")

            if not full_response:
                raise RuntimeError("生成完成但回答为空")
            await heartbeat.wait(Message.create(
                conversation_id=conversation.id,
                role="assistant",
                content=full_response,
            ))
            if active_conversation.title == "新对话":
                title = (
                    data.message[:20] + "..."
                    if len(data.message) > 20 else data.message
                )
                await heartbeat.wait(Conversation.filter(
                    id=conversation.id,
                    user_id=current_user["user_id"],
                ).update(title=title))
            terminal = True
            yield encode_sse(
                {"status": "completed", "done": True}, event="done"
            )
        except asyncio.CancelledError:
            interrupted = PUBLIC_FAILURE_MESSAGES["stream_disconnected"]
            try:
                if generation_started:
                    await asyncio.shield(Message.create(
                        conversation_id=conversation.id,
                        role="assistant",
                        content=interrupted,
                    ))
            except Exception:
                logger.exception("记录 SSE 断开状态失败: conversation=%s", conversation.id)
            logger.info("SSE 客户端断开: conversation=%s status=disconnected", conversation.id)
            raise
        except Exception as exc:
            lease_lost = isinstance(exc, GenerationLeaseLostError)
            if lease_lost:
                code = "generation_lease_lost"
                message = str(exc)
                logger.warning(
                    "聊天生成租约失效: conversation=%s", conversation.id
                )
            elif isinstance(exc, HTTPException):
                code = str(exc.status_code)
                message = str(exc.detail)
                logger.info(
                    "聊天请求被拒绝: conversation=%s code=%s",
                    conversation.id,
                    code,
                )
            else:
                code = str(getattr(exc, "code", "generation_failed"))
                message = PUBLIC_FAILURE_MESSAGES.get(
                    code, PUBLIC_FAILURE_MESSAGES["generation_failed"]
                )
                logger.exception(
                    "聊天生成失败: conversation=%s code=%s", conversation.id, code
                )
            if generation_started and not lease_lost:
                create_failure = Message.create(
                    conversation_id=conversation.id,
                    role="assistant",
                    content=message,
                )
                if heartbeat is not None:
                    await heartbeat.wait(create_failure)
                else:
                    await create_failure
            terminal = True
            yield encode_sse({
                "status": "failed",
                "code": code,
                "message": message,
            }, event="status")
            yield encode_sse({
                "status": "failed",
                "code": code,
                "done": True,
            }, event="done")
        finally:
            if capacity_acquired:
                llm_capacity_limiter.release()
            if heartbeat is not None:
                await heartbeat.close()
            if generation_started:
                try:
                    await asyncio.shield(
                        finish_generation(Conversation, conversation.id, request_id)
                    )
                except Exception:
                    logger.exception(
                        "释放会话生成租约失败: conversation=%s",
                        conversation.id,
                    )
            if not terminal:
                logger.info(
                    "SSE 流非正常终止: conversation=%s status=disconnected",
                    conversation.id,
                )

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Request-ID": request_id,
        }
    )


@router.delete("/conversation/{conversation_id}")
async def delete_conversation(
    conversation_id: int,
    current_user: dict = Depends(get_current_chat_user),
):
    await delete_conversation_with_lock(
        Conversation,
        Message,
        conversation_id=conversation_id,
        owner_field="user",
        owner_id=current_user["user_id"],
    )
    return Result.success()
