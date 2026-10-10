import multiprocessing
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).parents[1] / "fastapi-app"
sys.path.insert(0, str(BACKEND_DIR))

from services.knowledge_service import KnowledgeService
from common import process_lock


def _bare_service(root: str) -> KnowledgeService:
    service = object.__new__(KnowledgeService)
    service._artifact_repository = SimpleNamespace(root=Path(root))
    return service


def _hold_release_lock(root: str, ready, release) -> None:
    with _bare_service(root)._release_lock():
        ready.set()
        release.wait(5)


class RagReleaseProcessLockTests(unittest.TestCase):
    def test_process_lock_module_imports_when_fcntl_is_unavailable(self):
        script = f"""
import builtins
import sys
real_import = builtins.__import__
def guarded_import(name, *args, **kwargs):
    if name == 'fcntl':
        raise ImportError('simulated Windows')
    return real_import(name, *args, **kwargs)
builtins.__import__ = guarded_import
sys.path.insert(0, {str(BACKEND_DIR)!r})
import common.process_lock as module
assert module._fcntl is None
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_windows_backend_locks_and_unlocks_the_same_byte(self):
        class FakeMsvcrt:
            LK_NBLCK = 1
            LK_UNLCK = 2

            def __init__(self):
                self.calls = []

            def locking(self, file_descriptor, mode, count):
                self.calls.append((file_descriptor, mode, count))

        backend = FakeMsvcrt()
        with tempfile.TemporaryDirectory() as root, mock.patch.object(
            process_lock, "_fcntl", None
        ), mock.patch.object(process_lock, "_msvcrt", backend):
            with process_lock.exclusive_file_lock(Path(root) / "release.lock"):
                self.assertEqual(backend.calls[-1][1:], (backend.LK_NBLCK, 1))

        self.assertEqual(backend.calls[-1][1:], (backend.LK_UNLCK, 1))

    def test_second_process_cannot_enter_release_critical_section(self):
        try:
            context = multiprocessing.get_context("fork")
        except ValueError:
            self.skipTest("当前平台不支持 fork")

        with tempfile.TemporaryDirectory() as root:
            ready = context.Event()
            release = context.Event()
            process = context.Process(
                target=_hold_release_lock,
                args=(root, ready, release),
            )
            process.start()
            self.assertTrue(ready.wait(3), "子进程未能取得发布锁")

            acquired = threading.Event()

            def acquire_in_parent():
                with _bare_service(root)._release_lock():
                    acquired.set()

            thread = threading.Thread(target=acquire_in_parent, daemon=True)
            thread.start()
            time.sleep(0.15)
            self.assertFalse(acquired.is_set())
            release.set()
            thread.join(3)
            process.join(3)

            self.assertTrue(acquired.is_set())
            self.assertEqual(process.exitcode, 0)
