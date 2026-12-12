"""Immediate Review feedback reuses build checks. Only a full build can authorize release."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from localizer.application.review_index import ReviewIndex, _digest
from localizer.domain.translation_unit import TranslationUnit

# 面板算不了的东西。写进每一份响应体，UI 必须原样显示。
NOT_EVALUATED = (
    "quality_gate",
    "failed_unit_count",
    "legacy_debt_baseline",
)


_EMPTY_TRANSLATION = _digest("")


def _divergent(counts):
    return sum(1 for key, count in counts.items() if count and key != _EMPTY_TRANSLATION) > 1


@dataclass(frozen=True)
class UnitVerdict:
    stable_identity: str
    # 送进判据的文本（可能被 rules.yaml 的 mappings 改写过）。
    judged_text: str
    input_text: str
    fixed: Tuple[str, ...]
    remaining: Tuple[str, ...]
    introduced: Tuple[str, ...]
    records: Tuple[Mapping[str, Any], ...]

    @property
    def introduced_errors(self) -> Tuple[str, ...]:
        return tuple(
            record["code"]
            for record in self.records
            if record["severity"] == "error" and record["code"] in self.introduced
        )


@dataclass(frozen=True)
class ConsistencyDelta:
    resolved_groups: Tuple[str, ...] = ()
    introduced_groups: Tuple[str, ...] = ()


@dataclass(frozen=True)
class RecheckResult:
    verdicts: Tuple[UnitVerdict, ...]
    consistency: ConsistencyDelta
    # 永远是 False。面板算的是「这条编辑本身还有没有问题」，不是「能不能发布」。
    authoritative: bool = False
    not_evaluated: Tuple[str, ...] = NOT_EVALUATED
    unknown_identities: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {
            "authoritative": self.authoritative,
            "not_evaluated": list(self.not_evaluated),
            "unknown_identities": list(self.unknown_identities),
            "consistency": {
                "resolved_groups": list(self.consistency.resolved_groups),
                "introduced_groups": list(self.consistency.introduced_groups),
            },
            "verdicts": [
                {
                    "stable_identity": verdict.stable_identity,
                    "judged_text": verdict.judged_text,
                    "input_text": verdict.input_text,
                    # 两者不同说明 rules.yaml 的 mappings 改写了译文，
                    # UI 必须并排显示 —— 否则人看到的和实际入库的不是一个东西。
                    "rewritten_by_rules": verdict.judged_text != verdict.input_text,
                    "fixed": list(verdict.fixed),
                    "remaining": list(verdict.remaining),
                    "introduced": list(verdict.introduced),
                    "records": [dict(record) for record in verdict.records],
                }
                for verdict in self.verdicts
            ],
        }

    @property
    def introduced_errors(self) -> Tuple[Tuple[str, str], ...]:
        """(stable_identity, code)。落库前的硬闸就看它。"""
        return tuple(
            (verdict.stable_identity, code)
            for verdict in self.verdicts
            for code in verdict.introduced_errors
        )


class ReviewRechecker:
    def __init__(self, index: ReviewIndex, pipeline) -> None:
        self.index = index
        self.pipeline = pipeline

    def scope_identities(self, scope: Optional[str]) -> Optional[Tuple[str, ...]]:
        """把 `cluster:<id>` 解析成该术语覆盖的词条。

        改一个术语会改变全部术语违规的判据基准。对全量单元重判实测要 9.5 秒，
        43 个术语决策就是 7 分钟纯卡顿 —— 必须限定到该 cluster 的违规词条
        （851 条量级约 0.14 秒）。
        """
        if not scope:
            return None
        if not scope.startswith("cluster:"):
            raise ValueError(f"unsupported recheck scope: {scope}")
        cluster = self.index.cluster_for(scope[len("cluster:") :])
        if cluster is None:
            raise ValueError(f"unknown glossary cluster: {scope}")
        return tuple(cluster["violation_identities"])

    def check(
        self,
        edits: Mapping[str, str],
        *,
        scope: Optional[str] = None,
    ) -> RecheckResult:
        scoped = self.scope_identities(scope)
        limit = set(scoped) if scoped is not None else None
        verdicts: List[UnitVerdict] = []
        unknown: List[str] = []
        for identity, text in sorted(edits.items()):
            if limit is not None and identity not in limit:
                continue
            unit_payload = self.index.units.get(identity)
            if unit_payload is None:
                unknown.append(identity)
                continue
            verdicts.append(self._check_one(identity, unit_payload, text))
        return RecheckResult(
            tuple(verdicts),
            self.consistency_delta(edits),
            unknown_identities=tuple(unknown),
        )

    def _check_one(
        self, identity: str, payload: Mapping[str, Any], text: str
    ) -> UnitVerdict:
        unit = TranslationUnit(
            project_id=self.index.payload.get("project_id", ""),
            adapter_id=payload["adapter_id"],
            relative_path=payload["relative_path"],
            logical_key=payload["logical_key"],
            source_text=payload["source_text"],
            source_locale=self.index.payload.get("source_locale") or "und",
            target_locale=self.index.payload.get("target_locale") or "und",
        )
        # 判据只有一份。这里刻意直接调 pipeline，不复制任何判定逻辑。
        inspection = self.pipeline.inspect_unit(
            unit, text, payload.get("provenance", "unknown")
        )
        # R03: compare suppressed checks on both sides of an empty translation.
        now = {record.code for record in inspection.records} | set(inspection.suppressed_codes)
        was = set(payload.get("codes") or ()) | set(payload.get("suppressed_codes") or ())
        return UnitVerdict(
            stable_identity=identity,
            judged_text=inspection.text,
            input_text=text,
            fixed=tuple(sorted(was - now)),
            remaining=tuple(sorted(was & now)),
            introduced=tuple(sorted(now - was)),
            records=tuple(record.to_dict() for record in inspection.records),
        )

    def consistency_delta(self, edits: Mapping[str, str]) -> ConsistencyDelta:
        """Compare only changed source buckets, preserving the immutable original counts."""
        buckets = self.index.source_buckets
        if not buckets:
            return ConsistencyDelta()
        touched = {}
        for identity, text in edits.items():
            payload = self.index.units.get(identity)
            if payload is None:
                continue
            key = _digest(payload["source_text"])
            bucket = buckets.get(key)
            if bucket is None:
                continue
            if key not in touched:
                touched[key] = dict(bucket.get("t") or {})
            counts = touched[key]
            old, new = _digest(payload.get("translation") or ""), _digest(text)
            if counts.get(old):
                counts[old] -= 1
            counts[new] = counts.get(new, 0) + 1

        resolved, introduced = [], []
        for key in sorted(touched):
            before = _divergent(buckets[key].get("t") or {})
            after = _divergent(touched[key])
            if before != after:
                (resolved if before else introduced).append(key)
        return ConsistencyDelta(tuple(resolved), tuple(introduced))
