# Translation memory health audit

[中文](../tm-audit.md) | **English**

[Issue #8](https://github.com/AllenXiao95/Game-Localizer/issues/8) covers the state that survives a translation run. Use this inspection after a migration, a change of authority or an unexpected reuse decision. Release readiness stays with Validate, QA and QualityGate.

## Run an audit

```bash
localizer tm audit projects/example/project.yaml
localizer tm audit project.yaml --scope active --variant preview --stdout
localizer tm audit project.yaml --scope all --report reports/versions.json
localizer tm audit project.yaml --scope tm --stdout
```

The CLI prints JSON and saves `tm-audit.json` under the project's workspace `reports` directory by default. `--stdout` suppresses the file. `--report` accepts a separate JSON path outside project inputs. Only a previous audit for this project can be replaced. Keep distinct filenames when comparing two snapshots. An exit status of 0 means no audit errors, 1 means the report contains errors and 2 indicates a command, configuration or report path error.

In Web or Windows Tauri, enable local tasks and open **Translation memory → TM health audit**. Pick the scope and run it once. Filter by severity and expand a finding for evidence. Web downloads JSON. In the desktop client the report is selected for copying. The server does not save reports for this action. Read-only dashboards do not expose the action. An import or environment switch clears the displayed result. Rerun the audit after other changes.

| Scope | What is compared |
| --- | --- |
| `active` (default) | This project's stored entries and the selected resource variant. Only this scope accepts the CLI `--variant` option. |
| `all` | One TM against every configured source variant. Use this before investigating a possibly missing coordinate. |
| `tm` | Storage, authority, persisted entries and configured debt evidence. No resource scan. |

## Interpret the report

- `schema_version` is 1. Compare `subject.project_id`, `scope`, `variant`, `tm_revision` and `project_snapshot` before comparing counts. The TM revision covers project rows, history and relevant store metadata. The resource fingerprint covers adapter coordinates and source versions. These snapshots are taken separately. For a reproducible comparison, pause external changes while the audit runs.
- `storage` covers the database as a whole, including schema, indices, pending review markers and cutover evidence. TM row counts and entry findings are scoped to this project. `summary.entries` counts current rows. `formal` and `shadow` partition them. Quarantine, legacy origin and human authorship can overlap. `history` is separate. Linked debt keys show a coordinate relationship only. QualityGate determines whether any debt applies to current output.
- `correlation` shows resource coverage by variant. A matching, usable archived version can account for a changed source. An exact current row masks that version even when blocked. `history_hits` counts coordinates. `stale_formal` counts each current formal coordinate once, with uncovered source fingerprints listed by variant.
- `unreachable` is deliberately conservative. It covers absent non-legacy coordinates in files still scanned by the same adapter, only with complete coverage of every configured variant. Entirely missing files, scope changes, legacy aliases and partial inventories cannot prove removal. `null` or a dash means unverified. Zero is scoped to what was checked. Keep the records and investigate the source selection.
- `findings` provide stable IDs, scope, severity, fingerprints where applicable, evidence and a suggested action. Compare IDs within the same scope to track recurring problems. Errors concern persisted state or unavailable checks, warnings need investigation and information highlights inventory. The first 100 examples per code are retained in deterministic order. Totals include omitted examples. The report contains project and variant names and hashes, with resource text, translations, paths and raw review data omitted.

## Safety and limits

The audit copies the database and WAL into private temporary storage and verifies two reads. Only that copy is opened with SQLite. The service checks integrity and reads a separate SQLite backup. Reserve space for both copies and the WAL. A changing store, an outstanding rollback journal or a damaged WAL layout can require a retry after writes finish. Only SQLite-visible committed state is inspected. A successful backup check does not create a durable backup or certify every byte of a journal.

A missing TM stays missing. Older v2 stores without source history keep their schema. Unavailable resources leave storage checks usable. The audit runs offline without a model, credentials or an agent. It never applies a repair, resumes a review, retires a record, switches authority or accepts debt. `repair_possible` is advisory. The normal translation and release workflow has no audit prerequisite.

## Rule ownership and parity

The historical full-resource audit and its integration tests combined storage, migration, language checks and output review. This matrix records which behavior belongs in the shared audit. Each example uses synthetic data. No game installation or historical production TM is a test dependency.

| Legacy check | Generic invariant? | Current owner | Action | Minimal golden case | Finding or evidence |
| --- | --- | --- | --- | --- | --- |
| Stop on a corrupt history store | Yes | TM Audit | Migrate to SQLite | Invalid header or unsupported schema | `store_unreadable`, `schema_unsupported` |
| Recover a frozen copy before maintenance | Yes | TM Audit | Reuse SQLite backup and integrity checks | One committed row still in WAL | Backup status, `snapshot_unstable` |
| File and key identity, including nested paths | Yes | TM Audit | Reuse TranslationUnit | Two IDs for one coordinate | `identity_mismatch`, `coordinate_collision` |
| Stored source changed without updating its digest | Yes | TM Audit | Migrate | One inconsistent history row | `source_fingerprint_mismatch` |
| Missing or empty translation | Conditional | TM Audit, migration, QA | Split by state | Empty formal versus quarantined shadow | `unusable_formal` only for the persisted formal |
| Human work protected from machine replacement | Yes | TM repository and TM Audit | Reuse write guard, inspect persisted flags | Machine row claiming human authority | `authority_conflict` |
| Remote stage and lock preservation | Yes | ParaTranzStagePolicy | Reuse | Hidden remote work and a broken lock | `authority_conflict` |
| Old import classification and final cutover proof | Yes | Legacy migration and TM Audit | Reuse classification and inspect evidence | Quarantined import, incomplete cutover | `legacy_state_conflict`, `authority_metadata_invalid` |
| Provenance of reviewed or promoted work | Yes | TM Audit | Migrate | Promoted machine row without run evidence | `missing_provenance` |
| Two-level reuse after source changes | Yes | Planner and TM Audit | Reuse exact history eligibility | A → B → A with and without usable history | History hit or `stale_formal` |
| Keys absent from a client version | Conditional | Resource inventory and TM Audit | Supersede a single-file comparison | Two variants, one missing directory | `unseen_coordinates` only with adequate coverage |
| Accepted carried debt | Conditional | QualityGate | Reuse baseline reader | Two issue keys on one coordinate | Linked key and coordinate counts only |
| Same-source variants, normalization and cross-file convergence | Contextual | Planner and Review | Keep with owner | Two legitimate roles | Reuse decisions and review guards |
| Missing named, positional, brace or tag tokens, escaping, round trips | Yes | Placeholder rules, Validate and Eval | Keep with owners | A repeated field disappears | Production QA and offline evaluation |
| Source equals target, script residue, line breaks, control characters | Project policy | Migration and Validate | Keep with owners | Short label or intentional line break | QA report |
| Glossary clusters, prohibited terms and fixes | Project policy | Glossary, QA and Review | Keep with owners | Term with multiple legitimate senses | Existing term and review evidence |
| Date order, language-specific punctuation, client markup, mission and vehicle checks | No | Project rules | Retire from generic scope | None | Project-specific validation |
| Sequential row numbers, one primary reason per row, raw-text dumps | No | TM Audit | Supersede | One row with two defects | Independent stable findings |

The maintenance replay that informed these cases kept a frozen store, inspected current and archived versions separately and checked multiple resource trees. We retain those safeguards. Project dictionaries, repair decisions, overrides and write-back scripts stay outside the audit.
