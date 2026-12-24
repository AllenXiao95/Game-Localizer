from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from localizer.adapters.providers.openai_compatible import (
    PermanentProviderError,
    ReadTimeoutError,
    TransientProviderError,
)
from localizer.application.prompt import Correction, PromptComposer
from localizer.application.token_budget import (
    TokenBudgetBatchPlanner,
    TokenCounter,
    conservative_token_count,
)
from localizer.application.response_parser import (
    NumberingError,
    ParsedResponse,
    ResponseParser,
    ResponseProtocolError,
    TruncatedResponse,
)
from localizer.domain.translation_unit import TranslationUnit
from localizer.infrastructure.atomic_io import AtomicIO, AtomicWriteError
from localizer.ports.provider import TranslationProvider
from localizer.rules.validation import QAIssue, ValidationRule
from localizer.rules.placeholder import (
    PlaceholderMap,
    PlaceholderRule,
    has_meaningful_text,
)


# Planning assigns the resume sequence. Each outcome must also be durable.
# The four intermediate events can share the next checkpoint write.
BATCH_STATES = {
    "planned", "submitted", "received", "parsed", "validated",
    "succeeded", "retryable", "split_required", "failed",
}
_DURABLE_BATCH_STATES = BATCH_STATES - {"submitted", "received", "parsed", "validated"}
_RESOURCE_COUNTERS = ("batches_total", "requests", "input_tokens", "output_tokens")
_UNIT_COUNTERS = {"succeeded": "units_succeeded", "failed": "units_failed"}


# Provider 对「请求太大」的报法五花八门，但都是 400/413 系的永久错误。
# 这类错误缩批能解决，其余永久错误缩批只是白烧钱。
_OVERSIZED_MARKERS = (
    "context_length_exceeded",
    "context length",
    "maximum context",
    "too many tokens",
    "reduce the length",
    "request entity too large",
    "payload too large",
    "413",
)


def _is_oversized_request(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _OVERSIZED_MARKERS)


class BudgetExceeded(RuntimeError):
    pass


class ExecutionBudget:
    """Reserve before submission, including splits, transport retries and QA retries."""
    def __init__(self, requests, tokens, *, used=0, charged=0):
        self.requests, self.tokens = requests, tokens
        self.used, self.charged, self.reserved = used, charged, 0
        self.condition = threading.Condition()

    def reserve(self, upper):
        with self.condition:
            while True:
                if self.used >= self.requests:
                    raise BudgetExceeded(f"request limit reached: {self.requests}")
                if self.charged + upper > self.tokens:
                    raise BudgetExceeded(f"insufficient token budget for request: {self.tokens}")
                if self.charged + self.reserved + upper <= self.tokens:
                    self.used += 1
                    self.reserved += upper
                    return
                self.condition.wait()

    def settle(self, upper, debit):
        with self.condition:
            self.reserved -= upper
            self.charged += debit
            self.condition.notify_all()
            return self.charged > self.tokens


@dataclass(frozen=True)
class UnitResult:
    stable_identity: str
    translation: Optional[str]
    state: str
    issues: Tuple[QAIssue, ...] = ()


@dataclass(frozen=True)
class BatchRunResult:
    results: Tuple[UnitResult, ...]
    requests: int
    input_tokens: int
    output_tokens: int

    @property
    def failed(self) -> Tuple[UnitResult, ...]:
        return tuple(item for item in self.results if item.state == "failed")


class JsonCheckpoint:
    """Serialize each resource, worker and unit transition under the same lock.

    Coalesce observations and unit updates, but persist planned batches and
    outcomes immediately. A brief replace conflict must not abort paid work.
    """

    DEFAULT_MIN_FLUSH_INTERVAL = 0.5
    _MAX_CONSECUTIVE_FLUSH_FAILURES = 12

    def __init__(self, path: Path, *, min_flush_interval: Optional[float] = None) -> None:
        self.path = Path(path).resolve()
        self.min_flush_interval = (
            self.DEFAULT_MIN_FLUSH_INTERVAL
            if min_flush_interval is None
            else max(0.0, float(min_flush_interval))
        )
        self._last_flush = 0.0
        self._pending_flush = False
        self._flush_failures = 0
        self._flush_degraded = False
        self._last_flush_error = ""
        self._unit_resources: Dict[str, str] = {}
        self._lock = threading.RLock()

        raw = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        if not isinstance(raw, Mapping):
            raise ValueError("checkpoint root must be an object")
        self.units: Dict[str, dict] = dict(raw.get("units", {}))
        self.unit_fingerprints: Dict[str, str] = dict(raw.get("unit_fingerprints", {}))
        self.input_fingerprints = dict(raw.get("input_fingerprints", {}))
        self.batches: List[dict] = list(raw.get("batches", []))
        self.metrics: Dict[str, object] = {
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "translation_units_total": 0,
            "translation_files_total": 0,
            "completed_files": [],
            **dict(raw.get("metrics", {})),
        }
        self.workers: Dict[str, dict] = dict(raw.get("workers", {}))
        self.resources: Dict[str, dict] = dict(raw.get("resources", {}))
        self._batch_sequence = sum(1 for event in self.batches if event.get("state") == "planned")

    def succeeded(self, identity: str) -> Optional[str]:
        with self._lock:
            item = self.units.get(identity)
            if item and item.get("state") == "succeeded":
                value = item.get("translation")
                return value if isinstance(value, str) else None
            return None

    def add_metrics(self, **amounts):
        with self._lock:
            for name, value in amounts.items():
                self.metrics[name] = int(self.metrics.get(name, 0)) + value

    def bind_inputs(self, inputs: Mapping[str, str]) -> None:
        """Bind successful same-run results to their effective translation settings."""
        with self._lock:
            for key, digest in inputs.items():
                if self.succeeded(key) is not None and self.input_fingerprints.get(key) != digest:
                    self.units[key] = dict(state="stale_input", translation=None, issues=[])
                    self.add_metrics(stale_input_invalidated=1)
                self.input_fingerprints[key] = digest
            self._flush(force=True)

    def batch_summary(self) -> Dict[str, int]:
        """Count planned batch sizes, including old events with identities only."""
        with self._lock:
            events = list(self.batches)
        summary: Dict[str, int] = {state: 0 for state in BATCH_STATES}
        planned_sizes = []
        for event in events:
            state = event.get("state")
            if state in summary:
                summary[state] += 1
            if state == "planned":
                size = event.get("size")
                if size is None:  # `size` 之前写的 checkpoint
                    size = len(event.get("identities") or ())
                planned_sizes.append(int(size or 0))
        summary["units_planned"] = sum(planned_sizes)
        summary["largest_batch"] = max(planned_sizes, default=0)
        summary["smallest_batch"] = min(planned_sizes, default=0)
        return summary

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def configure_run(
        self,
        *,
        translation_units_total: int,
        translation_files_total: int,
        resource_units: Optional[Mapping[str, Sequence[str]]] = None,
        unit_fingerprints: Optional[Mapping[str, str]] = None,
    ) -> None:
        with self._lock:
            self.metrics["translation_units_total"] = translation_units_total
            self.metrics["translation_files_total"] = translation_files_total
            if unit_fingerprints:
                # Invalidate before merging so resume still sees the prior source.
                self._invalidate_stale_units(unit_fingerprints)
                self.unit_fingerprints.update(dict(unit_fingerprints))
            if resource_units is not None:
                now = self._now()
                for path, identities in resource_units.items():
                    previous = dict(self.resources.get(path, {}))
                    counts = self._resource_counts(path, list(identities), previous)
                    self.resources[path] = {
                        "state": previous.get("state", "queued"),
                        "worker_id": previous.get("worker_id"),
                        **counts,
                        "batch_id": previous.get("batch_id"),
                        "batch_state": previous.get("batch_state"),
                        "reason": previous.get("reason", ""),
                        "started_at": previous.get("started_at"),
                        "completed_at": previous.get("completed_at"),
                        "updated_at": now,
                    }
            self._flush(force=True)

    def _resource_counts(
        self, path: str, identities: Sequence[str], previous: Optional[dict] = None
    ) -> dict:
        """Bind units on both entry paths. Only configure_run replays unit state."""
        counts = Counter()
        for identity in identities:
            self._unit_resources[identity] = path
            if previous is not None:
                unit = self.units.get(identity) or {}
                counts[str(unit.get("state", "pending"))] += 1
        prior = previous or {}
        return {
            "units_total": len(identities),
            **{key: counts[state] for state, key in _UNIT_COUNTERS.items()},
            **{key: int(prior.get(key) or 0) for key in _RESOURCE_COUNTERS},
        }

    def start_resource(
        self,
        worker_id: str,
        resource_path: str,
        identities: Sequence[str],
    ) -> None:
        with self._lock:
            now = self._now()
            counts = self._resource_counts(resource_path, identities)
            resource = self.resources.setdefault(resource_path, counts)
            resource.update(
                state="running",
                worker_id=worker_id,
                batch_id=None,
                batch_state=None,
                reason="",
                started_at=resource.get("started_at") or now,
                completed_at=None,
                updated_at=now,
            )
            self._update_worker(worker_id, resource_path, "running", now)
            self._flush(force=True)

    def start_batch(
        self,
        identities: Sequence[str],
        *,
        resource_path: str,
        worker_id: str,
    ) -> str:
        with self._lock:
            self._batch_sequence += 1
            batch_id = f"batch-{self._batch_sequence:06d}"
        self.record_batch(
            identities,
            "planned",
            batch_id=batch_id,
            resource_path=resource_path,
            worker_id=worker_id,
        )
        return batch_id

    def record_batch(
        self,
        identities: Sequence[str],
        state: str,
        reason: str = "",
        *,
        batch_id: Optional[str] = None,
        resource_path: str = "",
        worker_id: str = "translation-0",
        request_delta: int = 0,
        reserved_tokens: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        if state not in BATCH_STATES:
            raise ValueError(f"unknown batch state: {state}")
        with self._lock:
            now = self._now()
            usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
            event = {
                "batch_id": batch_id,
                "size": len(identities),
                "resource_path": resource_path,
                "worker_id": worker_id,
                "state": state,
                "reason": reason,
                **usage,
                "timestamp": now,
            }
            # Avoid repeating the full identity list on every observation.
            if state == "planned":
                event["identities"] = list(identities)
            self.batches.append(event)
            if reserved_tokens:
                # The provider may receive this request before we ever see its response.
                # Persist a conservative charge together with the submission counter.
                self.metrics.setdefault("budget_tokens", int(self.metrics["input_tokens"]) + int(self.metrics["output_tokens"]))
                self.add_metrics(budget_tokens=reserved_tokens, estimated_requests=1)
            for field, delta in (("requests", request_delta), *usage.items()):
                self.metrics[field] = int(self.metrics.get(field, 0)) + delta
            batch = {"batch_id": batch_id, "batch_state": state}
            self._update_worker(
                worker_id, resource_path, "running", now, batch_size=event["size"], **batch
            )
            if resource_path:
                resource = self.resources.setdefault(resource_path, {})
                resource.update(
                    state="running", worker_id=worker_id, **batch, reason=reason, updated_at=now
                )
                # Resource request counts follow submissions, even if a caller
                # explicitly passes a different global request_delta.
                if state == "planned":
                    resource["batches_total"] = int(resource.get("batches_total") or 0) + 1
                elif state == "submitted":
                    resource["requests"] = int(resource.get("requests") or 0) + 1
                for field, delta in usage.items():
                    resource[field] = int(resource.get(field) or 0) + delta
            self._flush(force=bool(reserved_tokens) or state in _DURABLE_BATCH_STATES)
            if reserved_tokens and self._pending_flush:
                self.add_metrics(requests=-request_delta, budget_tokens=-reserved_tokens, estimated_requests=-1)
                if resource_path:
                    resource["requests"] -= 1
                event.update(state="retryable", reason="checkpoint reservation failed")
                raise AtomicWriteError("Cannot persist request budget before provider submission")

    def _update_worker(self, worker_id: str, path: str, state: str, now: str, **batch) -> None:
        # Replace stale batch fields under the caller's lock. Each caller
        # still chooses whether this state requires an immediate flush.
        self.workers[worker_id] = {
            "state": state,
            "resource_path": path,
            "batch_id": None,
            "batch_size": 0,
            "batch_state": None,
            **batch,
            "updated_at": now,
        }

    def set_worker(
        self,
        worker_id: str,
        *,
        state: str,
        resource_path: str = "",
        batch_id: Optional[str] = None,
        batch_size: int = 0,
    ) -> None:
        with self._lock:
            self._update_worker(
                worker_id, resource_path, state, self._now(),
                batch_id=batch_id, batch_size=batch_size,
            )
            self._flush()

    def complete_resource(self, worker_id: str, resource_path: str) -> None:
        self._finish_resource(worker_id, resource_path, failed=False)

    def fail_resource(self, worker_id: str, resource_path: str, reason: str) -> None:
        self._finish_resource(worker_id, resource_path, failed=True, reason=reason)

    def _finish_resource(self, worker_id: str, path: str, *, failed: bool, reason: str = "") -> None:
        with self._lock:
            now = self._now()
            resource = self.resources.setdefault(path, {})
            if failed:
                # Preserve the current batch ID for diagnosing the exception.
                state = "failed"
                batch = {"batch_state": "failed", "reason": reason}
            else:
                completed = set(self.metrics.get("completed_files", []))
                completed.add(path)
                self.metrics["completed_files"] = sorted(completed)
                failures = int(resource.get("units_failed") or 0)
                state = "completed_with_failures" if failures else "completed"
                batch = {"batch_id": None, "batch_state": None}
            resource.update(
                state=state, worker_id=worker_id, **batch, completed_at=now, updated_at=now
            )
            if failed:
                self._update_worker(
                    worker_id, path, "failed", now, batch_id=resource.get("batch_id"), **batch
                )
                self._flush_best_effort()
            else:
                self._update_worker(worker_id, path, "idle", now)
                self._flush(force=True)

    def _invalidate_stale_units(self, fingerprints: Mapping[str, str]) -> None:
        """Invalidate previously successful units under the configure_run lock."""
        stale = 0
        for identity, fingerprint in fingerprints.items():
            previous = self.unit_fingerprints.get(identity)
            if previous is None or previous == fingerprint:
                continue
            item = self.units.get(identity)
            if not item or item.get("state") != "succeeded":
                continue
            self.units[identity] = {
                "state": "stale_source",
                "translation": None,
                "issues": [],
            }
            stale += 1
        if stale:
            # 计入 metrics 而不是只打日志：一次恢复作废了多少条已付费译文，
            # 是运维判断「这次恢复到底省了多少」的唯一依据。
            self.metrics["stale_source_invalidated"] = int(
                self.metrics.get("stale_source_invalidated", 0)
            ) + stale

    def record_result(self, result: UnitResult) -> None:
        with self._lock:
            previous = self.units.get(result.stable_identity) or {}
            self.units[result.stable_identity] = {
                "state": result.state,
                "translation": result.translation,
                "issues": [asdict(issue) for issue in result.issues],
            }
            resource_path = self._unit_resources.get(result.stable_identity)
            if resource_path:
                resource = self.resources.setdefault(resource_path, {})
                for state, field in _UNIT_COUNTERS.items():
                    if previous.get("state") == state:
                        resource[field] = max(0, int(resource.get(field) or 0) - 1)
                    if result.state == state:
                        resource[field] = int(resource.get(field) or 0) + 1
                resource["updated_at"] = self._now()
            self._flush()

    def _flush(self, *, force: bool = False) -> None:
        """Retry transient write failures on the next flush, retaining pending state."""
        now = time.monotonic()
        if not force and (now - self._last_flush) < self.min_flush_interval:
            self._pending_flush = True
            return
        try:
            AtomicIO.write_json(
                self.path,
                {
                    "schema_version": 3,
                    "units": self.units,
                    "unit_fingerprints": self.unit_fingerprints,
                    "input_fingerprints": self.input_fingerprints,
                    "batches": self.batches,
                    "metrics": self.metrics,
                    "workers": self.workers,
                    "resources": self.resources,
                },
            )
        except AtomicWriteError as exc:
            self._flush_failures += 1
            self._flush_degraded = True
            self._last_flush_error = str(exc)
            # 状态没落盘 —— 必须保持 pending，否则下一次合并窗口会以为
            # 「已经写过了」而永远不补。
            self._pending_flush = True
            self.metrics["checkpoint_degraded"] = True
            self.metrics["checkpoint_flush_failures"] = self._flush_failures
            self.metrics["checkpoint_last_error"] = self._last_flush_error
            if self._flush_failures >= self._MAX_CONSECUTIVE_FLUSH_FAILURES:
                raise
            return
        self._last_flush = now
        self._pending_flush = False
        self._flush_failures = 0
        if self._flush_degraded:
            # 恢复了也要留痕：面板不能显示「一切正常」而抹掉中间那段窗口。
            self._flush_degraded = False
            self.metrics["checkpoint_degraded"] = False
            self.metrics["checkpoint_recovered_after_failures"] = True

    def flush_now(self) -> None:
        """强制落盘一次（外部调用点，例如批次收尾）。"""
        with self._lock:
            self._flush(force=True)

    def _flush_best_effort(self) -> None:
        # Failure reporting and finalization must preserve the original error.
        # _flush has already recorded the failure and kept the snapshot pending.
        try:
            self._flush(force=True)
        except AtomicWriteError:
            pass

    def finalize(self) -> None:
        """Flush pending results even on exceptional exits."""
        with self._lock:
            if self._pending_flush:
                self._flush_best_effort()


Validator = Callable[[TranslationUnit, str], Tuple[QAIssue, ...]]
_RecordBatch = Callable[..., None]


class BatchOrchestrator:
    """Run one resource in source order, recovering successes from its checkpoint."""

    def __init__(
        self,
        provider: TranslationProvider,
        composer: PromptComposer,
        checkpoint: JsonCheckpoint,
        *,
        validator: Optional[Validator] = None,
        parser: Optional[ResponseParser] = None,
        validation_rule: Optional[ValidationRule] = None,
        max_transient_retries: int = 2,
        max_requests: int = 128,
        # 读超时缩批的深度上限。97 条二分到 1 条要 7 层；给 8 层留余量，
        # 同时最坏情况的请求总数仍受 max_requests 约束。
        max_timeout_splits: int = 8,
        max_total_tokens: int = 1_000_000,
        execution_budget: Optional[ExecutionBudget] = None,
        context_window: int = 32_000,
        max_output_tokens: int = 4_096,
        token_counter: TokenCounter = conservative_token_count,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.provider = provider
        self.composer = composer
        self.checkpoint = checkpoint
        self.parser = parser or ResponseParser()
        self.validator = validator
        # Translation and final QA must share project rules and adapter syntax.
        self.validation_rule = validation_rule or ValidationRule()
        self._placeholder_rules: Dict[str, PlaceholderRule] = {}
        self.placeholder_maps: Dict[str, PlaceholderMap] = {}
        # stable_identity -> 掩码后仍「像占位符」的片段，说明有语法没被覆盖。
        self.unknown_placeholders: Dict[str, Tuple[str, ...]] = {}
        self.max_transient_retries = max_transient_retries
        self.max_requests = max_requests
        if max_timeout_splits < 0:
            raise ValueError("max_timeout_splits must not be negative")
        self.max_timeout_splits = max_timeout_splits
        self.max_total_tokens = max_total_tokens
        self.budget = execution_budget or ExecutionBudget(max_requests, max_total_tokens)
        self._batch_worker = threading.local()
        self._usage_lock = threading.Lock()
        self.batch_planner = TokenBudgetBatchPlanner(
            composer,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            count_tokens=token_counter,
        )
        self.sleep = sleep
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def _placeholder_rule_for(self, adapter_id: str) -> PlaceholderRule:
        rule = self._placeholder_rules.get(adapter_id)
        if rule is None:
            # Protect literal protocol markers as data using the same lossless map as game tokens.
            rule = PlaceholderRule.for_adapter(
                adapter_id, project_extra=(r"---END---", r"(?m:^[ \t]*\[\d+\])"),
            )
            self._placeholder_rules[adapter_id] = rule
        return rule

    def run(
        self,
        units: Sequence[TranslationUnit],
        *,
        resource_path: Optional[str] = None,
        worker_id: str = "translation-0",
        parallelism: int = 1,
    ) -> BatchRunResult:
        active_path = resource_path or self._resource_label(units)
        self._resource_path = active_path
        self._worker_id = worker_id
        identities = [unit.stable_identity for unit in units]
        self.checkpoint.start_resource(worker_id, active_path, identities)
        results: Dict[str, UnitResult] = {}
        pending = []
        for unit, identity in zip(units, identities):
            hit = self._resume(identity)
            if hit is None:
                pending.append(self._mask(unit, identity))
            else:
                results[identity] = hit

        if results:
            self.checkpoint.add_metrics(checkpoint_hits=len(results))
        resource_failed = False
        try:
            batches = self.batch_planner.plan(pending)
            if len(batches) > 1 and parallelism > 1:
                self._parallel(batches, min(parallelism, len(batches)), results)
            else:
                for batch in batches:
                    for result in self._run_planned(batch):
                        results[result.stable_identity] = result
        except BudgetExceeded as exc:
            # Earlier siblings in a split may have succeeded before the
            # top-level batch could return. Preserve those paid results.
            issue = QAIssue("budget_exceeded", "error", str(exc), {})
            for unit in pending:
                identity = unit.stable_identity
                if identity not in results:
                    results[identity] = self._resume(identity) or self._fail_unit(identity, (issue,))
        except Exception as exc:
            resource_failed = True
            self.checkpoint.fail_resource(worker_id, active_path, str(exc))
            raise
        finally:
            if not resource_failed:
                self.checkpoint.complete_resource(worker_id, active_path)
        ordered = tuple(results[unit.stable_identity] for unit in units)
        return BatchRunResult(
            ordered, self.requests, self.input_tokens, self.output_tokens
        )

    def _parallel(self, batches, width, results):
        # One coordinator owns resource lifetime and checkpoint finalization.
        # Lanes claim only disjoint initial batches. Splits stay in the same lane.
        iterator = iter(batches)
        lock = threading.Lock()
        stopped = threading.Event()

        def lane(index):
            worker = self._worker_id if not index else f"{self._worker_id}-batch-{index}"
            self._batch_worker.name = worker
            try:
                while not stopped.is_set():
                    with lock:
                        batch = next(iterator, None)
                    if batch is None:
                        break
                    values = self._run_planned(batch)
                    with lock:
                        results.update((v.stable_identity, v) for v in values)
            except BaseException:
                stopped.set()
                raise
            finally:
                self.checkpoint.set_worker(worker, state="idle")

        with ThreadPoolExecutor(max_workers=width, thread_name_prefix="localizer-batch") as pool:
            futures = [pool.submit(lane, i) for i in range(width)]
            errors = [error for f in futures if (error := f.exception()) is not None]
            if errors:
                raise next((e for e in errors if not isinstance(e, BudgetExceeded)), errors[0])

    @staticmethod
    def _resource_label(units: Sequence[TranslationUnit]) -> str:
        paths = sorted({unit.relative_path for unit in units})
        if not paths:
            return ""
        return paths[0] if len(paths) == 1 else "<multiple resources>"

    def _resume(self, identity: str) -> Optional[UnitResult]:
        text = self.checkpoint.succeeded(identity)
        return None if text is None else UnitResult(identity, text, "succeeded")

    def _mask(self, unit: TranslationUnit, identity: str) -> TranslationUnit:
        rule = self._placeholder_rule_for(unit.adapter_id)
        masked = rule.mask(unit.source_text, namespace=identity)
        self.placeholder_maps[identity] = masked
        unknown = rule.find_unmasked_candidates(masked.masked_text)
        if unknown:
            self.unknown_placeholders[identity] = unknown
        return replace(unit, source_text=masked.masked_text, placeholders=masked.tokens)

    def _run_planned(self, units: Tuple[TranslationUnit, ...]) -> Tuple[UnitResult, ...]:
        estimate = self.batch_planner.estimate(units)
        if estimate.fits:
            return self._process(units)
        return self._fail_all(
            units,
            "single unit exceeds provider token budget: "
            f"input={estimate.input_tokens}/{estimate.input_budget}, "
            f"estimated_output={estimate.output_tokens}/{estimate.output_budget}",
        )

    def _start_batch(self, units: Sequence[TranslationUnit]) -> _RecordBatch:
        """Bind all attempts to the same checkpoint batch and worker."""
        identities = [unit.stable_identity for unit in units]
        context = {"resource_path": self._resource_path,
                   "worker_id": getattr(self._batch_worker, "name", self._worker_id)}
        batch_id = self.checkpoint.start_batch(identities, **context)
        return partial(self.checkpoint.record_batch, identities, batch_id=batch_id, **context)

    def _request(
        self, units: Tuple[TranslationUnit, ...], record: _RecordBatch, *, prompt: str
    ) -> ParsedResponse:
        """One billable attempt. Persist usage before checking limits or parsing."""
        upper = self.batch_planner.count_tokens(prompt) + self.batch_planner.max_output_tokens
        self.budget.reserve(upper)
        started = time.monotonic()
        debit, estimated, submitted = 0, True, False
        try:
            record("submitted", request_delta=1, reserved_tokens=upper)
            debit, submitted = upper, True
            with self._usage_lock:
                self.requests += 1
            response = self.provider.translate(prompt, units)
            with self._usage_lock:
                self.input_tokens += response.usage.input_tokens
                self.output_tokens += response.usage.output_tokens
            if response.usage.input_tokens > 0 and response.usage.output_tokens > 0:
                debit = response.usage.input_tokens + response.usage.output_tokens
                estimated = False
        finally:
            exceeded = self.budget.settle(upper, debit)
            if submitted:
                self.checkpoint.add_metrics(request_ms=round((time.monotonic() - started) * 1000),
                                            budget_tokens=debit - upper, estimated_requests=int(estimated) - 1)
        record(
            "received",
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        if exceeded:
            raise BudgetExceeded(f"token limit exceeded: {self.budget.tokens}")
        parsed = self.parser.parse(response, len(units))
        record("parsed")
        return parsed

    def _process(
        self,
        units: Tuple[TranslationUnit, ...],
        *,
        corrections: Optional[Mapping[str, Correction]] = None,
        timeout_splits_left: Optional[int] = None,
    ) -> Tuple[UnitResult, ...]:
        """Keep transport retries and protocol repair independent within one plan.

        Read-timeout bisection passes its remaining depth to both halves.
        Protocol, size and QA retries start their own timeout budgets.
        """
        if not units:
            return ()
        if timeout_splits_left is None:
            timeout_splits_left = self.max_timeout_splits
        record = self._start_batch(units)
        repair = False
        transient_attempt = 0
        child_budget = None
        while True:
            prompt = self.batch_planner.request_prompt(units, repair=repair, corrections=corrections)
            if prompt is None:
                reason = "prompt with repair instructions exceeds the provider input budget"
                record("split_required", reason)
                break
            try:
                parsed = self._request(units, record, prompt=prompt)
            except TransientProviderError as exc:
                transient_attempt += 1
                if transient_attempt <= self.max_transient_retries:
                    record("retryable", str(exc))
                    self.sleep(float(2 ** (transient_attempt - 1)))
                    continue
                if not isinstance(exc, ReadTimeoutError) or len(units) == 1:
                    reason = f"provider transient retries exhausted: {exc}"
                    return self._fail_all(units, reason, record)
                if timeout_splits_left <= 0:
                    reason = f"read timeout and bisection budget exhausted: {exc}"
                    return self._fail_all(units, reason, record)
                child_budget = timeout_splits_left - 1
                reason = f"read timeout on {len(units)} units: {exc}"
                record("split_required", reason)
            except (NumberingError, ResponseProtocolError) as exc:
                if not repair and not isinstance(exc, TruncatedResponse):
                    repair = True
                    record("retryable", str(exc))
                    continue
                reason = str(exc)
                record("split_required", reason)
            except PermanentProviderError as exc:
                if not _is_oversized_request(exc):
                    return self._fail_all(units, str(exc), record)
                # Historical 413 checkpoints go directly to child plans.
                reason = f"oversized request: {exc}"
            else:
                return self._finish_batch(units, parsed.translations, record, qa_retry=corrections is not None)
            break

        if len(units) == 1:
            return self._fail_all(units, reason, record)
        midpoint = len(units) // 2
        return tuple(
            result
            for half in (units[:midpoint], units[midpoint:])
            for result in self._process(half, corrections=corrections, timeout_splits_left=child_budget)
        )

    def _finish_batch(
        self,
        units: Tuple[TranslationUnit, ...],
        translations: Sequence[str],
        record: _RecordBatch,
        *,
        qa_retry: bool,
    ) -> Tuple[UnitResult, ...]:
        """Checkpoint successes before retrying only the units that failed QA."""
        successes: List[UnitResult] = []
        failed_units: List[TranslationUnit] = []
        failed_issues: Dict[str, Tuple[QAIssue, ...]] = {}
        corrections = {}
        for unit, translation in zip(units, translations):
            normalized, issues = self._validate_and_restore(unit, translation)
            if any(issue.severity == "error" for issue in issues):
                failed_units.append(unit)
                failed_issues[unit.stable_identity] = issues
                corrections[unit.stable_identity] = Correction(
                    tuple(dict.fromkeys(issue.code for issue in issues if issue.severity == "error")),
                    translation,
                )
                continue
            result = UnitResult(unit.stable_identity, normalized, "succeeded", issues)
            self.checkpoint.record_result(result)
            successes.append(result)
        record("validated")
        if not failed_units:
            record("succeeded")
            return tuple(successes)
        retried = []
        if not qa_retry:
            record("split_required", f"content QA retry for {len(failed_units)} unit(s)")
            retried = list(self._process(tuple(failed_units), corrections=corrections))

        # Account for every missing result, including the terminal retry.
        retry_ids = {item.stable_identity for item in retried}
        for unit in failed_units:
            identity = unit.stable_identity
            if identity not in retry_ids:
                retried.append(self._fail_unit(identity, failed_issues[identity]))
        if qa_retry:
            record("failed", "content QA retry failed")
        return tuple(successes + retried)

    def _fail_unit(self, identity: str, issues: Tuple[QAIssue, ...]) -> UnitResult:
        result = UnitResult(identity, None, "failed", issues)
        self.checkpoint.record_result(result)
        return result

    def _fail_all(
        self,
        units: Sequence[TranslationUnit],
        reason: str,
        record: Optional[_RecordBatch] = None,
    ) -> Tuple[UnitResult, ...]:
        issue = QAIssue("translation_failed", "error", reason, {})
        results = tuple(self._fail_unit(unit.stable_identity, (issue,)) for unit in units)
        if record is None:
            # An over-budget plan records unit failures before opening its batch.
            record = self._start_batch(units)
        record("failed", reason)
        return results

    def _validate_and_restore(
        self, unit: TranslationUnit, translation: str
    ) -> Tuple[str, Tuple[QAIssue, ...]]:
        placeholder_map = self.placeholder_maps[unit.stable_identity]
        placeholder_rule = self._placeholder_rule_for(unit.adapter_id)
        issues = list(
            self.validation_rule.validate_masked_translation(
                translation, placeholder_map
            )
        )
        normalized = translation
        if not any(issue.code == "placeholder_mismatch" for issue in issues):
            normalized = placeholder_rule.restore(translation, placeholder_map)
        summary = self.validation_rule.validate_text(
            normalized,
            adapter_id=unit.adapter_id,
            relative_path=unit.relative_path,
        )
        issues.extend(summary.issues)
        unknown = self.unknown_placeholders.get(unit.stable_identity, ())
        if unknown:
            # warning 而非 error：探测式必然宽于真实语法，用它阻断发布会误伤。
            # 它的价值是让「有语法没被识别」这件事在 QA 报告里可见，
            # 而不是像现在这样零匹配 + round_trip 恒真地静默通过。
            issues.append(
                QAIssue(
                    "unknown_placeholder",
                    "warning",
                    "source contains placeholder-like syntax no rule recognises",
                    {"fragments": list(unknown)},
                )
            )
        original_source = placeholder_rule.restore(unit.source_text, placeholder_map)
        # 纯占位符/纯符号条目（$VALUE$、纯数字、纯人名）本来就不该被翻译，
        # 译文与源文必然相同。任何键值型格式都有这类条目，判 untranslated
        # 会大批误报并直接阻断 release。
        # unit.source_text 在批次里已经是掩码后的形态，直接用掩码版判据。
        if has_meaningful_text(unit.source_text) and summary.text.strip() == original_source.strip():
            issues.append(
                QAIssue(
                    "untranslated",
                    "error",
                    "translation is identical to source text",
                    {},
                )
            )
        # restore 之后再扫一遍残留的占位符 token 变体。
        # find_tokens 的多重集比较只认严格半角小写形式：模型把占位符写成
        # 【PH_xxx_0】同时又保留一份半角的，两边计数仍然 1:1 相等，
        # restore 也不认识全角那份，字面量就这样直达 .mo。
        residue = placeholder_rule.find_token_residue(summary.text)
        if residue:
            issues.append(
                QAIssue(
                    "placeholder_variant_residue",
                    "error",
                    "placeholder token survived restore in a variant form",
                    {"fragments": list(residue)},
                )
            )
        for term in self.composer.terms.get(unit.stable_identity, ()):
            if term.is_violated_by(original_source, summary.text, relative_path=unit.relative_path):
                issues.append(QAIssue(
                    "glossary_violation", "error", "reviewed glossary target is missing",
                    {"source_term": term.source, "required_target": term.target},
                ))
        if self.validator is not None:
            issues.extend(self.validator(unit, summary.text))
        return summary.text, tuple(issues)
