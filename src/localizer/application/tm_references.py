"""Read-only examples for pending text. These never participate in TM resolution."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re
from typing import Mapping, Sequence, Tuple
import unicodedata

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
from localizer.application.local_build import LocalBuildPipeline, ResourceBuild
from localizer.domain.translation_unit import TranslationUnit
from localizer.application.reuse_policy import group, role


@dataclass(frozen=True)
class Reference:
    source: str
    translation: str


# Use word overlap for inflected/spaced languages and bigrams for unsegmented text.
_WORD = re.compile(r"[^\W\d_]+")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_MARKUP = re.compile(r"<[^>]+>|\{[^}]+\}|%\([^)]+\)\w?|\$[^$]+\$")


def _features(text: str) -> frozenset[str]:
    text = unicodedata.normalize("NFKC", _MARKUP.sub(" ", text)).casefold()
    features = set()
    for word in _WORD.findall(text):
        if _CJK.search(word):
            features.update(word[i:i + 2] for i in range(len(word) - 1))
        elif len(word) > 1:
            features.add(word)
    return frozenset(features)


def select_references(
    tm: SQLiteTranslationMemory, resources: Sequence[ResourceBuild],
    translations: Mapping[str, str], pending: Sequence[TranslationUnit],
    pipeline: LocalBuildPipeline, limit: int,
) -> Mapping[str, Tuple[Reference, ...]]:
    """Restrict an optional retrieval pass to reviewed hits in the active language pair.

    TM coordinates do not store locales. Join to current extracted units to exclude stale
    sources, removed files, filtered entries, inactive variants and unrelated projects.
    """
    if not pending or not translations or not limit:
        return {}
    project = pending[0].project_id
    approved = {
        key: fingerprint for key, fingerprint, target in tm.reviewed_prompt_rows(project)
        if translations.get(key) == target and target.strip() and len(target) <= 512
    }
    if not approved:
        return {}
    examples = []
    targets = {}
    conflicts = set()
    postings = defaultdict(list)
    for resource in resources:
        for unit in resource.units:
            key = unit.stable_identity
            if (key not in approved or unit.project_id != project or len(unit.source_text) > 512
                    or approved[key] != unit.source_fingerprint):
                continue
            target = translations[key]
            pair = (unit.source_locale, unit.target_locale)
            source_key = (pair, unit.source_text)
            if targets.setdefault(source_key, target) != target:
                conflicts.add(source_key)
            features = _features(unit.source_text)
            if not features or any(issue.severity == "error"
                                   for issue in pipeline.inspect_unit(unit, target).records):
                continue
            index = len(examples)
            examples.append((unit, features, Reference(unit.source_text, target)))
            for word in features:
                postings[pair, word].append(index)

    selected = {}
    for unit in pending:
        if unit.project_id != project:
            continue
        pair = (unit.source_locale, unit.target_locale)
        features = _features(unit.source_text[:512])
        # Bound per-unit work even for very common words in large games.
        buckets = [postings[pair, word] for word in sorted(features) if (pair, word) in postings]
        candidates = set()
        for bucket in sorted(buckets, key=len)[:6]:
            candidates.update(bucket[:128])
        ranked = []
        for index in candidates:
            other, words, example = examples[index]
            if ((pair, example.source) in conflicts or example.source == unit.source_text
                    or (role(other) and role(unit) and role(other) != role(unit))):
                continue
            shared = features & words
            similarity = 2 * len(shared) / (len(features) + len(words))
            same_file = (other.adapter_id, other.relative_path) == (unit.adapter_id, unit.relative_path)
            same_context = bool(role(unit) and role(unit) == role(other))
            same_group = bool(same_file and group(unit) and group(unit) == group(other))
            if similarity < 0.45 or (len(shared) < 2 and not (
                    (same_file or same_context or same_group) and any(len(word) >= 5 for word in shared))):
                continue
            score = similarity + 0.15 * same_file + 0.2 * same_context + 0.15 * same_group
            ranked.append((-score, other.stable_identity, example))
        unique = dict.fromkeys(example for _, _, example in sorted(ranked))
        if unique:
            selected[unit.stable_identity] = tuple(unique)[:limit]
    return selected
