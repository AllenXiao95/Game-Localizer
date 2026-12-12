"""File-to-file preview on synthetic gettext resources. No network, no provider."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import polib

from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory, TMEntry
from localizer.application.local_build import BuildMode
from localizer.application.project_runner import ProjectRunner
from localizer.config.models import ProjectConfig


class Offline:
    def translate(self, *args, **kwargs):
        raise AssertionError("expected an exact translation for every coordinate")


def bench(root, terms, units, repeats):
    source = root / "source"
    source.mkdir()
    po = polib.POFile()
    po.metadata = {"Content-Type": "text/plain; charset=UTF-8"}
    for i in range(units):
        po.append(polib.POEntry(msgid=f"Открыть предмет {i}"))
    po.save(str(source / "menu.po"))
    glossary = root / "glossary.json"
    glossary.write_text(json.dumps({f"предмет {i}": f"道具{i}" for i in range(terms)}))
    rules = root / "rules.yaml"
    rules.write_text("schema_version: 1")
    prompt = root / "prompt.md"
    prompt.write_text("Translate.")
    config = ProjectConfig(
        schema_version=1, project=dict(id="game", name="Game", game_version="1"),
        paths=dict(source=source, workspace=root / "workspace", output=root / "output"),
        languages=dict(source="ru-RU", target="zh-Hans"),
        resources=dict(adapters=[dict(type="gettext", include=["**/*.po"])]),
        prompt=dict(template=prompt), glossary=dict(file=glossary), rules=dict(file=rules),
        provider=dict(base_url="https://provider.invalid/v1", api_key_env="UNUSED", model="offline"),
        tm=dict(database=root / "tm.sqlite3"),
    )
    runner = ProjectRunner(config, provider=Offline())
    with SQLiteTranslationMemory(config.tm.database) as tm:
        tm.upsert_many([
            TMEntry(u.stable_identity, u.project_id, u.adapter_id, u.relative_path, u.logical_key,
                    u.source_text, u.source_fingerprint, "打开道具" + u.source_text.split()[-1],
                    "human", "reviewed", "coordinate_exact", quality_state="passed",
                    human_authored=True, is_formal=True)
            for resource in runner.plan().resources for u in resource.units
        ])

    samples, outputs = [], set()
    for n in range(repeats):
        start = perf_counter()
        result = ProjectRunner(config, provider=Offline()).run(mode=BuildMode.PREVIEW, run_id=f"run-{n}")
        samples.append(perf_counter() - start)
        if not result.build.quality_gate.passed or result.tm_hits != units or result.failed_units:
            raise AssertionError(result)
        outputs.add(hashlib.sha256(result.build.rendered[0].read_bytes()).hexdigest())
    if len(outputs) != 1:
        raise AssertionError("inconsistent rendered catalogs")
    print(f"{terms=} {units=} median={median(samples):.6f}s samples={samples} sha256={outputs.pop()}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms", type=int, default=2000)
    parser.add_argument("--units", type=int, default=200)
    parser.add_argument("--repeats", type=int, default=3)
    with TemporaryDirectory() as directory:
        bench(Path(directory), **vars(parser.parse_args()))
