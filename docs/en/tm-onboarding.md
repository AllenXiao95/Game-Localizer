# Add a game and import existing translations

[中文](../tm-onboarding.md) | **English**

Start with stable resource keys and a separate SQLite translation memory (TM) for each game. Import preview uses the build planner and its per-unit QA. It runs offline. Only candidates you explicitly approve enter TM as reviewed human translations. Machine translations still follow the release quality gate.

## 1. Create a project

Skip this step if you have a `project.yaml`. Choose a new project directory outside the game's resource folder. For example, a game might use a file called `ui.json` containing the following rows.

```json
[
  {"id": 101, "en": "Start", "zh": "开始"},
  {"id": 102, "en": "Welcome {name}", "zh": ""}
]
```

```powershell
localizer project-init projects/harbor --project-id harbor --name Harbor `
  --source D:/Games/Harbor/strings --adapter paratranz_json `
  --json-key id --json-source en --json-translation zh `
  --source-locale en-US --target-locale zh-Hans --game-version 1.0.0
$config = "projects/harbor/project.yaml"
localizer scan $config
```

| Resource | Options |
| --- | --- |
| Standard PO / MO with source text in msgid | `--adapter gettext` |
| Keyed PO / MO with the key in msgid and source text in msgstr | `--adapter gettext --gettext-layout keyed_source` |
| JSON array of objects | `--adapter paratranz_json` with default fields `key`, `original`, `translation` |
| Paradox YML | `--adapter paradox_yml` with locale folders, file names and headers identifying translated counterparts |
| Standard YAML | `--adapter yaml` selects nonempty strings in nested mappings by default. Choose a layout below to narrow the scope |

Repeat `--adapter` for mixed formats. Scan, import preview and task preflight share resource discovery and extraction. Setup checks that units can be extracted, refuses existing destinations and leaves the game files intact.

The new directory contains a configuration, prompt, empty glossary, rules and ignore file. Setup leaves the TM uncreated and ignores parent `.env` files. The project uses `.localizer/tm.sqlite`, `.localizer/workspace` and `.localizer/output`. Give each game its own ID. [Variants of one game](project-configuration.md) can share TM while keeping separate run artifacts.

### Standard YAML

In Tauri, choose YAML and a layout when creating a game. For Web, open an existing project or create one with the CLI. Both clients let you inspect, review and approve translations in Translation Memory. Point the project at localization files to keep gameplay configuration out of the translation queue.

| `--yaml-layout` | Selection |
| --- | --- |
| `mapping` / `nested` | Top-level strings or recursive mappings. Select arrays explicitly |
| `records` | `--yaml-records 'story.lines[*]' --yaml-key id --yaml-source text --yaml-translation zh --yaml-context speaker`. Use `'[*]'` for a root array. Omit the translation field to replace the source field in the output copy |
| `mixed` | Nested mappings and one named array, using the record options above |
| `multilingual` | Language fields within each entry, e.g. `--yaml-source en --yaml-translation zh`. Defaults to project language tags |
| `paired` | Match the same relative files and key paths under two directories. A record path restricts pairing to that array and its stable IDs |

For example, place the unpacked original in `original/Strings/ru.yaml` and the existing translation in `localized/Strings/ru.yaml`. Keep the game's file name in both directories. The two files may list entries in a different order.

```powershell
localizer project-init projects/demo-ru --project-id demo-ru --source D:/StringsWork --adapter yaml --yaml-layout paired --yaml-source-dir original --yaml-target-dir localized --source-locale ru-RU --target-locale zh-Hans
localizer scan projects/demo-ru/project.yaml
```

Under the adapter's `options` in `project.yaml`, `translate.include_keys` and `translate.exclude_keys` narrow mapping selection by leaf name or full path. Paths escape `~` and `/` in keys as `~0` and `~1`. Record IDs keep coordinates stable across reordering. Use one UTF-8 document with unambiguous keys and string values. Quote keys and text that YAML might interpret as booleans or other types. Duplicate keys, missing or duplicate IDs, anchors, aliases and explicit tags stop processing.

Web and Tauri separately report paired files, unmatched files, files without entries and unmatched arrays. Only extracted entries count towards pending work. New YAML projects report matching `.yaml.dvpl` and `.yml.dvpl` files as unrecognized. Provide unpacked text. The build produces plain YAML. Verify container packaging, fonts and in-game rendering separately.

## 2. Inspect the plan

Paired translations await approval before reuse. Existing TM matches have priority. A source change blocks automatic reuse of an outdated translation even after its TM entry is archived. Resolve the gap with a reviewed Seed for the current source or the normal translation workflow.

```powershell
$review = localizer tm-onboard $config | ConvertFrom-Json
$review.plan
$review.counts
$review.rows | Format-Table relative_path,logical_key,source_text,translation,status,issues
```

For multiple resource variants, use the same `--variant <name>` throughout. The example returns one candidate and one pending row. The plan covers the game, including match scopes, files, embedded translations, filters and pending work. The rows cover the input under review.

| Status | Action |
| --- | --- |
| `candidate` | Inspect the normalized translation after per-unit QA |
| `pending` | The input contains no translation. Keep the existing plan |
| `covered` / `conflict` | TM already supplies the translation. Keep it even when the incoming text differs |
| `protected` | Leave existing rows, stale source versions, unreviewed work and protected external stages in place |
| `filtered` | Preserve the resource according to project filters |
| `blocked` | Fix all blocking issues before applying the batch. Check coordinates, source text, placeholders, glossary, fuzzy flags and other QA findings |

## 3. Optionally bring in external translations

```powershell
localizer tm-onboard $config --template harbor-seed.json
```

The template contains editable coordinates with blank translations. Keep adapter ID, path, key and source intact. Fill only reviewed `translation` values. For example, enter `欢迎 {name}` for the second entry. With `--seed`, only supplied Seed entries participate in the import. Repeat the option for multiple files. Review embedded translations separately without `--seed`.

The [TM Seed v1](tm-bootstrap.md) format omits project ID and locales, so verify the game and languages before approving. Duplicates, mismatched coordinates, outdated sources, translations for excluded rows or QA errors block the batch. For historical material without matching live resources, see [offline import](tm-bootstrap.md).

## 4. Approve and verify

Select one input and check every candidate. For embedded translations, omit `--seed harbor-seed.json` from both commands below.

```powershell
$review = localizer tm-onboard $config --seed harbor-seed.json | ConvertFrom-Json
$review.rows | Format-List
$review.can_apply
```

Proceed only if `can_apply` is true and you have reviewed the complete batch. Replace the example reviewer name with your own.

```powershell
localizer tm-onboard $config --seed harbor-seed.json `
  --apply --fingerprint $review.fingerprint --accepted-by localization-owner
localizer tm-onboard $config
```

The writer checks the plan again inside a SQLite transaction. Preview again after changes to resources, rules, input, relevant TM matches or the variant. Existing databases are backed up under the adjacent `backups` directory. New databases have no prior backup. The receipt records reviewer, time, fingerprint, inserted identities and backup path in the same transaction. A repeat preview excludes existing matches from insertion.

The Dashboard offers the same workflow under **Translation memory → Import existing translations**. It uses the configured resource root. Filtering the table changes only the display. Download the template in a browser, or copy it in the desktop window and save as UTF-8 JSON. Use the CLI for uploads exceeding the 8 MiB request limit.

## 5. Translate remaining gaps

Inspect `plan.tm_hits`, `plan.by_match_scope` and `plan.pending_units` again. Exact source reuse requires agreement among eligible reviewed translations within the same project. The full build still runs QA.

```powershell
localizer build $config --mode preview --run-id first-preview
```

After filling the second entry, this example can build offline. If gaps remain, open [Project settings](project-configuration.md) in the Web Dashboard or Tauri. Enter the base URL, model ID and API key variable name. Check TM hits and pending entries, save and apply the changes, then run a fresh preflight. Keep the key in the environment or the task's `.env` file. The release quality gate still controls promotion of machine candidates. New projects do not require a legacy authority switch.
