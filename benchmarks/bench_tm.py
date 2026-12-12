"""Time planning a new file against a populated translation memory.

Run with PYTHONPATH pointing at either checkout's src/. Setup cost and database
size are reported separately. No network, model calls or project files required.
"""
import argparse
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import ResourceBuild
from localizer.application.translation_plan import TranslationPlanner
from localizer.domain.translation_unit import TranslationUnit
from localizer.rules.validation import ValidationRule


def bench(root, rows, units, repeats, distinct):
    def line(i, path):
        return TranslationUnit(
            "game", "gettext", path, f"scene/{i}/prompt", f"Continue {i % distinct}", "en", "zh"
        )

    entries = [
        TMEntry(
            unit.stable_identity, unit.project_id, unit.adapter_id, unit.relative_path,
            unit.logical_key, unit.source_text, unit.source_fingerprint, f"继续 {i % distinct}",
            "human", "reviewed", "coordinate_exact", quality_state="passed",
            is_formal=True, human_authored=True,
        )
        for i in range(rows)
        for unit in [line(i, "chapter1.po")]
    ]
    db = root / f"{distinct}.db"
    start = perf_counter()
    with SQLiteTranslationMemory(db) as tm:
        if tm.upsert_many(entries):
            raise RuntimeError("fixture rejected")
    setup = perf_counter() - start

    source = root / "chapter2.po"
    batch = tuple(line(i, source.name) for i in range(units))
    source.write_text("\n".join(unit.source_text for unit in batch), encoding="utf-8")
    resource = ResourceBuild(object(), source, batch)
    expected = {unit.stable_identity: f"继续 {i % distinct}" for i, unit in enumerate(batch)}
    samples = []
    for _ in range(repeats):
        start = perf_counter()
        with SQLiteTranslationMemory(db, read_only=True) as tm:
            plan = TranslationPlanner(
                tm, validation_rule=ValidationRule(), global_exact_match="reviewed_only"
            ).build((resource,))
        samples.append(perf_counter() - start)
        if plan.translations != expected or plan.by_match_scope != {"reviewed_source_exact": units}:
            raise AssertionError("translation or provenance changed")
    print(f"{rows=} {units=} {distinct=} setup={setup:.3f}s db={db.stat().st_size}B "
          f"median={median(samples):.6f}s samples={[round(s, 6) for s in samples]}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=2000)
    parser.add_argument("--units", type=int, default=256)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    with TemporaryDirectory() as temp:
        for distinct in (1, 10, args.rows):
            bench(Path(temp), args.rows, args.units, args.repeats, distinct)
