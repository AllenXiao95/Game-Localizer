"""One adapter selection pass shared by CLI scan, TM onboarding and task preflight."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from localizer.adapters.resources import build_adapter
from localizer.application.local_build import ResourceBuild
from localizer.application.scan import ResourceScanner, ScanResult
from localizer.config.models import ProjectConfig
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.ports.resource import resolve_destination


@dataclass(frozen=True)
class ResourceInventory:
    scan: ScanResult
    resources: tuple[ResourceBuild, ...]
    coverage: dict


def inspect_resources(config: ProjectConfig, *, strict_scan: bool = False) -> ResourceInventory:
    root = config.paths.source.resolve()
    scanner = ResourceScanner()
    candidates, best, ignored = {}, {}, set()
    for spec in config.resources.adapters:
        adapter = build_adapter(
            spec.type, project_id=config.project.id, source_root=root,
            source_locale=config.languages.source, target_locale=config.languages.target,
            options=spec.options,
        )
        scan = scanner.scan(root, includes=spec.include, excludes=spec.exclude, strict=strict_scan)
        ignored.update(scan.ignored_symlinks)
        for resource in scan.resources:
            path = resource.absolute_path
            candidates[path] = resource
            confidence = adapter.probe(path)
            if confidence > 0 and (path not in best or confidence > best[path][0]):
                best[path] = confidence, adapter

    companions = set()
    resources = []
    empty = []
    skipped = []
    for path, (_, adapter) in sorted(best.items(), key=lambda item: str(item[0])):
        paired = getattr(adapter, "paired_target", None)
        if paired:
            target = paired(path)
            if target is not None and target.is_file():
                companions.add(target)
        diagnose = getattr(adapter, "extract_with_diagnostics", None)
        if diagnose:
            units, sections = diagnose(path)
            skipped.extend(f"{candidates[path].relative_path} · {part}" for part in sections)
        else:
            units = adapter.extract(path)
        if not units:
            empty.append(candidates[path].relative_path)
        resources.append(ResourceBuild(adapter, path, tuple(units)))
    if companions.intersection(best):
        raise ValueError("a translation companion was also selected as a source file")
    # Detect output collisions before a provider can be called or TM entries staged.
    AtomicIO.assert_unique_targets(
        resolve_destination(item.adapter, item.source, config.paths.output) for item in resources
    )
    scan = ScanResult(root, tuple(sorted(candidates.values(), key=lambda r: r.relative_path)),
                      tuple(sorted(ignored)))
    coverage = {
        "candidate_files": len(candidates),
        "recognized_files": len(resources),
        "paired_files": sorted(p.relative_to(root).as_posix() for p in companions),
        "skipped_sections": sorted(skipped),
        "unrecognized_files": sorted(candidates[p].relative_path for p in candidates.keys() - best.keys() - companions),
        "empty_files": empty,
        "ignored_symlinks": sorted(ignored),
    }
    return ResourceInventory(scan, tuple(resources), coverage)
