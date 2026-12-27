# Changelog

All notable user-facing changes to Game Localizer will be documented in this file.

The project follows semantic-version-style release numbering. Pre-1.0 interfaces may still evolve as the framework is generalized across more games and localization workflows.

## [Unreleased]

### Added

- Review prompt, background, glossary and rule changes in Prompt Workbench on the Web Dashboard, Windows desktop or CLI (`localizer prompt`). Compare offline EvalCase outputs, accept or reject a patch and verify the locked baseline against release metadata.

## [0.2.0] - 2026-12-21

### Added

- Create an isolated game project with `localizer project-init` or the Windows desktop wizard. Use Gettext PO/MO, ParaTranz JSON or Paradox YAML, including mixed-format projects.
- Preview existing translations against the current translation plan with `localizer tm-onboard` or **Translation memory** in the dashboard. Import reviewed translations from resources or Seed files with a backup, a review receipt and a check for changes since preview.
- Open a project folder in the Windows x64 Tauri client. The bundled Python service runs the same dashboard, translation planner, checks and builds as the Web app.
- Edit project settings in Web and Tauri. Preview the effect on TM hits and pending entries, then save with a backup of `project.yaml`.
- Check the selected tokenizer locally and download missing files on demand. The app reloads the selected revision and tests encoding before reporting success.

### Changed

- Projects fully covered by existing translations can build without model credentials or a tokenizer cache. Only pending entries need model setup.

## [0.1.0] - 2026-08-24

First public release baseline of Game Localizer.

### Added

- Resource scanning and normalized translation-unit abstractions for Gettext PO/MO, ParaTranz JSON, and Paradox YAML workflows.
- SQLite translation memory with stable coordinates, source fingerprints, migration/bootstrap support, and stale-entry recovery.
- OpenAI-compatible model-assisted translation with configurable concurrency, rate limiting, and tokenizer support.
- Deterministic QA for placeholders, terminology, residual source-language text, filtering, normalization, and release readiness.
- Auditable human revision, failure recovery, checkpoints, and incremental rebuilds.
- `preview` artifacts and QualityGate-protected `release` artifacts.
- Publishing targets for local directories, GitHub Releases, Cloudflare R2, and Alibaba Cloud OSS.
- Local dashboard workflows for observability and targeted single-user revision.
- Bilingual Chinese/English documentation site and task-oriented setup/configuration guides.
- Cross-platform automated test matrix covering Windows and Ubuntu with Pydantic 1.x and 2.x.
- Full-history secret scanning in CI.
- Repository contribution and security policies, structured issue forms, and pull-request review guidance.
- Public M8 roadmap for controlled agent workflows, Prompt evaluation, governed build orchestration, and a future Tauri desktop client.

### Current limitations

- Community-platform workflows have configuration and offline synchronization components but no online API client yet.
- The dashboard is designed for local observability and single-user revision rather than multi-user approval workflows.
- Remote publishing requires the relevant optional dependencies, environment credentials, and explicit governance configuration.
- M8 agentic workflows and the Tauri client remain a design/roadmap milestone and are not part of this release.
