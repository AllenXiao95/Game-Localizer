# Prompt Workbench

[简体中文](../prompt-workbench.md)

The Web Dashboard, Windows desktop and `localizer prompt` share one workbench for the template, optional background, glossary and rules. Inspect the patch, compare two sets of outputs on the same [EvalCase v1 suite](m8-evalcase-v1-contract.md), then accept or reject it. Only explicit acceptance of a passing comparison installs the edits and locks a baseline.

## Web and Windows desktop

Run `localizer dashboard project.yaml` in the project directory and open the printed loopback address, or open the project in the Windows Tauri client. Select **Prompt Workbench** in the sidebar. Read-only servers hide this entry. Drafts stay in memory. Export your proposal before changing projects or closing the window.

1. Under **Current materials**, check locales, digests, the baseline and conflict locations. Expand **Bundle manifest and baseline** to see full revisions and the baseline ID. After an external edit, save drafts you need and select **Check again**.
2. Select **Edit materials**. Switch between materials and type or import UTF-8 files, then choose **Preview patch**. You can also import CLI proposal JSON or **Draft a prompt from a style goal**. Zero samples skips resource access. A positive count authorizes translation unit features from the selected environment.
3. Review each file’s additions, removals and digests. Use **Export proposal** to reproduce the edits in an isolated copy for candidate generation. Web downloads JSON. The desktop window selects JSON to copy and save as UTF-8. Evaluation evidence exports the same way.
4. Under **Before and after**, choose the development or locked suite. Paste or import cases and both sets of translations. You can select multiple JSONL case files for the same suite. **Compare translations** shows regressions, hard failures, reference matches, cost, tokens and latency. Missing measurements stay unknown. The JSON request including patch and inputs is limited to 16 MiB. Use the CLI for larger evaluations.
5. Enter the reviewer name and confirm your review. **Reject proposal** records a rejection and keeps the originals. **Accept and lock baseline** requires a passing comparison. Editing inputs clears confirmation. The server scores again before acceptance and blocks decisions during queued or running tasks. Run preflight again after acceptance.

Try the two case files and the filtered `mutations.jsonl` and `valid.jsonl` from the example below. Keep locked cases and runtime logs out of material inputs. The browser submits content without server file paths. Verify the suite and candidate revisions before deciding.

## Try it offline

Start in the repository root with the installed Python environment active. The PowerShell commands below make a fresh copy of the example. They require no model, credentials, tokenizer or TM.

```powershell
$demo = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
Copy-Item -Recurse projects/example $demo
$eval = (Resolve-Path evals/i18n-prompt).Path
Push-Location $demo
localizer prompt inspect project.yaml
localizer prompt scaffold project.yaml --style "Use short, natural Chinese. Start buttons with verbs." --samples 6 --out proposal.json
```

Review `patches`. Each edit gives a one-based line in the original file, lines to remove and lines to insert. The scaffold proposes replacing the template. By default it reads no resources. Opting in with `--samples 1` through `50` runs the existing scanner and adapters for the selected source. The scaffold uses context, plural and line-break features of sampled units. It keeps the source strings, translations and evaluation answers out of the template. Use `--variant` for a specific source variant.

The repository examples cover multiple language pairs. Select the 21 matching protocol and translation constraint cases. The synthetic failures and passing examples demonstrate the workflow. They cannot establish that this template improves translations.

```powershell
foreach ($set in 'mutations', 'valid') {
  Get-Content "$eval/examples/$set.jsonl" -Encoding UTF8 |
    Where-Object { ($_ | ConvertFrom-Json).case_id -match '^(quality|response)\.' } |
    Set-Content "$set.jsonl" -Encoding UTF8
}
$inputs = @(
  '--cases', "$eval/cases/dev/response-boundaries.jsonl",
  '--cases', "$eval/cases/dev/translation-constraints.jsonl",
  '--before', 'mutations.jsonl', '--after', 'valid.jsonl'
)
$review = localizer prompt evaluate project.yaml proposal.json @inputs | ConvertFrom-Json
$review.comparison | ConvertTo-Json -Depth 6
$review.gate_passed
$review.review_id
```

Review the actual edits, gate and comparison. **Choose one decision.** To accept this change in the example copy, supply the reviewer and exact review ID.

```powershell
localizer prompt evaluate project.yaml proposal.json @inputs --accept $review.review_id --reviewer "demo-reviewer"
localizer prompt verify project.yaml
Pop-Location
```

To reject it instead, run `localizer prompt reject project.yaml proposal.json --reviewer "demo-reviewer"` in the example copy, then `Pop-Location`. Rejection leaves materials unchanged and invalidates that proposal. Generate a new proposal to try again.

## Use your own project

1. Run `localizer prompt inspect project.yaml`. The read-only manifest includes SHA-256 digests, sizes, locales, context settings, and versions of the Python assembler and protocol. An unconfigured background appears as `null`. Inspection skips dotenv loading. Text line numbers start at one and glossary indices start at zero.
2. Edit separate copies. Combine changes using `localizer prompt propose project.yaml --prompt edited.md --background world.md --glossary terms.yaml --rules policy.yaml --out patch.json`. Pass only configured materials you want to change. Choose a new output file. Review `source`, `proposed`, `findings` and `patches`. Treat the patch as private because it contains actual edits.
3. Generate separate outputs for the original and proposed materials with the same cases, model and settings. The workbench uses the offline evaluator from #9. **It does not call a translation model.** Pass candidate JSON or JSONL to `--before` and `--after`. With plain files the operator attests to their origin, marked `supplied_by_operator`. An optional envelope `{"bundle_revision":"<matching manifest revision>","candidates":[...]}` enables a revision check, marked `declared`. A declaration cannot prove which inputs the model used.
4. Run the comparison above with your cases and outputs. Match the project locales and repeat `--cases` as needed. The default suite is `dev`. Pass `--suite locked` for held-out data. Supply held-out cases only to the evaluator. Keep answers out of materials. Evaluation rejects inserted text containing literal locked references.
5. Deltas are after minus before. Unmeasured metrics stay `null`. The #9 gate covers protocol, placeholders, hard failures and new assertion regressions. Semantic hints and preferences cannot override failures. Acceptance scores both sets again and checks the configuration, materials, prior baseline, patch, suite and candidate digests. Changes require a fresh review.
6. Keep the accepted `baseline_id`. Pin it with `localizer prompt verify project.yaml --expect <baseline_id>`. Exit code 0 means success, 1 indicates failed lint, evaluation or verification, and 2 indicates invalid input or a refused operation.

## Protection and recovery

- Use distinct regular files inside the project, up to 8 MiB each. Use Markdown or plain text for prompt and background, YAML or JSON for glossary, and YAML for rules. Links, source directories, credential files and locked directories are excluded. Workbench decisions leave settings, TM and game resources unchanged. They cannot publish or override QualityGate.
- Lint flags repeated instructions, possible glossary or rules entries and duplicate protocol instructions. Conflicts, invalid rules, duplicate YAML keys and recognizable secrets or runtime logs block proposals. The existing bulk glossary guard protects human-reviewed entries and minimum retention. Review free text for unmarked secrets or paraphrased answers that pattern checks cannot detect.
- Decisions and backups live under `.localizer/prompt-workbench/<project digest>/` next to the template. Acceptance saves original bytes and the previous lock, then replaces each changed file atomically. Ordinary failures roll back. Keep backups and patch files private.
- If a crash leaves `pending.json`, first confirm there is no active writer. Preserve the files and compare the matching `backup-<proposal_id>-*` and receipt. If the backup is complete and no external edits would be lost, restore the originals and previous `baseline.json`, then move the unfinished records and marker aside. For a fully installed version with matching receipts, retain the new version and move the marker aside. Run `inspect` and `verify` again. Before the first acceptance expect `unlocked`. Keep the marker when unsure.
- Releases retain `prompt_revision` and include `prompt_bundle` and `prompt_baseline`. Only `locked` means the current materials match the receipt. Check `drift` for edited materials or protocol changes and `invalid` or `missing` for damaged records. The baseline provides traceability. The existing QualityGate decides release eligibility. Runs cannot start during an incomplete decision.
