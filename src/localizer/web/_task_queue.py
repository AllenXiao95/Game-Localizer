"""One lifecycle for local builds, rebuilds and explicit publish jobs."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from localizer.infrastructure.atomic_io import AtomicIO


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _failure(exc: Exception) -> dict:
    return {"status": "failed", "error": {"type": type(exc).__name__, "message": str(exc)}}


class _TaskQueue:
    """Admission is serialized by the service. Only registry operations hold this lock."""

    def __init__(self, executor: Optional[ThreadPoolExecutor]) -> None:
        self._owns_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="localizer-task"
        )
        self._lock = threading.Lock()
        self._tasks: dict[str, dict] = {}
        self._active: set[str] = set()

    def list_tasks(self) -> list[dict]:
        with self._lock:
            snapshots = [dict(item) for item in self._tasks.values()]
        return sorted(snapshots, key=lambda item: item["created_at"], reverse=True)

    def task(self, task_id: str) -> Optional[dict]:
        with self._lock:
            value = self._tasks.get(task_id)
            return dict(value) if value else None

    def _local_busy(self) -> bool:
        with self._lock:
            return bool(self._active)

    def _publishing(self, run_id: str) -> bool:
        with self._lock:
            return any(
                self._tasks[key].get("kind") == "publish" and self._tasks[key]["run_id"] == run_id
                for key in self._active
            )

    def _enqueue(
        self,
        task: dict,
        operation: Callable[[], dict],
        path: Path,
        *,
        release: Optional[Callable[[], None]] = None,
        original: Optional[bytes] = None,
    ) -> dict:
        # A build owns its workspace and records a resumable request before dispatch.
        # Publishing only writes its receipt on completion, never over the build snapshot.
        task_id = task["task_id"]
        task.update(status="queued", created_at=_now(), started_at=None, finished_at=None,
                    result=None, error=None)
        with self._lock:
            self._tasks[task_id] = task
            self._active.add(task_id)
        persisted = False
        try:
            if release is not None:
                previous = AtomicIO.read_bytes(path) if path.is_file() else None
                # A different dashboard may have finished and released its lock
                # between the resume check and our successful claim.
                if previous != original:
                    raise FileExistsError(f"run {path.parent.name} changed during task admission")
                AtomicIO.write_json(path, task)
                persisted = True
            self._executor.submit(self._execute, task_id, operation, path, release)
        except Exception:
            try:
                if persisted:
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        AtomicIO.write_bytes(path, original)
            finally:
                with self._lock:
                    self._active.discard(task_id)
                    self._tasks.pop(task_id, None)
                if release is not None:
                    release()
            raise
        return dict(task)

    def _execute(self, task_id: str, operation: Callable[[], dict], path: Path, release) -> None:
        try:
            with self._lock:
                task = self._tasks[task_id]
                task.update(status="running", started_at=_now())
            try:
                changes = operation()
            except Exception as exc:
                changes = _failure(exc)
            finished_at = _now()
            snapshot = {**task, **changes, "finished_at": finished_at}
            try:
                AtomicIO.write_json(path, snapshot)
            except Exception as exc:
                # Preserve the queued checkpoint on disk. Never advertise an unsaved
                # result or let a failed write block later work in this process.
                snapshot = {**task, **_failure(exc), "finished_at": finished_at}
            with self._lock:
                self._tasks[task_id] = snapshot
                self._active.remove(task_id)
        finally:
            if release is not None:
                release()

    def shutdown(self) -> None:
        if self._owns_executor:
            self._executor.shutdown(wait=False, cancel_futures=False)
