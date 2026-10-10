# 文件上传和下载
import asyncio
import io
import logging
import mimetypes
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, UploadFile, File, Depends, HTTPException, Query
from PIL import Image, UnidentifiedImageError
from starlette.responses import FileResponse

from common.auth import get_current_user
from common.exception_handler import CustomException
from common.result import Result
from models import Admin, FileUploadThrottle, StoredFile, User
from settings import (
    API_PREFIX,
    FILE_UPLOAD_DIR,
    FILE_UPLOAD_MAX_BYTES,
    FILE_UPLOAD_MAX_FILES_PER_OWNER,
    FILE_UPLOAD_MAX_TOTAL_BYTES_PER_OWNER,
    FILE_UPLOAD_RATE_LIMIT_ATTEMPTS,
    FILE_UPLOAD_RATE_LIMIT_WINDOW_SECONDS,
)
from tortoise.transactions import in_transaction

logger = logging.getLogger(__name__)

UPLOAD_DIR = FILE_UPLOAD_DIR
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

CATEGORY_DIRS = {
    "avatar": "avatars",
    "image": "images",
    "inference": "inference",
}
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}

MAX_UPLOAD_BYTES = FILE_UPLOAD_MAX_BYTES

# 各扩展名允许的 Magic Bytes 签名变体：外层为可任选其一的版本（如 GIF87a/
# GIF89a），每个变体内为必须全部匹配的（偏移量, 字节序列）列表。用于校验文件
# 头与声明的图片类型一致，拦截改扩展名伪装的任意文件。
MAGIC_SIGNATURES = {
    ".jpg": (((0, b"\xff\xd8\xff"),),),
    ".jpeg": (((0, b"\xff\xd8\xff"),),),
    ".png": (((0, b"\x89PNG\r\n\x1a\n"),),),
    ".gif": (((0, b"GIF87a"),), ((0, b"GIF89a"),)),
    ".bmp": (((0, b"BM"),),),
    ".webp": (((0, b"RIFF"), (8, b"WEBP")),),
}

router = APIRouter(prefix="/files")


def _matches_signatures(ext: str, content: bytes) -> bool:
    return any(
        all(content[offset:offset + len(expected)] == expected for offset, expected in variant)
        for variant in MAGIC_SIGNATURES[ext]
    )


def _verify_image(content: bytes) -> None:
    with Image.open(io.BytesIO(content)) as image:
        image.verify()


async def _persist_file_record(
    *,
    file_id: str,
    category: str,
    relative_path: str,
    original_name: str,
    owner_id: int,
    owner_role: str,
    access_scope: str,
    size_bytes: int,
    media_type: str | None,
    temp_path: Path,
    file_path: Path,
) -> None:
    """账号锁、配额、限频和元数据在同一事务内裁决。

    删除账号也锁同一行：上传先获锁时，删除会在其提交后
    撤销该文件；删除先获锁时，上传重读不到账号并拒绝。
    """
    owner_model = Admin if owner_role == "管理员" else User
    now = datetime.now(UTC)
    throttle_key = f"{owner_role}:{owner_id}"
    async with in_transaction() as connection:
        owner = await owner_model.filter(id=owner_id).using_db(
            connection
        ).select_for_update().first()
        if owner is None:
            raise HTTPException(status_code=409, detail="账号已不存在，文件未保存")

        throttle = await FileUploadThrottle.filter(key=throttle_key).using_db(
            connection
        ).select_for_update().first()
        if throttle is None:
            await FileUploadThrottle.create(
                key=throttle_key,
                attempts=1,
                window_started=now,
                using_db=connection,
            )
        else:
            started = throttle.window_started
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            elapsed = (now - started).total_seconds()
            if elapsed >= FILE_UPLOAD_RATE_LIMIT_WINDOW_SECONDS:
                await FileUploadThrottle.filter(key=throttle_key).using_db(
                    connection
                ).update(attempts=1, window_started=now)
            elif throttle.attempts >= FILE_UPLOAD_RATE_LIMIT_ATTEMPTS:
                retry_after = max(
                    1,
                    int(FILE_UPLOAD_RATE_LIMIT_WINDOW_SECONDS - elapsed),
                )
                raise HTTPException(
                    status_code=429,
                    detail="上传过于频繁，请稍后重试",
                    headers={"Retry-After": str(retry_after)},
                )
            else:
                await FileUploadThrottle.filter(key=throttle_key).using_db(
                    connection
                ).update(attempts=throttle.attempts + 1)

        owned_query = StoredFile.filter(
            owner_id=owner_id,
            owner_role=owner_role,
        ).using_db(connection)
        current_count = await owned_query.count()
        if current_count >= FILE_UPLOAD_MAX_FILES_PER_OWNER:
            raise HTTPException(status_code=409, detail="文件数量已达账号配额上限")
        current_bytes = sum(await owned_query.values_list("size_bytes", flat=True))
        if current_bytes + size_bytes > FILE_UPLOAD_MAX_TOTAL_BYTES_PER_OWNER:
            raise HTTPException(status_code=413, detail="文件总量已达账号存储配额上限")

        await asyncio.to_thread(os.replace, temp_path, file_path)
        await StoredFile.create(
            id=file_id,
            category=category,
            relative_path=relative_path,
            original_name=original_name,
            owner_id=owner_id,
            owner_role=owner_role,
            access_scope=access_scope,
            size_bytes=size_bytes,
            media_type=media_type,
            using_db=connection,
        )


@router.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    category: str = Query("avatar", description="文件分类: avatar / image / inference"),
    current_user: dict = Depends(get_current_user),
):
    """上传单个文件，按分类保存到子目录，生成唯一文件名避免冲突。"""
    if category not in CATEGORY_DIRS:
        raise HTTPException(status_code=422, detail="不支持的文件分类")

    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        logger.warning("拒绝不支持的扩展名: filename=%s ext=%s", file.filename, ext)
        raise HTTPException(status_code=415, detail=f"不支持的文件格式: {ext}")

    # 只读取上限+1 字节即可判定是否超限，避免超大请求占满内存
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        logger.warning("上传文件超过大小上限: filename=%s", file.filename)
        raise HTTPException(
            status_code=413,
            detail=f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB 大小上限",
        )

    if not _matches_signatures(ext, content):
        logger.warning("文件头与扩展名不符: filename=%s ext=%s", file.filename, ext)
        raise HTTPException(status_code=415, detail="文件内容与声明的图片格式不一致")

    try:
        await asyncio.to_thread(_verify_image, content)
    except UnidentifiedImageError:
        logger.warning("Pillow 无法识别上传内容: filename=%s ext=%s", file.filename, ext)
        raise HTTPException(status_code=415, detail="无法识别的图片文件")
    except Exception as exc:
        logger.warning("图片解码校验失败: filename=%s ext=%s error=%s", file.filename, ext, exc)
        raise HTTPException(status_code=400, detail="图片文件损坏或内容不完整")

    subdir = UPLOAD_DIR / CATEGORY_DIRS[category]
    subdir.mkdir(parents=True, exist_ok=True)

    date_prefix = datetime.now().strftime("%Y%m%d")
    unique_name = f"{date_prefix}_{uuid.uuid4().hex[:8]}{ext}"
    file_path = subdir / unique_name

    relative_path = f"{CATEGORY_DIRS[category]}/{unique_name}"
    file_id = str(uuid.uuid4())
    temp_path = file_path.with_suffix(f"{file_path.suffix}.uploading")
    access_scope = "AUTHENTICATED" if category == "avatar" else "OWNER"
    original_name = Path(file.filename or unique_name).name[:255]

    try:
        await asyncio.to_thread(temp_path.write_bytes, content)
        await _persist_file_record(
            file_id=file_id,
            category=category,
            relative_path=relative_path,
            original_name=original_name,
            owner_id=int(current_user["user_id"]),
            owner_role=str(current_user["role"]),
            access_scope=access_scope,
            size_bytes=len(content),
            media_type=file.content_type or mimetypes.guess_type(original_name)[0],
            temp_path=temp_path,
            file_path=file_path,
        )
    except HTTPException:
        temp_path.unlink(missing_ok=True)
        file_path.unlink(missing_ok=True)
        raise
    except Exception:
        temp_path.unlink(missing_ok=True)
        file_path.unlink(missing_ok=True)
        logger.exception("文件与元数据持久化失败: file_id=%s", file_id)
        raise CustomException("文件保存失败")

    return Result.success(f"{API_PREFIX}/files/download/{file_id}")


def _is_authorized(record: StoredFile, current_user: dict) -> bool:
    if record.access_scope == "AUTHENTICATED":
        return True
    if current_user.get("role") == "管理员":
        return True
    return (
        record.owner_id == int(current_user["user_id"])
        and record.owner_role == str(current_user["role"])
    )


async def _is_referenced_legacy_avatar(relative_path: str) -> bool:
    """旧版头像没有元数据；只对仍被账号记录精确引用的头像兼容放行。"""
    if not relative_path.startswith("avatars/"):
        return False
    suffix = f"/files/download/{relative_path}"
    return (
        await User.filter(avatar__endswith=suffix).exists()
        or await Admin.filter(avatar__endswith=suffix).exists()
    )


@router.get("/download/{file_ref:path}")
async def download_file(
    file_ref: str,
    current_user: dict = Depends(get_current_user),
):
    """根据文件对象授权下载；拒绝时统一返回 404，避免泄露对象存在性。"""
    if ".." in file_ref or file_ref.startswith("/"):
        raise HTTPException(status_code=404, detail="文件不存在")

    record = await StoredFile.get_or_none(id=file_ref)
    if record is not None:
        if not _is_authorized(record, current_user):
            raise HTTPException(status_code=404, detail="文件不存在")
        relative_path = record.relative_path
        download_name = record.original_name
        media_type = record.media_type or "application/octet-stream"
    else:
        # 兼容升级前头像 URL；非头像历史路径默认关闭（fail closed）。
        if not await _is_referenced_legacy_avatar(file_ref):
            raise HTTPException(status_code=404, detail="文件不存在")
        relative_path = file_ref
        download_name = Path(file_ref).name
        media_type = mimetypes.guess_type(download_name)[0] or "application/octet-stream"

    root = UPLOAD_DIR.resolve()
    file_location = (UPLOAD_DIR / relative_path).resolve()
    if root not in file_location.parents or not file_location.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    return FileResponse(
        path=str(file_location),
        filename=download_name,
        media_type=media_type,
    )
