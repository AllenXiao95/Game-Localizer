"""审查服务：把 sidecar、决策日志、ledger 与 TM 串成面板能用的接口。

边界（framework-design §16.4）：这是 **QA 缺陷的定点修复**，不是审核平台。
没有审核队列、任务分发、多人审批、权限模型、审核状态机，也不与 ParaTranz
同步 stage。它只处理 QA 报告已经识别出来的四类问题。

三条硬性不变量：
1. 落库前服务端**自己**重跑判据，不信客户端传来的结果；新增 error 无
   `accepted_debt` 一律拒绝。
2. `written < requested` 一律按错误返回，绝不显示「已落表」。
3. 永不输出 `QualityGateResult.passed`。
"""
from __future__ import annotations

import fnmatch
import getpass
import os
import socket
import uuid
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from difflib import SequenceMatcher
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from localizer.adapters.storage.glossary import GlossaryRepository, GlossaryTerm, _GlossaryIndex
from localizer.adapters.storage.sqlite_tm import (
    HUMAN_REVIEW_FIELDS,
    SQLiteTranslationMemory,
    TMEntry,
    TMGuardError,
)
from localizer.application.local_build import LocalBuildPipeline
from localizer.application.review_index import INDEX_FILENAME, ReviewIndex
from localizer.application.review_ledger import ReviewLedger, _ACTION_STATE
from localizer.application.review_log import (
    ReviewDecisionEvent,
    ReviewDecisionLog,
)
from localizer.application.review_recheck import ReviewRechecker
from localizer.config.models import ProjectConfig
from localizer.rules.loader import load_validation_rule
from localizer.rules.placeholder import PlaceholderRule

MAX_COMMIT_ITEMS = 100
MAX_DECISION_ITEMS = 200
_MARK_ACTIONS = {"draft", "skip", "defer"}


# 队列排序用的处置优先级。**已处理的沉到底部** —— 2000 个决策的场景下，
# 每定完一条它还留在原地会让人反复扫过同一批已经做完的东西。
# 未决 → 待议 → 跳过 → 已定稿/已撤销。
_STATE_RANK = {
    "pending": 0,
    "draft": 1,
    "deferred": 2,
    "skipped": 3,
    "reverted": 4,
    "committed": 5,
}


def diff_ops(before: str, after: str) -> List[Dict[str, Any]]:
    """字符级差异。替换按先删除、再插入的顺序返回给前端。"""
    if before == after:
        return [{"op": "equal", "text": after}]
    ops: List[Dict[str, Any]] = []
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            ops.append({"op": "equal", "text": after[j1:j2]})
        if tag in {"delete", "replace"}:
            ops.append({"op": "delete", "text": before[i1:i2]})
        if tag in {"insert", "replace"}:
            ops.append({"op": "insert", "text": after[j1:j2]})
    return ops


def _matches_intended_human_write(row, translation: str) -> bool:
    if row is None or row.get("translation") != translation:
        return False
    for field, expected in HUMAN_REVIEW_FIELDS.items():
        actual = row.get(field)
        if isinstance(expected, bool):
            actual = bool(actual)
        if actual != expected:
            return False
    return True


class ReviewConflict(RuntimeError):
    """有运行在跑、或者索引/日志已经变了 —— 现在不能写。"""


def _reconcile(database, log, events, history):
    """Preserve published decisions. Undo only the invisible TM writes, as one batch."""
    visible = log._visible_ids(events)
    missing = [event for event in events if event.after and event.decision_id not in visible]
    if missing:
        snapshots = [
            {"stable_identity": key, "row": event.before[key]}
            for event in missing for key in event.targets
        ]
        expected = {key: event.after[key] for event in missing for key in event.targets}
        with SQLiteTranslationMemory(database) as tm:
            tm._restore_if_unchanged(snapshots, expected, history=history)
    return [event for event in events if event.decision_id in visible]


def _project_ledger(service, run_id, events, mode):
    """Apply the same projection after an append, a partial failure or a restart."""
    ledger = service.ledger(run_id)
    for event in events:
        state = "committed" if mode == "commit" else _ACTION_STATE[event.action]
        for target in event.targets:
            ledger.mark(target, state, decision_id=event.decision_id, translation=event.translation)
    if events and mode == "mark":
        ledger.cursor = events[-1].targets[0]
    ledger.save()
    return ledger


class ReviewUnavailable(RuntimeError):
    """这次运行没有审查索引。"""


@dataclass(frozen=True)
class CommitOutcome:
    audit_id: str
    requested: int
    written: int
    guarded: Tuple[Tuple[str, str], ...]
    rejected: Tuple[Tuple[str, str], ...]
    log_revision: str
    committed_target_ids: Tuple[str, ...]

    @property
    def complete(self) -> bool:
        return self.written == self.requested and not self.guarded and not self.rejected

    def as_dict(self) -> Dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "requested": self.requested,
            "written": self.written,
            # written < requested 一律按错误渲染，绝不显示「已落表」。
            "complete": self.complete,
            "guarded": [{"stable_identity": s, "reason": r} for s, r in self.guarded],
            "rejected": [{"stable_identity": s, "reason": r} for s, r in self.rejected],
            "log_revision": self.log_revision,
            "committed_target_ids": list(self.committed_target_ids),
        }


@dataclass(frozen=True)
class _PluralityChoice:
    """The same group membership drives validation, the write and its receipt."""

    group_id: str
    source: str
    translation: str
    ratio: Optional[float]
    targets: Tuple[str, ...]

    @classmethod
    def from_group(cls, row):
        winner = row["plurality"]
        return cls(
            row["group_id"], row["source"], winner["translation"], winner.get("ratio"),
            tuple(member["stable_identity"] for member in row["members"]),
        )

    def report(self, written, guarded, errors, audit_id):
        saved = [i for i in self.targets if i in written]
        rejected = [
            {"stable_identity": i, "codes": errors[i]} for i in self.targets if i in errors
        ]
        return {
            "group_id": self.group_id,
            "source": self.source,
            "translation": self.translation,
            "ratio": self.ratio,
            "audit_id": audit_id if saved else "",
            "complete": len(saved) == len(self.targets) and not rejected,
            "requested": len(self.targets),
            "written": len(saved),
            "guarded": [
                {"stable_identity": i, "reason": guarded[i]} for i in self.targets if i in guarded
            ],
            "rejected": [],
            "validation_errors": rejected,
            "committed_target_ids": saved,
        }


def _plurality_edits(choices):
    return {
        identity: str(choice.translation)
        for choice in choices
        for identity in choice.targets
    }


class ReviewService:
    def __init__(
        self,
        config: ProjectConfig,
        *,
        output_root: Path,
        workspace_root: Path,
        is_busy=None,
    ) -> None:
        self.config = config
        self.output = Path(output_root)
        self.workspace = Path(workspace_root)
        # 有 queued/running 的任务时一律拒绝写入：SQLite 单写者，
        # 而且跑到一半的运行会读到半截 TM。
        self._is_busy = is_busy or (lambda: False)
        self._glossary = GlossaryRepository(config.glossary.file)
        self._terms: Optional[Tuple[GlossaryTerm, ...]] = None
        self._pipeline: Optional[LocalBuildPipeline] = None
        self._term_index: Optional[_GlossaryIndex] = None

    # ------------------------------------------------------------------ paths

    def _index_path(self, run_id: str) -> Optional[Path]:
        for mode in ("release", "preview"):
            candidate = self.output / mode / run_id / "reports" / INDEX_FILENAME
            if candidate.is_file():
                return candidate
        return None

    def _run_review_dir(self, run_id: str) -> Path:
        return self.workspace / "runs" / run_id / "review"

    def _ledger_path(self, run_id: str) -> Path:
        return self._run_review_dir(run_id) / "ledger.json"

    def _log(self) -> ReviewDecisionLog:
        configured = self.config.review.decisions_file
        if configured is None:
            configured = Path(self.config.glossary.file).parent / "review" / "decisions.jsonl"
        return ReviewDecisionLog(Path(configured))

    # ---------------------------------------------------------------- loading

    def terms(self) -> Tuple[GlossaryTerm, ...]:
        if self._terms is None:
            self._terms = tuple(self._glossary.load())
        return self._terms

    def pipeline(self) -> LocalBuildPipeline:
        if self._pipeline is None:
            self._pipeline = LocalBuildPipeline(
                validation_rule=load_validation_rule(
                    self.config.rules.file, source_locale=self.config.languages.source
                ),
                # Keep the editing inventory complete, but apply only this language pair in QA.
                glossary_terms=self._glossary.load(
                    language_pair=(self.config.languages.source, self.config.languages.target),
                ),
            )
        return self._pipeline

    def index(self, run_id: str) -> ReviewIndex:
        path = self._index_path(run_id)
        if path is None:
            raise ReviewUnavailable(
                f"运行 {run_id} 没有审查索引（qa-review-index.json）。"
                f"它由构建期产出 —— 重跑一次 preview 即可。"
            )
        return ReviewIndex.load(path)

    def rechecker(self, run_id: str) -> ReviewRechecker:
        return ReviewRechecker(self.index(run_id), self.pipeline())

    def ledger(self, run_id: str) -> ReviewLedger:
        return ReviewLedger.load(self._ledger_path(run_id))

    def human_translations(self, identities: Sequence[str]) -> Dict[str, str]:
        """这些坐标当前的**人工定稿**译文。

        sidecar 里的 translation 是那次运行产出的原值，落表之后它不会变 ——
        再点开一条已修复的条目却看到旧译文，人会以为自己的修改没保存。
        """
        keys = [key for key in identities if key]
        if not keys:
            return {}
        with SQLiteTranslationMemory(self.config.tm.database) as tm:
            rows = tm.rows_for(keys)
        return {
            key: row["translation"]
            for key, row in rows.items()
            if row.get("origin") == "human"
        }

    # ---------------------------------------------------------------- queries

    def session(self, run_id: str) -> Dict[str, Any]:
        try:
            index = self.index(run_id)
        except ReviewUnavailable as exc:
            return {"available": False, "reason": str(exc)}
        ledger = self.ledger(run_id)
        glossary_clusters = self._current_glossary_clusters(index)
        # A concurrent acknowledgement must invalidate this snapshot, even if
        # the append lands between reading the group filters and returning.
        revision = self._log().revision()
        groups, extra_counts = self._visible_groups(index.same_source_groups)
        with_majority = sum(1 for g in groups if g.get("majority"))
        with_plurality = sum(1 for g in groups if self._plurality_of(g))
        collapsible = sum(1 for g in groups if g.get("normalized_collapse"))
        return {
            "available": True,
            "run_id": run_id,
            "log_revision": revision,
            "mappings_empty": index.mappings_empty,
            "cursor": ledger.cursor,
            "counters": {
                **ledger.counters(),
                "glossary_clusters": len(glossary_clusters),
                "glossary_violations": sum(
                    c["violation_count"] for c in glossary_clusters
                ),
                "same_source_groups": len(groups),
                # 两种口径都在运行时计算：majority 是历史自动收敛的 >=80%，
                # plurality 是审查页显式一键操作的唯一最高频（无比例门槛）。
                "groups_with_majority": with_majority,
                "groups_with_plurality": with_plurality,
                "groups_normalized_collapse": collapsible,
                "groups_needing_case_by_case": len(groups) - with_plurality,
                **extra_counts,
            },
            # same_source_inconsistency 是 warning，既不进基线也从不阻断 release。
            # 不写清楚，操作者会先啃最大的那堆，干完发现照样发不出去。
            "notes": {
                "same_source": "一致性收益，不解阻断 —— same_source_inconsistency 是 "
                               "warning，既不进存量债基线也从不阻断 release。"
                               "解阻断的是术语队列。",
                "authority": "面板不输出 release 结论。权威闸门只来自换新 run_id 的整轮运行。",
            },
        }

    def glossary_clusters(self, run_id: str) -> Dict[str, Any]:
        index = self.index(run_id)
        return {"available": True, "clusters": self._current_glossary_clusters(index)}

    def glossary_units(self, run_id: str, cluster_id: str) -> Dict[str, Any]:
        """返回一个术语决策覆盖的全部词条，并回显当前人工定稿译文。"""
        index = self.index(run_id)
        clusters = self._current_glossary_clusters(index)
        cluster = next((c for c in clusters if c.get("cluster_id") == cluster_id), None)
        if cluster is None:
            raise ValueError(f"unknown glossary cluster: {cluster_id}")
        identities = list(cluster.get("violation_identities") or ())
        committed = self.human_translations(identities)
        rows = []
        for identity in identities:
            payload = index.units.get(identity)
            if payload is None:
                continue
            original = payload.get("translation") or ""
            rows.append({
                "stable_identity": identity,
                **payload,
                "original_translation": original,
                "committed_translation": committed.get(identity),
                "current_translation": committed.get(identity, original),
                "resolved": identity in committed,
            })
        rows.sort(key=lambda item: (item["relative_path"], item["logical_key"]))
        return {"available": True, "cluster_id": cluster_id, "total": len(rows), "units": rows}

    def _term_for_cluster(
        self, cluster: Mapping[str, Any], *, candidates: Optional[Sequence[GlossaryTerm]] = None
    ) -> Optional[GlossaryTerm]:
        matches = [
            term
            for term in (self.terms() if candidates is None else candidates)
            if term.source == cluster.get("source_term")
            and term.target == cluster.get("required_target")
            and term.scope == cluster.get("scope")
        ]
        if len(matches) > 1:
            raise ValueError(
                "glossary cluster is ambiguous: multiple terms share source/target/scope"
            )
        return matches[0] if matches else None

    def _current_glossary_clusters(self, index: ReviewIndex) -> List[Dict[str, Any]]:
        """用当前 glossary 覆盖不可变 sidecar 中的 scope 投影。

        QA sidecar 属于旧 run，不能重写；但操作者刚加完 exclude_scope 后，列表必须立即
        反映当前规则，否则看起来像“按钮没生效”。这里仅做非权威投影，正式结论仍靠重建。
        """
        if not index.glossary_clusters:
            return []
        # 按原文分桶，不折叠不同语境的候选，也不缓存已被审查员改过的术语表。
        by_source: Dict[str, List[GlossaryTerm]] = {}
        for term in self.terms():
            by_source.setdefault(term.source, []).append(term)
        units = index.units
        rows: List[Dict[str, Any]] = []
        for raw in index.glossary_clusters:
            cluster = dict(raw)
            source = cluster.get("source_term")
            candidates = by_source.get(source, ()) if isinstance(source, str) else ()
            term = self._term_for_cluster(cluster, candidates=candidates)
            if term is not None:
                identities = [
                    key for key in cluster.get("violation_identities", ())
                    if key in units and term.applies_to(units[key]["relative_path"])
                ]
                files = sorted({units[key]["relative_path"] for key in identities})
                cluster.update(
                    match_mode=term.match_mode,
                    variants=list(term.variants),
                    scope=term.scope,
                    exclude_scope=list(term.exclude_scope),
                    status=term.status,
                    provenance=term.provenance,
                    protected=term.human_reviewed,
                    violation_identities=identities,
                    violation_count=len(identities),
                    file_count=len(files),
                    files=files,
                )
            rows.append(cluster)
        rows.sort(key=lambda item: (-item["violation_count"], item["source_term"]))
        return rows

    def groups(
        self,
        run_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        has_majority: Optional[bool] = None,
        query: str = "",
    ) -> Dict[str, Any]:
        rows = self._group_rows(run_id, has_majority, query)
        return {
            "available": True,
            "total": len(rows),
            "offset": offset,
            "groups": rows[offset : offset + max(1, min(limit, 500))],
        }

    def _visible_groups(self, groups):
        """Return the groups in scope for session counts, listing and bulk edits."""
        return groups, {}

    def _group_rows(self, run_id: str, has_majority=None, query="") -> List[Dict[str, Any]]:
        index = self.index(run_id)
        ledger = self.ledger(run_id)
        rows = list(index.same_source_groups)
        if has_majority is not None:
            rows = [g for g in rows if bool(g.get("majority")) is has_majority]
        needle = (query or "").strip().lower()
        if needle:
            rows = [
                g
                for g in rows
                if needle in g["source"].lower()
                or any(needle in m["translation"].lower() for m in g["members"])
            ]
        identities = [m["stable_identity"] for group in rows for m in group["members"]]
        committed = self.human_translations(identities)
        decorated = []
        for group in rows:
            members = group["members"]
            keys = (m["stable_identity"] for m in members)
            saved = [committed[key] for key in keys if key in committed]
            unified = set(saved)
            state = ledger.state_of(group["group_id"])
            # Only unanimous, complete human coverage resolves a group.
            resolved = len(unified) == 1 and len(saved) == len(members)
            decorated.append({
                **group,
                "state": "committed" if resolved else state,
                "resolved": resolved,
                "committed_translation": next(iter(unified), None),
                "committed_members": len(saved),
                "variants": self._variants_of(group),
                "plurality": self._plurality_of(group),
            })
        # 已处理的沉到底部；其余按「有唯一最高频译法（可批量）、变体少」排。
        decorated.sort(
            key=lambda g: (
                _STATE_RANK.get(g["state"], 0),
                not g.get("plurality"),
                g["variant_count"],
                g["source"],
            )
        )
        return decorated

    @staticmethod
    def _variants_of(group: Mapping[str, Any]) -> List[Dict[str, Any]]:
        counts = Counter(member["translation"] for member in group["members"])
        return [
            {"translation": text, "count": count}
            for text, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    @staticmethod
    def _plurality_of(group: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """返回非空译文中唯一的最高频译法；并列第一没有多数胜者。"""
        counts = Counter(str(member.get("translation") or "") for member in group["members"])
        counts.pop("", None)
        ranked = counts.most_common(2)
        if not ranked or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
            return None
        text, count = ranked[0]
        total = sum(counts.values())
        return {
            "translation": text,
            "count": count,
            "total": total,
            "ratio": round(count / total, 4),
        }

    def units(
        self, run_id: str, *, code: str, limit: int = 200, offset: int = 0
    ) -> Dict[str, Any]:
        index = self.index(run_id)
        ledger = self.ledger(run_id)
        matching = [
            (identity, payload)
            for identity, payload in sorted(index.units.items())
            if code in (payload.get("codes") or ())
        ]
        committed = self.human_translations([identity for identity, _ in matching])
        # Preserve identity order on ties and only copy the requested page of payloads.
        ranked = [(identity, unit, ledger.state_of(identity)) for identity, unit in matching]
        ranked.sort(key=lambda item: (
            _STATE_RANK.get(item[2], 0), item[1]["relative_path"], item[1]["logical_key"]
        ))
        page = ranked[offset : offset + max(1, min(limit, 500))]
        rows = [
            {
                "stable_identity": identity,
                **unit,
                "state": state,
                "committed_translation": committed.get(identity),
                "resolved": identity in committed,
            }
            for identity, unit, state in page
        ]
        return {"available": True, "total": len(ranked), "offset": offset, "units": rows}

    def unit(self, run_id: str, stable_identity: str) -> Optional[Dict[str, Any]]:
        index = self.index(run_id)
        payload = index.units.get(stable_identity)
        if payload is None:
            return None
        rule = PlaceholderRule.for_adapter(payload["adapter_id"])
        terms = self.terms()
        term_index = self._term_index
        if term_index is None:
            term_index = self._term_index = _GlossaryIndex(terms)
        spans = []
        for term in term_index.candidates(terms, payload.get("source_text")):
            if term.status != "reviewed" or not term.applies_to(payload["relative_path"]):
                continue
            for start, end, form in term.find_source_spans(payload["source_text"]):
                spans.append(
                    {
                        "start": start,
                        "end": end,
                        "matched": form,
                        "source_term": term.source,
                        "required_target": term.target,
                        "satisfied": term.target in (payload.get("translation") or ""),
                    }
                )
        placeholders = [
            {"start": m.start(), "end": m.end(), "text": m.group(0)}
            for m in rule._pattern.finditer(payload["source_text"])
        ]
        group = None
        if payload.get("source_group"):
            group = index.group_for(payload["source_group"])
        committed = self.human_translations([stable_identity]).get(stable_identity)
        original = payload.get("translation") or ""
        return {
            "available": True,
            "stable_identity": stable_identity,
            **payload,
            # 回显：已定稿的看到自己写的那条，不是运行时的原值。
            "committed_translation": committed,
            "resolved": committed is not None,
            "original_translation": original,
            # 差异由服务端算（CSP 不允许外部库，手写 JS diff 又是一份没人测的实现）。
            "diff": diff_ops(original, committed) if committed is not None else [],
            # 高亮区间由服务端算，前端只渲染 —— 前端另写一套正则必然与判据漂移。
            "glossary_spans": sorted(spans, key=lambda s: s["start"]),
            "placeholder_spans": placeholders,
            "group": group,
            "ledger_state": self.ledger(run_id).state_of(stable_identity),
        }

    def decisions(self, run_id: str, *, limit: int = 100) -> Dict[str, Any]:
        events = [event for event in self._log().read_all() if event.run_id == run_id]
        rows = [
            {
                "decision_id": event.decision_id,
                "decided_at": event.decided_at,
                "action": event.action,
                "targets": list(event.targets),
                "translation": event.translation,
                "reason": event.reason,
                "actor": dict(event.actor),
                "details": dict(event.details),
            }
            for event in events[-limit:]
        ]
        return {"available": True, "total": len(events), "decisions": rows}

    # ----------------------------------------------------------------- checks

    def recheck(
        self, run_id: str, edits: Mapping[str, str], *, scope: Optional[str] = None
    ) -> Dict[str, Any]:
        return self.rechecker(run_id).check(edits, scope=scope).as_dict()

    # ----------------------------------------------------------------- writes

    def _actor(self) -> Dict[str, str]:
        # 这是操作会话与 OS 账户，**不是密码学身份**。面板无认证、只绑回环。
        try:
            os_user = getpass.getuser()
        except Exception:  # pragma: no cover
            os_user = ""
        return {
            "name": self.config.review.reviewer or os_user,
            "os_user": os_user,
            "host": socket.gethostname(),
            "pid": str(os.getpid()),
        }

    def _assert_writable(self) -> None:
        if self._is_busy():
            raise ReviewConflict(
                "有运行正在进行。TM 是单写者，且跑到一半的运行会读到半截数据 —— "
                "等它结束再提交。"
            )

    @staticmethod
    def _checked_revision(log: ReviewDecisionLog, expected_log_revision: Optional[str]) -> str:
        # Preserve the existing HTTP 500 on a stale bulk/glossary preflight.
        # Importing LogRevisionMismatch here would change the response to 409.
        revision = log.revision()
        if expected_log_revision is not None and expected_log_revision != revision:
            raise LogRevisionMismatch(
                "review log changed since you read it "
                f"(expected {expected_log_revision}, now {revision}); reload and retry"
            )
        return revision

    _pending = None

    def _write_scope(self):
        return nullcontext()

    def _record(self, run_id, events, expected_revision, *, mode="mark", history=None, log=None):
        log = log or self._log()
        pending = self._pending if events else None
        if pending and mode == "mark":
            pending.stage(events, mode)
        try:
            revision = log.append(events, expected_revision=expected_revision)
        except Exception:
            if not events or (not pending and not all(event.after for event in events)):
                raise
            try:
                saved = _reconcile(self.config.tm.database, log, events, history or {})
            except Exception as exc:
                # A live caller can handle an explicit external-edit conflict.
                # Keep unresolved I/O failures for a later recovery attempt.
                if pending and isinstance(exc, TMGuardError):
                    pending.clear(mode)
                raise ReviewConflict("Review 日志写入失败且无法安全还原 TM，请人工核对：" + str(exc)) from exc
            if saved:
                _project_ledger(self, run_id, saved, mode)
            if pending:
                pending.clear(mode)
            raise
        ledger = _project_ledger(self, run_id, events, mode)
        if pending:
            pending.clear(mode)
        return revision, ledger

    def commit(
        self,
        run_id: str,
        edits: Mapping[str, str],
        *,
        reason: str,
        expected_log_revision: Optional[str] = None,
        accepted_debt: Optional[Mapping[str, Any]] = None,
        allow_remote_override: bool = False,
        action: str = "commit",
        _trusted_bulk: bool = False,
    ) -> CommitOutcome:
        self._assert_writable()
        if not edits:
            raise ValueError("commit requires at least one edit")
        if len(edits) > MAX_COMMIT_ITEMS and not _trusted_bulk:
            raise ValueError(
                f"commit accepts at most {MAX_COMMIT_ITEMS} items per request; "
                f"split into chunks and carry the returned log_revision forward"
            )
        if not reason.strip():
            raise ValueError("commit requires a non-empty reason")

        # Validate and write the same immutable sidecar. Custom checkers need
        # not expose an index, so keep the service as their coordinate source.
        checker = self.rechecker(run_id)
        index = checker.index if type(checker) is ReviewRechecker else self.index(run_id)
        self._check_debt(checker.check(edits), accepted_debt)
        guard = partial(self._guard_unify, edits) if action == "unify" and self._guard_unify else None
        history = {} if self._pending else None
        entries = self._review_entries(index, edits)
        audit_id = uuid.uuid4().hex
        actor = self._actor()
        details = {"audit_id": audit_id, "accepted_debt": dict(accepted_debt or {})}
        try:
            with SQLiteTranslationMemory(self.config.tm.database) as tm, tm._review_with_images(
                entries, allow_remote_override, guard, history,
            ) as (outcome, before, after):
                events = [
                    ReviewDecisionEvent(
                        action="accept_debt" if accepted_debt else action,
                        run_id=run_id, targets=(identity,), translation=edits[identity],
                        reason=reason, actor=actor, details=details,
                        before={identity: before.get(identity)},
                        after={identity: after[identity]} if self._capture_after else {},
                    )
                    for identity in outcome.written
                ]
                if self._pending:
                    self._pending.stage(events, "commit", tm, history)
        except TMGuardError as exc:
            raise ReviewConflict(str(exc)) from exc
        revision, _ = self._record(run_id, events, expected_log_revision, mode="commit", history=history)
        return CommitOutcome(
            audit_id=audit_id,
            requested=len(edits),
            written=len(outcome.written),
            guarded=outcome.guarded,
            rejected=(),
            log_revision=revision,
            committed_target_ids=outcome.written,
        )

    @staticmethod
    def _check_debt(result, accepted_debt):
        if result.unknown_identities:
            raise ValueError(
                f"these identities are not in this run's review index: "
                f"{', '.join(result.unknown_identities)}"
            )
        introduced = result.introduced_errors
        if introduced:
            allowed = set((accepted_debt or {}).get("codes") or ())
            unexplained = [
                f"{identity}:{code}" for identity, code in introduced if code not in allowed
            ]
            if unexplained or not str((accepted_debt or {}).get("reason", "")).strip():
                raise ValueError(
                    "这次编辑引入了新的 error："
                    + ", ".join(unexplained or [f"{i}:{c}" for i, c in introduced])
                    + "。确认要带着它们落表的话，请提供 accepted_debt{codes, reason}。"
                )

    # The legacy service writes before-images only. The coordinated dashboard
    # records both images and rechecks unanimous edits under the SQLite lock.
    _capture_after = False
    _guard_unify = None

    def _review_entries(self, index, edits):
        entries = []
        for identity, text in edits.items():
            unit = index.units[identity]
            entries.append(TMEntry(
                stable_identity=identity,
                project_id=self.config.project.id,
                adapter_id=unit["adapter_id"],
                relative_path=unit["relative_path"],
                logical_key=unit["logical_key"],
                source_text=unit["source_text"],
                source_fingerprint=unit["source_fingerprint"],
                translation=text,
                **HUMAN_REVIEW_FIELDS,
            ))
        return entries

    def unify(
        self,
        run_id: str,
        group_id: str,
        translation: str,
        *,
        reason: str,
        expected_log_revision: Optional[str] = None,
        allow_remote_override: bool = False,
    ) -> CommitOutcome:
        """把一个同源组的**全部成员**统一到同一条译文。

        必须为每个成员各写一行：靠「写一条然后指望同源传播」在真机上不成立 ——
        `_resolve` 的第一分支是 `lookup()`，它对 legacy_clean 影子行照样返回，
        `lookup_reviewed_source` 根本轮不到。
        成员含空译文的那些（QA 记录里看不见），漏掉就只统一了一半。
        """
        index = self.index(run_id)
        group = index.group_for(group_id)
        if group is None:
            raise ValueError(f"unknown same-source group: {group_id}")
        edits = {member["stable_identity"]: translation for member in group["members"]}
        return self.commit(
            run_id,
            edits,
            reason=reason,
            expected_log_revision=expected_log_revision,
            allow_remote_override=allow_remote_override,
            action="unify",
        )

    def _bulk_groups(self, run_id: str):
        """Page through the public filter before any commit can reorder the queue."""
        rows = []
        while True:
            page = self.groups(run_id, limit=500, offset=len(rows))
            batch = list(page["groups"])
            rows.extend(batch)
            if not batch or len(rows) >= int(page["total"]):
                return rows

    def unify_majorities(
        self,
        run_id: str,
        *,
        reason: str,
        expected_log_revision: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按唯一最高频的非空译文同步，每组遇到新增 error 就整组跳过。

        候选取自服务端审查队列，可超过普通请求的 100 条上限。
        写入时重新校验剩余候选，保留远端保护并逐组报告不完整的写入。
        """
        self._assert_writable()
        if not reason.strip():
            raise ValueError("majority sync requires a non-empty reason")
        log = self._log()
        revision = self._checked_revision(log, expected_log_revision)

        rows = self._bulk_groups(run_id)
        unresolved = [row for row in rows if not row.get("resolved")]
        eligible = [_PluralityChoice.from_group(row) for row in unresolved if row.get("plurality")]
        skipped = [row for row in unresolved if not row.get("plurality")]

        precheck = self.rechecker(run_id).check(_plurality_edits(eligible))
        errors: Dict[str, List[str]] = {}
        for identity, code in precheck.introduced_errors:
            errors.setdefault(identity, []).append(code)
        validation_skipped = [choice for choice in eligible if any(i in errors for i in choice.targets)]
        blocked = {choice.group_id for choice in validation_skipped}
        writable_edits = _plurality_edits(choice for choice in eligible if choice.group_id not in blocked)

        outcome = None
        if writable_edits:
            outcome = self.commit(
                run_id, writable_edits, reason=reason, expected_log_revision=revision,
                action="unify", _trusted_bulk=True,
            )
            revision = outcome.log_revision

        written = set(outcome.committed_target_ids if outcome else ())
        guarded = dict(outcome.guarded if outcome else ())
        audit_id = outcome.audit_id if outcome else ""
        results = [choice.report(written, guarded, errors, audit_id) for choice in eligible]
        completed = sum(1 for item in results if item["complete"])
        return {
            "strategy": "unique_non_empty_plurality",
            "minimum_ratio": None,
            "groups_total": len(rows),
            "groups_unresolved": len(unresolved),
            "groups_eligible": len(eligible),
            "groups_skipped_tied": len(skipped),
            "groups_skipped_validation": len(validation_skipped),
            "groups_completed": completed,
            "groups_incomplete": len(results) - completed,
            "items_requested": sum(int(item["requested"]) for item in results),
            "items_written": sum(int(item["written"]) for item in results),
            "log_revision": revision,
            "skipped": [
                {"group_id": row["group_id"], "source": row["source"]}
                for row in skipped
            ],
            "results": results,
        }

    def exclude_glossary_scope(
        self,
        run_id: str,
        cluster_id: str,
        path_glob: str,
        *,
        reason: str,
        expected_log_revision: Optional[str] = None,
    ) -> Dict[str, Any]:
        """把当前术语从指定资源路径排除，并留下双重审计。

        术语文件是版本控制资产，human+reviewed 又受 G01 绝对保护，因此不能走普通
        ``upsert_term``。这里复用 destructive maintenance：自动备份、diff、维护日志，
        同时在面板 append-only 决策日志登记操作者、理由和前后像。
        """
        self._assert_writable()
        if not reason.strip():
            raise ValueError("glossary exclusion requires a non-empty reason")
        pattern = str(path_glob or "").strip().replace("\\", "/")
        if not pattern:
            raise ValueError("glossary exclusion requires a path or path glob")
        pure = PurePosixPath(pattern)
        if pure.is_absolute() or ".." in pure.parts or ":" in pattern:
            raise ValueError("exclude_scope must be a project-relative POSIX path glob")
        if pattern in {"*", "**", "*.mo", "**/*", "**/*.mo"}:
            raise ValueError(
                "exclude_scope is too broad for the review panel; use glossary maintenance "
                "to disable or rescope a term"
            )

        index = self.index(run_id)
        cluster = index.cluster_for(cluster_id)
        if cluster is None:
            raise ValueError(f"unknown glossary cluster: {cluster_id}")
        matching_files = [
            path
            for path in cluster.get("files", ())
            if fnmatch.fnmatchcase(path, pattern)
        ]
        if not matching_files:
            raise ValueError(
                "exclude_scope does not match any affected file in this review cluster"
            )
        term = self._term_for_cluster(cluster)
        if term is None:
            raise ValueError("glossary term behind this cluster no longer exists")

        log = self._log()
        revision = self._checked_revision(log, expected_log_revision)
        if pattern in term.exclude_scope:
            return {
                "complete": True,
                "changed": False,
                "source_term": term.source,
                "required_target": term.target,
                "exclude_scope": list(term.exclude_scope),
                "matched_files": matching_files,
                "log_revision": revision,
            }

        updated = replace(term, exclude_scope=(*term.exclude_scope, pattern))
        terms = list(self.terms())
        terms[terms.index(term)] = updated
        self._glossary.destructive_replace_all(terms, destructive=True, reason=reason)
        self._terms = tuple(terms)
        self._pipeline = None
        self._term_index = None
        event = ReviewDecisionEvent(
            action="glossary",
            run_id=run_id,
            targets=(cluster_id,),
            reason=reason,
            before={cluster_id: asdict(term)},
            details={
                "operation": "add_exclude_scope",
                "path_glob": pattern,
                "matched_files": matching_files,
                "after": asdict(updated),
                "maintenance_directory": str(self._glossary.maintenance_directory),
            },
            actor=self._actor(),
        )
        revision = log.append([event], expected_revision=revision)
        return {
            "complete": True,
            "changed": True,
            "source_term": updated.source,
            "required_target": updated.target,
            "exclude_scope": list(updated.exclude_scope),
            "matched_files": matching_files,
            "decision_id": event.decision_id,
            "log_revision": revision,
        }

    def revert(
        self,
        run_id: str,
        decision_ids: Sequence[str],
        *,
        expected_log_revision: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._assert_writable()
        wanted = set(decision_ids)
        if not wanted:
            raise ValueError("revert requires at least one decision_id")
        log = self._log()
        events = [event for event in log.read_all() if event.decision_id in wanted]
        missing = wanted - {event.decision_id for event in events}
        if missing:
            raise ValueError(f"unknown decision ids: {', '.join(sorted(missing))}")

        snapshots = [
            {"stable_identity": key, "row": event.before.get(key)}
            for event in events for key in event.targets
        ]
        targets = [snapshot["stable_identity"] for snapshot in snapshots]
        with SQLiteTranslationMemory(self.config.tm.database) as tm:
            try:
                restored = tm.restore_rows(snapshots)
            except TMGuardError as exc:
                raise ReviewConflict(str(exc)) from exc

        event = ReviewDecisionEvent(
            action="revert",
            run_id=run_id,
            targets=tuple(targets),
            reason="撤销",
            details={"reverted_decision_ids": sorted(wanted)},
            actor=self._actor(),
        )
        revision = log.append([event], expected_revision=expected_log_revision)
        ledger = self.ledger(run_id)
        for identity in targets:
            ledger.mark(identity, "reverted")
        ledger.save()
        return {"restored": restored, "targets": targets, "log_revision": revision}

    def mark(
        self,
        run_id: str,
        items: Sequence[Mapping[str, Any]],
        *,
        expected_log_revision: Optional[str] = None,
    ) -> Dict[str, Any]:
        """草稿 / 跳过 / 待议。不写 TM，只进日志与 ledger。"""
        if len(items) > MAX_DECISION_ITEMS:
            raise ValueError(f"at most {MAX_DECISION_ITEMS} items per request")
        actor = self._actor()
        events = []
        for item in items:
            action = str(item.get("action", ""))
            if action not in _MARK_ACTIONS:
                raise ValueError(f"mark only accepts draft/skip/defer, got {action!r}")
            events.append(
                ReviewDecisionEvent(
                    action=action,
                    run_id=run_id,
                    targets=(str(item["target_id"]),),
                    translation=item.get("translation"),
                    reason=str(item.get("reason", "")),
                    actor=actor,
                )
            )
        revision, ledger = self._record(run_id, events, expected_log_revision)
        return {"log_revision": revision, "counters": ledger.counters()}
