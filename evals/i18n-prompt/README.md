# Run the synthetic EvalCase v1 examples

The files under `cases/dev/` are original synthetic examples licensed under GPL-3.0-or-later.
They contain no project data. Each case defines a constraint, not a model answer.
The [contract](../../docs/en/m8-evalcase-v1-contract.md) defines the case, candidate and result formats.

## Try the workflow

In a task-enabled Web or Tauri session, open **Translation memory → Offline translation evaluation**.
Choose **Development**, import all three JSONL files in `cases/dev/` and click **Validate cases**.
Import `examples/mutations.jsonl` as candidates and `examples/valid.jsonl` as the baseline.
Choose **Evaluate**. Each damaged case should have one failing check.
Clear the inputs to start a different comparison.

The 36 cases include dynamic `printf` widths and precision, numbered lists within one translation and bracketed text such as `[5%]`. Every control must pass. The 36 mutations must each trigger their expected failure code.

From the repository root with the framework installed, run the same checks offline.

```shell
localizer quality-eval --cases evals/i18n-prompt/cases/dev/field-integrity.jsonl --cases evals/i18n-prompt/cases/dev/response-boundaries.jsonl --cases evals/i18n-prompt/cases/dev/translation-constraints.jsonl --validate-only
localizer quality-eval --cases evals/i18n-prompt/cases/dev/field-integrity.jsonl --cases evals/i18n-prompt/cases/dev/response-boundaries.jsonl --cases evals/i18n-prompt/cases/dev/translation-constraints.jsonl --candidates evals/i18n-prompt/examples/valid.jsonl --report control.json
localizer quality-eval --cases evals/i18n-prompt/cases/dev/field-integrity.jsonl --cases evals/i18n-prompt/cases/dev/response-boundaries.jsonl --cases evals/i18n-prompt/cases/dev/translation-constraints.jsonl --candidates evals/i18n-prompt/examples/mutations.jsonl --baseline control.json --report changed.json
```

The first two commands should exit with 0. The third should exit with 1 and write the regressions.
The CLI reads supplied outputs only. It does not open a project, call a provider, create a TM or change a release gate.

## Add a regression without changing Python

1. Add a single UTF-8 JSON object on a new line in one of the three development files. Choose a unique lowercase dotted ID. Include the license and provenance. Use the [authoring guide](../../docs/en/i18n-eval-case-authoring.md) for examples.
2. Write one good candidate with that `case_id` in `examples/valid.jsonl` and one targeted defect in `examples/mutations.jsonl`. For protocol assertions supply the entire numbered batch in `raw_response`. Keep the decoded primary item in `text`.
3. Independently specify the expected failure code for that ID in `examples/expected.json`. Never generate that file with the checker being tested.
4. Run `python -X utf8 -m unittest tests.test_eval_contract`. When the [author validator](https://github.com/AllenXiao95/Game-Localizer/pull/68) is installed, also run `python -X utf8 -m unittest discover -s evals/i18n-prompt` for schema parity.

Keep independent suites and locked cases separate. Other contributors can add separate case files without extending these example vectors. A changed case changes the suite fingerprint. Regenerate the control report from the original **candidate outputs** after adding a case.

## What these checks establish

- A control and its single mutation test field identity, count, ordering or protocol structure. Standard numbered batches get an additional runtime parser check after the independent structural check.
- When a saved baseline includes per-case measurements, the evaluator checks them against the totals before reporting changes. Regenerate inconsistent baselines from the original candidates. Older v1 summary-only reports have no measurements to verify per case.
- A numeric multiset cannot distinguish swapped bindings. The binding example adds explicit required phrases. Literal terms can catch known omissions and prohibited wording only when the case declares them.
- Reference matches, blind preferences and attributed external assessments are separate from hard checks. A passing case does not establish general translation quality. Review reports for sensitive evidence before sharing them.
