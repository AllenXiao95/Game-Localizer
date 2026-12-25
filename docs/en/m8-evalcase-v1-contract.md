# M8 EvalCase v1 contract

[中文](../m8-evalcase-v1-contract.md) | **English**

- Status: maintainer contract for the first public eval slice
- Parent roadmap: #30
- Parent capability: #9
- Coordinates: #13 fixtures/checks, #15 schema validation
- Contract version: `EvalCase schema_version = 1`

For practical case-writing and provenance guidance, see the [authoring guide](i18n-eval-case-authoring.md).

## 1. Why this contract exists

Issue #13 is intentionally contributor-sized and issue #15 will independently implement schema
validation. They must not invent two different evaluation formats.

This document freezes the **smallest shared contract** needed for those tasks. It is not an
evaluator implementation and it does not require an AgentRuntime, model provider, baseline runner,
or semantic judge.

The boundary is:

```text
EvalCase definition
        +
Evaluation candidate
        ↓
provider-independent deterministic check
        ↓
AssertionResult evidence
```

Case definitions never contain provider credentials, hidden Prompt material, runtime secrets, or
answers from a test set that is prohibited from Prompt composition.

## 2. Directory ownership

The target layout is:

```text
evals/i18n-prompt/
├── manifest.yaml
├── cases/
│   ├── dev/
│   │   ├── protocol.jsonl
│   │   └── placeholders.jsonl
│   └── locked/
├── rubrics/
└── baselines/
```

For #13, only `cases/dev/protocol.jsonl` and `cases/dev/placeholders.jsonl` are required.

`locked/` means **excluded from Prompt/background/few-shot composition paths**. It does not imply
that a file committed to this public repository is secret. Code that builds Prompt material must
not read locked cases.

`rubrics/` and `baselines/` belong to later #9 work and are not part of #13 or #15 implementation
scope.

## 3. EvalCase v1

A public case is one JSON object per JSONL line.

### 3.1 Required fields

| Field | Type | Contract |
| --- | --- | --- |
| `schema_version` | integer | Must be exactly `1` for this contract. |
| `id` | string | Stable lowercase case ID; see §3.3. |
| `source_locale` | string | Canonical BCP-47-style locale tag such as `en-US`. |
| `target_locale` | string | Canonical BCP-47-style locale tag such as `zh-Hans`. |
| `domain` | string | Short stable domain such as `game-ui`; do not encode a real private project name. |
| `source` | string | Source text presented to the translation system. |
| `assertions` | array | One or more assertion objects from the v1 vocabulary in §4. |
| `provenance` | object | Redistribution/provenance metadata in §3.4. |

### 3.2 Optional fields

| Field | Type | Contract |
| --- | --- | --- |
| `context` | object | Non-secret context needed to evaluate the case, e.g. screen role or length budget. |
| `required_tokens` | array[string] | Literal tokens that must survive or appear when an assertion uses them. Default `[]`. |
| `references` | array[string] | Accepted references when reference scoring is meaningful. Default `[]`; #13 does not need to score them. |
| `difficulty` | string | `basic`, `intermediate`, or `advanced`. |
| `tags` | array[string] | Stable lowercase discovery/filter tags. |

Unknown future fields must not silently change the meaning of a v1 field. #15 may either reject
unknown fields in its public schema or explicitly document a forward-compatible extension point;
it must not reinterpret existing fields.

### 3.3 Stable IDs

Use lowercase ASCII segments separated by `.`. The recommended shape is:

```text
<dimension>.<subtype>.<three-digit-sequence>
```

Examples:

```text
placeholder.printf.001
placeholder.python.004
protocol.item-count.002
protocol.terminator.003
```

Once merged, a case ID is an identity and must not be recycled for a semantically different case.
If the case meaning changes materially, add a new ID.

### 3.4 Provenance

`provenance` must contain:

```json
{
  "kind": "synthetic",
  "license": "GPL-3.0-or-later"
}
```

Allowed `kind` values for v1:

- `synthetic`
- `public-domain`
- `compatible-licensed`
- `authorized-regression`

`license` must be an explicit SPDX-style license expression or another unambiguous redistribution
statement accepted by maintainers. Do not write `unknown`, `fair-use`, or a blank value.

External/derived material should additionally record a `source` identifier/URL and, when relevant,
a short `transformation` description. `authorized-regression` cases must be de-identified and must
not expose restricted game/project text.

## 4. Assertion vocabulary v1

Assertions are objects, not bare strings:

```json
{
  "name": "placeholder_integrity",
  "severity": "hard",
  "params": {
    "syntax": "printf",
    "allow_reorder": true
  }
}
```

`severity` is `hard` or `report`. Deterministic protocol/placeholder regressions used by #13 are
`hard`.

### 4.1 Assertions required by #13

#### `protocol_complete`

Checks the structural response protocol independently of translation quality. Its parameters may
include:

- `expected_items`: positive integer;
- `terminator`: optional literal terminator when the protocol uses one;
- `allow_extra_items`: boolean, default `false`.

A pass requires the expected structure to be complete. Missing items, extra items when disallowed,
malformed item boundaries, or a required missing/malformed terminator are failures.

#### `placeholder_integrity`

Checks **identity and multiplicity**, not merely set membership. This is deliberately named
`placeholder_integrity` rather than `placeholder_set`: `%s %s` becoming `%s` must fail.

Parameters:

- `syntax`: `auto`, `printf`, `python`, `icu`, or `custom`;
- `allow_reorder`: boolean, default `true`.

A pass requires every expected placeholder/token occurrence to be preserved without mutation,
loss, or unintended duplication. Reordering is allowed only when `allow_reorder` is true and the
placeholder syntax supports it.

### 4.2 Reserved deterministic names for #9/#15

The following names are valid v1 vocabulary but #13 is **not required to implement them**:

- `number_fidelity`
- `required_tokens`
- `forbidden_renderings`
- `max_chars`

Their executable semantics belong to #9. #15 may validate their shape, but the first #13 PR should
stay focused on protocol and placeholders.

Adding a new assertion name is an additive contract change and must be documented before fixtures
rely on it. Existing assertion names must never be silently redefined.

## 5. Case definition is not candidate output

Public case files describe **what should be evaluated**. They do not persist a model/provider run
as the canonical answer.

A deterministic checker receives a separate candidate object conceptually equivalent to:

```json
{
  "case_id": "placeholder.printf.001",
  "text": "Welcome, %s! You have %d coins.",
  "raw_response": null
}
```

- `text` is the decoded candidate translation for content assertions.
- `raw_response` is optional and is used when `protocol_complete` must inspect the provider's raw
  batch/protocol response.

#13 may use small local test vectors for candidate outputs. Those vectors are test inputs, not a
replacement for the public EvalCase schema.

## 6. Deterministic result contract

Every check returns structured evidence. A result has at least:

```json
{
  "case_id": "placeholder.printf.001",
  "assertion": "placeholder_integrity",
  "passed": false,
  "severity": "hard",
  "code": "placeholder_missing",
  "message": "Expected placeholder %d is missing.",
  "evidence": {
    "expected": ["%s", "%d"],
    "actual": ["%s"]
  }
}
```

Required result fields:

- `case_id`
- `assertion`
- `passed`
- `severity`
- `code`
- `message`
- `evidence` (object; may be empty on a clean pass)

`code` must be machine-stable. Human-readable `message` may improve without changing result
identity. Evidence should contain the smallest deterministic facts needed to understand/reproduce
the result and must not include credentials or unrelated source material.

Suggested #13 failure codes include:

```text
protocol_missing_item
protocol_extra_item
protocol_malformed_item
protocol_missing_terminator
placeholder_missing
placeholder_extra
placeholder_mutated
placeholder_count_mismatch
```

These codes are guidance for #13; if implementation reveals a clearer minimal partition, maintainers
may adjust them before merge as long as result fields remain stable.

## 7. Minimal illustrative case

This example is illustrative contract documentation, not the #13 fixture corpus:

```json
{
  "schema_version": 1,
  "id": "placeholder.printf.001",
  "source_locale": "en-US",
  "target_locale": "zh-Hans",
  "domain": "game-ui",
  "source": "Welcome, %s! You have %d coins.",
  "required_tokens": ["%s", "%d"],
  "references": [],
  "assertions": [
    {
      "name": "placeholder_integrity",
      "severity": "hard",
      "params": {"syntax": "printf", "allow_reorder": true}
    }
  ],
  "provenance": {"kind": "synthetic", "license": "GPL-3.0-or-later"},
  "difficulty": "basic",
  "tags": ["printf", "placeholder"]
}
```

## 8. Compatibility responsibilities

### #13

Implement synthetic dev fixtures and provider-independent deterministic checks for
`protocol_complete` and `placeholder_integrity`. Do not implement a separate schema format.

### #15

Translate this same v1 field meaning and assertion vocabulary into actionable offline schema
validation. Do not invent a parallel case model.

### #9

Own the later evaluator/report/baseline runtime and any additive assertion vocabulary. It must
continue to accept valid v1 cases or provide an explicit migration when a future major schema
version is introduced.

## 9. Out of scope for v1 prerequisite

This contract does not define semantic model judging, BLEU/COMET-style metrics, Prompt patching,
baseline acceptance policy, provider adapters, AgentRun integration, release gates, or a hidden
benchmark distribution mechanism.

## 10. Running the offline evaluator

The offline runner [#9](https://github.com/AllenXiao95/Game-Localizer/issues/9) connects the [public examples](https://github.com/AllenXiao95/Game-Localizer/tree/master/evals/i18n-prompt) from [#13](https://github.com/AllenXiao95/Game-Localizer/issues/13) with the v1 contract tracked in [#15](https://github.com/AllenXiao95/Game-Localizer/issues/15). See the [M8 roadmap](https://github.com/AllenXiao95/Game-Localizer/issues/30).

Open **Translation memory → Offline translation evaluation** in task-enabled Web or Tauri. Load the example or import UTF-8 case files from one suite. **Validate cases** returns the case count, assertion count, provenance kinds and suite fingerprint before you supply translations. Import candidates and optionally a baseline, then choose **Evaluate**. To compare translations blind, supply two sets of candidates. The form randomizes A/B order for each case and records preferences and time separately. Reuse the exported JSON report as a baseline. Embedded desktop views select the report for copying. Clearing inputs or switching projects clears this form.

```shell
localizer quality-eval --cases ui.jsonl --cases messages.jsonl --validate-only
localizer quality-eval --cases cases.jsonl --candidates candidates.jsonl --suite dev --report first.json
localizer quality-eval --cases cases.jsonl --candidates next.jsonl --suite dev --baseline first.json --report next.json
```

The CLI consumes existing outputs without a project, model, key, tokenizer or database. Use `locked` for baselines isolated from `dev`. Neither suite enters prompts or TM. The local task endpoint `POST /api/quality/evaluate` accepts inline data up to 4 MiB and 2,000 cases. Desktop sessions keep the existing authorization checks.

Supply exactly one candidate per ID. Optional metrics should be attributed once per case. Avoid counting a shared batch multiple times.

```json
{"case_id":"placeholder.printf.001","text":"欢迎，%s","metrics":{"input_tokens":30,"output_tokens":5,"requests":1,"retries":0,"latency_ms":640,"edit_ms":0,"cost":0.002}}
```

The CLI accepts repeated `--cases` arguments. Each input may be JSONL, one object or a JSON array. The Web endpoint accepts the original arrays or inline JSON text. Set `validate_only` to `true` and omit `candidates` and `baseline` for a case check. Duplicate members, repeated IDs and non-finite numbers fail before scoring. The CLI checks the path convention `cases/dev` and `cases/locked` against `--suite`. For pasted data and other paths, select the correct suite yourself.

`case_results` preserves the locale pair, domain, public provenance and license per ID. `comparison.delta` uses current minus baseline for hard failures, passing cases, reference matches and each metric. Reference gains and losses list individual IDs when the baseline has case results. Earlier v1 reports still support aggregate comparisons. To compare different evaluator revisions, replay both candidate sets with the same code. A reference mismatch alone never fails a case.

A candidate may carry an existing external assessment such as `"judge":{"model":"example/v1","rubric":"ui.1","dimension":"style","score":0.8}`. Only `semantics` or `style` and scores from 0 to 1 are supported. The runner retains the attribution for review. It never invokes the judge or uses its score to pass a check.

Use consistent currency and pricing. Missing measurements leave the corresponding total and delta unknown. Cost per passing case divides total cost by cases passing the blocking checks and is unknown with zero passes. Reports contain check evidence. Review them for sensitive fragments before sharing.

When a baseline includes `case_results`, the evaluator recomputes tokens, requests, retries, latency, editing time, cost and cost per passing case in case ID order. If totals disagree, comparison stops. Regenerate the baseline from the original candidates. Legacy v1 summaries remain usable, although missing details cannot be checked. These checks establish internal consistency only.

| Check | Local behavior |
| --- | --- |
| `protocol_complete` | Read consecutive numbered items starting with `[1]` in `raw_response`. An item may span lines. The specified `terminator` must stand alone at the end. `finish_reason: "length"` fails. Standard batches ending in `---END---` also go through the production parser after independent checks. |
| `placeholder_integrity` | Compare complete fields and their counts. Unnumbered printf arguments and anonymous Python fields retain order. Declare custom literals in `params.tokens`. |
| `number_fidelity` | Compare numeric literals and counts including signs, common decimal separators and percent signs. |
| `required_tokens` and `forbidden_renderings` | Specify required or forbidden literals in `params.tokens`. Required literals can also come from `required_tokens`. |
| `max_chars` | Check a positive `params.limit` in Unicode code points. Pixel width in the game requires a separate check. |

A single translation may contain a list such as `1) Save` followed by `2) Exit` on a new line. `[5%]`, `[2x]` and `[12:30]` are ordinary content. Each numbered item starts with a fresh list context. An isolated `2)` on a continuation line of item `[1]` is ambiguous without a preceding list and fails the protocol check. Use `[2]` to start the next item.

Baseline fingerprints cover case content, assertion order and suite. Reordering case lines is allowed. Protocol, placeholders and hard assertions must pass. Each new failure is tracked by case and assertion, so an unrelated fix cannot offset it. Reference matches and human preferences remain separate. The CLI exits with `0` on success, `1` for a failed gate and `2` for invalid arguments. Passing these checks cannot establish semantic accuracy, approve a build or modify formal TM.

### Format fields in offline evaluations

- `printf` compares the argument index, flags, width, precision, length and conversion as one field. In `%3$*1$.*2$f`, arguments 1 and 2 supply the width and precision for argument 3. Swapping their bindings fails. When reordering is allowed, complete indexed fields can move. `%*.*f` depends on argument order. A mix of indexed and implicit positions within a field, a zero index or a recognizable incomplete binding fails the check. Use `%%` for a literal percent sign.

- `python` treats `{value!r:>{width}}` as one field, including the conversion and one level of dynamic format parameters. Renaming a width, precision or outer field fails the check. Use `{{` and `}}` for literal braces. Parsing never evaluates a field.
- `icu` supports simple arguments and the types `number`, `date`, `time`, `spellout`, `ordinal` and `duration`. The check compares the original spelling of the name, type and style, including internal whitespace. Select `icu` explicitly for apostrophe-quoted braces. Branching messages and unknown types fail as unsupported.
- `auto` recognizes mixed printf, Python and typed ICU fields. It uses Python double-brace escaping. Prefer an explicit syntax when known. Incomplete or unsupported patterns block the check. The `evidence.side` field identifies the `source` or `candidate` that failed parsing.

Recompute both the baseline and the candidate with the same evaluator when revisiting older reports. Earlier versions could miss typed ICU arguments or outer Python fields.

## Optional semantic review

[Evaluation #9](https://github.com/AllenXiao95/Game-Localizer/issues/9) reads `context.semantic_review` locally as optional report metadata. The EvalCase v1 assertion vocabulary stays unchanged. Define up to 16 criteria per case. This fragment checks the action and the item independently.

```json
{"context":{"role":"shop action","semantic_review":[
  {"kind":"action","accept":["redeem","exchange"],"avoid":["sell"],"match":"contains"},
  {"kind":"item","accept":["gift box","gift pack"],"match":"contains","group":"shop.reward"}
]}}
```

- Choose `proper_name`, `item`, `action` or `meaning` for `kind`. Any of the 1–16 entries in `accept` can match. Forbidden substrings in `avoid` take precedence. The default `exact` matches the entire translation. Use `contains` for literal substrings. Both modes normalize NFC and whitespace and retain case. Substrings can miss negation or match inside other words.
- Use `group` only where consistent wording is required. A comparison needs at least two cases with unambiguous renderings in the same language pair, domain, kind and group. Variants are flagged. Separate unrelated contexts. Cases without criteria count as unchecked.
- Reports list coverage, evidence, new flags and cleared flags under `semantic_review`. Blind comparisons hide criteria. These flags leave hard checks unchanged, never write TM and make no model requests. Freeze criteria before generating candidates. When revising the evaluator, retain the original report and rescore both arms.

Project setting `tm.review_threshold` also controls semantic suggestions. The CLI accepts `--review-threshold 80`. A forbidden rendering scores 95, a declared consistency conflict 85, a missing approved rendering 70 and an ambiguous group member 50. Only scores strictly above the threshold set `needs_review` to true. The report retains raw diagnostics, baseline comparisons and hard checks separately.
