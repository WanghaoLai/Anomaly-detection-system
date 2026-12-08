import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import tempfile
import time

from fastapi import FastAPI, Response
import logging
import uvicorn
from starlette.middleware.cors import CORSMiddleware
from tortoise import connections
from tortoise.contrib.fastapi import register_tortoise

from api import api_router
from api.admin_chat import _chat_service, _llm_service
from api.chat import chat_service, llm_service
from api.knowledge import recover_pending_knowledge_releases
from common.auth import validate_password_storage
from common.auth_state_cleanup import run_auth_state_cleanup
from common.rag_trace_cleanup import run_rag_trace_cleanup
from common.exception_handler import setup_exceptions
from common.migrations import check_schema_current
from common.request_body_limit import RequestBodyLimitMiddleware

from common.result import Result
from settings import (
    API_PREFIX,
    APP_VERSION,
    CORS_ALLOWED_ORIGINS,
    DB_SCHEMA_CHECK_ENABLED,
    FILE_UPLOAD_DIR,
    MAX_REQUEST_BODY_BYTES,
    TORTOISE_ORM,
)
from services.knowledge_service import knowledge_service
from services.training_executor_service import training_executor_service
from services.inference_executor_service import inference_executor_service

logger = logging.getLogger(__name__)


def _path_is_writable(path: Path) -> tuple[bool, str]:
    """用真实创建/删除操作验证持久化目录。

    os.access() 会在 ACL、容器挂载和 root 用户下给出误导结果，因此
    readiness 必须验证应用实际需要的写入能力。
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".readiness-", delete=True):
            pass
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    return True, "writable"


def _monitor_readiness(service) -> dict[str, object]:
    if not service.enabled:
        return {"ready": True, "status": "disabled"}
    task = service._monitor_task
    if task is None:
        return {"ready": False, "status": "not_started"}
    if task.done():
        detail = "stopped"
        if not task.cancelled():
            try:
                error = task.exception()
            except asyncio.InvalidStateError:
                error = None
            if error is not None:
                detail = f"failed: {type(error).__name__}"
        return {"ready": False, "status": detail}
    return {"ready": True, "status": "running"}


async def _readiness_report(app: FastAPI) -> dict[str, object]:
    checks: dict[str, dict[str, object]] = {}
    try:
        await connections.get("default").execute_query("SELECT 1")
    except Exception as exc:
        checks["database"] = {
            "ready": False,
            "status": f"unavailable: {type(exc).__name__}",
        }
    else:
        checks["database"] = {"ready": True, "status": "available"}

    checks["schema"] = {
        "ready": bool(getattr(app.state, "schema_current", False)),
        "status": (
            "validation_disabled"
            if not DB_SCHEMA_CHECK_ENABLED
            else "current"
            if getattr(app.state, "schema_current", False)
            else "not_validated"
        ),
    }
    checks["training_monitor"] = _monitor_readiness(training_executor_service)
    checks["inference_monitor"] = _monitor_readiness(inference_executor_service)

    persistence_paths = {
        "uploads": FILE_UPLOAD_DIR,
        "knowledge_artifacts": knowledge_service._artifact_root,
    }
    persistence_ready = True
    persistence_status: dict[str, str] = {}
    for name, path in persistence_paths.items():
        writable, detail = await asyncio.to_thread(_path_is_writable, Path(path))
        persistence_ready = persistence_ready and writable
        persistence_status[name] = detail
    checks["persistence"] = {
        "ready": persistence_ready,
        "status": persistence_status,
    }

    return {
        "ready": all(bool(check["ready"]) for check in checks.values()),
        "checks": checks,
    }


def _validate_rag_startup_state() -> None:
    """只读检查向量索引配置，连接异常不阻断其他服务启动。

    待发布操作由启动流程预先恢复；恢复失败仍会阻断启动。
    """
    started_at = time.perf_counter()
    try:
        try:
            report = knowledge_service.validate_embedding_config()
        except Exception:
            logger.exception(
                "RAG 向量库启动检查不可用，知识库将暂时降级，"
                "其余系统功能继续启动"
            )
            return
        if not report["consistent"]:
            logger.warning(
                "RAG embedding 配置不一致，新增文档与检索将被拒绝/降级：\n  %s",
                "\n  ".join(report["issues"]),
            )
    finally:
        logger.info(
            "RAG 向量库后台启动检查已完成，耗时 %.2f 秒",
            time.perf_counter() - started_at,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.schema_current = not DB_SCHEMA_CHECK_ENABLED
    if DB_SCHEMA_CHECK_ENABLED:
        # 在任何后台任务启动前 fail closed，禁止新代码运行在旧表结构上。
        await check_schema_current()
        app.state.schema_current = True
    legacy_password_count = await validate_password_storage()
    if legacy_password_count:
        logger.warning(
            "检测到 %s 个遗留明文密码账号；当前兼容窗口仍开启，"
            "请尽快运行 migrate_passwords.py --apply 后关闭兼容",
            legacy_password_count,
        )
    # 元数据事务已提交但指针尚未切换的 release 必须先恢复，避免用户看到
    # MySQL 与实际检索版本不一致的知识库。
    await recover_pending_knowledge_releases()
    await training_executor_service.start_monitor()
    await inference_executor_service.start_monitor()
    auth_cleanup_task = asyncio.create_task(
        run_auth_state_cleanup(),
        name="auth-state-cleanup",
    )
    rag_trace_cleanup_task = asyncio.create_task(
        run_rag_trace_cleanup(),
        name="rag-trace-cleanup",
    )
    # 远程 Qdrant 只读检查在网络不佳时可能等待数秒。它只用于
    # 提前记录配置警告，不应阻塞健康接口与其他完整功能就绪。
    rag_validation_task = asyncio.create_task(
        asyncio.to_thread(_validate_rag_startup_state),
        name="rag-startup-validation",
    )
    yield
    auth_cleanup_task.cancel()
    with suppress(asyncio.CancelledError):
        await auth_cleanup_task
    rag_trace_cleanup_task.cancel()
    with suppress(asyncio.CancelledError):
        await rag_trace_cleanup_task
    if not rag_validation_task.done():
        rag_validation_task.cancel()
    with suppress(asyncio.CancelledError):
        await rag_validation_task
    # 先停止本地精排执行器，再关闭 API 单例复用的 Qwen HTTP 连接池。
    await chat_service.aclose()
    await _chat_service.aclose()
    await knowledge_service.aclose()
    await llm_service.aclose()
    await _llm_service.aclose()
    await inference_executor_service.stop_monitor()
    await training_executor_service.stop_monitor()


app = FastAPI(
    title="工业视觉异常检测系统 API",
    version=APP_VERSION,
    lifespan=lifespan,
    openapi_url=f"{API_PREFIX}/openapi.json",
    docs_url=f"{API_PREFIX}/docs",
    redoc_url=f"{API_PREFIX}/redoc",
    swagger_ui_oauth2_redirect_url=f"{API_PREFIX}/docs/oauth2-redirect",
)

# 直连 Uvicorn 的 Windows/开发部署同样在 multipart 解析前
# 拒绝过大请求，不再依赖 Nginx 才有内存保护。
app.add_middleware(RequestBodyLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)

# 跨域配置 CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],  # 允许所有 HTTP 方法
    allow_headers=["*"],  # 允许所有请求头
)


# 配置路由
app.include_router(api_router, prefix=API_PREFIX)
# 注册orm
register_tortoise(app, config=TORTOISE_ORM, add_exception_handlers=True)
# 注册异常处理器
setup_exceptions(app)


@app.get(f"{API_PREFIX}/health")
async def root():
    return Result.success()


@app.get(f"{API_PREFIX}/health/live")
async def health_live():
    """进程存活检查：不访问外部依赖，避免依赖故障导致重启风暴。"""
    return Result.success({"live": True, "version": APP_VERSION})


@app.get(f"{API_PREFIX}/health/ready")
async def health_ready(response: Response):
    """就绪检查：只在本进程能安全接受业务流量时返回 200。"""
    report = await _readiness_report(app)
    if not report["ready"]:
        response.status_code = 503
    return Result.success(report)

if __name__ == "__main__":
    uvicorn.run("main:app", reload=True, port=9090, reload_dirs=["api", "common", "services"])
