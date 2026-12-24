"""Explain cross-coordinate reuse without changing stored identities or review state."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import re
import unicodedata

from localizer.domain.translation_unit import TranslationUnit
from localizer.application.review_confidence import DEFAULT_THRESHOLD, threshold, variant_score


def _normalized(value):
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _parts(key):
    # A coordinate is opaque to the core. Delimiters are weak grouping evidence
    # only, never a game-specific dictionary or a substitute for an explicit role.
    return tuple(p for p in re.split(r"[/.:\\]+", _normalized(key).replace("~1", "/")) if p)


def role(unit):
    return _normalized(unit.metadata.get("tm_context") or unit.context)


def keyed_id(unit):
    """Only an explicitly keyed catalog may expose a technical msgid as data."""
    if unit.adapter_id != "gettext" or unit.metadata.get("gettext_layout") != "keyed_source":
        return ""
    key = unit.metadata.get("msgid")
    if (not isinstance(key, str) or not re.fullmatch(r"[\w./:-]{1,120}", key)
            or key.startswith(("/", ".")) or ".." in key or "://" in key
            or "---end---" in key.casefold() or _normalized(key) == _normalized(unit.source_text)):
        return ""
    return key


def catalog_hint(unit):
    key = keyed_id(unit)
    if not key:
        return {}
    data = {"key": key}
    # A short catalog name can distinguish namespaces. Never send parent directories.
    filename = unit.relative_path.rsplit("/", 1)[-1]
    if (re.fullmatch(r"[\w.-]{1,64}\.(?:po|mo)", filename, re.I)
            and ".." not in filename and "---end---" not in filename.casefold()):
        data["catalog"] = filename
    return data


def _key(unit):
    if unit.adapter_id == "gettext":
        return keyed_id(unit)
    return unit.logical_key if unit.logical_key != unit.source_text else ""


def group(unit):
    return _parts(_key(unit))[:-1]


def _family(unit):
    """Numbered siblings are weak evidence only, never a stand-alone match."""
    key = _normalized(_key(unit))
    if not any(c.isdigit() for c in key) or sum(c.isalpha() for c in key) < 3:
        return ""
    return re.sub(r"\d+", "#", key)


def neighbor_hints(resources, pending):
    """Only adjacent, already pending sources. Never send filtered data or stored translations."""
    eligible = {u.stable_identity for u in pending}
    hints = {}
    for resource in resources:
        rows = resource.units
        for i, unit in enumerate(rows):
            if unit.stable_identity not in eligible:
                continue
            branch, context = group(unit), role(unit)
            if not (branch or context):
                continue
            nearby = []
            for j in (i - 1, i + 1):
                if not 0 <= j < len(rows):
                    continue
                other = rows[j]
                if (other.stable_identity in eligible and other.source_text != unit.source_text
                        and (other.project_id, other.adapter_id, other.relative_path)
                        == (unit.project_id, unit.adapter_id, unit.relative_path)
                        and (unit.source_locale, unit.target_locale) == (other.source_locale, other.target_locale)
                        and role(other) == context and branch == group(other)):
                    if other.placeholders or re.search(r"[%{}<>$\r\n]|---END---|\[\d+\]", other.source_text):
                        continue
                    key = _key(other)[:100]
                    nearby.append((other.stable_identity, key, other.source_text[:160]))
            if nearby:
                hints[unit.stable_identity] = tuple(nearby)
    return hints


@dataclass(frozen=True)
class ReuseDecision:
    action: str
    reason: str
    scope: str = ""
    origin: str = ""
    previous_key: str = ""
    previous_file: str = ""

    def as_dict(self):
        return dict(asdict(self), evidence=evidence_level(self.reason))


class ContextIndex:
    """Collect active, approved evidence once. Avoid dependence on the newest row alone."""

    def __init__(self, resources, tm, filtered):
        self.roles = defaultdict(set)
        self.adapters = defaultdict(set)
        self.groups = defaultdict(set)
        self.keys = defaultdict(set)
        self.leaves = defaultdict(set)
        self.local_groups = defaultdict(set)
        self.families = Counter()
        self.local_count = Counter()
        self.sources = {}
        self.group_counts = Counter()
        self.active_identities = {u.stable_identity for r in resources for u in r.units}
        active = {u.stable_identity: u for r in resources for u in r.units
                  if u.stable_identity not in filtered}
        self.active = active
        self.by_coordinate = None
        if not active:
            return
        for project in {u.project_id for u in active.values()}:
            for identity, fingerprint, translation in tm.reviewed_prompt_rows(project):
                other = active.get(identity)
                if other is None or other.source_fingerprint != fingerprint:
                    continue
                key = (project, fingerprint, translation, other.source_locale, other.target_locale)
                self.sources.setdefault(("active", key), other)
                if role(other):
                    self.roles[key].add(role(other))
                    self.sources.setdefault(("same_context", key, role(other)), other)
                self.adapters[key].add(other.adapter_id)
                pair = key, other.adapter_id
                self.sources.setdefault(("format", pair), other)
                if not _key(other):
                    continue
                self.keys[pair].add(_key(other))
                self.leaves[pair].add(_parts(_key(other))[-1:])
                self.sources.setdefault(("same_key", pair, _key(other)), other)
                self.sources.setdefault(("same_leaf", pair, _parts(_key(other))[-1:]), other)
                local = pair, other.relative_path
                self.sources.setdefault(("file", local), other)
                self.local_count[local] += 1
                if _family(other):
                    self.families[local, _family(other)] += 1
                    self.sources.setdefault(("numbered_consensus", local, _family(other)), other)
                if group(other):
                    self.groups[pair].add(group(other))
                    self.local_groups[local].add(group(other))
                    self.group_counts[local, group(other)] += 1
                    self.sources.setdefault(("same_group", local, group(other)), other)

    def witness(self, unit, entry, reason):
        key = (unit.project_id, unit.source_fingerprint, entry.translation,
               unit.source_locale, unit.target_locale)
        pair = key, unit.adapter_id
        local = pair, unit.relative_path
        if reason == "same_context":
            return self.sources.get((reason, key, role(unit)))
        if reason == "same_key":
            return self.sources.get((reason, pair, _key(unit)), entry)
        if reason == "same_leaf":
            return self.sources.get((reason, pair, _parts(_key(unit))[-1:]))
        if reason == "numbered_consensus":
            return self.sources.get((reason, local, _family(unit)))
        if reason == "same_group":
            return self.sources.get((reason, local, group(unit)))
        return (self.sources.get(("same_group", local, group(unit)))
                or self.sources.get(("file", local))
                or self.sources.get(("format", pair))
                or self.sources.get(("active", key)))

    def assess(self, unit: TranslationUnit, entry):
        key = (unit.project_id, unit.source_fingerprint, entry.translation,
               unit.source_locale, unit.target_locale)
        pair = key, unit.adapter_id
        here, branch = role(unit), group(unit)
        # Strongest evidence first. A matching explicit context can cross files or formats.
        roles = self.roles.get(key)
        if here and roles:
            return "same_context" if here in roles else "context_shift"
        if here or roles:
            return "missing_context"
        if not _key(unit):
            return "missing_context"
        if key not in self.adapters:
            # A moved file can retain its full key. Never treat an existing but
            # filtered, changed or other-language coordinate as evidence of a move.
            if (unit.adapter_id != "gettext" and entry.stable_identity not in self.active_identities
                    and entry.adapter_id == unit.adapter_id
                    and entry.relative_path != unit.relative_path and entry.logical_key == unit.logical_key):
                return "same_key"
            return "missing_context"
        if unit.adapter_id not in self.adapters[key]:
            return "different_adapter"
        if _key(unit) in self.keys[pair]:
            return "same_key"
        local = pair, unit.relative_path
        if branch in self.local_groups.get(local, ()):
            # A single sibling can be the reverse action or a different object.
            if unit.adapter_id == "gettext" and self.group_counts[local, branch] < 2:
                return "weak_context"
            return "same_group"
        if _family(unit) and self.families[local, _family(unit)] >= 2:
            return "numbered_consensus"
        if unit.adapter_id == "gettext":
            if branch and branch in self.groups.get(pair, ()):
                return "weak_context"
            if branch and self.groups.get(pair):
                return "group_shift"
            return "weak_context" if self.local_count[local] else "missing_context"
        if branch and branch in self.groups.get(pair, ()):
            return "same_group"
        if branch and self.groups.get(pair):
            return "group_shift"
        # An unqualified key moved under a prefix can still identify the same label.
        parts = _parts(unit.logical_key)
        if parts and parts[-1:] in self.leaves[pair]:
            return "same_leaf"
        return "missing_context"

    def assess_legacy(self, unit, coordinates):
        """Require two clean, current siblings. A normalized majority alone is insufficient."""
        if not coordinates or role(unit) or not _key(unit):
            return "legacy_consensus"
        if self.by_coordinate is None:
            self.by_coordinate = {(u.project_id, u.adapter_id, u.relative_path, u.logical_key): u
                                  for u in self.active.values()}
        branch, family = group(unit), _family(unit)
        matches = 0
        for adapter, path, key, source in coordinates:
            if (adapter, path, source) != (unit.adapter_id, unit.relative_path, unit.source_text):
                continue
            other = self.by_coordinate.get((unit.project_id, adapter, path, key))
            if (other is None or other.source_text != source or role(other)
                    or other.logical_key == unit.logical_key
                    or (other.source_locale, other.target_locale) != (unit.source_locale, unit.target_locale)):
                continue
            if (branch and branch == group(other)) or (family and family == _family(other)):
                matches += 1
                if matches >= 2:
                    return "legacy_siblings"
        return "legacy_consensus"


SAFE_REASONS = {"same_context", "same_group", "same_key", "same_leaf",
                "numbered_consensus", "legacy_siblings"}


def evidence_level(reason):
    if reason in ("context_shift", "reviewed_conflict", "target_qa"):
        return "conflict"
    if reason in ("same_context", "coordinate"):
        return "strong"
    if reason in SAFE_REASONS:
        return "structural"
    if reason in ("weak_context", "legacy_consensus", "group_shift", "different_adapter"):
        return "weak"
    return "unknown"


def review_variants(resources, translations, cutoff=DEFAULT_THRESHOLD):
    """Compare resolved entries within this plan. Differences are leads, not TM edits."""
    first, variants = {}, set()
    cutoff = threshold(cutoff)
    local = defaultdict(dict)
    examples = []
    checked = 0
    for resource in resources:
        for unit in resource.units:
            value = translations.get(unit.stable_identity)
            if not value:
                continue
            checked += 1
            key = (unit.project_id, unit.source_locale, unit.target_locale, unit.source_text)
            if first.setdefault(key, value) != value:
                variants.add(key)
    if variants:
        for resource in resources:
            for unit in resource.units:
                key = (unit.project_id, unit.source_locale, unit.target_locale, unit.source_text)
                if key not in variants:
                    continue
                value = translations.get(unit.stable_identity)
                context = role(unit)
                if not value or not (context or group(unit)):
                    continue
                scope = (key, context or (unit.adapter_id, unit.relative_path, group(unit)))
                local[scope].setdefault(value, []).append(unit)
    groups = queued = 0
    for (_, context), values in local.items():
        if len(values) < 2:
            continue
        groups += 1
        counts = Counter({value: len(units) for value, units in values.items()})
        score, evidence = variant_score(counts, explicit=isinstance(context, str))
        if score <= cutoff:
            continue
        queued += 1
        ranked = counts.most_common()
        other, unit = values[ranked[0][0]][0], values[ranked[-1][0]][0]
        examples.append(dict(file=unit.relative_path, key=unit.logical_key, confidence=score, reason=evidence,
                             previous_file=other.relative_path, previous_key=other.logical_key))
    examples.sort(key=lambda row: (-row["confidence"], row["file"], row["key"]))
    return dict(checked=checked, distinct_sources=len(first), variable_sources=len(variants),
                same_context_groups=groups, threshold=cutoff, review_groups=queued,
                below_or_equal=groups - queued, examples=examples[:12])


def summarize(policy, decisions, resources, old_hits, new_hits, old_pending, new_pending):
    counts = Counter(d.action for d in decisions.values())
    reasons = Counter(d.reason for d in decisions.values())
    levels = Counter(evidence_level(d.reason) for d in decisions.values() if d.reason != "filtered")
    samples = []
    for r in resources:
        for u in r.units:
            d = decisions[u.stable_identity]
            if d.reason in SAFE_REASONS or d.reason in ("coordinate", "filtered", "unmatched", "embedded"):
                continue
            samples.append({"file": u.relative_path, "key": u.logical_key, **d.as_dict()})
            if len(samples) == 30:
                break
        if len(samples) == 30:
            break
    return {"policy": policy, "actions": dict(counts), "reasons": dict(reasons), "evidence": dict(levels),
            "classic": {"hits": old_hits, "pending": old_pending},
            "contextual": {"hits": new_hits, "pending": new_pending}, "examples": samples}
