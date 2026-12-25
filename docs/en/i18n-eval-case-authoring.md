# Authoring i18n evaluation cases

Use this guide to propose public evaluation data for the M8 i18n Prompt work. The
[EvalCase v1 contract](m8-evalcase-v1-contract.md) defines the fields and assertion vocabulary;
it remains the source of truth if the schema changes.

## Where cases go

The intended layout is `evals/i18n-prompt/manifest.yaml`, `cases/dev/`, `cases/locked/`,
`rubrics/`, and `baselines/`. The first fixtures are JSONL files in `cases/dev/`:
`protocol.jsonl` and `placeholders.jsonl`. Each line is one JSON object. Rubrics and baselines
are for later work.

Development cases may help authors develop prompts. Locked cases must be excluded from Prompt,
background, and few-shot composition, including their answers. A public `locked/` file is not
secret; do not commit confidential data there.

## Check a file offline

Save the valid example below as `cases.jsonl` with one object per line. From the repository
root, install the authoring dependency once, then run the validator.

```sh
python -m pip install -r evals/i18n-prompt/requirements.txt
python evals/i18n-prompt/validate_cases.py cases.jsonl
```

Pass multiple paths to check for duplicate IDs across files. The command reads only the named
files and the local `evals/i18n-prompt/evalcase-v1.schema.json` (JSON Schema Draft 2020-12).
It exits with status 2 on the first error and reports its file and line. For example,
`cases.jsonl:3: $.assertions[1].name` points to the second assertion on line 3.

The schema rejects unknown top-level fields. Keep attribution details in `provenance` and
case-specific context in `context`. Use integer literals such as `1` for versions and counts.
Validation cannot establish redistribution rights or translation quality.

## Choose the case

- Set `schema_version` to `1`. Use a stable lowercase ASCII `id` with dot-separated segments,
  such as `placeholder.printf.001`. Do not reuse an ID for a different case; give a materially
  changed case a new ID.
- Choose canonical BCP-47-style `source_locale` and `target_locale` tags, a short stable `domain`
  such as `game-ui`, and the `source` text. Do not use a private project name as the domain.
- Add non-secret `context` only when it matters, such as a screen role or character budget.
  Use `required_tokens` for literal tokens an assertion checks and `references` only when
  reference scoring is meaningful. Both default to empty arrays.
- Choose a `difficulty` of `basic`, `intermediate`, or `advanced` if useful, and stable lowercase
  `tags` for discovery. These fields, like context, tokens, and references, are optional.
- Include at least one assertion object with `name`, `severity`, and `params`. For the initial
  fixtures, use hard `protocol_complete` or `placeholder_integrity` checks. The latter checks
  placeholder identity and counts, not just membership; configure syntax and reordering as
  appropriate. See the contract for parameters and the other reserved v1 names.

Deterministic checks produce reproducible evidence for protocol and token requirements without a
model provider. A future optional model judge might assess semantic quality; its dimensions are not
defined by v1 and do not replace deterministic checks. Candidate outputs are separate test inputs,
not canonical answers embedded in the case definition.

## Provenance and safety

Every case needs `provenance.kind` and `provenance.license`. The v1 kinds are `synthetic`,
`public-domain`, `compatible-licensed`, and `authorized-regression`. Give an explicit SPDX-style
license expression or another unambiguous redistribution statement accepted by maintainers;
`unknown`, `fair-use`, and blank licenses are not sufficient. For external or derived material,
record a source identifier or URL and, when relevant, describe the transformation. Authorized
regression cases must be de-identified and must not expose restricted game or project text.

Do not commit game text with uncertain redistribution rights, personal or unpublished material,
credentials or other secrets, restricted datasets, or locked-test answers used in Prompt material.
If rights or de-identification are uncertain, leave the material out until maintainers can verify it.

## Examples

This original synthetic case is acceptable as a dev case, assuming the contribution is licensed
under the repository license. In a JSONL file, put the object on one line:

```json
{"schema_version":1,"id":"placeholder.printf.101","source_locale":"en-US","target_locale":"zh-Hans","domain":"game-ui","source":"You have %d gems.","assertions":[{"name":"placeholder_integrity","severity":"hard","params":{"syntax":"printf","allow_reorder":true}}],"provenance":{"kind":"synthetic","license":"GPL-3.0-or-later"},"difficulty":"basic","tags":["placeholder","printf"]}
```

Reject this invented example: calling material synthetic does not resolve an unknown license or
an unverified external source. Its other fields are omitted to focus on the provenance failure.

```json
{"source":"A made-up example of text copied from an unverified game","provenance":{"kind":"synthetic","license":"unknown"}}
```

## Review checklist

- [ ] Is the case valid against the current v1 contract, with a stable, non-reused ID and a
      meaningful assertion?
- [ ] Are source, license, authorization, and any transformation clear and redistributable?
      Is authorized regression data de-identified?
- [ ] Is the material free of secrets, personal or unpublished text, restricted data, and
      project-specific content that cannot be published?
- [ ] Is the case in the appropriate dev or locked location, with locked answers excluded from
      Prompt, background, and few-shot inputs?
- [ ] Are deterministic expectations clear, including placeholder counts and protocol boundaries,
      without treating an optional semantic judgment as a deterministic result?
