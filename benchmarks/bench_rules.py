"""Time QA including index construction. Set PYTHONPATH to either checkout's src."""

import argparse
import hashlib
import statistics
import time

from localizer.adapters.storage.glossary import GlossaryTerm
from localizer.application.local_build import LocalBuildPipeline
from localizer.domain.translation_unit import TranslationUnit
from localizer.rules.filtering import FilterRule, FilterRuleSet
from localizer.rules.language_profile import BUILTIN_PROFILES


def measure(label, run, repeat):
    samples = []
    checksums = set()
    for _ in range(repeat):
        start = time.perf_counter()
        output = run()
        samples.append(time.perf_counter() - start)
        checksums.add(hashlib.sha256(repr(output).encode()).hexdigest())
    if len(checksums) != 1:
        raise RuntimeError(f"{label} results differ between runs")
    print(f"{label}: median {statistics.median(samples):.6f}s, sha256 {checksums.pop()}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terms", type=int, default=1000)
    parser.add_argument("--units", type=int, default=100)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    terms = tuple(
        GlossaryTerm(
            f"Предмет {i}", f"道具{i}", status="reviewed",
            match_mode=("exact", "substring")[i % 2] if i % 5 < 2 else "word",
            variants=(f"Предмета {i}",) if i % 3 else (),
            exclude_scope=("debug/*",) if i % 4 else (),
        )
        for i in range(args.terms)
    )
    units = []
    for i in range(args.units):
        term = terms[i * 71 % len(terms)]
        text = (term.source, f"Открыть {term.source}", f"Найти Предмета {i}", "Пусто")[i % 4]
        units.append(TranslationUnit(
            "bench", "gettext", "ui/menu.mo" if i % 7 else "debug/log.mo",
            str(i), text, "ru-RU", "zh-Hans", term.target if i % 3 else "未知",
        ))

    def inspect():
        pipeline = LocalBuildPipeline(glossary_terms=terms)
        return [pipeline.inspect_unit(unit, unit.translation) for unit in units]

    print(f"terms={args.terms} units={args.units} repeat={args.repeat}")
    measure("inspect_unit + setup", inspect, args.repeat)
    rules = [FilterRule(str(i), "Debug", path_glob=f"debug/{i}/*") for i in range(args.terms)]
    measure("FilterRuleSet construction", lambda: FilterRuleSet(rules).rules, args.repeat)
    text = "resource_1234/" * 100 + " КВ-1"
    measure("long identifier", lambda: BUILTIN_PROFILES["ru"].find_runs(text), args.repeat)


if __name__ == "__main__":
    main()
