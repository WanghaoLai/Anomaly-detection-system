import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from models import (  # noqa: E402
    Admin,
    Algorithm,
    Dataset,
    GpuLease,
    TrainingArtifact,
    TrainingJob,
)
from services.training_executor_service import (  # noqa: E402
    TrainingExecutorError,
    TrainingExecutorService,
    _utc_now,
)
from tortoise import Tortoise, connections  # noqa: E402


class _Connection:
    async def start_sftp_client(self):
        return object()

    def close(self):
        pass

    async def wait_closed(self):
        pass


class TrainingStateMachineRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["models"]})
        self.addAsyncCleanup(self._shutdown_db)
        await Tortoise.generate_schemas()
        await Admin.create(id=1, username="admin", password="x", role="管理员")
        self.algorithm = await Algorithm.create(
            id=1, algorithm_no="1", name="PBAS", abbreviation="PBAS", created_by_id=1
        )
        self.dataset = await Dataset.create(
            id=1, dataset_no="1", name="MVTec AD", created_by_id=1
        )

    @staticmethod
    async def _shutdown_db():
        await connections.close_all(discard=True)
        await Tortoise._reset_apps()

    async def _job(self, **overrides):
        values = {
            "job_no": "training-state-test",
            "owner_id": 1,
            "owner_role": "管理员",
            "algorithm_id": self.algorithm.id,
            "dataset_id": self.dataset.id,
            "status": "RUNNING",
            "config_json": {"adapter": {"key": "PBAS"}},
            "assigned_gpu": 0,
            "started_at": _utc_now(),
        }
        values.update(overrides)
        return await TrainingJob.create(**values)

    async def test_starting_timeout_uses_immutable_started_at(self):
        job = await self._job(
            status="STARTING",
            launcher_pid=None,
            started_at=_utc_now() - timedelta(seconds=120),
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        service.config = {**service.config, "command_timeout": 1}

        with mock.patch.object(service, "_event", new=mock.AsyncMock()), mock.patch.object(
            service, "audit", new=mock.AsyncMock()
        ):
            result = await service.reconcile_job(job)

        self.assertEqual(result.status, "LOST")
        self.assertFalse(await GpuLease.filter(gpu_index=0).exists())

    async def test_starting_timeout_recovers_remote_pid_and_keeps_lease(self):
        job = await self._job(
            status="STARTING",
            launcher_pid=None,
            started_at=_utc_now() - timedelta(seconds=120),
            remote_control_dir="/control/training-state-test",
            remote_run_dir="/runs/training-state-test",
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        service.config = {**service.config, "command_timeout": 1}

        with mock.patch.object(
            service,
            "_resolve_starting_launcher",
            new=mock.AsyncMock(return_value=(4242, False)),
        ), mock.patch.object(service, "_event", new=mock.AsyncMock()):
            result = await service.reconcile_job(job, connection=_Connection())

        self.assertEqual(result.status, "RUNNING")
        self.assertEqual(result.launcher_pid, 4242)
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())

    async def test_starting_timeout_ssh_outage_keeps_lease(self):
        job = await self._job(
            status="STARTING",
            launcher_pid=None,
            started_at=_utc_now() - timedelta(seconds=120),
            remote_control_dir="/control/training-state-test",
            remote_run_dir="/runs/training-state-test",
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        service.config = {**service.config, "command_timeout": 1}

        with mock.patch.object(
            service,
            "_resolve_starting_launcher",
            new=mock.AsyncMock(side_effect=RuntimeError("ssh down")),
        ):
            with self.assertRaises(RuntimeError):
                await service.reconcile_job(job, connection=_Connection())

        await job.refresh_from_db()
        self.assertEqual(job.status, "STARTING")
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())

    async def test_dead_process_with_running_manifest_converges_to_lost(self):
        job = await self._job(launcher_pid=123, remote_run_dir="/runs/job")
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        reads = mock.AsyncMock(
            side_effect=[json.dumps({"status": "RUNNING"}), json.dumps({})]
        )

        with mock.patch.object(
            service, "_adapter_for_job", new=mock.AsyncMock(return_value=object())
        ), mock.patch.object(
            service, "_sync_remote_log_with_sftp", new=mock.AsyncMock()
        ), mock.patch.object(service, "_read_text", new=reads), mock.patch.object(
            service,
            "_run",
            new=mock.AsyncMock(return_value=SimpleNamespace(exit_status=1)),
        ), mock.patch.object(service, "_event", new=mock.AsyncMock()), mock.patch.object(
            service, "audit", new=mock.AsyncMock()
        ):
            result = await service.reconcile_job(job, connection=_Connection())

        self.assertEqual(result.status, "LOST")
        self.assertFalse(await GpuLease.filter(gpu_index=0).exists())

    async def test_reconcile_outage_keeps_running_job_and_gpu_lease(self):
        job = await self._job()
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()

        with mock.patch.object(service, "_event", new=mock.AsyncMock()), mock.patch.object(
            service, "audit", new=mock.AsyncMock()
        ):
            for _ in range(3):
                current = await TrainingJob.get(id=job.id)
                await service._record_reconcile_failure(current, "temporary SSH outage")

        current = await TrainingJob.get(id=job.id)
        self.assertEqual(current.status, "RUNNING")
        self.assertEqual(current.assigned_gpu, 0)
        self.assertEqual(current.reconcile_failures, 3)
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())

    async def test_stop_request_persists_deadline_and_targets_all_known_processes(self):
        job = await self._job(
            launcher_pid=101,
            worker_pid=202,
            process_pid=303,
            process_pgid=404,
            remote_run_dir="/runs/job",
        )
        service = TrainingExecutorService()
        run = mock.AsyncMock(return_value=SimpleNamespace(exit_status=0))

        with mock.patch.object(
            service, "_connect", new=mock.AsyncMock(return_value=_Connection())
        ), mock.patch.object(
            service,
            "_read_text",
            new=mock.AsyncMock(return_value=json.dumps({"worker_pid": 202})),
        ), mock.patch.object(service, "_run", new=run), mock.patch.object(
            service, "_event", new=mock.AsyncMock()
        ):
            result = await service.stop_job(job.id)

        commands = [call.args[1] for call in run.await_args_list]
        self.assertEqual(result.status, "STOPPING")
        self.assertIsNotNone(result.stop_requested_at)
        self.assertTrue(any("/bin/kill -TERM -- -404" in item for item in commands))
        self.assertTrue(any("/bin/kill -TERM 202" in item for item in commands))
        self.assertTrue(any("/bin/kill -TERM 303" in item for item in commands))
        self.assertTrue(any("/bin/kill -TERM 101" in item for item in commands))
        self.assertTrue(all("ANOMALY_JOB_ID=training-state-test" in item for item in commands))

    async def test_stop_request_cannot_overwrite_concurrent_terminal_state(self):
        job = await self._job(status="RUNNING", launcher_pid=101)
        stale_job = await TrainingJob.get(id=job.id)
        await TrainingJob.filter(id=job.id).update(
            status="SUCCEEDED",
            assigned_gpu=None,
            finished_at=_utc_now(),
        )
        service = TrainingExecutorService()

        with mock.patch.object(
            TrainingJob,
            "get_or_none",
            new=mock.AsyncMock(return_value=stale_job),
        ), mock.patch.object(service, "_connect", new=mock.AsyncMock()) as connect:
            result = await service.stop_job(job.id)

        self.assertEqual(result.status, "SUCCEEDED")
        connect.assert_not_awaited()

    async def test_stop_rejects_queued_job_without_mutating_or_connecting(self):
        job = await self._job(status="QUEUED", launcher_pid=None)
        service = TrainingExecutorService()

        with mock.patch.object(service, "_connect", new=mock.AsyncMock()) as connect:
            with self.assertRaisesRegex(
                TrainingExecutorError,
                "排队任务只能取消",
            ):
                await service.stop_job(job.id)

        await job.refresh_from_db()
        self.assertEqual(job.status, "QUEUED")
        self.assertIsNone(job.stop_requested_at)
        connect.assert_not_awaited()

    async def test_stopping_launch_without_pid_keeps_lease_during_startup_grace(self):
        job = await self._job(
            status="STOPPING",
            launcher_pid=None,
            remote_control_dir="/control/training-state-test",
            remote_run_dir="/runs/training-state-test",
            stop_requested_at=_utc_now(),
            started_at=_utc_now(),
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        service.config = {**service.config, "command_timeout": 1}

        with mock.patch.object(
            service,
            "_resolve_starting_launcher",
            new=mock.AsyncMock(return_value=(None, True)),
        ), mock.patch.object(
            service, "_adapter_for_job", new=mock.AsyncMock()
        ) as adapter:
            result = await service.reconcile_job(job, connection=_Connection())

        self.assertEqual(result.status, "STOPPING")
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())
        adapter.assert_not_awaited()

    async def test_stopping_launch_recovers_pid_and_resends_term(self):
        job = await self._job(
            status="STOPPING",
            launcher_pid=None,
            remote_control_dir="/control/training-state-test",
            remote_run_dir="/runs/training-state-test",
            stop_requested_at=_utc_now(),
            started_at=_utc_now(),
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        reads = mock.AsyncMock(side_effect=[None, json.dumps({})])

        with mock.patch.object(
            service,
            "_resolve_starting_launcher",
            new=mock.AsyncMock(return_value=(4242, False)),
        ), mock.patch.object(
            service,
            "_signal_remote_processes",
            new=mock.AsyncMock(),
        ) as signal, mock.patch.object(
            service, "_event", new=mock.AsyncMock()
        ), mock.patch.object(
            service, "_adapter_for_job", new=mock.AsyncMock(return_value=object())
        ), mock.patch.object(
            service, "_sync_remote_log_with_sftp", new=mock.AsyncMock()
        ), mock.patch.object(
            service, "_read_text", new=reads
        ), mock.patch.object(
            service, "_remote_process_alive", new=mock.AsyncMock(return_value=True)
        ):
            result = await service.reconcile_job(job, connection=_Connection())

        self.assertEqual(result.status, "STOPPING")
        self.assertEqual(result.launcher_pid, 4242)
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())
        signal.assert_awaited_once()
        self.assertEqual(signal.await_args.args[3], "TERM")

    async def test_expired_stopping_job_escalates_and_keeps_live_gpu_isolated(self):
        job = await self._job(
            status="STOPPING",
            launcher_pid=101,
            process_pgid=404,
            stop_requested_at=_utc_now() - timedelta(seconds=60),
            remote_run_dir="/runs/job",
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        service.config = {
            **service.config,
            "stop_grace_seconds": 1,
            "force_kill_retry_seconds": 30,
        }

        async def run_command(_connection, command, check=True):
            return SimpleNamespace(exit_status=0)

        run = mock.AsyncMock(side_effect=run_command)
        reads = mock.AsyncMock(side_effect=[
            json.dumps({"status": "RUNNING"}),
            json.dumps({"worker_pid": 202, "process_pgid": 404}),
        ])
        with mock.patch.object(
            service, "_adapter_for_job", new=mock.AsyncMock(return_value=object())
        ), mock.patch.object(
            service, "_sync_remote_log_with_sftp", new=mock.AsyncMock()
        ), mock.patch.object(service, "_read_text", new=reads), mock.patch.object(
            service, "_run", new=run
        ), mock.patch.object(service, "_event", new=mock.AsyncMock()), mock.patch.object(
            service, "audit", new=mock.AsyncMock()
        ):
            result = await service.reconcile_job(job, connection=_Connection())

        commands = [call.args[1] for call in run.await_args_list]
        self.assertEqual(result.status, "STOPPING")
        self.assertIsNotNone(result.force_kill_sent_at)
        self.assertTrue(any("/bin/kill -KILL -- -404" in item for item in commands))
        self.assertTrue(any("/bin/kill -KILL 202" in item for item in commands))
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())

    async def test_live_worker_prevents_release_when_launcher_has_exited(self):
        job = await self._job(
            status="STOPPING",
            launcher_pid=101,
            worker_pid=202,
            stop_requested_at=_utc_now(),
            remote_run_dir="/runs/job",
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        reads = mock.AsyncMock(side_effect=[
            json.dumps({"status": "RUNNING"}),
            json.dumps({"worker_pid": 202}),
        ])

        async def probe(_connection, command, check=True):
            return SimpleNamespace(
                exit_status=0 if "/bin/kill -0 202" in command else 1
            )

        with mock.patch.object(
            service, "_adapter_for_job", new=mock.AsyncMock(return_value=object())
        ), mock.patch.object(
            service, "_sync_remote_log_with_sftp", new=mock.AsyncMock()
        ), mock.patch.object(service, "_read_text", new=reads), mock.patch.object(
            service, "_run", new=mock.AsyncMock(side_effect=probe)
        ):
            result = await service.reconcile_job(job, connection=_Connection())

        self.assertEqual(result.status, "STOPPING")
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())

    async def test_reused_pid_without_job_identity_is_never_signaled(self):
        service = TrainingExecutorService()
        connection = _Connection()
        run = mock.AsyncMock(return_value=SimpleNamespace(exit_status=3))
        job = await self._job(
            launcher_pid=101,
            process_pgid=404,
            remote_run_dir="/runs/job",
        )

        with mock.patch.object(service, "_run", new=run):
            await service._signal_remote_processes(connection, job, {}, "KILL")
            alive = await service._remote_process_alive(connection, job, {})

        self.assertFalse(alive)
        commands = [call.args[1] for call in run.await_args_list]
        self.assertTrue(commands)
        self.assertTrue(all("ANOMALY_JOB_ID=training-state-test" in item for item in commands))
        self.assertTrue(all("matched" in item for item in commands))

    async def test_reconcile_cannot_undo_concurrent_stop_request(self):
        job = await self._job(
            status="RUNNING",
            launcher_pid=101,
            remote_run_dir="/runs/job",
        )
        await GpuLease.create(
            gpu_index=0, workload_type="TRAINING", workload_id=job.id
        )
        service = TrainingExecutorService()
        reads = mock.AsyncMock(side_effect=[
            json.dumps({"status": "RUNNING"}),
            json.dumps({"worker_pid": 202}),
        ])

        async def stop_while_probing(*_args, **_kwargs):
            await TrainingJob.filter(id=job.id, status="RUNNING").update(
                status="STOPPING",
                stop_requested_at=_utc_now(),
            )
            return True

        with mock.patch.object(
            service, "_adapter_for_job", new=mock.AsyncMock(return_value=object())
        ), mock.patch.object(
            service, "_sync_remote_log_with_sftp", new=mock.AsyncMock()
        ), mock.patch.object(service, "_read_text", new=reads), mock.patch.object(
            service, "_remote_process_alive", side_effect=stop_while_probing
        ):
            result = await service.reconcile_job(job, connection=_Connection())

        self.assertEqual(result.status, "STOPPING")
        self.assertTrue(await GpuLease.filter(gpu_index=0).exists())

    async def test_monitor_survives_one_iteration_failure(self):
        service = TrainingExecutorService()

        async def fail_once():
            service._stop_event.set()
            raise RuntimeError("database unavailable")

        service.recover_active_jobs = fail_once
        service.dispatch_queued_jobs = mock.AsyncMock()
        await service._monitor()
        service.dispatch_queued_jobs.assert_not_awaited()

    async def test_cleanup_intent_recovers_after_remote_delete_failure(self):
        job = await self._job(
            status="SUCCEEDED",
            assigned_gpu=None,
            cleanup_status="RETAINED",
            remote_run_dir="/outputs/training-state-test",
            remote_control_dir="/control/training-state-test",
        )
        artifact = await TrainingArtifact.create(
            job_id=job.id,
            artifact_type="LOG",
            artifact_role="TRAIN_LOG",
            name="raw.log",
            remote_path=f"{job.remote_run_dir}/raw.log",
            downloadable=True,
        )
        service = TrainingExecutorService()
        service.config = {
            **service.config,
            "output_root": "/outputs",
            "control_root": "/control",
        }

        with mock.patch.object(
            service, "_connect", new=mock.AsyncMock(return_value=_Connection())
        ), mock.patch.object(
            service,
            "_run",
            new=mock.AsyncMock(side_effect=TrainingExecutorError("ssh failed")),
        ):
            with self.assertRaises(TrainingExecutorError):
                await service.cleanup_job_artifacts(
                    job,
                    {"user_id": 1, "role": "管理员"},
                )

        await job.refresh_from_db()
        await artifact.refresh_from_db()
        self.assertEqual(job.cleanup_status, "CLEANING")
        self.assertTrue(artifact.downloadable)

        with mock.patch.object(
            service, "_connect", new=mock.AsyncMock(return_value=_Connection())
        ), mock.patch.object(
            service,
            "_run",
            new=mock.AsyncMock(return_value=SimpleNamespace(exit_status=0)),
        ), mock.patch.object(
            service, "_event", new=mock.AsyncMock()
        ), mock.patch.object(service, "audit", new=mock.AsyncMock()):
            await service.recover_pending_cleanups()

        await job.refresh_from_db()
        await artifact.refresh_from_db()
        self.assertEqual(job.cleanup_status, "CLEANED")
        self.assertIsNotNone(job.cleaned_at)
        self.assertFalse(artifact.downloadable)


if __name__ == "__main__":
    unittest.main()
