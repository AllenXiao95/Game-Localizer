from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from queue import SimpleQueue
from typing import Mapping, Optional, Sequence, Tuple

from localizer.adapters.providers.openai_compatible import (
    OpenAICompatibleProvider,
    OpenAICompatibleSettings,
)
from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMEntry
from localizer.adapters.storage.glossary import GlossaryRepository, GlossaryTerm
from localizer.application.batch_orchestrator import (
    BatchOrchestrator,
    ExecutionBudget,
    JsonCheckpoint,
    UnitResult,
)
from localizer.application.local_build import (
    BuildMode,
    LocalBuildPipeline,
    LocalBuildResult,
    ResourceBuild,
    resolve_run_output,
)
from localizer.application.prompt import PromptComposer, terms_for_units
from localizer.application.prompt_bundle import baseline_status, bundle_manifest, material_text, read_materials
from localizer.application.quality_gate import (
    PROVENANCE_THIS_RUN,
    LegacyDebtBaseline,
    QualityGate,
)
from localizer.application.resource_inventory import inspect_resources
from localizer.application.token_budget import TokenCounter
from localizer.application.translation_evidence import (
    TranslationEvidenceStore,
    aggregate_execution_metrics,
    normalize_execution_record,
)
from localizer.application.translation_plan import TranslationPlan, TranslationPlanner
from localizer.config.models import ProjectConfig, _model_data
from localizer.domain.translation_unit import TranslationUnit
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.infrastructure.token_counting import (
    build_token_counter,
    warm_up_token_counter,
)
from localizer.infrastructure.workspace import validate_run_id
from localizer.ports.provider import TranslationProvider
from localizer.rules.loader import load_filter_rules, load_validation_rule
from localizer.rules.validation import ValidationRule


class StaleFormalEntryError(RuntimeError):
    """已有正式译文的源文发生变化，TM 拒绝写入新机器译文。"""

    def __init__(self, message: str, identities: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.identities = tuple(str(value) for value in identities if value)


@dataclass(frozen=True)
class RebuildPlan:
    """父运行的复用计划。生成它不需要任何 Provider 调用。"""

    parent_run_id: str
    # 真正提供可复用机器结果的 checkpoint。通常等于 parent_run_id；如果选中的
    # 最新运行没有调用 Provider，则沿运行谱系回溯到最近的物化 checkpoint。
    reuse_checkpoint_run_id: str
    # 从 reuse checkpoint 直接复用的译文。
    reused: Mapping[str, str]
    # 仍然要送模型的坐标。
    retry: Tuple[str, ...]
    # 父运行成功、但源文已经变了 —— 不能复用，必须重译。
    stale: Tuple[str, ...]
    # 已经由人工定稿、这次连模型都不用调的坐标。
    resolved_by_human: Tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "parent_run_id": self.parent_run_id,
            "reuse_checkpoint_run_id": self.reuse_checkpoint_run_id,
            "reused": len(self.reused),
            "retried": len(self.retry),
            "stale": len(self.stale),
            "resolved_by_human": len(self.resolved_by_human),
        }


class IncompatibleParentRun(RuntimeError):
    """父运行与当前配置不兼容，复用它的译文不安全。"""


@dataclass(frozen=True)
class ProjectRunResult:
    build: LocalBuildResult
    extracted_units: int
    tm_hits: int
    machine_successes: int
    failed_units: int
    rebuild: Optional[RebuildPlan] = None


@dataclass(frozen=True)
class ResourceQueueItem:
    """Schedule by estimated work and collect by original index."""

    original_index: int
    group: Tuple[TranslationUnit, ...]
    relative_path: str
    estimated_work: int
    remaining_units: int
    estimate_kind: str


_ResourceGroup = Tuple[ResourceBuild, Tuple[TranslationUnit, ...]]


class _Run:
    """State of one invocation. Only the coordinator stages translations and failures."""

    def __init__(
        self, run_id: str, mode: BuildMode, plan: TranslationPlan,
        rebuild: Optional[RebuildPlan], rule: ValidationRule, terms: Tuple[GlossaryTerm, ...],
    ) -> None:
        self.run_id = run_id
        self.mode = mode
        self.plan = plan
        self.rebuild = rebuild
        self.rule = rule
        self.terms = terms
        self.checkpoint: Optional[JsonCheckpoint] = None
        self.extracted = sum(len(resource.units) for resource in plan.resources)

        # Reused translations face the same zero-tolerance QA as fresh output.
        self.reused = rebuild.reused if rebuild is not None else {}
        # A failed retry must never fall back to a withheld embedded value during rendering.
        self.translations = {**dict.fromkeys(plan.withheld, ""), **plan.translations, **self.reused}
        self.provenance = dict(plan.provenance)
        self.provenance.update(dict.fromkeys(self.reused, PROVENANCE_THIS_RUN))
        self.units: dict[str, TranslationUnit] = {}
        self.provider_units = 0
        self.provider_files: set[str] = set()
        for unit in plan.pending:
            key = unit.stable_identity
            self.units[key] = unit
            if key not in self.reused:
                self.provider_units += 1
                self.provider_files.add(unit.relative_path)

        self.staged: list[TMEntry] = []
        self.machine_successes = 0
        self.failed: list[str] = []
        self.causes: dict[str, dict] = {}

    def configure(self, checkpoint: JsonCheckpoint) -> list[_ResourceGroup]:
        """Materialize every candidate. Queue only work left after parent reuse."""
        self.checkpoint = checkpoint
        resource_units = {}
        groups = []
        reused_paths = []
        for resource in self.plan.resources:
            selected = [
                (key, self.units[key]) for unit in resource.units
                if (key := unit.stable_identity) in self.units
            ]
            if not selected:
                continue
            _, first = selected[0]
            path = first.relative_path
            resource_units[path] = [key for key, _unit in selected]
            pending = tuple(unit for key, unit in selected if key not in self.reused)
            if pending:
                groups.append((resource, pending))
            else:
                reused_paths.append(path)

        checkpoint.configure_run(
            translation_units_total=len(self.plan.pending),
            translation_files_total=len(groups) + len(reused_paths),
            resource_units=resource_units,
            unit_fingerprints={key: unit.source_fingerprint for key, unit in self.units.items()},
        )
        if self.reused:
            for key, translation in self.reused.items():
                checkpoint.record_result(UnitResult(key, translation, "succeeded"))
            for path in reused_paths:
                checkpoint.complete_resource("rebuild-reuse", path)
            checkpoint.flush_now()
        return groups

    def record_failure(self, result: UnitResult) -> None:
        # Preserve the original provider/QA cause even when build reports an empty translation.
        self.failed.append(result.stable_identity)
        self.causes[result.stable_identity] = {
            "state": result.state,
            "issues": [
                {"code": issue.code, "severity": issue.severity, "message": issue.message}
                for issue in result.issues
            ],
        }

    def save_evidence(self, root: Path, lineage: Tuple[str, ...]) -> dict:
        """Keep current-run diagnostics separate from deduplicated public totals."""
        raw = dict(self.checkpoint.metrics) if self.checkpoint else aggregate_execution_metrics(())
        worked = int(raw.get("requests", 0) or 0) > 0
        files = sorted(self.provider_files) if worked else []
        current = {
            **raw,
            "translation_units_total": self.provider_units if worked else 0,
            "translation_files_total": len(files),
        }
        if files:
            current["translation_files"] = files
        record = normalize_execution_record(self.run_id, current, translation_files=files)
        store = TranslationEvidenceStore(root)
        records = []
        if self.rebuild:
            records.extend(store.inherited_for_rebuild(
                parent_run_id=self.rebuild.parent_run_id,
                reuse_checkpoint_run_id=self.rebuild.reuse_checkpoint_run_id,
                lineage=lineage,
                reused_count=len(self.reused),
            ))
        if record["requests"] > 0:
            records.append(record)
        if self.checkpoint is not None or records:
            records = list(store.save(self.run_id, records))
        return {
            "translation_metrics": {**raw, **aggregate_execution_metrics(records)},
            "translation_metrics_current_run": current,
            "translation_evidence_runs": records,
            "translation_metrics_scope": "contributing_run_execution",
        }


def _read_parent(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise IncompatibleParentRun(f"无法读取运行谱系：{path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise IncompatibleParentRun(f"运行快照不是 JSON 对象：{path}")
    return str(payload.get("parent_run_id") or "").strip()


class ProviderSetupRequired(ValueError):
    """Generated projects may run entirely from TM before configuring a provider."""


class ProjectRunner:
    def __init__(
        self,
        config: ProjectConfig,
        *,
        provider: Optional[TranslationProvider] = None,
    ) -> None:
        self.config = config
        self._token_counter = None
        self._provider_setup_required = provider is None and config.provider.needs_setup
        self.provider = provider or OpenAICompatibleProvider(
            OpenAICompatibleSettings(
                base_url=config.provider.base_url,
                api_key_env=config.provider.api_key_env,
                model=config.provider.model,
                temperature=config.provider.temperature,
                timeout_seconds=config.provider.timeout_seconds,
                max_output_tokens=config.provider.max_output_tokens,
                custom_parameters=config.provider.custom_parameters,
            )
        )

    def prepare_translation_runtime(self):
        """Initialize local runtime dependencies before any worker claims a file."""

        if self._provider_setup_required:
            raise ProviderSetupRequired(
                "仍有待译条目。可先接入已有汉化，或在「项目配置」中设置服务地址、模型和密钥环境变量名"
                "（provider.base_url、provider.model、provider.api_key_env）。"
            )
        if self._token_counter is None:
            counter = build_token_counter(
                self.config.provider.tokenizer,
                self.config.cache.tokenizers,
            )
            warm_up_token_counter(counter)
            self._token_counter = counter
        return self._token_counter

    def plan(self) -> TranslationPlan:
        """构建 WebUI 预检与正式执行共同使用的只读翻译计划。"""
        materials = read_materials(self.config)
        with SQLiteTranslationMemory(self.config.tm.database, read_only=True) as tm:
            return self._plan_with_tm(tm, materials, *self._rules(materials))

    def plan_for_review(self, tm: SQLiteTranslationMemory) -> Tuple[TranslationPlan, LocalBuildPipeline]:
        """Plan and inspect candidate translations with the same rules and TM snapshot."""
        if tm.path != self.config.tm.database.resolve():
            raise ValueError("translation plan requires the configured project TM")
        materials = read_materials(self.config)
        rule, terms = self._rules(materials)
        plan = self._plan_with_tm(tm, materials, rule, terms)
        return plan, LocalBuildPipeline(validation_rule=rule, glossary_terms=terms)

    def _plan_with_tm(
        self, tm: SQLiteTranslationMemory, materials: dict[str, bytes],
        validation_rule: ValidationRule, terms: Tuple[GlossaryTerm, ...],
    ) -> TranslationPlan:
        inventory = inspect_resources(self.config)
        resources = inventory.resources
        if not resources:
            missing = inventory.coverage["unrecognized_files"]
            detail = f" ({len(missing)} unmatched: {', '.join(missing[:5])})" if missing else ""
            raise ValueError(
                f"no supported resources matched source path: {self.config.paths.source}{detail}"
            )
        prompt = self.config.prompt
        use_examples = prompt.tm_references == "reviewed"
        plan = TranslationPlanner(
            tm,
            validation_rule=validation_rule,
            global_exact_match=self.config.tm.global_exact_match,
            context_policy=self.config.tm.context_policy,
            review_threshold=self.config.tm.review_threshold,
            neighbor_context=prompt.neighbor_context == "same_group",
            filter_rules=load_filter_rules(self.config.rules.file, text=material_text(materials["rules"])),
            reference_limit=prompt.reference_limit if use_examples else 0,
            reference_pipeline=LocalBuildPipeline(validation_rule=validation_rule, glossary_terms=terms),
        ).build(resources, revision_materials=self._plan_revision_materials(materials), coverage=inventory.coverage)
        return replace(plan, prompt_bundle_revision=bundle_manifest(self.config, materials)["revision"])

    def _rules(self, materials: dict[str, bytes]) -> Tuple[ValidationRule, Tuple[GlossaryTerm, ...]]:
        # Preflight must catch an invalid glossary even though it only uses the validation rule.
        languages = self.config.languages
        rule = load_validation_rule(self.config.rules.file, source_locale=languages.source,
                                    text=material_text(materials["rules"]))
        return rule, GlossaryRepository(self.config.glossary.file).parse(
            material_text(materials["glossary"]), language_pair=(languages.source, languages.target),
        )

    def _validation_rule_for_test(self):
        return self._validation_rule()

    def _validation_rule(self):
        return load_validation_rule(
            self.config.rules.file, source_locale=self.config.languages.source
        )

    def rebuild_from_run(
        self,
        parent_run_id: str,
        *,
        mode: BuildMode,
        run_id: str,
        plan: Optional[TranslationPlan] = None,
    ) -> ProjectRunResult:
        """父运行保持不可变。子运行只重试未解决的词条，并重新执行完整 QA。"""
        if run_id == parent_run_id:
            raise ValueError("rebuild must create a new run; parent runs are immutable")
        checkpoint_id, parent = self._resolve_parent_checkpoint(parent_run_id)
        active_plan = plan or self.plan()
        rebuild = self._plan_rebuild(parent_run_id, checkpoint_id, parent, active_plan)
        return self.run(mode=mode, run_id=run_id, plan=active_plan, rebuild=rebuild)

    def _resolve_parent_checkpoint(
        self, parent_run_id: str
    ) -> Tuple[str, JsonCheckpoint]:
        """旧版零请求重建没有物化 checkpoint，沿任务快照查找最近的祖先。"""
        try:
            current = validate_run_id(parent_run_id)
        except ValueError as exc:
            raise IncompatibleParentRun(str(exc)) from exc
        visited = {}
        while True:
            if current in visited:
                chain = " -> ".join((*visited, current))
                raise IncompatibleParentRun(
                    f"运行谱系存在循环，无法寻找 checkpoint：{chain}"
                )
            visited[current] = None
            run_path = self._runs_root / current
            checkpoint_path = run_path / "checkpoint.json"
            if checkpoint_path.is_file():
                return current, JsonCheckpoint(checkpoint_path)

            request_path = run_path / "task-request.json"
            if not request_path.is_file():
                chain = " -> ".join(visited)
                raise IncompatibleParentRun(
                    f"运行 {parent_run_id} 及其祖先没有可复用的 checkpoint.json；"
                    f"已检查：{chain}"
                )
            ancestor_raw = _read_parent(request_path)
            if not ancestor_raw:
                chain = " -> ".join(visited)
                raise IncompatibleParentRun(
                    f"运行 {parent_run_id} 没有 checkpoint，且谱系在 {current} 中断；"
                    f"已检查：{chain}"
                )
            try:
                current = validate_run_id(ancestor_raw)
            except ValueError as exc:
                raise IncompatibleParentRun(
                    f"运行谱系包含非法 parent_run_id：{ancestor_raw!r}"
                ) from exc

    def _plan_rebuild(
        self,
        parent_run_id: str,
        reuse_checkpoint_run_id: str,
        parent: JsonCheckpoint,
        active_plan: TranslationPlan,
    ) -> RebuildPlan:
        pending_ids = {unit.stable_identity: unit for unit in active_plan.pending}
        resolved = sorted(
            key for key, entry in parent.units.items()
            if entry.get("state") == "failed" and key not in pending_ids
        )
        reused = {}
        stale = []
        for key, unit in pending_ids.items():
            entry = parent.units.get(key)
            if not entry or entry.get("state") != "succeeded":
                continue
            translation = entry.get("translation")
            recorded = parent.unit_fingerprints.get(key)
            # A successful legacy checkpoint without a fingerprint cannot prove source identity.
            if not isinstance(translation, str) or not translation or recorded is None:
                continue
            if recorded == unit.source_fingerprint:
                reused[key] = translation
            else:
                stale.append(key)
        return RebuildPlan(
            parent_run_id=parent_run_id,
            reuse_checkpoint_run_id=reuse_checkpoint_run_id,
            reused=reused,
            retry=tuple(sorted(pending_ids.keys() - reused.keys())),
            stale=tuple(sorted(stale)),
            resolved_by_human=tuple(resolved),
        )

    @staticmethod
    def _ordered_resource_queue(
        resource_groups: Sequence[_ResourceGroup],
        *,
        checkpoint: JsonCheckpoint,
        token_counter,
    ) -> Tuple[ResourceQueueItem, ...]:
        """Score unfinished work only. Keep each complete group for checkpoint resume."""
        items = []
        for original_index, (_resource, group) in enumerate(resource_groups):
            remaining = tuple(
                unit
                for unit in group
                if checkpoint.succeeded(unit.stable_identity) is None
            )
            try:
                work = sum(max(0, int(token_counter(unit.source_text))) for unit in remaining)
            except Exception:
                # Queue estimation is advisory. The batch planner enforces the real budget.
                work = 0
            fallback = bool(remaining) and work == 0
            items.append(ResourceQueueItem(
                original_index=original_index,
                group=group,
                relative_path=group[0].relative_path,
                estimated_work=len(remaining) if fallback else work,
                remaining_units=len(remaining),
                estimate_kind="pending_units" if fallback else "source_tokens",
            ))
        items.sort(key=lambda item: (-item.estimated_work, item.relative_path, item.original_index))
        return tuple(items)

    def _machine_candidate_entry(
        self, unit: TranslationUnit, translation: str, run_id: str
    ) -> TMEntry:
        """Both parent reuse and fresh output must pass the same guarded TM write."""
        return TMEntry(
            stable_identity=unit.stable_identity,
            project_id=unit.project_id,
            adapter_id=unit.adapter_id,
            relative_path=unit.relative_path,
            logical_key=unit.logical_key,
            source_text=unit.source_text,
            source_fingerprint=unit.source_fingerprint,
            translation=translation,
            origin="machine",
            review_state="unreviewed",
            match_scope="coordinate_exact",
            run_id=run_id,
            model=self.config.provider.model,
            quality_state="passed",
            is_formal=False,
        )

    def run(
        self,
        *,
        mode: BuildMode,
        run_id: str,
        plan: Optional[TranslationPlan] = None,
        rebuild: Optional[RebuildPlan] = None,
    ) -> ProjectRunResult:
        """Validate the output identity before any paid work or checkpoint mutation."""
        resolve_run_output(self.config.paths.output, mode=mode, run_id=run_id)
        materials = read_materials(self.config)
        manifest = bundle_manifest(self.config, materials)
        baseline = baseline_status(self.config, manifest)
        if baseline["status"] == "incomplete":
            raise ValueError("A prompt decision is incomplete. Check the prompt workbench before running.")
        rule, terms = self._rules(materials)
        run = _Run(run_id, mode, plan or self.plan(), rebuild, rule, terms)
        if run.plan.prompt_bundle_revision and run.plan.prompt_bundle_revision != manifest["revision"]:
            raise ValueError("Prompt materials changed. Refresh the translation plan.")
        run.plan.require_resolved_reviews()
        counter = self.prepare_translation_runtime() if run.provider_units else None
        groups: list[_ResourceGroup] = []
        if run.provider_units or rebuild is not None:
            checkpoint = JsonCheckpoint(self._runs_root / run_id / "checkpoint.json")
            if rebuild is not None:
                self._record_lineage(run_id, rebuild)
            groups = run.configure(checkpoint)

        with SQLiteTranslationMemory(self.config.tm.database) as tm:
            if mode is BuildMode.RELEASE:
                self._stage_reused(run)
            if run.provider_units:
                self._translate(run, groups, counter, materials)
            if (bundle_manifest(self.config, read_materials(self.config)) != manifest
                    or baseline_status(self.config, manifest) != baseline):
                raise ValueError("Prompt materials or baseline changed during translation. Refresh the plan.")
            self._commit_candidates(run, tm)
            build = self._build(run, tm, manifest, baseline)
        return ProjectRunResult(
            build, run.extracted, run.plan.tm_hits, run.machine_successes, len(run.failed), rebuild
        )

    def _stage_reused(self, run: _Run) -> None:
        # A zero-provider release must still establish a formal TM baseline (#55).
        for key, translation in run.reused.items():
            unit = run.units.get(key)
            if unit is None:
                raise IncompatibleParentRun(
                    f"rebuild reuse contains an identity outside the active pending plan: {key}"
                )
            run.staged.append(self._machine_candidate_entry(unit, translation, run.run_id))

    def _translate(self, run: _Run, groups: Sequence[_ResourceGroup], counter: TokenCounter,
                   materials: dict[str, bytes]) -> None:
        checkpoint = run.checkpoint
        assert checkpoint is not None
        prompt = self.config.prompt
        template = material_text(materials["prompt"])
        background = material_text(materials.get("background", b""))
        glossary = terms_for_units((unit for _, group in groups for unit in group), run.terms)
        provider = self.config.provider
        concurrency = min(provider.concurrency, 64)
        workers = min(concurrency, len(groups))
        prior = checkpoint.metrics
        budget = ExecutionBudget(provider.run_request_limit or max(16, run.provider_units * 8),
                                 provider.run_token_limit, used=int(prior["requests"]),
                                 charged=int(prior.get("budget_tokens", prior["input_tokens"] + prior["output_tokens"])))
        checkpoint.metrics.update(request_limit=budget.requests, token_limit=budget.tokens)
        # Hash only translation inputs, never keys or raw prompt text in the checkpoint.
        # A user-requested rebuild has its own explicit parent reuse policy.
        profile = sha256(json.dumps([
            "prompt-v2", prompt.neighbor_context, template, background, provider.base_url, provider.model, provider.temperature,
            provider.context_window, provider.max_output_tokens, provider.custom_parameters,
            str(provider.tokenizer), material_text(materials["rules"]),
            prompt.reference_tokens, prompt.reference_limit, self.config.tm.context_policy,
        ], sort_keys=True).encode()).hexdigest()
        inputs = {}
        for _, units in groups:
            for unit in units:
                key = unit.stable_identity
                material = [profile, key, unit.source_fingerprint, unit.source_locale, unit.target_locale,
                            unit.context, unit.plural_index, unit.placeholders, unit.metadata.get("gettext_layout"),
                            [(t.source, t.target) for t in glossary.get(key, ())],
                            [(r.source, r.translation) for r in run.plan.references.get(key, ())],
                            run.plan.neighbors.get(key), str(run.plan.decisions.get(key))]
                inputs[key] = sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
        checkpoint.bind_inputs(inputs)
        queue: SimpleQueue[Optional[ResourceQueueItem]] = SimpleQueue()
        for item in self._ordered_resource_queue(groups, checkpoint=checkpoint, token_counter=counter):
            queue.put(item)
        for _ in range(workers):
            queue.put(None)
        composer = PromptComposer(
            template, background, terms=glossary,
            neighbors=run.plan.neighbors,
            include_catalog=prompt.neighbor_context == "same_group",
            references=run.plan.references if prompt.tm_references == "reviewed" else {},
            reference_limit=prompt.reference_limit, reference_tokens=prompt.reference_tokens,
        )

        def worker(index: int):
            # All workers and in-file lanes draw from one admission budget.
            orchestrator = BatchOrchestrator(
                self.provider, composer, checkpoint, validation_rule=run.rule,
                context_window=provider.context_window,
                max_output_tokens=provider.max_output_tokens,
                token_counter=counter,
                execution_budget=budget,
            )
            completed = {}
            for item in iter(queue.get, None):
                batch = orchestrator.run(
                    item.group, resource_path=item.relative_path, worker_id=f"translation-{index}",
                    parallelism=concurrency if len(groups) == 1 else 1,
                )
                completed[item.original_index] = batch.results
            return completed

        results = {}
        try:
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="localizer-translation"
            ) as pool:
                futures = [pool.submit(worker, index) for index in range(workers)]
                for future in as_completed(futures):
                    results.update(future.result())
        finally:
            # Join all workers before flushing the last window, including on error.
            checkpoint.finalize()

        # Keep TM and QA writes deterministic regardless of worker completion order.
        for index in range(len(groups)):
            for result in results[index]:
                key = result.stable_identity
                unit = run.units[key]
                if result.state != "succeeded" or result.translation is None:
                    run.record_failure(result)
                    continue
                run.translations[key] = result.translation
                run.provenance[key] = PROVENANCE_THIS_RUN
                run.machine_successes += 1
                run.staged.append(self._machine_candidate_entry(unit, result.translation, run.run_id))

    def _commit_candidates(self, run: _Run, tm: SQLiteTranslationMemory) -> None:
        # A guarded upsert can silently reject stale rows. Stop before rendering.
        rejected = tm.upsert_many(run.staged)
        if not rejected:
            return
        preview = ", ".join(sorted(rejected)[:10])
        more = f"（另有 {len(rejected) - 10} 条）" if len(rejected) > 10 else ""
        variant = self.config.active_variant
        variant_hint = f" --variant {variant}" if variant else ""
        raise StaleFormalEntryError(
            f"{len(rejected)} 个坐标在 TM 里已是 formal，但源文已经变了，"
            f"本次翻译结果无法写入：{preview}{more}\n"
            f"这些是上一轮 release 晋升过、之后源文又被改动的条目。"
            f"先用 `localizer review-retire --stale <config>"
            f"{variant_hint}` 预览，再加 `--apply` 清理后恢复同一 run_id。",
            rejected,
        )

    def _build(self, run: _Run, tm: SQLiteTranslationMemory, manifest: dict, prompt_baseline: dict) -> LocalBuildResult:
        lineage = self._run_lineage(run.rebuild.parent_run_id) if run.rebuild else ()
        evidence = run.save_evidence(self._runs_root, lineage)
        baseline = LegacyDebtBaseline.load(self.config.quality_gate.legacy_debt_baseline)
        pipeline = LocalBuildPipeline(
            validation_rule=run.rule, glossary_terms=run.terms, quality_gate=QualityGate(baseline)
        )
        metadata = self._manifest_metadata(run.plan.resources, tm, manifest)
        metadata["prompt_baseline"] = prompt_baseline
        metadata.update(evidence)
        metadata["batch_summary"] = run.checkpoint.batch_summary() if run.checkpoint else {}
        if run.rebuild:
            metadata["rebuild"] = {**run.rebuild.as_dict(), "lineage": list(lineage)}

        build = self.config.build
        return pipeline.build(
            run.plan.resources,
            run.translations,
            mode=run.mode,
            project_id=self.config.project.id,
            run_id=run.run_id,
            output_root=self.config.paths.output,
            failed_unit_identities=run.failed,
            unit_provenance=run.provenance,
            unit_root_causes=run.causes,
            filtered_identities=tuple(run.plan.filtered),
            tm=tm,
            formal_tm_identities=[entry.stable_identity for entry in run.staged],
            manifest_metadata=metadata,
            artifact_options={
                "version": self.config.project.game_version,
                "variant": build.variant,
                "artifact_prefix": build.artifact_prefix,
                "compression": build.compression,
                "encryption": build.encryption,
                "password_env": build.password_env,
                "archive_root": build.archive_root,
                "compatibility_metadata": _model_data(build.compatibility_metadata),
            },
        )

    @property
    def _runs_root(self) -> Path:
        return self.config.paths.workspace / "runs"

    LINEAGE_FILENAME = "run-lineage.json"

    def _record_lineage(self, run_id: str, rebuild: "RebuildPlan") -> None:
        """Persist CLI lineage even when no WebUI task snapshot exists."""
        path = self._runs_root / run_id / self.LINEAGE_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        AtomicIO.write_json(
            path,
            {
                "schema_version": 1,
                "run_id": run_id,
                "parent_run_id": rebuild.parent_run_id,
                "reuse_checkpoint_run_id": rebuild.reuse_checkpoint_run_id,
            },
        )

    def _run_lineage(self, run_id: str, *, limit: int = 32) -> Tuple[str, ...]:
        """Best-effort release history. Only checkpoint resolution is fail-closed."""
        chain = []
        current = run_id
        while current and current not in chain and len(chain) < limit:
            chain.append(current)
            current = self._parent_of(self._runs_root / current)
        if len(chain) >= limit:
            # 静默截断会让读的人以为那就是全部。
            chain.append("…(谱系被截断)")
        return tuple(chain)

    @staticmethod
    def _parent_of(run_path: Path) -> str:
        for name in (ProjectRunner.LINEAGE_FILENAME, "task-request.json"):
            candidate = run_path / name
            if not candidate.is_file():
                continue
            try:
                parent = _read_parent(candidate)
            except IncompatibleParentRun:
                continue
            if parent:
                return parent
        return ""

    def _plan_revision_materials(self, files: dict[str, bytes]) -> Tuple[bytes, ...]:
        config_data = _model_data(self.config)
        materials = [
            json.dumps(config_data, sort_keys=True, default=str).encode("utf-8"),
            files["prompt"],
            files["glossary"],
            files["rules"],
        ]
        if self.config.prompt.background is not None:
            materials.append(files["background"])
        return tuple(materials)

    def _resources(self) -> Sequence[ResourceBuild]:
        return inspect_resources(self.config).resources

    def _manifest_metadata(
        self,
        resources: Sequence[ResourceBuild],
        tm: SQLiteTranslationMemory,
        manifest: dict,
    ) -> dict:
        source_hasher = sha256()
        sources = ((item.adapter.scan(item.source).relative_path, item.source) for item in resources)
        for relative, path in sorted(sources, key=lambda pair: pair[0]):
            source_hasher.update(relative.encode("utf-8"))
            source_hasher.update(path.read_bytes())

        files = manifest["materials"]
        provider = self.config.provider
        metadata = {
            "game_version": self.config.project.game_version,
            "release_channel": self.config.build.release_channel,
            "workflow_mode": self.config.workflow.mode,
            "quality_level": "quality_gate_passed",
            "source_fingerprint": source_hasher.hexdigest(),
            "tm_revision": f"sqlite-schema-1-authoritative-{str(tm.is_authoritative()).lower()}",
            "glossary_revision": files["glossary"]["sha256"],
            "rules_revision": files["rules"]["sha256"],
            "prompt_revision": files["prompt"]["sha256"],
            "prompt_bundle": manifest,
            "provider": {
                "type": provider.type,
                "model": provider.model,
                "context_window": provider.context_window,
                "max_output_tokens": provider.max_output_tokens,
                "custom_parameters": dict(provider.custom_parameters),
            },
        }
        if provider.tokenizer is not None:
            metadata["provider"]["tokenizer"] = {
                "type": provider.tokenizer.type,
                "model": provider.tokenizer.model,
                "revision": provider.tokenizer.revision,
            }
        if self.config.workflow.mode == "paratranz":
            metadata["paratranz_project_id"] = self.config.workflow.project_id
        return metadata
