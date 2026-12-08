"""通用训练执行器：算法适配器驱动的白名单启动、监控与任务生命周期。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import posixpath
import re
import shlex
import stat
import uuid
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

from models import (
    Admin,
    Algorithm,
    Dataset,
    InferenceJob,
    TrainingArtifact,
    TrainingAudit,
    TrainingEvent,
    TrainingJob,
    TrainingJobDeletion,
    TrainingLog,
    TrainingMetric,
    User,
)
from settings import GPU_SERVER_CONFIG, TRAINING_EXECUTOR_CONFIG
from tortoise import connections
from tortoise.exceptions import IntegrityError
from tortoise.transactions import in_transaction

from services.algorithm_adapters import (
    AlgorithmAdapter,
    AlgorithmAdapterError,
    algorithm_adapter_registry,
)
from services.gpu_lease_service import gpu_lease_coordinator
from services.training_log_parser import ParsedTrainingLine
from services.training_reliability import (
    classify_failure,
    hard_delete_blockers,
    safe_artifact_path,
)

try:
    import asyncssh
except ImportError:  # pragma: no cover - 由部署依赖检查覆盖
    asyncssh = None


logger = logging.getLogger(__name__)
ACTIVE_STATUSES = {"QUEUED", "STARTING", "RUNNING", "STOPPING"}
REMOTE_ACTIVE_STATUSES = {"STARTING", "RUNNING", "STOPPING"}
TERMINAL_STATUSES = {"SUCCEEDED", "FAILED", "STOPPED", "LOST"}
class TrainingExecutorError(RuntimeError):
    pass


class NoGpuAvailableError(TrainingExecutorError):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _age_seconds(value: datetime | None) -> float:
    if value is None:
        return 0.0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return max(0.0, (_utc_now() - value).total_seconds())


def _load_json_object(text: str | None) -> dict[str, Any] | None:
    """解析远程 JSON 产物；写入未完成等损坏情况返回 None 由调用方降级。"""
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("远程 JSON 产物损坏（可能正在写入），本轮忽略")
        return None
    return value if isinstance(value, dict) else None


def _absolute_path(value: str, name: str) -> str:
    normalized = posixpath.normpath(value)
    if not value or not posixpath.isabs(normalized):
        raise TrainingExecutorError(f"{name} 必须是绝对路径")
    return normalized


def _safe_directory_segment(value: str, prefix: str, record_id: int) -> str:
    """生成不可逃逸且在重命名后仍能通过 ID 区分的目录段。"""
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip())
    normalized = normalized.strip("._-")[:48] or "unnamed"
    return f"{prefix}-{record_id}-{normalized}"


def _isolated_output_root(
    output_root: str,
    *,
    algorithm_id: int,
    algorithm_name: str,
    dataset_id: int,
    dataset_name: str,
) -> str:
    root = _absolute_path(output_root, "输出目录")
    return posixpath.join(
        root,
        _safe_directory_segment(algorithm_name, "algorithm", algorithm_id),
        _safe_directory_segment(dataset_name, "dataset", dataset_id),
    )


class TrainingExecutorService:
    def __init__(self) -> None:
        self.config = TRAINING_EXECUTOR_CONFIG
        # 当前执行器仍连接主 GPU 服务器。目录记录归属其他服务器时必须
        # 显式拒绝，直到多服务器训练路由在后续阶段接入。
        self.server_id = str(GPU_SERVER_CONFIG.get("id") or "primary")
        self._monitor_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._reconcile_lock = asyncio.Lock()
        self._dispatch_lock = asyncio.Lock()
        self._submit_lock = asyncio.Lock()
        self._log_sync_locks: dict[int, asyncio.Lock] = {}
        self._event_locks: dict[int, asyncio.Lock] = {}

    @property
    def enabled(self) -> bool:
        return bool(
            self.config["enabled"]
            and self.config["host"]
            and self.config["ssh_user"]
            and self.config["private_key_path"]
        )

    def _connection_options(self) -> dict[str, Any]:
        options = {
            "host": self.config["host"],
            "port": self.config["port"],
            "username": self.config["ssh_user"],
            "client_keys": [self.config["private_key_path"]],
        }
        if self.config["known_hosts_path"]:
            options["known_hosts"] = self.config["known_hosts_path"]
        return options

    async def _connect(self):
        if asyncssh is None:
            raise TrainingExecutorError("后端缺少 asyncssh 依赖")
        if not self.enabled:
            raise TrainingExecutorError("训练执行器未启用或配置不完整")
        try:
            return await asyncio.wait_for(
                asyncssh.connect(**self._connection_options()),
                timeout=self.config["connect_timeout"],
            )
        except Exception as exc:
            raise TrainingExecutorError("无法连接低权限训练账号") from exc

    async def _run(self, connection, command: str, check: bool = True):
        try:
            return await connection.run(
                command,
                check=check,
                timeout=self.config["command_timeout"],
            )
        except Exception as exc:
            raise TrainingExecutorError("远程训练控制命令执行失败") from exc

    async def check_runtime(
        self,
        *,
        adapter: AlgorithmAdapter,
        conda_env_path: str,
        source_directory: str,
        entrypoint: str,
        dataset_root: str,
        inference_config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """用实际执行账号只读检查登记的远程路径和访问权限。"""
        def file_check(path: str, mode: str) -> str:
            quoted = shlex.quote(path)
            return f"test -f {quoted} && test {mode} {quoted}"

        def directory_check(path: str, mode: str) -> str:
            quoted = shlex.quote(path)
            return f"test -d {quoted} && test -x {quoted} && test {mode} {quoted}"

        checks = [
            ("Conda Python", file_check(posixpath.join(conda_env_path, "bin/python"), "-x")),
            ("算法工作目录", directory_check(source_directory, "-r")),
            ("训练入口", file_check(posixpath.join(source_directory, entrypoint), "-r")),
            ("训练 runner", file_check(adapter.runner_path(self.config), "-r")),
            ("数据集目录", directory_check(dataset_root, "-r")),
            ("训练控制目录", directory_check(self.config["control_root"], "-w")),
            ("训练输出目录", directory_check(self.config["output_root"], "-w")),
        ]
        if adapter.supports_inference:
            checks.extend([
                ("推理 runner", file_check(adapter.inference_runner_path(inference_config), "-r")),
                ("推理控制目录", directory_check(inference_config["control_root"], "-w")),
                ("推理输出目录", directory_check(inference_config["output_root"], "-w")),
            ])

        results: list[dict[str, Any]] = []
        try:
            connection = await self._connect()
        except TrainingExecutorError as exc:
            return [{"label": "SSH 连接", "passed": False, "message": str(exc)}]
        results.append({"label": "SSH 连接", "passed": True})
        try:
            try:
                async with asyncio.timeout(self.config["command_timeout"]):
                    async with connection.start_sftp_client() as sftp:
                        await sftp.stat(".")
            except (asyncssh.Error, OSError, TimeoutError):
                results.append({"label": "SFTP 访问", "passed": False, "message": "无法读取 SFTP 目录"})
            else:
                results.append({"label": "SFTP 访问", "passed": True})

            command = "\n".join(
                f"if {condition}; then printf 'ok\\n'; else printf 'failed\\n'; fi"
                for _, condition in checks
            )
            try:
                reply = await self._run(connection, command)
                statuses = reply.stdout.splitlines()
                if len(statuses) != len(checks) or set(statuses) - {"ok", "failed"}:
                    raise TrainingExecutorError("远程路径检查返回了无效结果")
            except TrainingExecutorError as exc:
                results.append({"label": "远程路径检查", "passed": False, "message": str(exc)})
            else:
                results.extend(
                    {"label": label, "passed": status == "ok"}
                    for (label, _), status in zip(checks, statuses, strict=True)
                )
            return results
        finally:
            connection.close()
            await connection.wait_closed()

    def _release_job_locks(self, job_id: int) -> None:
        """任务终态后回收 per-job 锁，避免长驻进程缓慢累积。

        仅回收未持有的锁：若极小概率与一次并发同步交错，最坏情况是
        撞 (job, sequence) 唯一键，与改造前的并发面一致。
        """
        for locks in (self._log_sync_locks, self._event_locks):
            lock = locks.get(job_id)
            if lock is not None and not lock.locked():
                locks.pop(job_id, None)

    @staticmethod
    def _remote_process_ids(
        job: TrainingJob,
        runtime: dict[str, Any],
    ) -> tuple[int | None, tuple[int, ...]]:
        """返回可信的进程组和进程 ID；所有值都必须是大于 1 的整数。"""

        def valid_pid(value: Any) -> int | None:
            try:
                pid = int(value or 0)
            except (TypeError, ValueError):
                return None
            return pid if pid > 1 else None

        process_pgid = valid_pid(runtime.get("process_pgid") or job.process_pgid)
        candidates = (
            runtime.get("worker_pid") or job.worker_pid,
            runtime.get("process_pid") or job.process_pid,
            job.launcher_pid,
        )
        process_ids = tuple(dict.fromkeys(
            pid for value in candidates if (pid := valid_pid(value)) is not None
        ))
        return process_pgid, process_ids

    @staticmethod
    def _verified_process_command(
        process_id: int,
        job_no: str,
        action: str,
    ) -> str:
        """只对携带当前任务身份标记的 Linux 进程执行操作。

        PID/PGID 会被内核复用，数字本身不是进程身份。启动器通过环境变量把
        唯一 job_no 传给 runner 及其所有子进程；历史 runner 则可由命令行中
        的独立 run-id 参数安全识别。身份检查和操作放在同一个远端 shell 中，
        尽量缩小检查后进程退出导致的竞态窗口。
        """
        pid = int(process_id)
        if pid <= 1:
            raise TrainingExecutorError("远程进程编号无效")
        normalized_job_no = str(job_no).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", normalized_job_no):
            raise TrainingExecutorError("任务编号无法用于远程进程身份校验")
        if not action or "\n" in action or "\r" in action:
            raise TrainingExecutorError("远程进程操作无效")
        proc_root = f"/proc/{pid}"
        env_marker = shlex.quote(f"ANOMALY_JOB_ID={normalized_job_no}")
        run_id_token = shlex.quote(normalized_job_no)
        return (
            "matched=0; "
            f"if [ -r {proc_root}/environ ] && "
            f"/usr/bin/tr '\\000' '\\n' < {proc_root}/environ "
            f"| /usr/bin/grep -Fqx -- {env_marker}; then matched=1; "
            f"elif [ -r {proc_root}/cmdline ] && "
            f"/usr/bin/tr '\\000' '\\n' < {proc_root}/cmdline "
            f"| /usr/bin/grep -Fqx -- {run_id_token}; then matched=1; fi; "
            f"if [ \"$matched\" -eq 1 ]; then {action}; else exit 3; fi"
        )

    async def _verified_process_alive(
        self,
        connection,
        process_id: int,
        job_no: str,
        *,
        process_group: bool = False,
    ) -> bool:
        target = f"-- -{int(process_id)}" if process_group else str(int(process_id))
        result = await self._run(
            connection,
            self._verified_process_command(
                process_id,
                job_no,
                f"/bin/kill -0 {target}",
            ),
            check=False,
        )
        return result.exit_status == 0

    async def _signal_verified_process(
        self,
        connection,
        process_id: int,
        job_no: str,
        signal_name: str,
        *,
        process_group: bool = False,
    ) -> bool:
        if signal_name not in {"TERM", "KILL"}:
            raise TrainingExecutorError("不支持的远程进程信号")
        target = f"-- -{int(process_id)}" if process_group else str(int(process_id))
        result = await self._run(
            connection,
            self._verified_process_command(
                process_id,
                job_no,
                f"/bin/kill -{signal_name} {target}",
            ),
            check=False,
        )
        return result.exit_status == 0

    async def _signal_remote_processes(
        self,
        connection,
        job: TrainingJob,
        runtime: dict[str, Any],
        signal_name: str,
    ) -> None:
        """向进程组及已知成员发信号，避免启动器退出后遗漏训练子进程。"""
        process_pgid, process_ids = self._remote_process_ids(job, runtime)
        if process_pgid is not None:
            await self._signal_verified_process(
                connection,
                process_pgid,
                job.job_no,
                signal_name,
                process_group=True,
            )
        for process_id in process_ids:
            await self._signal_verified_process(
                connection,
                process_id,
                job.job_no,
                signal_name,
            )

    async def _remote_process_alive(
        self,
        connection,
        job: TrainingJob,
        runtime: dict[str, Any],
    ) -> bool:
        """只要进程组或任一已知进程仍存在，就继续保留 GPU 租约。"""
        process_pgid, process_ids = self._remote_process_ids(job, runtime)
        if process_pgid is not None:
            if await self._verified_process_alive(
                connection,
                process_pgid,
                job.job_no,
                process_group=True,
            ):
                return True
        for process_id in process_ids:
            if await self._verified_process_alive(
                connection,
                process_id,
                job.job_no,
            ):
                return True
        return False

    def _force_kill_due(self, job: TrainingJob) -> bool:
        if job.status != "STOPPING" or job.stop_requested_at is None:
            return False
        if _age_seconds(job.stop_requested_at) < max(
            1.0, float(self.config["stop_grace_seconds"])
        ):
            return False
        return (
            job.force_kill_sent_at is None
            or _age_seconds(job.force_kill_sent_at) >= max(
                1.0, float(self.config["force_kill_retry_seconds"])
            )
        )

    async def _event(
        self,
        job_id: int,
        event_type: str,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        # (job, sequence) 有唯一约束；先查后写在用户操作与监控并发时会撞键。
        # 进程内 per-job 锁 + 唯一键冲突重试，覆盖单进程与多进程两种部署。
        lock = self._event_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            for attempt in range(2):
                latest = await TrainingEvent.filter(job_id=job_id).order_by(
                    "-sequence"
                ).first()
                sequence = (latest.sequence + 1) if latest else 1
                try:
                    await TrainingEvent.create(
                        job_id=job_id,
                        sequence=sequence,
                        event_type=event_type,
                        message=message,
                        payload_json=payload,
                    )
                    return
                except IntegrityError:
                    if attempt == 1:
                        raise

    async def audit(
        self,
        job_id: int,
        action: str,
        actor: dict[str, Any] | None = None,
        message: str | None = None,
        payload: dict[str, Any] | None = None,
        result: str = "SUCCESS",
    ) -> None:
        await TrainingAudit.create(
            job_id=job_id,
            actor_id=actor.get("user_id") if actor else None,
            actor_role=actor.get("role") if actor else "系统",
            action=action,
            result=result,
            message=message,
            payload_json=payload,
        )

    async def build_algorithm_allowlist(self) -> dict[str, dict[str, Any]]:
        algorithms = await Algorithm.filter(
            deleted_at__isnull=True,
        ).prefetch_related("algorithm_info")
        allowlist: dict[str, dict[str, Any]] = {}
        for algo in algorithms:
            if not algo.algorithm_info:
                continue
            if algo.algorithm_info.server_id != self.server_id:
                continue
            key = (algo.abbreviation or "").upper()
            adapter = algorithm_adapter_registry.get(key)
            if adapter is None:
                continue
            info = algo.algorithm_info
            resource_spec = info.resource_spec_json or {}
            configured_minimum = resource_spec.get(
                "min_free_gpu_memory_mb",
                self.config.get("min_free_gpu_memory_mb", 8000),
            )
            try:
                minimum_memory = max(0, int(configured_minimum))
            except (TypeError, ValueError):
                logger.warning(
                    "算法 %s 的 min_free_gpu_memory_mb 无效，使用系统默认值",
                    key,
                )
                minimum_memory = int(
                    self.config.get("min_free_gpu_memory_mb", 8000)
                )
            allowlist[key] = {
                "conda_env_path": info.conda_env_path or "",
                "source_directory": info.working_directory or "",
                "entrypoint": info.train_entrypoint or "",
                "min_free_gpu_memory_mb": minimum_memory,
                "adapter_key": adapter.key,
                "adapter_protocol_version": adapter.protocol_version,
            }
        return allowlist

    async def build_dataset_allowlist(self) -> dict[str, dict[str, Any]]:
        datasets = await Dataset.filter(
            deleted_at__isnull=True,
        ).prefetch_related("dataset_info")
        allowlist: dict[str, dict[str, Any]] = {}
        for ds in datasets:
            if not ds.dataset_info:
                continue
            if ds.dataset_info.server_id != self.server_id:
                continue
            info = ds.dataset_info
            allowlist[ds.name] = {
                "root_directory": info.root_directory or "",
            }
        return allowlist

    async def _resolve_whitelisted_runtime(
        self,
        algorithm_id: int,
        dataset_id: int,
        server_id: str | None = None,
    ) -> tuple[
        Algorithm,
        Dataset,
        dict[str, Any],
        dict[str, Any],
        AlgorithmAdapter,
    ]:
        algorithm = await Algorithm.filter(
            id=algorithm_id,
            deleted_at__isnull=True,
        ).prefetch_related("algorithm_info").first()
        dataset = await Dataset.filter(
            id=dataset_id,
            deleted_at__isnull=True,
        ).prefetch_related("dataset_info").first()
        if algorithm is None or not algorithm.algorithm_info:
            raise TrainingExecutorError("算法不存在或缺少运行配置")
        if dataset is None or not dataset.dataset_info:
            raise TrainingExecutorError("数据集不存在或缺少路径配置")

        algorithm_server_id = algorithm.algorithm_info.server_id
        dataset_server_id = dataset.dataset_info.server_id
        if algorithm_server_id != dataset_server_id:
            raise TrainingExecutorError("算法和数据集不属于同一 GPU 服务器，禁止跨服务器混用路径")
        expected_server_id = server_id or self.server_id
        if algorithm_server_id != expected_server_id:
            raise TrainingExecutorError("所选算法或数据集不属于当前选择的 GPU 服务器")
        if algorithm_server_id != self.server_id:
            raise TrainingExecutorError(
                "所选算法和数据集属于其他 GPU 服务器，该服务器的训练路由尚未启用"
            )

        algorithm_allowlist = await self.build_algorithm_allowlist()
        dataset_allowlist = await self.build_dataset_allowlist()
        algorithm_key = (algorithm.abbreviation or "").upper()
        adapter = algorithm_adapter_registry.get(algorithm_key)
        if adapter is None:
            raise TrainingExecutorError(
                f"算法 {algorithm_key or algorithm.name} 尚未安装训练适配器"
            )
        runtime = algorithm_allowlist.get(algorithm_key)
        dataset_runtime = dataset_allowlist.get(dataset.name)
        if not isinstance(runtime, dict):
            raise TrainingExecutorError("算法未进入训练白名单")
        if not isinstance(dataset_runtime, dict):
            raise TrainingExecutorError("数据集未进入训练白名单")

        info = algorithm.algorithm_info
        expected_env = _absolute_path(str(runtime.get("conda_env_path", "")), "Conda 环境")
        expected_source = _absolute_path(
            str(runtime.get("source_directory", "")),
            "算法源码目录",
        )
        expected_entrypoint = str(runtime.get("entrypoint", ""))
        expected_dataset = _absolute_path(
            str(dataset_runtime.get("root_directory", "")),
            "数据集目录",
        )
        if (
            posixpath.normpath(info.conda_env_path or "") != expected_env
            or posixpath.normpath(info.working_directory or "") != expected_source
            or info.train_entrypoint != expected_entrypoint
        ):
            raise TrainingExecutorError("数据库算法运行配置与管理员白名单不一致")
        dataset_info = dataset.dataset_info
        if posixpath.normpath(dataset_info.root_directory or "") != expected_dataset:
            raise TrainingExecutorError("数据库数据集路径与管理员白名单不一致")
        return algorithm, dataset, runtime, dataset_runtime, adapter

    async def _gpu_free_memory(self) -> dict[int, int]:
        connection = await self._connect()
        try:
            result = await self._run(
                connection,
                "nvidia-smi --query-gpu=index,memory.free "
                "--format=csv,noheader,nounits",
            )
        finally:
            connection.close()
            await connection.wait_closed()
        available = {}
        for line in result.stdout.splitlines():
            parts = [item.strip() for item in line.split(",")]
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                available[int(parts[0])] = int(parts[1])
        return available

    async def _allocate_gpu(
        self,
        job_id: int,
        requested_gpu: int | None,
        minimum_free_memory_mb: int,
    ) -> int:
        allowed = sorted(set(self.config["gpu_allowlist"]))
        if requested_gpu is not None and requested_gpu not in allowed:
            raise TrainingExecutorError("请求的 GPU 不在管理员白名单中")
        free_memory = await self._gpu_free_memory()
        candidates = [requested_gpu] if requested_gpu is not None else sorted(
            allowed,
            key=lambda gpu: free_memory.get(gpu, -1),
            reverse=True,
        )
        candidates = [
            gpu for gpu in candidates
            if free_memory.get(gpu, 0) >= minimum_free_memory_mb
        ]
        selected = await gpu_lease_coordinator.acquire(
            workload_type="TRAINING",
            workload_id=job_id,
            candidates=candidates,
            server_id=self.server_id,
        )
        if selected is None:
            raise NoGpuAvailableError(
                f"暂无满足 {minimum_free_memory_mb} MiB 剩余显存的可用 GPU"
            )
        return selected

    @staticmethod
    def _validate_adapter_job_parameters(
        adapter: AlgorithmAdapter,
        parameters: dict[str, Any],
        dataset_name: str,
        dataset_runtime: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            return adapter.validate_job_parameters(
                parameters,
                dataset_name,
                dataset_runtime,
            )
        except AlgorithmAdapterError as exc:
            raise TrainingExecutorError(str(exc)) from exc

    async def submit_job(
        self,
        owner: dict[str, Any],
        algorithm_id: int,
        dataset_id: int,
        parameters: dict[str, Any],
        requested_gpu: int | None = None,
        server_id: str = "primary",
        retry_of_job_id: int | None = None,
        attempt: int = 1,
    ) -> TrainingJob:
        if not self.enabled:
            raise TrainingExecutorError("训练执行器未启用或配置不完整")
        algorithm, dataset, runtime, dataset_runtime, adapter = (
            await self._resolve_whitelisted_runtime(algorithm_id, dataset_id, server_id)
        )
        del runtime
        validated = self._validate_adapter_job_parameters(
            adapter,
            parameters,
            dataset.name,
            dataset_runtime,
        )
        if requested_gpu is not None and requested_gpu not in self.config["gpu_allowlist"]:
            raise TrainingExecutorError("请求的 GPU 不在管理员白名单中")
        job_no = str(uuid.uuid4())
        owner_model = Admin if owner["role"] == "管理员" else User
        # 生产部署使用单 worker；提交锁让不同账号的并发请求也在同一个
        # 全局容量检查点串行化，避免按用户锁无法阻止的总量竞态。
        async with self._submit_lock:
            async with in_transaction() as connection:
                principal = await owner_model.filter(id=owner["user_id"]).using_db(
                    connection
                ).select_for_update().first()
                if principal is None:
                    raise TrainingExecutorError("任务所有者不存在或已被删除")
                active_query = TrainingJob.filter(
                    server_id=server_id,
                    status__in=ACTIVE_STATUSES,
                ).using_db(connection)
                total_pending = await active_query.count()
                if total_pending >= self.config["max_pending_jobs_total"]:
                    raise TrainingExecutorError("系统训练队列已满，请稍后再试")
                pending_count = await active_query.filter(
                    owner_id=owner["user_id"],
                    owner_role=owner["role"],
                ).count()
                if pending_count >= self.config["max_pending_jobs_per_user"]:
                    raise TrainingExecutorError(
                        f"每个用户最多保留 {self.config['max_pending_jobs_per_user']} 个活动或排队任务"
                    )
                job = await TrainingJob.create(
                    using_db=connection,
                    job_no=job_no,
                    owner_id=owner["user_id"],
                    owner_role=owner["role"],
                    server_id=server_id,
                    algorithm_id=algorithm.id,
                    dataset_id=dataset.id,
                    status="QUEUED",
                    config_json={
                        "server_id": algorithm.algorithm_info.server_id,
                        "parameters": validated,
                        "requested_gpu": requested_gpu,
                        "adapter": {
                            "key": adapter.key,
                            "protocol_version": adapter.protocol_version,
                        },
                    },
                    retry_of_job_id=retry_of_job_id,
                    attempt=attempt,
                    total_epochs=adapter.total_epochs(validated),
                    timeout_seconds=self.config["max_runtime_seconds"],
                )
                # 任务、首条事件和创建审计必须一起提交：任一写入失败时
                # 请求失败且任务不存在，避免用户收到失败后重试产生重复任务。
                await TrainingEvent.create(
                    using_db=connection,
                    job_id=job.id,
                    sequence=1,
                    event_type="JOB_CREATED",
                    message="训练任务已进入队列",
                    payload_json={"retry_of_job_id": retry_of_job_id, "attempt": attempt},
                )
                await TrainingAudit.create(
                    using_db=connection,
                    job_id=job.id,
                    actor_id=owner["user_id"],
                    actor_role=owner["role"],
                    action="JOB_CREATE",
                    result="SUCCESS",
                    message="创建训练任务",
                    payload_json={
                        "server_id": algorithm.algorithm_info.server_id,
                        "algorithm_id": algorithm.id,
                        "dataset_id": dataset.id,
                        "requested_gpu": requested_gpu,
                    },
                )
        return job

    async def dispatch_job(self, job_id: int) -> TrainingJob:
        job = await TrainingJob.get_or_none(id=job_id)
        if job is None:
            raise TrainingExecutorError("训练任务不存在")
        if job.status != "QUEUED":
            return job
        if job.server_id != self.server_id:
            raise TrainingExecutorError("该训练任务属于其他 GPU 服务器，当前执行器拒绝调度")
        algorithm, dataset, runtime, dataset_runtime, adapter = (
            await self._resolve_whitelisted_runtime(
                job.algorithm_id, job.dataset_id, job.server_id
            )
        )
        config = job.config_json or {}
        configured_adapter = (config.get("adapter") or {}).get("key")
        if (
            configured_adapter
            and str(configured_adapter).strip().upper() != adapter.key
        ):
            raise TrainingExecutorError("任务记录的算法适配器与当前算法不一致")
        validated = self._validate_adapter_job_parameters(
            adapter,
            config.get("parameters") or {},
            dataset.name,
            dataset_runtime,
        )
        requested_gpu = config.get("requested_gpu")
        minimum_memory = max(
            int(self.config["min_free_gpu_memory_mb"]),
            int(runtime.get("min_free_gpu_memory_mb") or 0),
        )
        try:
            gpu_index = await self._allocate_gpu(
                job.id,
                requested_gpu,
                minimum_memory,
            )
            await self._event(
                job.id,
                "GPU_ALLOCATED",
                f"已租用 GPU {gpu_index}",
                {"gpu_index": gpu_index},
            )
            await self._launch(
                job,
                algorithm,
                dataset,
                runtime,
                dataset_runtime,
                adapter,
                validated,
                gpu_index,
            )
        except NoGpuAvailableError:
            await TrainingJob.filter(id=job.id, status="QUEUED").update(
                assigned_gpu=None,
            )
            raise
        except asyncio.CancelledError:
            current = await TrainingJob.get(id=job.id)
            if current.status == "STARTING" and current.remote_control_dir:
                # 启动意图已落库后无法从取消异常判断 nohup
                # 是否已执行。保留状态与租约，由对账读取远端 PID
                # 标记或确认进程不存在后再收敛。
                await TrainingJob.filter(id=job.id, status="STARTING").update(
                    failure_code="LAUNCH_STATE_UNKNOWN",
                    failure_reason="训练任务启动被取消，正在确认远端进程状态",
                )
            else:
                updated = await TrainingJob.filter(id=job.id, status="STARTING").update(
                    status="FAILED",
                    assigned_gpu=None,
                    failure_code="LAUNCH_CANCELED",
                    failure_reason="训练任务启动被取消",
                    finished_at=_utc_now(),
                )
                if updated:
                    await gpu_lease_coordinator.release("TRAINING", job.id)
            raise
        except Exception as exc:
            current = await TrainingJob.get(id=job.id)
            if current.status == "STARTING" and current.remote_control_dir:
                await TrainingJob.filter(id=job.id, status="STARTING").update(
                    failure_code="LAUNCH_STATE_UNKNOWN",
                    failure_reason=(
                        f"远端启动结果待确认：{exc}"
                    )[:1000],
                )
            else:
                updated = await TrainingJob.filter(id=job.id, status="STARTING").update(
                    status="FAILED",
                    assigned_gpu=None,
                    failure_code="LAUNCH_FAILED",
                    failure_reason=str(exc),
                    finished_at=_utc_now(),
                )
                if updated:
                    await gpu_lease_coordinator.release("TRAINING", job.id)
                    await self._event(job.id, "LAUNCH_FAILED", str(exc))
                    await self.audit(
                        job.id,
                        "LAUNCH_FAILED",
                        message=str(exc),
                        result="FAILED",
                    )
            raise
        return await TrainingJob.get(id=job.id)

    async def create_job(
        self,
        owner: dict[str, Any],
        algorithm_id: int,
        dataset_id: int,
        parameters: dict[str, Any],
        requested_gpu: int | None = None,
        server_id: str = "primary",
    ) -> TrainingJob:
        """阶段 1 兼容入口：提交后立即尝试调度。"""
        job = await self.submit_job(
            owner,
            algorithm_id,
            dataset_id,
            parameters,
            requested_gpu,
            server_id,
        )
        return await self.dispatch_job(job.id)

    async def cancel_job(self, job_id: int) -> TrainingJob:
        job = await TrainingJob.get_or_none(id=job_id)
        if job is None:
            raise TrainingExecutorError("训练任务不存在")
        if job.status == "QUEUED":
            updated = await TrainingJob.filter(id=job.id, status="QUEUED").update(
                status="STOPPED",
                failure_code="CANCELED",
                failure_reason="任务在排队阶段被取消",
                finished_at=_utc_now(),
            )
            if updated:
                await self._event(job.id, "JOB_CANCELED", "排队任务已取消")
            return await TrainingJob.get(id=job.id)
        if job.status in {"STARTING", "RUNNING", "STOPPING"}:
            return await self.stop_job(job.id)
        return job

    async def retry_job(
        self,
        job_id: int,
        owner: dict[str, Any],
    ) -> TrainingJob:
        source = await TrainingJob.get_or_none(id=job_id)
        if source is None:
            raise TrainingExecutorError("训练任务不存在")
        if source.status not in TERMINAL_STATUSES:
            raise TrainingExecutorError("只有已结束的任务可以重试")
        config = source.config_json or {}
        return await self.submit_job(
            owner=owner,
            algorithm_id=source.algorithm_id,
            dataset_id=source.dataset_id,
            parameters=config.get("parameters") or {},
            requested_gpu=config.get("requested_gpu"),
            server_id=source.server_id,
            retry_of_job_id=source.id,
            attempt=source.attempt + 1,
        )

    async def _launch(
        self,
        job: TrainingJob,
        algorithm: Algorithm,
        dataset: Dataset,
        runtime: dict[str, Any],
        dataset_runtime: dict[str, Any],
        adapter: AlgorithmAdapter,
        parameters: dict[str, Any],
        gpu_index: int,
    ) -> None:
        control_root = _absolute_path(self.config["control_root"], "控制目录")
        output_root = _absolute_path(self.config["output_root"], "输出目录")
        isolated_output_root = _isolated_output_root(
            output_root,
            algorithm_id=algorithm.id,
            algorithm_name=algorithm.abbreviation or algorithm.name,
            dataset_id=dataset.id,
            dataset_name=dataset.name,
        )
        runner_path = _absolute_path(
            adapter.runner_path(self.config),
            f"{adapter.key} 训练适配器",
        )
        control_dir = posixpath.join(control_root, job.job_no)
        config_path = posixpath.join(control_dir, "config.json")
        bootstrap_log = posixpath.join(control_dir, "bootstrap.log")
        launch_pid_path = posixpath.join(control_dir, "launch.pid")
        remote_run_dir = posixpath.join(isolated_output_root, job.job_no)
        try:
            remote_config = adapter.build_remote_config(
                runtime=runtime,
                dataset_name=dataset.name,
                dataset_runtime=dataset_runtime,
                parameters=parameters,
                gpu_index=gpu_index,
                output_root=isolated_output_root,
            )
        except AlgorithmAdapterError as exc:
            raise TrainingExecutorError(str(exc)) from exc
        python_path = posixpath.join(runtime["conda_env_path"], "bin/python")

        snapshot = {
            "executor_protocol": "adapter-v1",
            "server_id": algorithm.algorithm_info.server_id,
            "ssh_account": self.config["ssh_user"],
            "algorithm": adapter.key,
            "algorithm_id": algorithm.id,
            "adapter_key": adapter.key,
            "adapter_protocol_version": adapter.protocol_version,
            "runner_path": runner_path,
            "conda_env_path": runtime["conda_env_path"],
            "source_directory": runtime["source_directory"],
            "entrypoint": runtime["entrypoint"],
            "dataset": dataset.name,
            "dataset_id": dataset.id,
            "dataset_root": dataset_runtime["root_directory"],
            "isolated_output_root": isolated_output_root,
            "gpu_index": gpu_index,
            "launcher": "nohup+setsid",
        }

        connection = await self._connect()
        try:
            sftp = await connection.start_sftp_client()
            await sftp.makedirs(control_dir, exist_ok=True)
            async with sftp.open(config_path, "w") as config_file:
                await config_file.write(
                    json.dumps(remote_config, ensure_ascii=False, indent=2) + "\n"
                )
            # 先持久化可对账的远端坐标，再产生远端副作用。
            # 如果服务在 nohup 返回前崩溃，新执行器仍能找到
            # launch.pid 并接管该进程，不会误放 GPU 租约。
            intent_updated = await TrainingJob.filter(
                id=job.id,
                status="STARTING",
            ).update(
                remote_control_dir=control_dir,
                remote_run_dir=remote_run_dir,
                runtime_snapshot_json=snapshot,
                last_reconciled_at=_utc_now(),
            )
            if intent_updated != 1:
                raise TrainingExecutorError("训练任务启动前状态已变化")
            argv = [
                python_path,
                runner_path,
                "--config",
                config_path,
                "--run",
                "--run-id",
                job.job_no,
            ]
            quoted = " ".join(shlex.quote(item) for item in argv)
            launch_pid_tmp = f"{launch_pid_path}.tmp"
            command = (
                f"/usr/bin/nohup /usr/bin/setsid /usr/bin/env "
                f"ANOMALY_JOB_ID={shlex.quote(job.job_no)} {quoted} "
                f"> {shlex.quote(bootstrap_log)} 2>&1 < /dev/null "
                f"& launcher=$!; printf '%s\\n' \"$launcher\" > "
                f"{shlex.quote(launch_pid_tmp)}; /bin/mv -f "
                f"{shlex.quote(launch_pid_tmp)} {shlex.quote(launch_pid_path)}; "
                "printf '%s' \"$launcher\""
            )
            result = await self._run(connection, command)
            launcher_pid = int(result.stdout.strip())
        finally:
            connection.close()
            await connection.wait_closed()

        updated = await TrainingJob.filter(id=job.id, status="STARTING").update(
            status="RUNNING",
            launcher_pid=launcher_pid,
            remote_control_dir=control_dir,
            remote_run_dir=remote_run_dir,
            runtime_snapshot_json=snapshot,
            started_at=_utc_now(),
            finished_at=None,
            failure_reason=None,
            exit_code=None,
            last_reconciled_at=_utc_now(),
        )
        if updated != 1:
            # 取消或监控收敛可能与远端启动并发发生。保存 PID 供停止/对账
            # 使用，并立即发出终止信号，绝不能把终态覆盖回 RUNNING。
            await TrainingJob.filter(id=job.id, status="STOPPING").update(
                launcher_pid=launcher_pid,
                remote_control_dir=control_dir,
                remote_run_dir=remote_run_dir,
                runtime_snapshot_json=snapshot,
            )
            try:
                await self._terminate_launcher(launcher_pid, job.job_no)
            except Exception:
                logger.exception("回收状态已变化的训练启动进程失败: %s", job.job_no)
            raise TrainingExecutorError("训练任务启动期间状态已变化，远程进程已请求停止")
        await self._event(
            job.id,
            "PROCESS_STARTED",
            f"远程训练进程已启动，PID {launcher_pid}",
            {"launcher_pid": launcher_pid, "remote_run_dir": remote_run_dir},
        )
        await self.audit(
            job.id,
            "PROCESS_START",
            message=f"远程训练进程已启动，PID {launcher_pid}",
            payload={"gpu_index": gpu_index, "launcher_pid": launcher_pid},
        )

    async def _read_text(self, sftp, path: str) -> str | None:
        try:
            async with sftp.open(path, "r") as remote_file:
                return await remote_file.read()
        except (FileNotFoundError, asyncssh.SFTPNoSuchFile):
            return None

    async def _adapter_for_job(self, job: TrainingJob) -> AlgorithmAdapter:
        """优先使用任务快照，兼容适配器重构前创建的历史 PBAS 任务。"""
        config = job.config_json or {}
        snapshot = job.runtime_snapshot_json or {}
        key = (
            snapshot.get("adapter_key")
            or snapshot.get("algorithm")
            or (config.get("adapter") or {}).get("key")
        )
        if not key:
            algorithm = await Algorithm.get_or_none(id=job.algorithm_id)
            key = algorithm.abbreviation if algorithm else ""
        adapter = algorithm_adapter_registry.get(str(key))
        if adapter is None:
            raise TrainingExecutorError(f"任务对应的算法适配器不可用: {key or '<empty>'}")
        return adapter

    async def _upsert_metrics(
        self,
        job_id: int,
        values: dict[tuple[str, int | None], float],
    ) -> None:
        """按 (指标名, epoch) 批量 upsert，替代逐条查询的 N+1 写入。"""
        if not values:
            return
        keyed_values = {
            self._metric_key(name, epoch, None): (name, epoch, value)
            for (name, epoch), value in values.items()
        }
        existing = await TrainingMetric.filter(
            job_id=job_id,
            metric_key__in=set(keyed_values),
        )
        updates = []
        matched: set[str] = set()
        for metric in existing:
            key = metric.metric_key
            if key in keyed_values and key not in matched:
                matched.add(key)
                desired_value = keyed_values[key][2]
                if metric.metric_value != desired_value:
                    metric.metric_value = desired_value
                    updates.append(metric)
        if updates:
            await TrainingMetric.bulk_update(updates, fields=["metric_value"])
        creations = [
            TrainingMetric(
                job_id=job_id,
                metric_name=name,
                metric_value=value,
                epoch=epoch,
                metric_key=key,
            )
            for key, (name, epoch, value) in keyed_values.items()
            if key not in matched
        ]
        if creations:
            # 多个 worker 可能同时看不到同一指标；数据库唯一键负责裁决。
            await TrainingMetric.bulk_create(creations, ignore_conflicts=True)

    @staticmethod
    def _metric_key(
        metric_name: str,
        epoch: int | None,
        step: int | None,
    ) -> str:
        identity = (
            f"{len(metric_name)}:{metric_name}:"
            f"{epoch if epoch is not None else 'null'}:"
            f"{step if step is not None else 'null'}"
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    async def _persist_parsed_log_lines(
        self,
        job: TrainingJob,
        parsed_lines: list[ParsedTrainingLine],
        remote_offset: int,
    ) -> None:
        latest = await TrainingLog.filter(job_id=job.id).order_by("-sequence").first()
        sequence = latest.sequence if latest else 0
        pending_logs = []
        pending_metrics: dict[tuple[str, int | None], float] = {}
        latest_live_progress = None
        has_final_metrics = False
        progress_updates: dict[str, Any] = {
            "progress_percent": float(job.progress_percent or 0),
            "current_epoch": int(job.current_epoch or 0),
        }

        for parsed in parsed_lines:
            if parsed.progress_percent is not None:
                progress_updates["progress_percent"] = min(
                    100.0,
                    max(
                        float(progress_updates["progress_percent"]),
                        parsed.progress_percent,
                    ),
                )
            if parsed.current_epoch is not None:
                progress_updates["current_epoch"] = max(
                    int(progress_updates["current_epoch"]),
                    parsed.current_epoch,
                )
            if parsed.total_epochs is not None:
                progress_updates["total_epochs"] = parsed.total_epochs
            for name, value, epoch in parsed.metrics:
                # 同键后者覆盖，与旧逐条 upsert 的最终值语义一致。
                pending_metrics[(name, epoch)] = value
                if "/" not in name:
                    has_final_metrics = True

            if parsed.persist:
                sequence += 1
                pending_logs.append(TrainingLog(
                    job_id=job.id,
                    sequence=sequence,
                    stream=parsed.stream,
                    content=parsed.content,
                    remote_offset=remote_offset,
                ))
            elif parsed.stream == "PROGRESS" and parsed.content.startswith("epoch:"):
                latest_live_progress = parsed

        await self._upsert_metrics(job.id, pending_metrics)

        if latest_live_progress is not None and not has_final_metrics:
            sequence += 1
            pending_logs.append(TrainingLog(
                job_id=job.id,
                sequence=sequence,
                stream="PROGRESS",
                content=latest_live_progress.content,
                remote_offset=remote_offset,
            ))
        if pending_logs:
            await TrainingLog.bulk_create(pending_logs)

        await TrainingJob.filter(id=job.id).update(
            log_offset=remote_offset,
            **progress_updates,
        )

    async def _sync_remote_log_with_sftp(
        self,
        job: TrainingJob,
        sftp,
        adapter: AlgorithmAdapter,
    ) -> None:
        if not job.remote_run_dir:
            return
        raw_log_path = posixpath.join(job.remote_run_dir, "raw.log")
        offset = int(job.log_offset or 0)
        parsed_lines: list[ParsedTrainingLine] = []
        max_chunks = 8
        for _ in range(max_chunks):
            try:
                async with sftp.open(raw_log_path, "rb") as remote_file:
                    await remote_file.seek(offset)
                    raw = await remote_file.read(512 * 1024)
            except (FileNotFoundError, asyncssh.SFTPNoSuchFile):
                return
            if not raw:
                break
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            last_delimiter = max(raw.rfind(b"\n"), raw.rfind(b"\r"))
            if last_delimiter < 0:
                break
            consumed = raw[:last_delimiter + 1]
            next_offset = offset + len(consumed)
            for fragment in re.split(rb"[\r\n]+", consumed):
                if not fragment:
                    continue
                parsed = adapter.parse_log_line(
                    fragment.decode("utf-8", errors="replace")
                )
                if parsed is not None:
                    parsed_lines.append(parsed)
            offset = next_offset
            if len(raw) < 512 * 1024:
                break
        if offset > int(job.log_offset or 0):
            await self._persist_parsed_log_lines(job, parsed_lines, offset)

    async def sync_job_output(self, job: TrainingJob) -> TrainingJob:
        """按持久化字节游标增量同步远程日志、进度和过程指标。"""
        if not job.remote_run_dir:
            return job
        lock = self._log_sync_locks.setdefault(job.id, asyncio.Lock())
        async with lock:
            job = await TrainingJob.get(id=job.id)
            adapter = await self._adapter_for_job(job)
            connection = await self._connect()
            try:
                sftp = await connection.start_sftp_client()
                await self._sync_remote_log_with_sftp(job, sftp, adapter)
            finally:
                connection.close()
                await connection.wait_closed()
            return await TrainingJob.get(id=job.id)

    async def _collect_terminal_data(
        self,
        job: TrainingJob,
        sftp,
        manifest: dict[str, Any],
    ) -> None:
        adapter = await self._adapter_for_job(job)
        text_artifacts: dict[str, str] = {}
        for relative in adapter.metric_artifact_paths():
            path = PurePosixPath(relative)
            if path.is_absolute() or ".." in path.parts:
                raise TrainingExecutorError("适配器声明了不安全的指标产物路径")
            value = await self._read_text(
                sftp,
                posixpath.join(job.remote_run_dir, relative),
            )
            if value is not None:
                text_artifacts[relative] = value
        final_metrics = adapter.extract_final_metrics(text_artifacts)
        if final_metrics:
            await self._upsert_metrics(
                job.id,
                {
                    (name, epoch): value
                    for name, value, epoch in final_metrics
                },
            )

        artifact_items = {
            str(item.get("path", "")): {
                "path": str(item.get("path", "")),
                "size_bytes": int(item.get("size_bytes") or 0),
            }
            for item in manifest.get("artifacts", [])
            if item.get("path")
        }
        for relative in ("raw.log", "config.json", "command.json", "manifest.json"):
            remote_path = posixpath.join(job.remote_run_dir, relative)
            try:
                attrs = await sftp.stat(remote_path)
            except (FileNotFoundError, asyncssh.SFTPNoSuchFile):
                continue
            if stat.S_ISREG(attrs.permissions):
                artifact_items[relative] = {
                    "path": relative,
                    "size_bytes": int(attrs.size or 0),
                }

        await TrainingArtifact.filter(job_id=job.id).delete()
        for item in artifact_items.values():
            relative = str(item.get("path", ""))
            if (
                not relative
                or PurePosixPath(relative).is_absolute()
                or ".." in PurePosixPath(relative).parts
            ):
                continue
            artifact_type, artifact_role, downloadable = (
                adapter.describe_artifact(relative)
            )
            await TrainingArtifact.create(
                job_id=job.id,
                artifact_type=artifact_type,
                artifact_role=artifact_role,
                name=posixpath.basename(relative),
                remote_path=posixpath.join(job.remote_run_dir, relative),
                size_bytes=int(item.get("size_bytes") or 0),
                downloadable=downloadable,
            )

    async def ensure_artifact_catalog(self, job: TrainingJob) -> None:
        if (
            job.cleanup_status != "RETAINED"
            or not job.remote_run_dir
            or await TrainingArtifact.filter(
                job_id=job.id,
                artifact_role="TRAIN_LOG",
            ).exists()
        ):
            return
        connection = await self._connect()
        try:
            sftp = await connection.start_sftp_client()
            manifest_text = await self._read_text(
                sftp,
                posixpath.join(job.remote_run_dir, "manifest.json"),
            )
            if manifest_text:
                manifest = _load_json_object(manifest_text)
                if manifest is None:
                    raise TrainingExecutorError(
                        "远程 manifest.json 已损坏或内容不是 JSON 对象"
                    )
                await self._collect_terminal_data(
                    job,
                    sftp,
                    manifest,
                )
        finally:
            connection.close()
            await connection.wait_closed()

    async def _recent_log_text(self, job_id: int) -> str:
        logs = await TrainingLog.filter(job_id=job_id).order_by("-id").limit(300)
        return "\n".join(item.content for item in reversed(logs))

    async def _database_runtime_seconds(self, job_id: int) -> float:
        database = connections.get("default")
        rows = await database.execute_query_dict(
            # Tortoise use_tz=True 将 DATETIME 按 UTC 写入 MySQL；必须使用
            # UTC_TIMESTAMP 比较，不能混用数据库服务器的 Asia/Shanghai NOW。
            "SELECT TIMESTAMPDIFF(SECOND, started_at, UTC_TIMESTAMP(6)) AS age "
            "FROM training_jobs WHERE id=%s AND started_at IS NOT NULL",
            [job_id],
        )
        return float(rows[0]["age"] or 0) if rows else 0

    async def artifact_size(
        self,
        job: TrainingJob,
        artifact: TrainingArtifact,
    ) -> int:
        if (
            job.cleanup_status != "RETAINED"
            or not artifact.downloadable
            or not job.remote_run_dir
            or not safe_artifact_path(job.remote_run_dir, artifact.remote_path)
        ):
            raise TrainingExecutorError("产物不可下载或路径不安全")
        connection = await self._connect()
        try:
            sftp = await connection.start_sftp_client()
            attrs = await sftp.stat(artifact.remote_path)
            if not stat.S_ISREG(attrs.permissions):
                raise TrainingExecutorError("产物不是普通文件")
            return int(attrs.size or 0)
        except (FileNotFoundError, asyncssh.SFTPNoSuchFile) as exc:
            raise TrainingExecutorError("远程产物已不存在") from exc
        finally:
            connection.close()
            await connection.wait_closed()

    async def stream_artifact(self, artifact: TrainingArtifact):
        connection = await self._connect()
        try:
            sftp = await connection.start_sftp_client()
            async with sftp.open(artifact.remote_path, "rb") as remote_file:
                while True:
                    chunk = await remote_file.read(1024 * 1024)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    yield chunk
        finally:
            connection.close()
            await connection.wait_closed()

    async def cleanup_job_artifacts(
        self,
        job: TrainingJob,
        actor: dict[str, Any] | None,
    ) -> TrainingJob:
        if job.status not in TERMINAL_STATUSES:
            raise TrainingExecutorError("只能清理已结束任务")
        if await InferenceJob.filter(
            training_job_id=job.id,
            status__in={"QUEUED", "STARTING", "RUNNING", "STOPPING"},
        ).exists():
            raise TrainingExecutorError("该训练任务仍有活动推理任务，暂不能清理产物")
        if job.cleanup_status == "CLEANED":
            return job
        output_root = _absolute_path(self.config["output_root"], "输出目录")
        algorithm = await Algorithm.get_or_none(id=job.algorithm_id)
        dataset = await Dataset.get_or_none(id=job.dataset_id)
        allowed_runs = {posixpath.join(output_root, job.job_no)}
        if algorithm is not None and dataset is not None:
            allowed_runs.add(
                posixpath.join(
                    _isolated_output_root(
                        output_root,
                        algorithm_id=algorithm.id,
                        algorithm_name=algorithm.abbreviation or algorithm.name,
                        dataset_id=dataset.id,
                        dataset_name=dataset.name,
                    ),
                    job.job_no,
                )
            )
        actual_run = posixpath.normpath(job.remote_run_dir or "")
        expected_run = next(
            (
                candidate
                for candidate in allowed_runs
                if posixpath.normpath(candidate) == actual_run
            ),
            None,
        )
        expected_control = posixpath.join(
            _absolute_path(self.config["control_root"], "控制目录"),
            job.job_no,
        )
        if (
            expected_run is None
            or posixpath.normpath(job.remote_control_dir or "") != expected_control
        ):
            raise TrainingExecutorError("任务目录不符合受控清理边界")
        if job.cleanup_status == "RETAINED":
            updated = await TrainingJob.filter(
                id=job.id,
                cleanup_status="RETAINED",
            ).update(cleanup_status="CLEANING", cleaned_at=None)
            if updated != 1:
                job = await TrainingJob.get(id=job.id)
                if job.cleanup_status == "CLEANED":
                    return job
                if job.cleanup_status != "CLEANING":
                    raise TrainingExecutorError("训练产物清理状态已变化")
        elif job.cleanup_status != "CLEANING":
            raise TrainingExecutorError("训练产物清理状态无效")
        connection = await self._connect()
        try:
            command = (
                f"/bin/rm -rf -- {shlex.quote(expected_run)} "
                f"{shlex.quote(expected_control)}"
            )
            await self._run(connection, command)
        finally:
            connection.close()
            await connection.wait_closed()
        async with in_transaction() as connection:
            await TrainingArtifact.filter(job_id=job.id).using_db(connection).update(
                downloadable=False
            )
            finalized = await TrainingJob.filter(
                id=job.id,
                cleanup_status="CLEANING",
            ).using_db(connection).update(
                cleanup_status="CLEANED",
                cleaned_at=_utc_now(),
            )
            if finalized != 1:
                current = await TrainingJob.get(id=job.id).using_db(connection)
                if current.cleanup_status != "CLEANED":
                    raise TrainingExecutorError("训练产物清理终态写入失败")
                return current
        await self._event(job.id, "ARTIFACTS_CLEANED", "远程训练目录已清理")
        await self.audit(
            job.id,
            "ARTIFACT_CLEANUP",
            actor,
            "管理员清理远程训练目录",
        )
        return await TrainingJob.get(id=job.id)

    async def recover_pending_cleanups(self) -> None:
        """继续数据库已提交、远程删除或终态提交尚未完成的清理。"""
        jobs = await TrainingJob.filter(
            server_id=self.server_id,
            status__in=TERMINAL_STATUSES,
            cleanup_status="CLEANING",
        ).order_by("id")
        for job in jobs:
            try:
                await self.cleanup_job_artifacts(job, None)
            except Exception:
                # 保留 CLEANING，下一轮继续执行幂等 rm；在最终提交前下载
                # 和新推理均保持关闭，避免暴露半清理状态。
                logger.exception("恢复训练产物清理失败: %s", job.job_no)

    async def archive_job(
        self,
        job: TrainingJob,
        actor: dict[str, Any],
    ) -> TrainingJob:
        if job.status not in TERMINAL_STATUSES:
            raise TrainingExecutorError("只能归档已结束任务")
        if job.archived_at is not None:
            return job
        archived_at = _utc_now()
        await TrainingJob.filter(id=job.id, archived_at__isnull=True).update(
            archived_at=archived_at,
            archived_by=actor["user_id"],
        )
        await self.audit(
            job.id,
            "JOB_ARCHIVE",
            actor,
            "管理员归档训练任务",
        )
        return await TrainingJob.get(id=job.id)

    async def restore_archived_job(
        self,
        job: TrainingJob,
        actor: dict[str, Any],
    ) -> TrainingJob:
        if job.archived_at is None:
            return job
        await self.audit(
            job.id,
            "JOB_RESTORE",
            actor,
            "管理员恢复已归档训练任务",
        )
        await TrainingJob.filter(id=job.id).update(
            archived_at=None,
            archived_by=None,
        )
        return await TrainingJob.get(id=job.id)

    async def _remote_deletion_state(
        self,
        job: TrainingJob,
    ) -> tuple[bool, bool]:
        """确认远程目录和包含任务 UUID 的进程均已释放。"""
        connection = await self._connect()
        try:
            sftp = await connection.start_sftp_client()
            remote_paths_exist = False
            for path in (job.remote_run_dir, job.remote_control_dir):
                if not path:
                    continue
                try:
                    await sftp.stat(path)
                    remote_paths_exist = True
                except (FileNotFoundError, asyncssh.SFTPNoSuchFile):
                    pass
            result = await self._run(
                connection,
                "/bin/ps -eo pid=,pgid=,user=,args=",
            )
            remote_process_exists = any(
                job.job_no in line
                for line in result.stdout.splitlines()
            )
            return remote_paths_exist, remote_process_exists
        finally:
            connection.close()
            await connection.wait_closed()

    async def hard_delete_job(
        self,
        job: TrainingJob,
        actor: dict[str, Any],
        confirmation: str,
        reason: str,
    ) -> None:
        if confirmation != job.job_no:
            raise TrainingExecutorError("确认任务编号不匹配")
        reason = reason.strip()
        if len(reason) < 3:
            raise TrainingExecutorError("请填写至少 3 个字符的删除原因")

        has_retry_children = await TrainingJob.filter(
            retry_of_job_id=job.id,
        ).exists()
        if await InferenceJob.filter(training_job_id=job.id).exists():
            raise TrainingExecutorError("仍有推理任务引用当前训练任务")
        database_blockers = hard_delete_blockers(
            status=job.status,
            archived=job.archived_at is not None,
            cleanup_status=job.cleanup_status,
            has_retry_children=has_retry_children,
            remote_paths_exist=False,
            remote_process_exists=False,
        )
        if database_blockers:
            raise TrainingExecutorError("；".join(database_blockers))

        remote_paths_exist, remote_process_exists = (
            await self._remote_deletion_state(job)
        )
        remote_blockers = hard_delete_blockers(
            status=job.status,
            archived=True,
            cleanup_status=job.cleanup_status,
            has_retry_children=False,
            remote_paths_exist=remote_paths_exist,
            remote_process_exists=remote_process_exists,
        )
        if remote_blockers:
            raise TrainingExecutorError("；".join(remote_blockers))

        async with in_transaction() as connection:
            locked = await TrainingJob.filter(id=job.id).using_db(
                connection
            ).select_for_update().first()
            if locked is None:
                raise TrainingExecutorError("训练任务已不存在")
            if await TrainingJob.filter(
                retry_of_job_id=job.id,
            ).using_db(connection).exists():
                raise TrainingExecutorError("仍有重试任务引用当前任务")
            if await InferenceJob.filter(
                training_job_id=job.id,
            ).using_db(connection).exists():
                raise TrainingExecutorError("仍有推理任务引用当前训练任务")
            locked_blockers = hard_delete_blockers(
                status=locked.status,
                archived=locked.archived_at is not None,
                cleanup_status=locked.cleanup_status,
                has_retry_children=False,
                remote_paths_exist=False,
                remote_process_exists=False,
            )
            if locked_blockers:
                raise TrainingExecutorError("；".join(locked_blockers))
            await TrainingAudit.create(
                job_id=locked.id,
                actor_id=actor["user_id"],
                actor_role=actor["role"],
                action="JOB_HARD_DELETE",
                result="SUCCESS",
                message=f"管理员彻底删除训练任务：{reason}",
                using_db=connection,
            )
            audits = await TrainingAudit.filter(
                job_id=locked.id,
            ).using_db(connection).order_by("id")
            snapshot = {
                "job": {
                    "id": locked.id,
                    "job_no": locked.job_no,
                    "owner_id": locked.owner_id,
                    "owner_role": locked.owner_role,
                    "server_id": locked.server_id,
                    "algorithm_id": locked.algorithm_id,
                    "dataset_id": locked.dataset_id,
                    "status": locked.status,
                    "failure_code": locked.failure_code,
                    "cleanup_status": locked.cleanup_status,
                    "submitted_at": (
                        locked.submitted_at.isoformat()
                        if locked.submitted_at else None
                    ),
                    "finished_at": (
                        locked.finished_at.isoformat()
                        if locked.finished_at else None
                    ),
                    "archived_at": (
                        locked.archived_at.isoformat()
                        if locked.archived_at else None
                    ),
                },
                "audits": [
                    {
                        "actor_id": audit.actor_id,
                        "actor_role": audit.actor_role,
                        "action": audit.action,
                        "result": audit.result,
                        "message": audit.message,
                        "payload": audit.payload_json,
                        "created_at": (
                            audit.created_at.isoformat()
                            if audit.created_at else None
                        ),
                    }
                    for audit in audits
                ],
            }
            await TrainingJobDeletion.create(
                original_job_id=locked.id,
                job_no=locked.job_no,
                owner_id=locked.owner_id,
                owner_role=locked.owner_role,
                server_id=locked.server_id,
                algorithm_id=locked.algorithm_id,
                dataset_id=locked.dataset_id,
                terminal_status=locked.status,
                actor_id=actor["user_id"],
                actor_role=actor["role"],
                reason=reason,
                snapshot_json=snapshot,
                using_db=connection,
            )
            await locked.delete(using_db=connection)
        self._release_job_locks(job.id)

    async def reconcile_job(
        self,
        job: TrainingJob,
        connection=None,
    ) -> TrainingJob:
        if job.status in TERMINAL_STATUSES or job.status == "QUEUED":
            return job
        async with self._reconcile_lock:
            job = await TrainingJob.get(id=job.id)
            if job.status in TERMINAL_STATUSES or job.status == "QUEUED":
                return job
            if job.status == "STOPPING" and job.stop_requested_at is None:
                # 兼容迁移前已处于 STOPPING 的任务：从首次看到它开始计算宽限期，
                # 避免升级部署后立刻向仍在正常收尾的进程发送 SIGKILL。
                await TrainingJob.filter(
                    id=job.id,
                    status="STOPPING",
                    stop_requested_at=None,
                ).update(stop_requested_at=_utc_now())
                job = await TrainingJob.get(id=job.id)
            if (
                job.status == "STOPPING"
                and not job.launcher_pid
                and job.remote_control_dir
            ):
                # stop_job 可能发生在远端 nohup 已提交、launcher PID 尚未返回的
                # 窗口。此时“数据库没有 PID”不等于“远端没有进程”。先复用启动
                # 标记恢复逻辑；在启动确认窗口结束前始终保留任务状态和 GPU 租约。
                owns_launch_connection = connection is None
                if owns_launch_connection:
                    connection = await self._connect()
                try:
                    launcher_pid, confirmed_absent = (
                        await self._resolve_starting_launcher(
                            connection,
                            job.job_no,
                            job.remote_control_dir,
                        )
                    )
                    if launcher_pid is not None:
                        updated = await TrainingJob.filter(
                            id=job.id,
                            status="STOPPING",
                            launcher_pid__isnull=True,
                        ).update(launcher_pid=launcher_pid)
                        job = await TrainingJob.get(id=job.id)
                        if updated:
                            # 最初的停止请求可能早于 launch.pid 出现，因此必须在
                            # 恢复 PID 后补发 TERM，而不是等待宽限期后直接 KILL。
                            await self._signal_remote_processes(
                                connection,
                                job,
                                {},
                                "TERM",
                            )
                            await self._event(
                                job.id,
                                "STOP_LAUNCHER_RECOVERED",
                                f"停止期间恢复远程启动进程 PID {launcher_pid}",
                            )
                    else:
                        startup_grace = max(
                            60.0,
                            float(self.config["command_timeout"]) * 3,
                        )
                        if (
                            not confirmed_absent
                            or _age_seconds(job.started_at or job.created_at)
                            <= startup_grace
                        ):
                            return job
                finally:
                    if owns_launch_connection:
                        connection.close()
                        await connection.wait_closed()
                        connection = None
            if job.status == "STARTING" and not job.launcher_pid:
                age = _age_seconds(job.started_at or job.submitted_at or job.created_at)
                startup_grace = max(60.0, self.config["command_timeout"] * 3)
                if age <= startup_grace:
                    return job
                if job.remote_control_dir:
                    owns_connection = connection is None
                    if owns_connection:
                        connection = await self._connect()
                    try:
                        launcher_pid, confirmed_absent = (
                            await self._resolve_starting_launcher(
                                connection,
                                job.job_no,
                                job.remote_control_dir,
                            )
                        )
                    finally:
                        if owns_connection:
                            connection.close()
                            await connection.wait_closed()
                    if launcher_pid is not None:
                        updated = await TrainingJob.filter(
                            id=job.id,
                            status="STARTING",
                            launcher_pid__isnull=True,
                        ).update(
                            status="RUNNING",
                            launcher_pid=launcher_pid,
                            failure_code=None,
                            failure_reason=None,
                            last_reconciled_at=_utc_now(),
                        )
                        if updated:
                            await self._event(
                                job.id,
                                "PROCESS_RECOVERED",
                                f"已从远端启动标记恢复进程 PID {launcher_pid}",
                            )
                        return await TrainingJob.get(id=job.id)
                    if not confirmed_absent:
                        return job
                updated = await TrainingJob.filter(id=job.id, status="STARTING").update(
                    status="LOST",
                    assigned_gpu=None,
                    failure_code="EXECUTOR_LOST",
                    failure_reason="远程启动超时且未记录 launcher PID",
                    finished_at=_utc_now(),
                    last_reconciled_at=_utc_now(),
                )
                if updated != 1:
                    return await TrainingJob.get(id=job.id)
                await gpu_lease_coordinator.release("TRAINING", job.id)
                await self._event(job.id, "PROCESS_LOST", "远程训练启动超时")
                await self.audit(
                    job.id,
                    "PROCESS_LOST",
                    message="远程启动超时且未记录 launcher PID",
                    result="FAILED",
                )
                self._release_job_locks(job.id)
                return await TrainingJob.get(id=job.id)
            if (
                job.status == "RUNNING"
                and job.timeout_seconds
                and await self._database_runtime_seconds(job.id) > job.timeout_seconds
            ):
                await self.stop_job(
                    job.id,
                    failure_code="TIMEOUT",
                    failure_reason="训练超过管理员设置的最长运行时间，已自动停止",
                )
                await self.audit(
                    job.id,
                    "TIMEOUT",
                    message="训练运行超时，执行器已请求停止",
                    payload={"timeout_seconds": job.timeout_seconds},
                    result="FAILED",
                )
                return await TrainingJob.get(id=job.id)
            owns_connection = connection is None
            if owns_connection:
                connection = await self._connect()
            try:
                sftp = await connection.start_sftp_client()
                log_lock = self._log_sync_locks.setdefault(job.id, asyncio.Lock())
                async with log_lock:
                    job = await TrainingJob.get(id=job.id)
                    adapter = await self._adapter_for_job(job)
                    await self._sync_remote_log_with_sftp(job, sftp, adapter)
                job = await TrainingJob.get(id=job.id)
                manifest = _load_json_object(await self._read_text(
                    sftp,
                    posixpath.join(job.remote_run_dir or "", "manifest.json"),
                ))
                runtime = _load_json_object(await self._read_text(
                    sftp,
                    posixpath.join(job.remote_run_dir or "", "runtime.json"),
                )) or {}
                runtime_updates = {
                    key: int(runtime[key])
                    for key in ("worker_pid", "process_pid", "process_pgid")
                    if runtime.get(key) is not None
                }
                if manifest:
                    remote_status = manifest.get("status")
                    if remote_status in {"SUCCEEDED", "FAILED"}:
                        status = (
                            "STOPPED"
                            if job.status == "STOPPING"
                            else remote_status
                        )
                        await self._collect_terminal_data(job, sftp, manifest)
                        failure_code = job.failure_code
                        failure_reason = job.failure_reason
                        if status == "SUCCEEDED":
                            failure_code = None
                            failure_reason = None
                        elif status == "FAILED":
                            failure_code, failure_reason = classify_failure(
                                manifest.get("exit_code"),
                                await self._recent_log_text(job.id),
                                job.failure_code,
                            )
                            if failure_code is None:
                                failure_code = "UNKNOWN_FAILURE"
                                failure_reason = "训练失败，但日志中没有匹配到已知错误类型"
                        updated = await TrainingJob.filter(
                            id=job.id,
                            status=job.status,
                        ).update(
                            status=status,
                            assigned_gpu=None,
                            exit_code=manifest.get("exit_code"),
                            failure_code=failure_code,
                            failure_reason=failure_reason,
                            reconcile_failures=0,
                            progress_percent=(
                                100 if status == "SUCCEEDED" else job.progress_percent
                            ),
                            finished_at=_utc_now(),
                            last_reconciled_at=_utc_now(),
                            **runtime_updates,
                        )
                        if updated != 1:
                            # 用户停止或其他收敛器可能已经推进了状态。过期的
                            # 远程观察结果无权覆盖新状态，也不能释放其 GPU 租约。
                            return await TrainingJob.get(id=job.id)
                        await gpu_lease_coordinator.release("TRAINING", job.id)
                        await self._event(
                            job.id,
                            "PROCESS_FINISHED",
                            f"远程训练结束：{status}",
                            {"exit_code": manifest.get("exit_code")},
                        )
                        await self.audit(
                            job.id,
                            "PROCESS_FINISH",
                            message=f"远程训练结束：{status}",
                            payload={
                                "exit_code": manifest.get("exit_code"),
                                "failure_code": failure_code,
                            },
                            result="SUCCESS" if status == "SUCCEEDED" else "FAILED",
                        )
                        self._release_job_locks(job.id)
                        return await TrainingJob.get(id=job.id)

                if self._force_kill_due(job):
                    await self._signal_remote_processes(
                        connection,
                        job,
                        runtime,
                        "KILL",
                    )
                    force_kill_sent_at = _utc_now()
                    await TrainingJob.filter(id=job.id, status="STOPPING").update(
                        force_kill_sent_at=force_kill_sent_at,
                        last_reconciled_at=force_kill_sent_at,
                    )
                    await self._event(
                        job.id,
                        "STOP_FORCE_KILL_SENT",
                        "停止宽限期已过，已向远程训练进程发送 SIGKILL",
                    )
                    await self.audit(
                        job.id,
                        "STOP_FORCE_KILL",
                        message="停止宽限期已过，已向远程训练进程发送 SIGKILL",
                        result="WARNING",
                    )

                alive = await self._remote_process_alive(connection, job, runtime)
                if not alive and (
                    not manifest or manifest.get("status") not in {"SUCCEEDED", "FAILED"}
                ):
                    # runner 可能在第一次读取清单和进程探测之间正常退出。
                    # 终态文件在进程退出前写入，由下一轮统一收集最终日志和产物。
                    final_manifest = _load_json_object(await self._read_text(
                        sftp,
                        posixpath.join(job.remote_run_dir or "", "manifest.json"),
                    ))
                    if final_manifest and final_manifest.get("status") in {"SUCCEEDED", "FAILED"}:
                        return job
                    lost_status = "STOPPED" if job.status == "STOPPING" else "LOST"
                    updated = await TrainingJob.filter(
                        id=job.id,
                        status=job.status,
                    ).update(
                        status=lost_status,
                        assigned_gpu=None,
                        failure_code=(
                            job.failure_code if lost_status == "STOPPED" else "EXECUTOR_LOST"
                        ),
                        failure_reason=(
                            job.failure_reason
                            if lost_status == "STOPPED"
                            else "远程进程已消失且未生成最终 manifest"
                        ),
                        finished_at=_utc_now(),
                        last_reconciled_at=_utc_now(),
                        **runtime_updates,
                    )
                    if updated != 1:
                        return await TrainingJob.get(id=job.id)
                    await gpu_lease_coordinator.release("TRAINING", job.id)
                    await self._event(job.id, "PROCESS_LOST", "远程训练进程不可追踪")
                    await self.audit(
                        job.id,
                        "PROCESS_LOST",
                        message="远程进程已消失且未生成最终 manifest",
                        result="FAILED",
                    )
                    self._release_job_locks(job.id)
                else:
                    updated = await TrainingJob.filter(
                        id=job.id,
                        status=job.status,
                    ).update(
                        last_reconciled_at=_utc_now(),
                        reconcile_failures=0,
                        **runtime_updates,
                    )
                    if updated != 1:
                        return await TrainingJob.get(id=job.id)
            finally:
                if owns_connection:
                    connection.close()
                    await connection.wait_closed()
            return await TrainingJob.get(id=job.id)

    async def stop_job(
        self,
        job_id: int,
        failure_code: str = "USER_STOPPED",
        failure_reason: str = "用户主动停止训练",
    ) -> TrainingJob:
        job = await TrainingJob.get_or_none(id=job_id)
        if job is None:
            raise TrainingExecutorError("训练任务不存在")
        if job.status in TERMINAL_STATUSES:
            return job
        if job.status == "QUEUED":
            raise TrainingExecutorError("排队任务只能取消，不能执行远程停止")
        if job.status not in REMOTE_ACTIVE_STATUSES:
            raise TrainingExecutorError("当前任务状态不能停止")
        first_request = job.status != "STOPPING" or job.stop_requested_at is None
        updates: dict[str, Any] = {"status": "STOPPING"}
        if first_request:
            updates.update({
                "failure_code": failure_code,
                "failure_reason": failure_reason,
                "stop_requested_at": _utc_now(),
                "force_kill_sent_at": None,
            })
        updated = await TrainingJob.filter(
            id=job.id,
            status__in=REMOTE_ACTIVE_STATUSES,
        ).update(**updates)
        if updated != 1:
            # 查询之后任务可能被监控并发收敛为终态；停止请求不得把终态
            # 重新改回 STOPPING，也不应再连接远端发送信号。
            return await TrainingJob.get(id=job.id)
        if first_request:
            await self._event(job.id, "STOP_REQUESTED", "已请求停止远程训练")
        job = await TrainingJob.get(id=job.id)
        connection = await self._connect()
        try:
            sftp = await connection.start_sftp_client()
            runtime = _load_json_object(await self._read_text(
                sftp,
                posixpath.join(job.remote_run_dir or "", "runtime.json"),
            )) or {}
            await self._signal_remote_processes(connection, job, runtime, "TERM")
        finally:
            connection.close()
            await connection.wait_closed()
        return await TrainingJob.get(id=job.id)

    async def _resolve_starting_launcher(
        self,
        connection,
        job_no: str,
        remote_control_dir: str,
    ) -> tuple[int | None, bool]:
        """恢复启动结果，返回 ``(pid, confirmed_absent)``。

        ``launch.pid`` 由远端启动 shell 在 fork 后立即原子写入。
        如果标记尚未写入，再用不会匹配 pgrep 自身的正则查找
        ``--run-id``。只有 pgrep 明确返回 1 才能证明进程不存在。
        SSH/SFTP/pgrep 错误会抛出，调用者必须保留 GPU 租约。
        """
        sftp = await connection.start_sftp_client()
        marker = await self._read_text(
            sftp,
            posixpath.join(remote_control_dir, "launch.pid"),
        )
        if marker:
            first_line = marker.strip().splitlines()[0]
            if first_line.isdigit() and int(first_line) > 1:
                return int(first_line), False
            raise TrainingExecutorError("远程启动 PID 标记损坏")

        normalized_job_no = str(job_no).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", normalized_job_no):
            raise TrainingExecutorError("任务编号无法用于远程进程恢复")
        # [a]bc 能匹配 abc，但不匹配 pgrep 自身命令行中的
        # 字面量 [a]bc，避免把 pgrep 误认为 runner。
        job_pattern = f"[{normalized_job_no[0]}]{normalized_job_no[1:]}"
        result = await self._run(
            connection,
            "/usr/bin/pgrep -o -f -- "
            + shlex.quote(f"--run-id {job_pattern}"),
            check=False,
        )
        if result.exit_status == 1:
            return None, True
        if result.exit_status != 0:
            raise TrainingExecutorError("无法确认远程启动进程是否存在")
        output = str(result.stdout or "").strip().splitlines()
        if not output or not output[0].isdigit() or int(output[0]) <= 1:
            raise TrainingExecutorError("远程进程查找返回了无效 PID")
        return int(output[0]), False

    async def _terminate_launcher(
        self,
        launcher_pid: int | None,
        job_no: str,
    ) -> bool:
        """终止远程进程组并确认它已消失。

        返回 True 才表示可以安全释放 GPU 租约。
        """
        pid = int(launcher_pid or 0)
        if pid <= 1:
            return False
        connection = await self._connect()
        try:
            await self._signal_verified_process(
                connection,
                pid,
                job_no,
                "TERM",
                process_group=True,
            )
            for _ in range(5):
                alive = await self._verified_process_alive(
                    connection,
                    pid,
                    job_no,
                    process_group=True,
                )
                if not alive:
                    return True
                await asyncio.sleep(0.2)
            await self._signal_verified_process(
                connection,
                pid,
                job_no,
                "KILL",
                process_group=True,
            )
            for _ in range(5):
                alive = await self._verified_process_alive(
                    connection,
                    pid,
                    job_no,
                    process_group=True,
                )
                if not alive:
                    return True
                await asyncio.sleep(0.2)
            return False
        finally:
            connection.close()
            await connection.wait_closed()

    async def _record_reconcile_failure(
        self,
        job: TrainingJob,
        message: str,
        *,
        include_traceback: bool = False,
    ) -> None:
        failures = int(job.reconcile_failures or 0) + 1
        updates: dict[str, Any] = {"reconcile_failures": failures}
        await TrainingJob.filter(
            id=job.id,
            status__in=ACTIVE_STATUSES,
        ).update(**updates)
        if failures == 3:
            await self._event(
                job.id,
                "EXECUTOR_UNREACHABLE",
                "连续 3 次无法完成对账，保留 GPU 租约并继续重试",
            )
            await self.audit(
                job.id,
                "PROCESS_UNREACHABLE",
                message=message,
                payload={"consecutive_failures": failures},
                result="WARNING",
            )
        if include_traceback:
            logger.exception("Training job recovery failed: %s", job.job_no)
        else:
            logger.warning(
                "Training executor unavailable for %s (%s/3): %s",
                job.job_no,
                failures,
                message,
            )

    async def recover_active_jobs(self) -> None:
        if not self.enabled:
            logger.info("Training executor is disabled")
            return
        jobs = await TrainingJob.filter(
            server_id=self.server_id,
            status__in=REMOTE_ACTIVE_STATUSES,
        )
        if not jobs:
            return
        # 一轮监控共享一条 SSH 连接，避免每个任务每 5 秒重建 TCP+SSH 会话。
        shared_connection = None
        try:
            shared_connection = await self._connect()
        except TrainingExecutorError:
            shared_connection = None  # 回退为逐任务独立连接，失败照常计数
        try:
            for job in jobs:
                try:
                    await self.reconcile_job(job, connection=shared_connection)
                except TrainingExecutorError as exc:
                    await self._record_reconcile_failure(job, str(exc))
                except Exception as exc:
                    # 无法确认远程进程已经退出时持续重试并保留租约，
                    # 避免同一块 GPU 被分配给第二个任务。
                    await self._record_reconcile_failure(
                        job, repr(exc), include_traceback=True
                    )
        finally:
            if shared_connection is not None:
                shared_connection.close()
                await shared_connection.wait_closed()

    async def dispatch_queued_jobs(self) -> None:
        if not self.enabled:
            return
        async with self._dispatch_lock:
            active_count = await TrainingJob.filter(
                server_id=self.server_id,
                status__in=REMOTE_ACTIVE_STATUSES,
            ).count()
            available_slots = max(
                0,
                int(self.config["max_concurrent_jobs"]) - active_count,
            )
            if available_slots == 0:
                return
            jobs = await TrainingJob.filter(
                server_id=self.server_id,
                status="QUEUED",
            ).order_by(
                "submitted_at",
                "id",
            ).limit(available_slots)
            for job in jobs:
                try:
                    await self.dispatch_job(job.id)
                except NoGpuAvailableError:
                    # 保持队列状态，下一轮根据显存和系统租约重试。
                    continue
                except Exception:
                    logger.exception("Queued training job launch failed: %s", job.job_no)

    async def _monitor(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.recover_pending_cleanups()
                await self.recover_active_jobs()
                await self.dispatch_queued_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:
                # 数据库或 SSH 基础设施的单轮故障不能永久杀死监控任务。
                logger.exception("训练监控本轮执行失败，等待下一轮重试")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.config["monitor_interval"],
                )
            except asyncio.TimeoutError:
                pass

    async def start_monitor(self) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._stop_event.clear()
            await gpu_lease_coordinator.reconcile()
            await self.recover_pending_cleanups()
            await self.recover_active_jobs()
            await self.dispatch_queued_jobs()
            self._monitor_task = asyncio.create_task(
                self._monitor(),
                name="training-job-monitor",
            )

    async def stop_monitor(self) -> None:
        self._stop_event.set()
        if self._monitor_task is not None:
            await self._monitor_task
            self._monitor_task = None


training_executor_service = TrainingExecutorService()
