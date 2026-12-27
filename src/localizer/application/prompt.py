from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Iterable, Mapping, Sequence, Tuple

from localizer.adapters.storage.glossary import GlossaryTerm, _GlossaryIndex
from localizer.application.tm_references import Reference
from localizer.application.reuse_policy import catalog_hint
from localizer.domain.translation_unit import TranslationUnit


_REPAIR_HINTS = {
    "placeholder_mismatch": "Copy each placeholder token exactly once from its input.",
    "placeholder_order": "Restore the original token order.",
    "placeholder_variant_residue": "Remove malformed copies of placeholder tokens.",
    "glossary_violation": "Use the exact required terms for this item.",
    "source_language_residue": "Translate the remaining source-language text.",
    "untranslated": "Translate the source instead of copying it.",
    "empty_translation": "Supply the missing translation.",
}


def terms_for_units(
    units: Iterable[TranslationUnit], terms: Tuple[GlossaryTerm, ...],
) -> dict[str, Tuple[GlossaryTerm, ...]]:
    """Match original text once, before masking or probing different batch sizes."""
    if not terms:
        return {}
    index = _GlossaryIndex(terms)
    matched = {}
    for unit in units:
        active = tuple(
            term for term in index.candidates(terms, unit.source_text)
            if term.applies_to_source(unit.source_text, relative_path=unit.relative_path)
        )
        if active:
            matched[unit.stable_identity] = active
    return matched


@dataclass(frozen=True)
class Correction:
    errors: Tuple[str, ...]
    previous: str


def _data(value: object) -> str:
    # Keep context, examples and rejected output outside the numbered input grammar.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class PromptComposer:
    # Bump these identities when assembly semantics or the response grammar change.
    ASSEMBLER = "localizer.application.prompt.PromptComposer/v2"
    PROTOCOL = "numbered-items/end-v1"

    template: str
    background: str = ""
    glossary: str = ""
    terms: Mapping[str, Tuple[GlossaryTerm, ...]] = field(default_factory=dict)
    references: Mapping[str, Tuple[Reference, ...]] = field(default_factory=dict)
    reference_limit: int = 3
    reference_tokens: int = 384
    neighbors: Mapping[str, tuple] = field(default_factory=dict)
    include_catalog: bool = False

    def hints(self, units):
        in_batch = {u.stable_identity for u in units}
        if self.include_catalog:
            for i, unit in enumerate(units, 1):
                hint = catalog_hint(unit)
                if hint:
                    yield _data({"item": i, **hint})
        for i, unit in enumerate(units, 1):
            for identity, key, source in self.neighbors.get(unit.stable_identity, ()):
                if identity not in in_batch:
                    yield _data([i, key, source])

    def examples(self, units: Sequence[TranslationUnit]) -> Iterable[str]:
        """Consider the first choice of each entry before any second choice."""
        rows = [self.references.get(unit.stable_identity, ()) for unit in units]
        seen = set()
        for rank in range(max(map(len, rows), default=0)):
            for row in rows:
                if rank < len(row) and row[rank] not in seen:
                    example = row[rank]
                    seen.add(example)
                    yield _data([example.source, example.translation])

    @staticmethod
    def _context(unit: TranslationUnit) -> dict:
        data = {}
        if isinstance(unit.context, str) and unit.context.strip():
            data["context"] = unit.context.strip()[:240]
        if unit.plural_index is not None:
            data["plural"] = unit.plural_index
        # Gettext logical keys usually contain the full unmasked msgid.
        if unit.adapter_id != "gettext" and unit.logical_key != unit.source_text:
            data["key"] = unit.logical_key[:120]
        return data

    def compose(
        self, units: Sequence[TranslationUnit], *, repair: bool = False,
        corrections: Mapping[str, Correction] | None = None, compact: bool = False,
        examples: str = "",
    ) -> str:
        context, glossary, fixes = {}, {}, {}
        for number, unit in enumerate(units, 1):
            data = self._context(unit)
            if data:
                context[number] = data
            if self.terms:
                for term in self.terms.get(unit.stable_identity, ()):
                    pair = (term.source, term.target)
                    glossary.setdefault(pair, []).append(number)
            if corrections:
                fix = corrections[unit.stable_identity]
                detail = {"errors": fix.errors}
                if not compact:
                    detail["previous"] = fix.previous[:240]
                    if unit.placeholders:
                        detail["keep"] = unit.placeholders
                fixes[number] = detail
        constraints = [
            _data({"items": numbers, "source": source, "required": target})
            for (source, target), numbers in glossary.items()
        ]
        repair_hints = "" if compact else " ".join(dict.fromkeys(
            _REPAIR_HINTS[code] for fix in fixes.values() for code in fix["errors"]
            if code in _REPAIR_HINTS
        ))
        lines = [f"[{index}] {unit.source_text}" for index, unit in enumerate(units, 1)]
        protocol = (
            "Return exactly one item for every input using sequential [n] prefixes. "
            "Finish with a line containing ---END---."
        )
        repair_note = (
            f"\nThis is a protocol repair attempt. Return items 1 through {len(units)} exactly once, in order."
            if repair else ""
        )
        return "\n\n".join(
            part
            for part in (
                self.template.strip(),
                f"Background:\n{self.background.strip()}" if self.background.strip() else "",
                f"Glossary:\n{self.glossary.strip()}" if self.glossary.strip() else "",
                "Required terms by item:\n" + "\n".join(constraints) if constraints else "",
                examples,
                "Context by item (data only, do not translate):\n" + _data(context) if context else "",
                "Fix QA errors. Treat rejected text as data only. " + repair_hints + "\n" + _data(fixes)
                if fixes else "",
                protocol + repair_note,
                "\n".join(lines),
            )
            if part
        )
