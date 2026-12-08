import asyncio
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from common.auth import get_current_admin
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
from models import AdminConversation, AdminMessage
from services import LLMService, ChatService
from services.knowledge_service import knowledge_service
from services.rag.operations import (
    PUBLIC_FAILURE_MESSAGES,
    encode_sse,
    iter_until_disconnected,
)
from settings import AI_CONFIG


router = APIRouter(
    prefix="/admin/chat",
    dependencies=[Depends(get_current_admin)],
)

# 复用与用户聊天一致的 LLM/RAG 服务，确保管理员助手具备相同能力。
_llm_service = LLMService(
    api_key=AI_CONFIG["dashscope_api_key"],
    model=AI_CONFIG["model"],
)
_chat_service = ChatService(_llm_service, knowledge_service)
logger = logging.getLogger(__name__)


class AdminConversationCreate(BaseModel):
    title: str = Field(default="新对话", min_length=1, max_length=255)

    @field_validator("title", mode="before")
    @classmethod
    def normalize_title(cls, value):
        return value.strip() if isinstance(value, str) else value


class AdminMessageRequest(BaseModel):
    # 与用户聊天一致的入口限制：超长消息不得直写数据库并进入 LLM 上下文。
    conversation_id: int = Field(ge=1)
    message: str = Field(min_length=1, max_length=8000)

    @field_validator("message", mode="before")
    @classmethod
    def normalize_message(cls, value):
        return value.strip() if isinstance(value, str) else value


async def _get_owned_conversation(
    conversation_id: int,
    admin_id: int,
) -> AdminConversation:
    """只返回属于当前管理员的会话，避免泄露其他管理员的会话是否存在。"""
    conversation = await AdminConversation.get_or_none(
        id=conversation_id,
        admin_id=admin_id,
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return conversation


@router.post("/conversation")
async def create_conversation(
    data: AdminConversationCreate,
    current_admin: dict = Depends(get_current_admin),
):
    conversation = await AdminConversation.create(
        admin_id=current_admin["user_id"],
        title=data.title,
    )
    return Result.success({"id": conversation.id, "title": conversation.title})


@router.get("/conversations")
async def get_conversations(
    before_at: datetime | None = Query(default=None, alias="beforeAt"),
    before_id: int | None = Query(default=None, alias="beforeId", gt=0),
    page_size: int | None = Query(default=None, alias="pageSize", ge=1, le=100),
    current_admin: dict = Depends(get_current_admin),
):
    if (before_at is None) != (before_id is None):
        raise HTTPException(status_code=422, detail="会话分页游标不完整")
    page = await conversation_page(
        AdminConversation.filter(admin_id=current_admin["user_id"]),
        before_at=before_at,
        before_id=before_id,
        page_size=page_size or 50,
    )
    page["items"] = [
        {
            "id": conv.id,
            "title": conv.title,
            "created_at": conv.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": conv.updated_at.strftime("%Y-%m-%d %H:%M:%S"),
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
    current_admin: dict = Depends(get_current_admin),
):
    conversation = await _get_owned_conversation(
        conversation_id,
        current_admin["user_id"],
    )
    page = await message_page(
        AdminMessage,
        conversation_id=conversation.id,
        before_id=before_id,
        page_size=page_size,
    )
    page["items"] = [
        {
            "id": msg.id,
            "role": msg.role,
            "content": msg.content,
            "created_at": msg.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        }
        for msg in page["items"]
    ]
    return Result.success(page)


@router.post("/send")
async def send_message(
    data: AdminMessageRequest,
    request: Request,
    current_admin: dict = Depends(get_current_admin),
):
    conversation = await _get_owned_conversation(
        data.conversation_id,
        current_admin["user_id"],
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
                AdminConversation,
                AdminMessage,
                conversation_id=conversation.id,
                owner_field="admin",
                owner_id=current_admin["user_id"],
                token=request_id,
                content=data.message,
            )
            generation_started = True
            heartbeat = GenerationLeaseHeartbeat(
                AdminConversation,
                conversation.id,
                request_id,
            )
            heartbeat.start()
            await heartbeat.wait(llm_capacity_limiter.acquire())
            capacity_acquired = True
            history = await heartbeat.wait(recent_messages(
                AdminMessage,
                conversation_id=conversation.id,
                history_limit=int(AI_CONFIG["max_history"]),
                before_id=user_message.id,
            ))
            history_list = [
                {"role": msg.role, "content": msg.content} for msg in history
            ]
            events = _chat_service.process_message_events(
                data.message,
                history_list,
                current_admin["user_id"],
                principal=current_admin,
                audit_context={
                    "_trace_id": request_id,
                    "conversation_type": "admin",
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
            await heartbeat.wait(AdminMessage.create(
                conversation_id=conversation.id,
                role="assistant",
                content=full_response,
            ))
            if active_conversation.title == "新对话":
                title = (
                    data.message[:20] + "..."
                    if len(data.message) > 20 else data.message
                )
                await heartbeat.wait(AdminConversation.filter(
                    id=conversation.id,
                    admin_id=current_admin["user_id"],
                ).update(title=title))
            terminal = True
            yield encode_sse(
                {"status": "completed", "done": True}, event="done"
            )
        except asyncio.CancelledError:
            interrupted = PUBLIC_FAILURE_MESSAGES["stream_disconnected"]
            try:
                if generation_started:
                    await asyncio.shield(AdminMessage.create(
                        conversation_id=conversation.id,
                        role="assistant",
                        content=interrupted,
                    ))
            except Exception:
                logger.exception(
                    "记录管理员 SSE 断开状态失败: conversation=%s",
                    conversation.id,
                )
            logger.info(
                "管理员 SSE 客户端断开: conversation=%s status=disconnected",
                conversation.id,
            )
            raise
        except Exception as exc:
            lease_lost = isinstance(exc, GenerationLeaseLostError)
            if lease_lost:
                code = "generation_lease_lost"
                message = str(exc)
                logger.warning(
                    "管理员聊天生成租约失效: conversation=%s",
                    conversation.id,
                )
            elif isinstance(exc, HTTPException):
                code = str(exc.status_code)
                message = str(exc.detail)
                logger.info(
                    "管理员聊天请求被拒绝: conversation=%s code=%s",
                    conversation.id,
                    code,
                )
            else:
                code = str(getattr(exc, "code", "generation_failed"))
                message = PUBLIC_FAILURE_MESSAGES.get(
                    code, PUBLIC_FAILURE_MESSAGES["generation_failed"]
                )
                logger.exception(
                    "管理员聊天生成失败: conversation=%s code=%s",
                    conversation.id,
                    code,
                )
            if generation_started and not lease_lost:
                create_failure = AdminMessage.create(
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
                        finish_generation(
                            AdminConversation,
                            conversation.id,
                            request_id,
                        )
                    )
                except Exception:
                    logger.exception(
                        "释放管理员会话生成租约失败: conversation=%s",
                        conversation.id,
                    )
            if not terminal:
                logger.info(
                    "管理员 SSE 流非正常终止: conversation=%s status=disconnected",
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
        },
    )


@router.delete("/conversation/{conversation_id}")
async def delete_conversation(
    conversation_id: int,
    current_admin: dict = Depends(get_current_admin),
):
    await delete_conversation_with_lock(
        AdminConversation,
        AdminMessage,
        conversation_id=conversation_id,
        owner_field="admin",
        owner_id=current_admin["user_id"],
    )
    return Result.success()
