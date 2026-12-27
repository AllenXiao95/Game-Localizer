from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import LocalBuildPipeline, ResourceBuild
from localizer.application.reuse_policy import (
    ContextIndex, ReuseDecision, SAFE_REASONS, neighbor_hints, review_variants, summarize,
)
from localizer.application.tm_references import Reference, select_references
from localizer.application.review_confidence import DEFAULT_THRESHOLD
from localizer.domain.translation_unit import TranslationUnit
from localizer.rules.filtering import FilterRuleSet
from localizer.rules.validation import ValidationRule


@dataclass(frozen=True)
class TranslationPlanFile:
    relative_path: str
    extracted_units: int
    tm_hits: int
    embedded_translations: int
    pending_units: int
    by_match_scope: Mapping[str, int]
    # FilterRule 移出翻译范围的词条（R12）。单列，不许混进 tm_hits 或 embedded ——
    # 「跳过」和「已经有译文」是完全不同的两件事，混在一起就再也看不出少译了多少。
    filtered_units: int = 0

    def as_dict(self) -> dict:
        return {
            "relative_path": self.relative_path,
            "extracted_units": self.extracted_units,
            "tm_hits": self.tm_hits,
            "embedded_translations": self.embedded_translations,
            "pending_units": self.pending_units,
            "by_match_scope": dict(self.by_match_scope),
            "filtered_units": self.filtered_units,
        }


@dataclass(frozen=True)
class TranslationPlan:
    fingerprint: str
    resources: Tuple[ResourceBuild, ...]
    translations: Mapping[str, str]
    # stable_identity -> 译文来源（match scope 或 "embedded"）。
    # QualityGate 据此区分「本次新增的缺陷」与「搬运过来的存量债」。
    provenance: Mapping[str, str]
    pending: Tuple[TranslationUnit, ...]
    files: Tuple[TranslationPlanFile, ...]
    tm_hits: int
    by_match_scope: Mapping[str, int]
    # stable_identity -> 命中的 FilterRule id。这些坐标既不送模型，也不参与
    # 构建期的 QA 判据 —— 否则「跳过」只是把噪声从翻译搬到报告里。
    filtered: Mapping[str, str] = field(default_factory=dict)
    # Kept in memory only. as_dict() deliberately never exposes example text.
    references: Mapping[str, Tuple[Reference, ...]] = field(default_factory=dict, repr=False)
    withheld: Mapping[str, str] = field(default_factory=dict)
    coverage: Mapping[str, object] = field(default_factory=dict)
    decisions: Mapping[str, ReuseDecision] = field(default_factory=dict)
    reuse_analysis: Mapping = field(default_factory=dict)
    neighbors: Mapping[str, tuple] = field(default_factory=dict, repr=False)
    prompt_bundle_revision: str = ""

    @property
    def requires_review(self) -> int:
        actions = self.reuse_analysis.get("actions", {})
        return actions.get("review", 0) + actions.get("blocked", 0)

    def require_resolved_reviews(self):
        count = self.requires_review
        if count:
            raise ValueError(f"{count} 条同文译文冲突或未通过目标校验，请先在翻译记忆库中复核并导入当前坐标的译文。")

    @property
    def extracted_units(self) -> int:
        return sum(item.extracted_units for item in self.files)

    @property
    def pending_files(self) -> int:
        return sum(1 for item in self.files if item.pending_units)

    def as_dict(self) -> dict:
        return {
            "reuse_analysis": self.reuse_analysis,
            "requires_review": self.requires_review,
            "plan_fingerprint": self.fingerprint,
            "resource_coverage": dict(self.coverage),
            "withheld_translations": dict(Counter(self.withheld.values())),
            "files_total": len(self.files),
            "files_pending": self.pending_files,
            "extracted_units": self.extracted_units,
            "tm_hits": self.tm_hits,
            "embedded_translations": sum(
                item.embedded_translations for item in self.files
            ),
            "pending_units": len(self.pending),
            "filtered_units": len(self.filtered),
            "by_match_scope": dict(self.by_match_scope),
            "files": [item.as_dict() for item in self.files],
        }


@dataclass(frozen=True)
class _Resolution:
    translation: str
    scope: str
    entry: Optional[TMEntry] = None
    risk: str = ""
    coordinates: tuple = ()


class TranslationPlanner:
    """Read-only translation selection shared by preflight and execution."""

    def __init__(
        self,
        tm: SQLiteTranslationMemory,
        *,
        validation_rule: ValidationRule,
        global_exact_match: str,
        context_policy: str = "classic",
        review_threshold: int = DEFAULT_THRESHOLD,
        neighbor_context: bool = False,
        filter_rules: Optional[FilterRuleSet] = None,
        reference_limit: int = 0,
        reference_pipeline: Optional[LocalBuildPipeline] = None,
    ) -> None:
        self.tm = tm
        self.validation_rule = validation_rule
        self.global_exact_match = global_exact_match
        self.context_policy = context_policy
        self.review_threshold = review_threshold
        self.neighbor_context = neighbor_context
        self.filter_rules = filter_rules or FilterRuleSet()
        # 判据只有一份：规划期与构建期共用同一个 pipeline 的 `inspect_unit`。
        # 术语表刻意不传 —— 术语违规由 `LegacyTMSynchronizer` 在入库分类时判，
        # 在这里再判一次会改变命中策略，超出「口径一致」这件事的范围。
        self.pipeline = LocalBuildPipeline(validation_rule=validation_rule)
        self.reference_limit = reference_limit
        self.reference_pipeline = reference_pipeline or self.pipeline
        self._legacy_convergence: Dict[str, Dict[str, _Resolution]] = {}

    def build(
        self,
        resources: Sequence[ResourceBuild],
        *,
        revision_materials: Sequence[bytes] = (),
        coverage: Optional[Mapping[str, object]] = None,
    ) -> TranslationPlan:
        translations: Dict[str, str] = {}
        provenance: Dict[str, str] = {}
        filtered: Dict[str, str] = {}
        withheld: Dict[str, str] = {}
        pending = []
        files = []
        seen = set()
        total_scopes: Counter[str] = Counter()
        decisions = {}
        contextual = self.context_policy == "contextual"
        old_hits = new_hits = old_pending = new_pending = 0
        index = None

        for resource in resources:
            file_scopes: Counter[str] = Counter()
            embedded = 0
            file_pending = 0
            file_filtered = 0
            for unit in resource.units:
                # FilterRule 先判：被跳过的词条连 TM 查询都不做。它既不是
                # 命中也不是待译，渲染时原样保留源文件里的内容。
                rule = self.filter_rules.match(unit)
                identity = unit.stable_identity
                if identity in seen:
                    raise ValueError(
                        f"duplicate resource coordinate: {unit.adapter_id} "
                        f"{unit.relative_path} / {unit.logical_key}"
                    )
                seen.add(identity)
                if rule is not None:
                    filtered[identity] = rule.id
                    decisions[identity] = ReuseDecision("filtered", "filtered")
                    file_filtered += 1
                    continue
                resolution = self._resolve(unit, identity)
                reason = resolution.risk if resolution else ""
                entry = resolution.entry if resolution else None
                witness = entry
                if resolution and (resolution.scope == "reviewed_source_exact" or reason == "legacy_consensus"):
                    if index is None:
                        index = ContextIndex(resources, self.tm, {
                            u.stable_identity for r in resources for u in r.units if self.filter_rules.match(u)
                        })
                    reason = (index.assess(unit, entry) if entry else
                              index.assess_legacy(unit, resolution.coordinates))
                    if entry:
                        witness = index.witness(unit, entry, reason)
                    if (entry or reason == "legacy_siblings") and any(
                            i.severity == "error" for i in self.reference_pipeline.inspect_unit(
                                unit, resolution.translation, resolution.scope).records):
                        reason = "target_qa"
                if resolution and not resolution.scope:
                    resolution = None
                risky = bool(reason and reason not in SAFE_REASONS)
                old_hit = resolution is not None
                new_hit = old_hit and not risky
                old_hits += old_hit
                new_hits += new_hit
                if contextual and risky:
                    resolution = None
                scope = resolution.scope if resolution else ""
                origin = entry.origin if entry else ""
                previous = (witness.logical_key, witness.relative_path) if witness and reason else ("", "")
                old_pending += not old_hit
                new_pending += not new_hit
                if resolution is not None:
                    translations[identity] = resolution.translation
                    provenance[identity] = resolution.scope
                    file_scopes[resolution.scope] += 1
                    decisions[identity] = ReuseDecision("reuse", reason or "coordinate", scope, origin, *previous)
                else:
                    action = "translate"
                    if contextual and risky:
                        action = {"reviewed_conflict": "review", "target_qa": "blocked"}.get(reason, "reference")
                    decisions[identity] = ReuseDecision(action, reason or "unmatched", "", origin, *previous)
                    if unit.translation and unit.translation.strip():
                        blocker = self.tm.embedded_conflict(identity, unit.source_fingerprint)
                        if blocker is None and unit.metadata.get("review_embedded"):
                            blocker = "unverified_pair"
                        if blocker is None and unit.metadata.get("embedded_review_blocker"):
                            blocker = "rejected_embedded"
                        if blocker is None and not old_hit:
                            old_pending -= 1
                            if not risky:
                                new_pending -= 1
                        if blocker is None and not (contextual and risky):
                            translations[identity] = unit.translation
                            provenance[identity] = "embedded"
                            decisions[identity] = ReuseDecision("reuse", reason or "embedded", "embedded")
                            embedded += 1
                            continue
                        withheld[identity] = blocker or "context_risk"
                        if not risky:
                            decisions[identity] = ReuseDecision("translate", blocker)
                        # Keep the original only in resources, for the admission review.
                        unit = replace(unit, translation=None)
                    pending.append(unit)
                    file_pending += 1
            total_scopes.update(file_scopes)
            relative_path = (
                resource.units[0].relative_path
                if resource.units
                else resource.adapter.scan(resource.source).relative_path
            )
            files.append(
                TranslationPlanFile(
                    relative_path=relative_path,
                    extracted_units=len(resource.units),
                    tm_hits=sum(file_scopes.values()),
                    embedded_translations=embedded,
                    pending_units=file_pending,
                    by_match_scope=dict(file_scopes),
                    filtered_units=file_filtered,
                )
            )

        references = {}
        if pending and self.reference_limit:
            references = select_references(
                self.tm, resources, translations, pending, self.reference_pipeline, self.reference_limit,
            )
            if references:
                # Reject stale preflight if review eligibility changes without changing text.
                digest = sha256()
                for key, examples in sorted(references.items()):
                    digest.update(json.dumps([key, [(e.source, e.translation) for e in examples]],
                                             ensure_ascii=False).encode("utf-8"))
                revision_materials = (*revision_materials, digest.digest())
        analysis = summarize(self.context_policy, decisions, resources, old_hits, new_hits, old_pending, new_pending)
        analysis["review"] = review_variants(resources, translations, self.review_threshold)
        if coverage or withheld:
            revision_materials = (*revision_materials, json.dumps(
                [coverage, withheld], sort_keys=True, ensure_ascii=False,
            ).encode("utf-8"))
        digest = sha256()
        for key in sorted(decisions):
            digest.update(json.dumps([key, vars(decisions[key])], sort_keys=True).encode())
        fingerprint = self._fingerprint(
            resources,
            translations,
            pending,
            revision_materials=(*revision_materials, digest.digest()),
        )
        return TranslationPlan(
            fingerprint=fingerprint,
            resources=tuple(resources),
            translations=translations,
            provenance=provenance,
            pending=tuple(pending),
            files=tuple(files),
            tm_hits=sum(total_scopes.values()),
            by_match_scope=dict(total_scopes),
            filtered=filtered,
            references=references,
            withheld=withheld,
            coverage=coverage or {},
            decisions=decisions,
            reuse_analysis=analysis,
            neighbors=neighbor_hints(resources, pending) if self.neighbor_context else {},
        )

    def _resolve(self, unit: TranslationUnit, identity: str) -> Optional[_Resolution]:
        fingerprint = unit.source_fingerprint
        hit = self.tm.lookup(identity, source_fingerprint=fingerprint, allow_shadow=True)
        if hit is not None:
            return _Resolution(hit.translation, self._scope(hit, "coordinate_exact"), hit)

        logical_keys = [unit.logical_key]
        legacy_key = unit.metadata.get("msgid")
        if legacy_key:
            logical_keys.append(str(legacy_key))
        coordinate = self.tm.lookup_legacy_coordinate(
            project_id=unit.project_id,
            adapter_id=unit.adapter_id,
            relative_path=unit.relative_path,
            logical_keys=logical_keys,
            source_fingerprint=fingerprint,
        )
        if coordinate:
            # Match v5/v6 precedence: relative path before basename.  A bad row at
            # the winning coordinate is not silently replaced by a lower-priority
            # alias; it falls through to the source-level policies instead.
            candidate = coordinate[0]
            cleaned = self._validated_legacy(candidate, unit)
            if cleaned is not None:
                return _Resolution(cleaned, "legacy_coordinate_exact", candidate)

        conflict = False
        if self.global_exact_match in {
            "reviewed_only",
            "reviewed_or_legacy_converged",
        }:
            reviewed, conflict = self.tm.reviewed_source_status(unit.project_id, fingerprint)
            if reviewed is not None:
                return _Resolution(reviewed.translation, "reviewed_source_exact", reviewed)

        unresolved = _Resolution("", "", risk="reviewed_conflict") if conflict else None
        if self.global_exact_match != "reviewed_or_legacy_converged":
            return unresolved
        converged = self._legacy_convergence_index(unit.project_id).get(
            self._normalize_source(unit.source_text)
        )
        if converged is not None and self._translation_is_valid(
            unit, converged.translation
        ):
            return replace(converged, risk="reviewed_conflict" if conflict else "legacy_consensus")
        return unresolved

    def _legacy_convergence_index(self, project_id: str) -> Dict[str, _Resolution]:
        if project_id in self._legacy_convergence:
            return self._legacy_convergence[project_id]
        stats: Dict[str, Counter[str]] = defaultdict(Counter)
        evidence = defaultdict(set)
        for entry in self.tm.legacy_source_candidates(project_id):
            unit = TranslationUnit(
                project_id=entry.project_id,
                adapter_id=entry.adapter_id,
                relative_path=entry.relative_path,
                logical_file=entry.relative_path,
                logical_key=entry.logical_key,
                source_text=entry.source_text,
                translation=entry.translation,
                source_locale="legacy",
                target_locale="legacy",
            )
            cleaned = self._validated_legacy(entry, unit)
            if cleaned is not None:
                source = self._normalize_source(entry.source_text)
                stats[source][cleaned] += 1
                if entry.classification == "legacy_clean":
                    evidence[source].add((entry.adapter_id, entry.relative_path, entry.logical_key, entry.source_text))
        result: Dict[str, _Resolution] = {}
        for source, counter in stats.items():
            total = sum(counter.values())
            translation, count = counter.most_common(1)[0]
            if total >= 2 and count / total >= 0.8:
                coords = tuple(evidence[source]) if count == total else ()
                result[source] = _Resolution(translation, "legacy_source_converged", coordinates=coords)
        self._legacy_convergence[project_id] = result
        return result

    def _validated_legacy(
        self, entry: TMEntry, unit: TranslationUnit
    ) -> Optional[str]:
        if entry.classification not in {"legacy_clean", "legacy_suspect"}:
            return None
        return entry.translation if self._translation_is_valid(unit, entry.translation) else None

    def _translation_is_valid(self, unit: TranslationUnit, translation: str) -> bool:
        """与构建期共用 inspect_unit：必须先归一化，再检查占位符等阻断错误。

        否则有问题的译文会直接命中 TM，重建也只重试 pending，无法自愈。
        """
        inspection = self.pipeline.inspect_unit(unit, translation)
        return not any(record.severity == "error" for record in inspection.records)

    @staticmethod
    def _scope(entry: TMEntry, fallback: str) -> str:
        if entry.origin == "legacy":
            return "legacy_coordinate_exact"
        if entry.origin == "paratranz":
            return "paratranz_coordinate_exact"
        return entry.match_scope or fallback

    @staticmethod
    def _normalize_source(text: str) -> str:
        normalized = unicodedata.normalize("NFKC", text or "")
        normalized = normalized.replace("ё", "е").replace("Ё", "Е")
        return re.sub(r"\s+", " ", normalized).strip().casefold()

    @staticmethod
    def _fingerprint(
        resources: Sequence[ResourceBuild],
        translations: Mapping[str, str],
        pending: Sequence[TranslationUnit],
        *,
        revision_materials: Sequence[bytes],
    ) -> str:
        digest = sha256()
        for material in revision_materials:
            digest.update(len(material).to_bytes(8, "big"))
            digest.update(material)
        for resource in sorted(resources, key=lambda item: str(item.source)):
            source = Path(resource.source)
            digest.update(str(source.resolve()).encode("utf-8"))
            digest.update(sha256(source.read_bytes()).digest())
        decisions = {
            "translations": sorted(
                (identity, sha256(value.encode("utf-8")).hexdigest())
                for identity, value in translations.items()
            ),
            "pending": sorted(unit.stable_identity for unit in pending),
        }
        digest.update(json.dumps(decisions, sort_keys=True).encode("utf-8"))
        return digest.hexdigest()
