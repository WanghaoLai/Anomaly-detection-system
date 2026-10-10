"""Cross-Encoder 精排端口与可选本地适配器。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import multiprocessing
import threading
import time
import uuid
from typing import Sequence


logger = logging.getLogger(__name__)


def _reranker_process_main(connection, model_name: str, max_length: int | None) -> None:
    """在可强制终止的子进程中持有 CrossEncoder 原生运行时。"""
    model = None
    try:
        while True:
            request = connection.recv()
            if request is None:
                return
            request_id, pairs = request
            try:
                if model is None:
                    from sentence_transformers import CrossEncoder

                    kwargs = {"max_length": max_length} if max_length else {}
                    model = CrossEncoder(model_name, **kwargs)
                values = model.predict(pairs)
                connection.send((request_id, "ok", [float(value) for value in values]))
            except BaseException as exc:
                connection.send((request_id, "error", type(exc).__name__))
    except (EOFError, BrokenPipeError, OSError):
        return
    finally:
        connection.close()


class CrossEncoderReranker:
    """
    懒加载 sentence-transformers CrossEncoder。依赖或模型不可用时
    fail-closed 为“不改变传入排序”，不影响 Dense/BM25/RRF 主链路。
    """

    def __init__(
        self,
        *,
        model_name: str,
        enabled: bool,
        timeout_seconds: float,
        max_length: int | None = None,
        model=None,
    ) -> None:
        self.model_name = str(model_name or "")
        self.enabled = bool(enabled and self.model_name)
        self.timeout_seconds = float(timeout_seconds)
        self.max_length = (
            int(max_length) if max_length is not None and int(max_length) > 0
            else None
        )
        self._model = model
        self._load_lock = threading.Lock()
        self._submit_lock = threading.Lock()
        self._active_future: concurrent.futures.Future | None = None
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._worker_process = None
        self._worker_connection = None
        self._process_active = False
        self._closed = False

    def close(self) -> None:
        """停止接收新任务，并释放尚未卡住的精排工作线程。"""
        with self._submit_lock:
            self._closed = True
            active_future = self._active_future
            executor = self._executor
            self._executor = None
        if active_future is not None and not active_future.done():
            active_future.cancel()
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        self._stop_worker()

    def _ensure_worker(self) -> None:
        if self._worker_process is not None and self._worker_process.is_alive():
            return
        self._stop_worker()
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        process = context.Process(
            target=_reranker_process_main,
            args=(child, self.model_name, self.max_length),
            name="rag-cross-encoder",
            daemon=True,
        )
        process.start()
        child.close()
        self._worker_connection = parent
        self._worker_process = process

    def _stop_worker(self) -> None:
        connection = self._worker_connection
        process = self._worker_process
        self._worker_connection = None
        self._worker_process = None
        self._process_active = False
        if connection is not None:
            try:
                connection.send(None)
            except (BrokenPipeError, EOFError, OSError):
                pass
        if process is not None:
            process.join(timeout=0.2)
            if process.is_alive():
                process.terminate()
                process.join(timeout=1.0)
            if process.is_alive() and hasattr(process, "kill"):
                process.kill()
                process.join(timeout=1.0)
        if connection is not None:
            connection.close()

    async def _rerank_in_process(
        self,
        query: str,
        original: list[dict],
        *,
        top_k: int,
        started_at: float,
    ) -> tuple[list[dict], dict]:
        with self._submit_lock:
            if self._closed:
                return self._fallback(original, top_k, started_at, "reranker_closed")
            if self._process_active:
                return self._fallback(original, top_k, started_at, "reranker_busy")
            self._ensure_worker()
            request_id = uuid.uuid4().hex
            pairs = [[query, self._document(candidate)] for candidate in original]
            try:
                self._worker_connection.send((request_id, pairs))
            except (BrokenPipeError, EOFError, OSError):
                self._stop_worker()
                return self._fallback(original, top_k, started_at, "worker_unavailable")
            self._process_active = True

        deadline = time.monotonic() + self.timeout_seconds
        try:
            while time.monotonic() < deadline:
                connection = self._worker_connection
                process = self._worker_process
                if connection is None or process is None or not process.is_alive():
                    self._stop_worker()
                    return self._fallback(original, top_k, started_at, "worker_exited")
                if connection.poll():
                    response_id, status, payload = connection.recv()
                    if response_id != request_id:
                        self._stop_worker()
                        return self._fallback(original, top_k, started_at, "worker_protocol")
                    if status != "ok" or len(payload) != len(original):
                        return self._fallback(original, top_k, started_at, str(payload))
                    scored = []
                    for candidate, value in zip(original, payload):
                        item = dict(candidate)
                        item["rerank_score"] = float(value)
                        scored.append(item)
                    results = sorted(
                        scored,
                        key=lambda item: item["rerank_score"],
                        reverse=True,
                    )[:top_k]
                    return results, {
                        "mode": "cross_encoder",
                        "model": self.model_name,
                        "fallback": False,
                        "fallback_reason": None,
                        "input_count": len(original),
                        "output_count": len(results),
                        "elapsed_ms": round((time.perf_counter() - started_at) * 1000, 2),
                        "max_length": self.max_length,
                    }
                await asyncio.sleep(min(0.01, self.timeout_seconds / 10))
            logger.warning("Cross-Encoder 超时，已终止精排子进程并回退 RRF")
            self._stop_worker()
            return self._fallback(original, top_k, started_at, "timeout")
        except asyncio.CancelledError:
            self._stop_worker()
            raise
        finally:
            with self._submit_lock:
                self._process_active = False

    def _fallback(
        self,
        original: list[dict],
        top_k: int,
        started_at: float,
        reason: str,
    ) -> tuple[list[dict], dict]:
        results = original[:top_k]
        return results, {
            "mode": "rrf_fallback",
            "model": self.model_name,
            "fallback": True,
            "fallback_reason": reason,
            "input_count": len(original),
            "output_count": len(results),
            "elapsed_ms": round((time.perf_counter() - started_at) * 1000, 2),
            "max_length": self.max_length,
        }

    def _get_model(self):
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as exc:
                raise RuntimeError(
                    "Cross-Encoder 未安装；请安装并预下载已审核模型"
                ) from exc
            kwargs = (
                {"max_length": self.max_length}
                if self.max_length is not None else {}
            )
            self._model = CrossEncoder(self.model_name, **kwargs)
            return self._model

    @staticmethod
    def _document(candidate: dict) -> str:
        heading = candidate.get("section_path") or candidate.get("heading_path") or ""
        return f"{heading}\n{candidate.get('content') or ''}".strip()

    def _predict(self, query: str, candidates: Sequence[dict]) -> list[dict]:
        model = self._get_model()
        values = model.predict([
            [query, self._document(candidate)] for candidate in candidates
        ])
        scored = []
        for candidate, value in zip(candidates, values):
            item = dict(candidate)
            item["rerank_score"] = float(value)
            scored.append(item)
        return sorted(
            scored, key=lambda item: item["rerank_score"], reverse=True
        )

    async def rerank(
        self,
        query: str,
        candidates: Sequence[dict],
        *,
        top_k: int,
    ) -> tuple[list[dict], dict]:
        original = [dict(item) for item in candidates]
        started_at = time.perf_counter()
        if not self.enabled or not original:
            return original[:top_k], {
                "mode": "rrf",
                "model": None,
                "fallback": False,
                "fallback_reason": None,
                "input_count": len(original),
                "output_count": min(len(original), top_k),
                "elapsed_ms": 0.0,
                "max_length": self.max_length,
            }
        # 生产路径在独立进程中执行原生模型推理；超时可以
        # 真正 terminate/kill，不会留下继续占用 CPU/GPU 的线程。
        if self._model is None:
            return await self._rerank_in_process(
                query,
                original,
                top_k=top_k,
                started_at=started_at,
            )
        with self._submit_lock:
            if self._closed:
                results = original[:top_k]
                return results, {
                    "mode": "rrf_fallback",
                    "model": self.model_name,
                    "fallback": True,
                    "fallback_reason": "reranker_closed",
                    "input_count": len(original),
                    "output_count": len(results),
                    "elapsed_ms": round(
                        (time.perf_counter() - started_at) * 1000, 2
                    ),
                    "max_length": self.max_length,
                }
            if self._active_future is not None and not self._active_future.done():
                results = original[:top_k]
                return results, {
                    "mode": "rrf_fallback",
                    "model": self.model_name,
                    "fallback": True,
                    "fallback_reason": "busy_after_timeout",
                    "input_count": len(original),
                    "output_count": len(results),
                    "elapsed_ms": round(
                        (time.perf_counter() - started_at) * 1000, 2
                    ),
                    "max_length": self.max_length,
                }
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="rag-cross-encoder",
                )
            self._active_future = self._executor.submit(
                self._predict, query, original
            )
            active_future = self._active_future
        try:
            ranked = await asyncio.wait_for(
                asyncio.wrap_future(active_future),
                timeout=self.timeout_seconds,
            )
            results = ranked[:top_k]
            return results, {
                "mode": "cross_encoder",
                "model": self.model_name,
                "fallback": False,
                "fallback_reason": None,
                "input_count": len(original),
                "output_count": len(results),
                "elapsed_ms": round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
                "max_length": self.max_length,
            }
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            logger.warning("Cross-Encoder 超时，已回退 RRF")
            results = original[:top_k]
            return results, {
                "mode": "rrf_fallback",
                "model": self.model_name,
                "fallback": True,
                "fallback_reason": "timeout",
                "input_count": len(original),
                "output_count": len(results),
                "elapsed_ms": round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
                "max_length": self.max_length,
            }
        except Exception as exc:
            logger.warning("Cross-Encoder 失败，已回退 RRF", exc_info=True)
            results = original[:top_k]
            return results, {
                "mode": "rrf_fallback",
                "model": self.model_name,
                "fallback": True,
                "fallback_reason": type(exc).__name__,
                "input_count": len(original),
                "output_count": len(results),
                "elapsed_ms": round(
                    (time.perf_counter() - started_at) * 1000, 2
                ),
                "max_length": self.max_length,
            }


__all__ = ["CrossEncoderReranker"]
