"""Time ReviewService.glossary_clusters with a warm glossary and a file-backed index.

Set PYTHONPATH to either checkout's src/. Includes reading and parsing the review
index and projecting current scopes, excludes HTTP, setup and result hashing.
"""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

from localizer.application.review_index import INDEX_FILENAME
from localizer.web.review import ReviewService


def fixture(root: Path, terms: int, clusters: int):
    glossary = root / "glossary.json"
    glossary.write_text(json.dumps({f"Предмет {i}": f"道具{i}" for i in range(terms)}))
    report = root / "preview" / "run" / "reports" / INDEX_FILENAME
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({
        "schema_version": 1,
        "units": {str(i): {"relative_path": f"ui/{i % 50}.mo"} for i in range(clusters)},
        "glossary_clusters": [
            {"cluster_id": str(i), "source_term": f"Предмет {i}", "required_target": f"道具{i}",
             "scope": None, "violation_identities": [str(i)], "violation_count": 1}
            for i in range(clusters)
        ],
    }))
    config = SimpleNamespace(glossary=SimpleNamespace(file=glossary))
    service = ReviewService(config, output_root=root, workspace_root=root)
    service.terms()
    return service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms", type=int, default=20000)
    parser.add_argument("--clusters", type=int, default=5000)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if not 0 < args.clusters <= args.terms or args.repeat < 1:
        parser.error("require 0 < clusters <= terms and repeat >= 1")
    samples, hashes = [], set()
    with TemporaryDirectory() as directory:
        service = fixture(Path(directory), args.terms, args.clusters)
        for _ in range(args.repeat):
            start = perf_counter()
            result = service.glossary_clusters("run")
            samples.append(perf_counter() - start)
            hashes.add(hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest())
    if len(hashes) != 1 or len(result["clusters"]) != args.clusters:
        raise RuntimeError("inconsistent glossary projection")
    print(f"terms={args.terms} clusters={args.clusters} repeat={args.repeat} "
          f"median={median(samples):.6f}s sha256={hashes.pop()}")


if __name__ == "__main__":
    main()
