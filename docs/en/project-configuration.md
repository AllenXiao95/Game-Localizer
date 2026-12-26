# `project.yaml` reference

[中文](../project-configuration.md) | **English**

## Edit settings in the Web Dashboard and Tauri

Open a project in a writable local Dashboard or Tauri window and choose **Project settings**. Start with **Translation memory** to import reviewed translations. A project with full coverage can build without a model.

1. Under **Model provider**, enter the OpenAI-compatible base URL, model ID and API key variable name. Expand the generation controls to adjust concurrency, timeout, temperature and token limits. Keep keys and archive passwords in the environment or the task's `.env` file. Restart the application to inherit changes to system environment variables.
2. **Project and files** controls the display name, game version and source directory. Only the source directory is specific to the selected environment. **Translation memory** controls reuse across locations. **Build output** controls ZIP naming, archive layout, compression and encryption.
3. Validate the changes and check the diff, TM hits, embedded translations and pending entries. Validation and saving leave the TM untouched and make no model requests. Changes to source directories and reuse policy require a successful plan.
4. When the queue is idle, choose **Save and apply**. All environments in the current instance receive the settings and previous preflights expire. Check task overrides and presets before running a fresh preflight. Reopen the project in any other running instances.

Under **Model provider → Local tokenizer**, select a cached repository or enter a repository ID. Leave it blank for the built-in estimator. On startup, after editing the API model ID and when selecting a tokenizer or changing its revision, the editor loads the exact local tokenizer and tests encoding. Changing repositories clears the old revision. Blank revisions resolve to `main`. The API model ID never changes the tokenizer selection.

Automatic checks read local files only. For a missing or incomplete snapshot, verify the repository and revision, then click **Download tokenizer**. The application downloads just the tokenizer files into the project's configured cache, reloads them locally and tests encoding. This leaves the form and TM unchanged and skips model weights. Retry a failed download or click **Check again** after repairing the cache manually.

If **Local files only** is saved, switch to **Allow downloads if missing** and save the change first. Offline environments also disable downloads. Builds covered by TM still work. Task preflight applies the download policy only when translation is needed.

The original file is backed up under `.localizer/config-backups/` before saving. To roll back, close the project, restore the indicated backup to the original configuration path and reopen the project. Reload after external edits. Reopen the project if the running settings differ from the file.

Project ID, language pair, TM path and quality gates stay fixed in the editor. Edit YAML directly for advanced settings such as adapters and publishing targets, for configurations with anchors or aliases, and for multiline values.

## Reading the configuration

`project.yaml` defines what to translate, which rules/provider to use, and where results go. It does not store secrets or run state. The schema is strict: unknown, misspelled, and invalid field combinations fail `validate-config`. Relative paths are resolved from the directory containing the YAML file.

Start by copying [`projects/example/project.yaml`](https://github.com/AllenXiao95/Game-Localizer/blob/master/projects/example/project.yaml). Do not enable remote publishing, AES, or legacy migration until the minimal local workflow works.

## Readable minimal configuration

```yaml
schema_version: 1

project:
  id: my-project
  name: My Project
  game_version: 1.0.0

paths:
  source: ./source
  workspace: ../../var/my-project/workspace
  output: ../../var/my-project/output

languages:
  source: en-US
  target: zh-Hans

resources:
  adapters:
    - type: gettext
      include: ["**/*.po", "**/*.mo"]
      exclude: []
      options:
        layout: standard
        empty_source: skip
        source_filter: all

prompt:
  template: ./prompt.md
  background: ./background.md

glossary:
  file: ./glossary.yaml
  auto_discovery: candidate_only

rules:
  file: ./rules.yaml

provider:
  type: openai_compatible
  base_url: https://api.example.com/v1
  api_key_env: LOCALIZER_API_KEY
  model: provider-model-name
  concurrency: 4
  timeout_seconds: 120
  context_window: 32768
  max_output_tokens: 4096

tm:
  database: ../../var/my-project/localizer.sqlite
  global_exact_match: reviewed_only
  commit_policy: quality_gate

workflow:
  mode: local

build:
  format: zip
  release_channel: stable
  artifact_prefix: localization
  compression: deflate
  encryption: none

publish:
  targets:
    - type: local
      destination: ../../releases/my-project
      versioned_prefix: true
```

## Configuration reference

### `schema_version`

Must be `1`. This is the configuration format version, not the game version.

### `project`

| Field | Meaning |
| --- | --- |
| `id` | Stable machine identity and part of every TM coordinate. Changing it after TM accumulation prevents old coordinate hits. |
| `name` | Human-facing display name; not part of paths or TM identity. |
| `game_version` | Resource/game version used in artifacts and release identity. Use path-safe characters and omit a leading `v`. |

The Dashboard's new-task form suggests the most recent version for the selected project and source variant with its final number incremented. It preserves zero padding, for example `1.44.0.009` → `1.44.0.010`. With no usable history it uses `project.game_version`. Manual edits and explicitly selected profiles take precedence.

### `paths`

| Field | Meaning |
| --- | --- |
| `source` | Single source directory. Prefer this for simple projects. |
| `sources` | `variant: directory` mapping for production/test, channels, or platforms. Use instead of `source`. |
| `default_variant` | Variant selected when `--variant` is omitted. Multiple variants without a default require an explicit selection. |
| `workspace` | Checkpoints, run state, reports, and backups. |
| `output` | Rendered resources, preview/release artifacts, and manifests. |

At least one of `source` or `sources` is required. Variants get separate workspace/output subdirectories while sharing TM, glossary, and rules.

### `cache`

| Field | Default | Meaning |
| --- | --- | --- |
| `root` | `../../var/cache` | Regenerable cache root; tokenizer snapshots live below `tokenizers`. |
| `scope` | `shared` | Ownership label (`shared` or `project`). Actual path isolation is controlled by `root`; use a project-specific root with `project`. |

Never commit caches.

### `environment`

| Field | Default | Meaning |
| --- | --- | --- |
| `dotenv_files` | `[]` | Explicit `.env` files. |
| `auto_discover` | `false` | Search from the configuration directory toward the repository root. |
| `override_existing` | `false` | Whether `.env` replaces variables already present in the process. Keep `false` in most cases. |

Every `*_env` value must be an uppercase environment-variable name such as `LOCALIZER_API_KEY`, never a credential value.

### `languages`

`source` and `target` are locale identifiers such as `en-US` and `zh-Hans`. They drive TM metadata and language QA but do not automatically define an adapter's directory layout.

### `resources.adapters[]`

Common fields:

| Field | Default | Meaning |
| --- | --- | --- |
| `type` | none | Registered adapter: `gettext`, `paratranz_json`, or `paradox_yml`. |
| `include` | `["**/*"]` | Include globs relative to source root. |
| `exclude` | `[]` | Exclude backup, temporary, or non-translatable files. |
| `options` | `{}` | Strict adapter-specific options. |

Gettext options:

- `layout: standard` means `msgid` is source and `msgstr` translation; `keyed_source` means `msgid` is the stable key and `msgstr` source text.
- `empty_source` is `skip` or `error`.
- `source_filter: all` is the general choice. `cyrillic_without_cjk` is a legacy compatibility filter.

ParaTranz JSON maps `key_field`, `source_field`, `translation_field`, `context_field`, `stage_field`, and `id_field`; key/source/translation field names must differ.

Paradox YAML `locale_folders` maps locale identifiers to safe directory names.

### `prompt`

`template` contains target-language, style, naming, and formatting requirements. The pipeline adds batches and the output protocol. Optional `background` contains world/UI context, never secrets or rapidly changing run data. Keep terminology in the structured glossary rather than duplicating it in prompts.

In Web and Tauri, go to **Project settings → Translation memory → TM examples for pending entries**. Check that the provider may receive reviewed source and target text before enabling this option. Turning it off keeps local TM matching available.

| Setting | Default | Behavior |
| --- | --- | --- |
| `tm_references` | `disabled` | Set to `reviewed` to share relevant reviewed pairs with the model provider. |
| `reference_limit` | 3 | Up to 1–8 examples per batch. |
| `reference_tokens` | 384 | Allow 1–2048 tokens per batch for examples, including their heading. |
| `neighbor_context` | `disabled` | `same_group` allows nearby pending sources from the same file and language pair with a matching context or group. |

Only pending neighbors outside the current batch qualify. Filters, resolved entries and neighbors with recognized placeholder markers are excluded. Required input and terminology come first, then approved examples, then up to 256 tokens of nearby text. Both types of optional context are omitted when space runs out and on repair requests. Enable them only if the provider can receive this material.

1. The plan resolves TM hits and embedded translations first. Full coverage skips both the model and tokenizer.
2. For pending entries, the prompt includes available PO context, plural indices or JSON context and reviewed terms that match the original text, language pair, path and exclusions. Keep sensitive information out of these fields.
3. With examples enabled, the planner selects current, formal, reviewed translations from the active project and language pair. The source must still match and the translation must pass QA. Similar wording, shared files and matching contexts influence ranking. Quarantined, retired, unreviewed and conflicting translations are excluded. Examples never count as hits or write to the TM.
4. Source text and required constraints take priority. Examples use spare input space. A content QA failure triggers one targeted retry for the failed entries. The request includes failure reasons and, when space permits, the rejected text. Persistent failures remain visible in QA.

### `glossary`

`file` points to glossary YAML. An empty glossary still has `schema_version: 1` and `terms: []`. `auto_discovery` is `candidate_only` (discoveries never auto-promote to mandatory terms) or `disabled`. Terms can specify exact/word matching, locales, review state, provenance, and path scope. See [`projects/example/glossary.yaml`](https://github.com/AllenXiao95/Game-Localizer/blob/master/projects/example/glossary.yaml).

### `rules`

`file` points to QA, filtering, and normalization rules. The minimum file is:

```yaml
schema_version: 1
```

Rules can define a source-language residue profile/allowlist, adapter/path/key/source filters, and scoped normalization regexes. Filtered entries are neither sent to the model nor included in QA. See [`projects/example/rules.yaml`](https://github.com/AllenXiao95/Game-Localizer/blob/master/projects/example/rules.yaml).

### `provider`

| Field | Default | Meaning |
| --- | --- | --- |
| `type` | `openai_compatible` | Currently the only provider type. |
| `base_url` | none | API root; `/chat/completions` is appended. |
| `api_key_env` | none | Environment variable containing the API key. |
| `model` | none | Server-side model ID. |
| `temperature` | `0.3` | Request temperature; translation usually benefits from a low value. |
| `timeout_seconds` | `120` | Per-request timeout. |
| `concurrency` | `4` | Process files in parallel, or batches within a single pending file. The effective maximum is 64. Collect results in source order and commit TM writes on the main thread. |
| `run_request_limit` | automatic | Maximum model requests for the run. Leave blank for `max(16, 8 × entries requiring a model)`. |
| `run_token_limit` | `1000000` | Positive input plus output allowance shared by every worker, split and retry in the run. |
| `rpm` / `tpm` | empty | Reserved request/token limits. The current runner does not wire them into a limiter; do not treat them as active protection. |
| `context_window` | `32000` | Total model context used for local batching. |
| `max_output_tokens` | `4096` | Maximum output, and it must be smaller than `context_window`. |
| `custom_parameters` | `{}` | Vendor JSON parameters such as `top_p`. They cannot replace framework-owned request fields or contain credentials. |

#### Run budget and recovery

Open **Project settings → Model provider** in Web or Tauri and expand the generation controls. Before each request, the runner reserves estimated input plus `max_output_tokens`. If other reservations occupy the remaining budget, the request waits. If the request cannot fit even after those reservations are released, it stops with `budget_exceeded` and earlier successes are retained.

For a budget of 10,000, estimated input of 700 and maximum output of 4,096, two parallel requests reserve 9,592. If one reports 700 input and 300 output tokens, its final charge is 1,000. Failed requests and incomplete usage consume the full reservation. Run details show the budget used, estimated requests, checkpoint hits and cumulative request time. Parallel requests can make this time longer than elapsed time. Tokenizer differences, provider overhead and interrupted checkpoint writes can affect accuracy. Use provider account controls for a hard spending cap.

Resuming the same run counts recorded requests and usage. Successful entries are restored only when their source, languages, model, rules, template and relevant terms, examples and neighbors match the saved input digest. Older checkpoints without digests may require translation again. Explicit parent rebuilds retain their own reuse rules. New runs have independent budgets. Full TM coverage requires no model, key or tokenizer.

Optional tokenizer:

```yaml
provider:
  tokenizer:
    type: huggingface
    model: organization/tokenizer-repository
    revision: pinned-revision
    local_files_only: false
```

Keeping this block requires `.[tokenizer-huggingface]`. Its model identity is independent of the provider model; removing it selects conservative estimation.

An omitted, null, or blank `revision` uses the default branch `main`; an explicit commit or tag loads that version. Switching tokenizer repositories requires downloading the corresponding files; another model's cache is not reused automatically.

An exact usable local snapshot takes priority, without network access even when `local_files_only: false`. If downloading through `hf-mirror.com` fails, the loader retries the same model/revision at the explicit `https://huggingface.co` endpoint, downloading only tokenizer assets rather than model weights. It loads the downloaded directory locally without changing the process-wide `HF_ENDPOINT`. If both attempts fail, the error includes both causes. Custom Hubs are not automatically redirected to the official service.

Keep `local_files_only: false` for automatic downloads when switching models. Set it to `true` for strict offline operation; missing assets must then be supplied manually or the setting changed to `false`. `HF_HUB_OFFLINE` and `TRANSFORMERS_OFFLINE` also disable the official fallback. When changing tokenizer repositories, update or clear the old `revision` as well, since a commit from the previous repository may not exist in the new one.

### `tm`

| Field | Default | Meaning |
| --- | --- | --- |
| `database` | none | SQLite path, created by the first write workflow. |
| `global_exact_match` | `reviewed_only` | Cross-coordinate source reuse: `disabled`, `reviewed_only`, or `reviewed_or_legacy_converged`. |
| `context_policy` | `classic` if omitted | New projects set `contextual`. This policy can only narrow enabled cross-coordinate reuse. |
| `commit_policy` | `quality_gate` | The only current policy: machine results become formal after passing the gate. |

Variants of one project may share a database. Avoid casually sharing one database path between unrelated project IDs.

In **Project settings → Translation memory**, validate a policy change to compare hits and pending counts on a single snapshot. Saving applies the selection. Select `classic` to restore compatibility. Both choices keep the existing TM schema and approvals.

Exact coordinates with a matching source fingerprint take priority. The contextual policy first considers explicit context, then full keys, parent groups and simple key moves within one adapter. Key structure is a heuristic. Missing or changed context, different groups and legacy consensus alone keep an entry pending. The suspect translation is withheld from the model. Conflicting approvals or failed target checks require a reviewed translation for the current coordinate. Use **Translation memory → Import existing translations** and repeat preflight. Policy previews, admission checks and [offline evaluation](m8-evalcase-v1-contract.md) make no model requests.

### `quality_gate`

Optional `legacy_debt_baseline` records known existing errors. Without it, release has zero tolerance for all errors. With it, new machine errors are still rejected; only explicitly registered existing debt is allowed.

### `workflow`

Use `mode: local` for normal projects. `paratranz` also requires `project_id` and `token_env` and can declare `minimum_release_stage` plus `sync.dry_run_by_default/delete_policy`. The repository currently contains its model and offline components but no online API client, so do not treat it as a ready online workflow.

### `build`

| Field | Default | Meaning |
| --- | --- | --- |
| `format` | `zip` | Currently only ZIP. |
| `release_channel` | `local-release` | Channel metadata such as stable/beta. |
| `variant` | empty | Public artifact variant, distinct from a `paths.sources` key. |
| `artifact_prefix` | `i18n` | Artifact filename prefix. |
| `compression` | `deflate` | `deflate`, `lzma`, or `stored`; deflate is most compatible. |
| `encryption` | `none` | `none` or `aes256`; AES requires `.[artifact-aes]`. |
| `password_env` | empty | Environment-variable name for the AES password; valid only with AES. |
| `archive_root` | empty | Safe relative root prepended inside the archive. |

`compatibility_metadata` supports legacy `metadata.json` consumers through `enabled`, fixed format `legacy_v6`, `filename`, and `env`. Leave it disabled for general new projects.

`variant_overrides` maps source variants to public release identity:

```yaml
build:
  variant_overrides:
    stable:
      variant: desktop
      compatibility_env: DESKTOP
```

Every mapping key must be declared in `paths.sources`.

### `review`

`decisions_file` is the base path for append-only monthly human-decision logs. `reviewer` is the Dashboard display identity and defaults to the OS user; it is not authentication.

### `security`

`credential_rotation_required` defaults to `false`, meaning no credential leak or mandatory rotation has been declared; empty rotation records alone do not block remote publishing. Set it to `true` for a known leak, accidental credential commit, or mandatory rotation. Remote targets then stay fail-closed until both `credential_rotation_completed_at` and `rotation_record` are present. Never insert fake values merely to pass validation.

### `publish.targets[]`

Common fields include `type`, `prefix`, `versioned_prefix`, and remote `timeout_seconds`.

| Type | Required fields | Extra |
| --- | --- | --- |
| `local` | `destination` | none |
| `github_release` | `repository`, `token_env`; optional `tag` | none |
| `cloudflare_r2` | `bucket`, access/secret env names, and `account_id` or `endpoint_url` | `publish-r2` |
| `alibaba_oss` | `endpoint`, `bucket`, `sts_token_url`, `sts_token_env`; optional header | `publish-oss` |

Credential fields always contain environment-variable names.

On Windows, GitHub publishing uses the native certificate chain through `truststore` when available. Without the desktop extras, the base installation includes `certifi` to supplement Python's default roots. Setting `SSL_CERT_FILE` or `SSL_CERT_DIR` keeps Python's own CA configuration. If verification fails, check the reported host's certificate chain and the CA settings of the publishing process.

## Validation order after changes

```powershell
localizer validate-config projects/my-project/project.yaml
localizer scan projects/my-project/project.yaml
localizer dashboard projects/my-project/project.yaml --host 127.0.0.1 --port 8765
```

This separates YAML/schema errors, resource matching errors, and runtime dependency errors.

## Review translations across a project

Open **Project review** in the Web or Tauri TM onboarding preview. Counts cover resolved translations in the current resource selection. Filtered, pending and retired entries are excluded. The preview groups exact source strings by project and language pair, then uses explicit context or a same-file key path to identify variants. A leaf key may distinguish direction, currency, label length or action target. Check those differences before editing TM. The preview is read-only and does not gate releases.

With `tm.context_policy: contextual`, exact coordinates and source fingerprints take priority. Cross-coordinate reuse must pass target checks. Explicitly different contexts override structural clues. Conflicting approvals need review. In keyed Gettext, a preserved technical key can supply evidence. A shared parent path or numbered family requires at least two active approved examples in the same file. A file alone, a group shift or absent evidence is insufficient. Legacy reuse additionally requires unanimous eligible candidates and two active, clean, unfiltered siblings with identical source text in the same file and group or numbered series. Review ambiguous short labels with care.

Enable `prompt.neighbor_context: same_group` to send adjacent pending source strings and, for `layout: keyed_source`, technical IDs and catalog filenames. Parent directories, comments and standard Gettext msgids are omitted from these hints. They share at most 256 spare tokens and are omitted during repair. Extra input can increase cache misses. [Compare a sample](m8-evalcase-v1-contract.md) before enabling the setting. Disabling hints leaves local TM decisions unchanged.

Set `tm.review_threshold` in project settings to an integer from 0 to 100. The default is 80. Only scores strictly above the threshold enter the advisory queue. The preview shows up to 12 groups in descending order. At 100, all suggestions are hidden. Counts remain available. The threshold leaves TM reuse, mandatory conflict review, hard checks and manual blind comparisons unchanged.

Scores are rule weights, not calibrated probabilities. Variants in the same explicit context score 90. A rendering supported by at least three coordinates and at least 80% of the group scores 95 for explicit contexts or 85 for structural groups. A shared path alone scores 55. Formatting differences such as punctuation, case or spacing score 20. Adjust the threshold if these distinctions matter for your resources.

Each model call persists its request count and token reservation before submission. When a process stops before usage arrives, resuming the same run retains that reservation. A failed reservation write stops submission. Check that the workspace is writable before retrying.

Related work includes [#30](https://github.com/AllenXiao95/Game-Localizer/issues/30), [Gettext compatibility #34](https://github.com/AllenXiao95/Game-Localizer/issues/34) and [resource conformance #35](https://github.com/AllenXiao95/Game-Localizer/issues/35). This uses the existing PO/MO layouts and TM schema.
