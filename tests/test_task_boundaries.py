"""Test public submissions at the boundaries between snapshots, locks and workers."""

import json
import os
import socket
import unittest
from concurrent.futures import Future
from functools import partial
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from localizer.application.local_build import BuildMode
from localizer.application.project_runner import ProjectRunner
from localizer.config.models import PublishSection, PublishTargetSection
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.web.tasks import TaskService
from tests.test_rebuild_from_run import _CountingProvider, _Project


def race(*calls):
    """Bound the wait even if submit re-enters a non-reentrant mutex."""
    ready = Barrier(len(calls), timeout=3)
    futures = [Future() for _ in calls]

    def run(call, future):
        try:
            ready.wait()
            future.set_result(call())
        except Exception as exc:
            future.set_exception(exc)

    for args in zip(calls, futures):
        Thread(target=run, args=args, daemon=True).start()
    for future in futures:
        future.exception(timeout=5)
    return futures


class TaskBoundaries(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = _Project(Path(temp.name)).config()
        self.config.publish = PublishSection(targets=[
            PublishTargetSection(type="local", destination=Path(temp.name) / "copies")
        ])
        self.executor = Mock()
        self.provider = _CountingProvider()
        self.runner = partial(ProjectRunner, provider=self.provider)
        self.service = TaskService(self.config, runner_factory=self.runner, executor=self.executor)
        self.runs = self.config.paths.workspace / "runs"
        self.request = dict(version="1", mode="preview", source_path=str(self.config.paths.source))

    def run_worker(self):
        # Run the job the executor actually received, without assuming its signature.
        submission = self.executor.submit.call_args
        fn, *args = submission.args
        fn(*args, **submission.kwargs)

    def test_exactly_one_submit_can_recover_an_unowned_checkpoint(self):
        for status, shared in product(("queued", "running"), (True, False)):
            with self.subTest(status=status, shared_service=shared):
                run_id = f"resume-{status}-{shared}"
                params = dict(self.request, run_id=run_id)
                folder = self.runs / run_id
                folder.mkdir(parents=True)
                AtomicIO.write_json(folder / "task-request.json", dict(params, task_id="old", status=status))
                AtomicIO.write_json(folder / "checkpoint.json", {})
                other = self.service if shared else TaskService(self.config, executor=self.executor)
                self.executor.reset_mock()
                futures = race(*(partial(s.submit, params) for s in (self.service, other)))
                winners = [f.result() for f in futures if f.exception() is None]
                self.assertEqual(1, len(winners))
                self.assertEqual(1, sum(isinstance(f.exception(), FileExistsError) for f in futures))
                self.assertEqual("old", winners[0]["resumed_from_task_id"])
                self.assertTrue((folder / "owner.lock").exists())
                self.assertEqual(1, self.executor.submit.call_count)

    def test_second_stale_claim_cannot_unlink_the_new_owners_lock(self):
        # Both dashboards observe the same obsolete process. Pause the second
        # after reading it until the first owns the run and has dispatched.
        folder = self.runs / "r"
        folder.mkdir(parents=True)
        params = dict(self.request, run_id="r")
        AtomicIO.write_json(folder / "task-request.json", dict(params, status="failed", task_id="old"))
        AtomicIO.write_json(folder / "checkpoint.json", {})
        lock = folder / "owner.lock"
        AtomicIO.write_json(lock, dict(host=socket.gethostname(), pid=os.getpid(), process_start="old"))
        observed = Barrier(2, timeout=3)
        dispatched = Event()

        def attempt(first):
            service = TaskService(self.config, executor=self.executor)
            alive = service._owner_is_alive
            initial = True

            def pause(owner):
                nonlocal initial
                active = alive(owner)
                if initial and not active:
                    initial = False
                    observed.wait()
                    if not first:
                        self.assertTrue(dispatched.wait(timeout=3))
                return active

            with patch.object(service, "_owner_is_alive", pause):
                task = service.submit(params)
                dispatched.set()
                return task

        first, second = race(partial(attempt, True), partial(attempt, False))
        winner = first.result()
        self.assertIsInstance(second.exception(), FileExistsError)
        self.assertEqual(1, self.executor.submit.call_count)
        self.assertEqual(winner, json.loads((folder / "task-request.json").read_text("utf-8")))
        self.assertTrue(self.service._owner_is_alive(json.loads(lock.read_text("utf-8"))))

    def test_failed_owner_write_does_not_poison_recovery(self):
        self.check_rejected_run("lock")

    def test_rejected_execution_preserves_the_previous_request_byte_for_byte(self):
        self.check_rejected_run("queue")

    def check_rejected_run(self, stage):
        for resume in (False, True):
            with self.subTest(stage=stage, resume=resume):
                run_id = f"claim-{resume}"
                params = dict(self.request, run_id=run_id)
                folder = self.runs / run_id
                request = folder / "task-request.json"
                if resume:
                    folder.mkdir(parents=True)
                    # Preserve original whitespace and unknown fields during rollback.
                    prior = dict(params, status="failed", task_id="prev", note="旧请求")
                    raw = json.dumps(prior, ensure_ascii=False, indent=3).encode() + b"\r\n"
                    request.write_bytes(raw)
                    AtomicIO.write_json(folder / "checkpoint.json", {})
                before = self.service.list_tasks()
                fault = OSError("owner unavailable") if stage == "lock" else RuntimeError("executor stopped")
                obj, method = (os, "write") if stage == "lock" else (self.executor, "submit")
                with patch.object(obj, method, side_effect=fault), self.assertRaises(type(fault)) as caught:
                    self.service.submit(params)
                self.assertIs(fault, caught.exception)
                self.assertFalse((folder / "owner.lock").exists())
                self.assertEqual(before, self.service.list_tasks())
                if resume:
                    self.assertEqual(raw, request.read_bytes())
                else:
                    self.assertFalse(request.exists())
                recovered = race(partial(self.service.submit, params))[0].result()
                self.assertEqual("queued", recovered["status"])
                self.assertEqual("prev" if resume else None, recovered["resumed_from_task_id"])
                self.run_worker()
                self.assertEqual("completed", self.service.task(recovered["task_id"])["status"])

    def test_concurrent_preflight_and_worker_do_not_share_dotenv_overrides(self):
        key = "LOCALIZER_TASK_SCOPE_TEST"
        for active, incoming in (("worker", "planner"), ("worker", None), (None, "planner")):
            with self.subTest(active=active, incoming=incoming), patch.dict(os.environ, {key: "base"}):
                worker_entered, planner_requested, planner_entered, worker_done = (Event() for _ in range(4))
                observed = {}

                def params(label):
                    request = dict(self.request, run_id=f"env-{active}-{incoming}")
                    if label:
                        path = self.runs.parent / (label + ".env")
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(f"{key}={label}\n", encoding="utf-8")
                        request["dotenv_path"] = str(path)
                    return request

                def run(**kwargs):
                    observed["worker-start"] = os.getenv(key)
                    worker_entered.set()
                    self.assertTrue(planner_requested.wait(timeout=3))
                    # A serialized planner cannot enter until the worker exits.
                    # Allow an unguarded one to enter and overwrite the variable.
                    planner_entered.wait(timeout=0.25)
                    observed["worker-end"] = os.getenv(key)
                    raise RuntimeError("provider failed")

                def plan():
                    observed["planner-start"] = os.getenv(key)
                    planner_entered.set()
                    self.assertTrue(worker_done.wait(timeout=3))
                    observed["planner-end"] = os.getenv(key)
                    return SimpleNamespace(resources=(), as_dict=lambda: {"pending_units": 0})

                def launch():
                    try:
                        self.run_worker()
                    finally:
                        worker_done.set()

                def preflight():
                    self.assertTrue(worker_entered.wait(timeout=3))
                    planner_requested.set()
                    return self.service.preflight(request)

                self.service.runner_factory = lambda _: SimpleNamespace(run=run, plan=plan)
                request = params(incoming)
                queued = self.service.submit(params(active))
                for future in race(launch, preflight):
                    future.result()
                self.assertEqual("failed", self.service.task(queued["task_id"])["status"])
                self.assertEqual({"worker-start": active or "base", "worker-end": active or "base",
                                  "planner-start": incoming or "base", "planner-end": incoming or "base"},
                                 observed)
                self.assertEqual("base", os.environ[key])

    def test_publish_executor_rejection_is_retryable_without_a_phantom_task(self):
        self.runner(self.config).run(mode=BuildMode.RELEASE, run_id="r")
        rejection = RuntimeError("executor stopped")
        self.executor.submit.side_effect = rejection
        with self.assertRaises(RuntimeError) as caught:
            self.service.submit_publish({"run_id": "r"})
        self.assertIs(rejection, caught.exception)
        self.assertEqual([], self.service.list_tasks())
        self.executor.submit.side_effect = None
        task = self.service.submit_publish({"run_id": "r"})
        with self.assertRaisesRegex(ValueError, "already queued"):
            self.service.submit_publish({"run_id": "r"})
        self.run_worker()
        self.assertTrue(self.service.task(task["task_id"])["result"]["passed"])

    def test_final_write_failure_never_exposes_completion_and_releases_the_claim(self):
        submit = partial(self.service.submit, dict(self.request, run_id="r"))
        first = submit()
        folder = self.runs / "r"
        path = folder / "task-request.json"
        queued = path.read_bytes()
        write = AtomicIO.write_json
        fault = OSError("snapshot unavailable")

        def fail_final(target, value, **kwargs):
            if Path(target) == path and value.get("status") == "completed":
                visible = self.service.task(first["task_id"])
                self.assertEqual("running", visible["status"])
                self.assertIsNone(visible["result"])
                raise fault
            return write(target, value, **kwargs)

        with patch.object(AtomicIO, "write_json", side_effect=fail_final):
            try:
                self.run_worker()
            except OSError as exc:
                self.assertIs(fault, exc)
        failed = self.service.task(first["task_id"])
        self.assertEqual("failed", failed["status"])
        self.assertEqual({"type": "OSError", "message": str(fault)}, failed["error"])
        self.assertIsNone(failed["result"])
        self.assertEqual(queued, path.read_bytes())
        self.assertFalse((folder / "owner.lock").exists())
        with self.assertRaisesRegex(ValueError, "unknown or expired"):
            self.service.confirm_stale({"preflight_id": "missing"})
        self.assertTrue(self.provider.requested)
        self.provider.requested.clear()
        retry = race(submit)[0].result()
        self.assertEqual(first["task_id"], retry["resumed_from_task_id"])
        self.run_worker()
        done = self.service.task(retry["task_id"])
        self.assertEqual("completed", done["status"])
        self.assertEqual(done, json.loads(path.read_text("utf-8")))
        self.assertFalse(self.provider.requested)
        self.assertFalse((folder / "owner.lock").exists())

    def test_completed_snapshot_wins_even_if_another_dashboard_has_already_released(self):
        params = dict(self.request, run_id="r")
        folder = self.runs / "r"
        request = folder / "task-request.json"
        AtomicIO.write_json(request, dict(params, status="failed", task_id="prev"))
        AtomicIO.write_json(folder / "checkpoint.json", {})
        claim = self.service._claim_run
        completed = dict(params, status="completed", task_id="winner")

        def finish_before_claim(path):
            AtomicIO.write_json(request, completed)
            claim(path)

        with patch.object(self.service, "_claim_run", finish_before_claim):
            with self.assertRaises(FileExistsError):
                self.service.submit(params)
        self.assertEqual(completed, json.loads(request.read_bytes()))
        self.assertFalse((folder / "owner.lock").exists())
        self.executor.submit.assert_not_called()

    def test_invalid_last_env_value_rolls_back_prior_overrides(self):
        key = "LOCALIZER_SCOPE_ORIGINAL"
        path = self.config.paths.workspace.parent / "invalid.env"
        path.write_text(f"{key}=first\nLOCALIZER_SCOPE_INVALID=bad\x00value\n", encoding="utf-8")
        with patch.dict(os.environ, {key: "original"}):
            with self.assertRaises(ValueError):
                self.service.preflight(dict(self.request, dotenv_path=str(path)))
            self.assertEqual("original", os.getenv(key))
