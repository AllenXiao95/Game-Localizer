"""Time a project-history page over independent edits to a single run, using real files."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from localizer.adapters.storage.sqlite_tm import HUMAN_REVIEW_FIELDS, SQLiteTranslationMemory, TMEntry
from localizer.application.quality_gate import QARecord
from localizer.application.review_index import ReviewIndex, ReviewIndexWriter
from localizer.application.review_log import ReviewDecisionEvent
from localizer.domain.translation_unit import TranslationUnit
from localizer.web.review import ReviewService
from localizer.web.review_recovery import project_change_history


def fixture(root, count):
    config = SimpleNamespace(
        glossary=SimpleNamespace(file=root / "glossary.json"),
        review=SimpleNamespace(decisions_file=root / "decisions.jsonl", reviewer="test"),
        tm=SimpleNamespace(database=root / "tm.sqlite"),
    )
    service = ReviewService(config, output_root=root, workspace_root=root)
    units = tuple(
        TranslationUnit("ui", "gettext", "menu.mo", f"key{i}", f"Нажмите здесь {i}", "ru", "zh", "")
        for i in range(count)
    )
    records = [QARecord("empty_translation", "error", "empty", u.stable_identity, u.relative_path)
               for u in units]
    ReviewIndexWriter.write(root / "preview" / "demo" / "reports", [(None, units)], records)
    stamp = "2026-08-01T00:00:00Z"
    with SQLiteTranslationMemory(config.tm.database) as tm:
        tm.apply_human_review([
            TMEntry(u.stable_identity, u.project_id, u.adapter_id, u.relative_path, u.logical_key,
                    u.source_text, u.source_fingerprint, f"点击这里 {i}", **HUMAN_REVIEW_FIELDS)
            for i, u in enumerate(units)
        ])
        with tm.transaction() as connection:
            connection.execute("UPDATE tm_entries SET created_at=?, updated_at=?", (stamp, stamp))
        rows = tm.rows_for([u.stable_identity for u in units])
    service._log().append([
        ReviewDecisionEvent(
            action="commit", run_id="demo", decision_id=f"d{i}", decided_at=stamp,
            targets=(key,), reason="review", translation=row["translation"],
            before={key: None}, after={key: row}, details={"audit_id": f"a{i}"},
        )
        for i, (key, row) in enumerate(sorted(rows.items()))
    ])
    return service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audits", type=int, default=1000)
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    if min(args.audits, args.repeat) < 1:
        parser.error("both counts must be positive")
    with TemporaryDirectory() as folder:
        service = fixture(Path(folder), args.audits)
        with patch("localizer.web.review_recovery.SQLiteTranslationMemory", wraps=SQLiteTranslationMemory) as db, \
                patch.object(ReviewIndex, "load", wraps=ReviewIndex.load) as index:
            expected = project_change_history(service, limit=20)
        page = expected["operations"]
        if expected["total"] != args.audits or len(page) != min(args.audits, 20):
            raise RuntimeError("history page size mismatch")
        if not all(op["revertible_count"] == 1 for op in page):
            raise RuntimeError("missing recoverable edit")
        samples = []
        for _ in range(args.repeat):
            start = perf_counter()
            result = project_change_history(service, limit=20)
            samples.append(perf_counter() - start)
            if result != expected:
                raise RuntimeError("history changed between reads")
    digest = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
    print(f"audits={args.audits} median={median(samples):.6f}s opens={db.call_count} "
          f"index_reads={index.call_count} sha256={digest}")


if __name__ == "__main__":
    main()
