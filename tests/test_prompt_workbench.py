"""Offline workbench boundaries and real on-disk decisions, including release references."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml
from typer.testing import CliRunner

from localizer.application.local_build import BuildMode
from localizer.application.project_init import initialize_project
from localizer.application.project_runner import ProjectRunner
from localizer.application.prompt import PromptComposer
from localizer.application.prompt_bundle import baseline_status
from localizer.application.prompt_proposal import PromptProject, WorkbenchError
from localizer.application.prompt_workbench import RecoveryRequired, accept, compare, reject
from localizer.application.tm_onboarding import TMOnboarding
from localizer.cli.main import app
from localizer.domain.translation_unit import TranslationUnit
from localizer.infrastructure.atomic_io import AtomicIO, AtomicWriteError
from localizer.ports.provider import ProviderResponse


def write(path, value):
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
    return path


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.resource = write(self.source / "game.json", [
            {"key": "play", "original": "Begin a new adventure", "translation": "开始冒险"}])
        self.game = self.root / "game"
        initialize_project(self.game, project_id="sample", source=self.source, source_locale="en-US",
                           target_locale="zh-Hans", adapters=["paratranz_json"])
        self.config = self.game / "project.yaml"
        self.template = self.game / "prompt.md"
        self.rules = self.game / "rules.yaml"
        self.glossary = self.game / "glossary.yaml"
        self.draft = write(self.root / "draft.md", "Write compact Chinese UI labels.\n")
        self.project = PromptProject(self.config)
        self.proposal = self.project.propose({"prompt": self.draft})
        self.case = dict(schema_version=1, id="ui.health", source_locale="en-US", target_locale="zh-Hans",
                         domain="game", source="Health %s", references=["生命值 %s"],
                         assertions=[dict(name="placeholder_integrity", severity="hard")],
                         provenance=dict(kind="synthetic", license="CC0-1.0"))
        self.before = dict(case_id="ui.health", text="状态 %s",
                           metrics=dict(input_tokens=18, output_tokens=4, cost=0.4, latency_ms=120))
        self.after = dict(case_id="ui.health", text="生命值 %s",
                          metrics=dict(input_tokens=10, output_tokens=3, cost=0.2, latency_ms=95))
        self.inputs = dict(cases=[write(self.root / "cases.jsonl", self.case)],
                           before=write(self.root / "before.jsonl", self.before),
                           after=write(self.root / "after.jsonl", self.after))

    def invoke(self, name, *args, code=0):
        result = CliRunner().invoke(app, ["prompt", name, str(self.config), *map(str, args)])
        self.assertEqual(code, result.exit_code, str(result.exception) + result.output)
        return json.loads(result.stdout) if code in (0, 1) else result.output

    def approve(self, proposal=None, reviewer="tester"):
        proposal = proposal or self.proposal
        report = compare(PromptProject(self.config), proposal, **self.inputs)
        return accept(self.config, proposal, reviewer=reviewer, review_id=report["review_id"], **self.inputs)

    def test_read_only_without_background_no_secrets_no_resources_or_tm(self):
        write(self.game / ".env", "BAD LINE\n")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with patch("localizer.config.loader.load_dotenv_files", side_effect=AssertionError), \
                patch("localizer.application.prompt_proposal.inspect_resources", side_effect=AssertionError):
            report = self.invoke("inspect")
            self.assertEqual(report, self.invoke("inspect"))
            self.assertEqual("unlocked", report["baseline"]["status"])
            bundle = report["bundle"]
            self.assertIsNone(bundle["materials"]["background"])
            self.assertEqual(PromptComposer.ASSEMBLER, bundle["assembler"])
            self.assertEqual(PromptComposer.PROTOCOL, bundle["protocol"])
            self.assertNotIn(str(self.game), str(report))
            self.assertNotIn("Begin a new adventure", str(report))
            self.assertFalse(self.invoke("verify", code=1)["verified"])
            self.assertFalse(self.project.directory.exists())
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_background_and_protocol_drift_change_full_identity(self):
        config = yaml.safe_load(self.config.read_text("utf-8"))
        config["prompt"]["background"] = "setting.md"
        write(self.config, yaml.safe_dump(config))
        background = write(self.game / "setting.md", "A short adventure.")
        old = PromptProject(self.config)
        proposal = old.propose({"prompt": self.draft})
        write(background, "A much longer adventure.")
        fresh = PromptProject(self.config)
        self.assertEqual(old.manifest["materials"]["prompt"], fresh.manifest["materials"]["prompt"])
        self.assertNotEqual(old.manifest["revision"], fresh.manifest["revision"])
        with self.assertRaisesRegex(WorkbenchError, "Stale"):
            fresh.replay(proposal)
        with patch.object(PromptComposer, "PROTOCOL", "test"):
            self.assertNotEqual(fresh.manifest, PromptProject(self.config).manifest)

    def test_lint_evidence_and_protected_glossary(self):
        write(self.template, "Start -> 启动\nStart -> 启动\nStart -> 开始\nUse regex\n---END---\n")
        term = dict(source="Start", target="开始", status="reviewed", provenance="human")
        write(self.glossary, yaml.safe_dump(dict(schema_version=1, terms=[term])))
        report = self.invoke("inspect", code=1)
        findings = {item["code"]: item for item in report["findings"]}
        self.assertTrue({"duplicate_instruction", "glossary_conflict", "conflicting_instruction",
                         "move_to_rules", "runtime_protocol_in_material"} <= findings.keys())
        self.assertEqual(1, findings["duplicate_instruction"]["related"]["line"])
        self.assertNotIn("启动", str(report))
        draft = write(self.root / "new.yaml", "schema_version: 1\nterms: []\n")
        with self.assertRaisesRegex(WorkbenchError, "Glossary protection"):
            PromptProject(self.config).propose({"prompt": self.draft, "glossary": draft})

    def test_rules_input_uses_production_validation_and_duplicate_key_check(self):
        draft = self.root / "new.yaml"
        for body in ("unknown_key: 3", "schema_version: 1", "filter_rules: [{id: oops}]",
                     "normalization_rules: [{id: bad, pattern: '[', replacement: x}]"):
            write(draft, "schema_version: 1\n" + body)
            with self.assertRaisesRegex(WorkbenchError, "rules"):
                self.project.propose({"rules": draft})
        write(self.glossary, "schema_version: 1\nterms: [{source: x, target: a}, {source: x, target: b}]")
        self.assertEqual("invalid_or_duplicate_terms", self.invoke("inspect", code=1)["findings"][0]["code"])

    def test_sensitive_inputs_never_echo_or_export_and_no_aliasing(self):
        out = self.root / "plan.json"
        for private in ("api_key: PRIVATE-MARKER", "Bearer PRIVATE-MARKER", "raw_response: PRIVATE-MARKER",
                        "unmarked " + "AIza" + "PRIVATE-MARKER", "unmarked " + "glpat-" + "PRIVATE-MARKER",
                        "locked_answer: PRIVATE-MARKER", "token=PRIVATE-MARKER"):
            write(self.draft, private)
            self.assertNotIn("PRIVATE-MARKER", self.invoke("propose", "--prompt", self.draft, "--out", out, code=2))
            self.assertFalse(out.exists())
        write(self.template, "client_secret: PRIVATE-MARKER")
        self.assertNotIn("PRIVATE-MARKER", str(self.invoke("inspect", code=1)))
        self.invoke("scaffold", "--style", "Natural", "--out", out, code=2)
        self.assertFalse(out.exists())

    def test_scaffold_authorized_samples_only_and_exclusive_output(self):
        out = self.root / "scaffold.json"
        with patch("localizer.application.prompt_proposal.inspect_resources", side_effect=AssertionError):
            self.project.scaffold("Polite")
        result = self.invoke("scaffold", "--style", "Concise", "--samples", 1, "--out", out)
        self.assertEqual(result, json.loads(out.read_text("utf-8")))
        self.assertEqual(["prompt"], list(result["patches"]))
        self.assertIn("Concise", str(result))
        self.assertNotIn("Begin a new adventure", str(result))
        self.assertNotIn("开始冒险", str(result))
        self.invoke("scaffold", "--style", "Another", "--out", out, code=2)
        self.assertEqual(result, json.loads(out.read_text("utf-8")))
        self.invoke("propose", "--prompt", self.draft, "--out", self.source / "hidden.json", code=2)
        self.assertFalse((self.source / "hidden.json").exists())
        self.assertFalse(self.project.config.tm.database.exists())

    def test_patch_replay_rejects_tampered_fields_and_locked_paths(self):
        for field, value in (("patches", {"../project.yaml": []}), ("accept", True), ("schema_version", 2),
                             ("proposal_id", "x"), ("proposed", self.project.manifest)):
            with self.assertRaises(WorkbenchError):
                self.project.replay({**self.proposal, field: value})
        forged = deepcopy(self.proposal)
        forged["patches"]["prompt"][0]["insert"] = ["token: do-not-echo"]
        with self.assertRaises(WorkbenchError):
            self.project.replay(forged)
        locked = self.root / "cases" / "locked"
        locked.mkdir(parents=True)
        with self.assertRaises(WorkbenchError):
            self.project.propose({"prompt": write(locked / "fake.md", "Reference")})
        self.inputs["cases"] = [write(locked / "set.jsonl", self.case)]
        with self.assertRaises(WorkbenchError):
            compare(self.project, self.proposal, **self.inputs)
        proposal = self.project.propose({"prompt": write(self.draft, self.after["text"])})
        with self.assertRaisesRegex(WorkbenchError, "locked reference"):
            compare(self.project, proposal, suite="locked", **self.inputs)

    def test_comparison_uses_both_evals_and_binds_metrics_and_all_candidates(self):
        result = compare(self.project, self.proposal, **self.inputs)
        delta = result["comparison"]["delta"]
        self.assertEqual((-8, -1, -25, -0.2, 1), tuple(delta[k] for k in
                         ("input_tokens", "output_tokens", "latency_ms", "cost", "reference_matches")))
        self.assertIsNone(delta["requests"])
        self.assertTrue(result["gate_passed"])
        self.assertNotIn("生命值", str(result))
        self.assertFalse(self.project.directory.exists())
        write(self.inputs["after"], dict(self.after, text="另一种 %s"))
        with self.assertRaises(WorkbenchError):
            accept(self.config, self.proposal, reviewer="Alice", review_id=result["review_id"], **self.inputs)
        write(self.inputs["before"], dict(bundle_revision=self.proposal["proposed"]["revision"], candidates=[self.before]))
        with self.assertRaisesRegex(WorkbenchError, "revision mismatch"):
            compare(self.project, self.proposal, **self.inputs)

    def test_hard_regression_cannot_be_approved_by_a_judge_or_human(self):
        write(self.inputs["after"], dict(self.after, text="无参数", judge=dict(
            model="mock", dimension="style", rubric="v1", score=1)))
        result = compare(self.project, self.proposal, **self.inputs)
        self.assertFalse(result["gate_passed"])
        self.assertEqual(1, result["comparison"]["delta"]["hard_failures"])
        with self.assertRaises(WorkbenchError):
            self.approve()
        self.assertFalse(self.project.directory.exists())
        self.assertEqual(self.project.files["prompt"], self.template.read_bytes())

    def test_rejection_is_final_and_approval_is_explicit(self):
        with self.assertRaises(WorkbenchError):
            self.approve(reviewer=" ")
        record = reject(self.config, self.proposal, reviewer="tester")
        self.assertEqual("rejected", record["decision"])
        with self.assertRaisesRegex(WorkbenchError, "rejected"):
            self.approve()
        self.assertEqual(self.project.files, PromptProject(self.config).files)
        self.assertFalse((self.project.directory / "baseline.json").exists())

    def test_cli_decision_lock_and_subsequent_drift(self):
        out = self.root / "p.json"
        self.invoke("propose", "--prompt", self.draft, "--out", out)
        args = [out, "--cases", self.inputs["cases"][0], "--before", self.inputs["before"],
                "--after", self.inputs["after"]]
        review = self.invoke("evaluate", *args)
        self.invoke("evaluate", *args, "--accept", review["review_id"], code=2)
        record = self.invoke("evaluate", *args, "--accept", review["review_id"], "--reviewer", "tester")
        self.assertEqual(self.template.read_bytes(), self.draft.read_bytes())
        self.assertTrue(self.invoke("verify", "--expect", record["baseline_id"])["verified"])
        self.assertFalse(self.invoke("verify", "--expect", "unrelated", code=1)["verified"])
        self.invoke("evaluate", *args, "--accept", review["review_id"], "--reviewer", "tester", code=2)
        self.assertFalse(self.project.config.tm.database.exists())
        for stored in self.project.directory.glob("*.json"):
            self.assertNotIn("生命值", stored.read_text("utf-8"))
            self.assertNotIn("compact Chinese", stored.read_text("utf-8"))
        write(self.rules, "schema_version: 1\n# manual edit\n")
        self.assertEqual("drift", self.invoke("verify", code=1)["baseline"]["status"])

    def test_multifile_failure_restores_content_and_previous_lock(self):
        first = self.approve()
        project = PromptProject(self.config)
        proposal = project.propose({"prompt": write(self.draft, "A second style"),
                                    "rules": write(self.root / "rules.yaml", "schema_version: 1\n# revision")})
        real = AtomicIO.write_bytes

        def failing(target, data):
            if target == self.rules:
                raise AtomicWriteError("simulated")
            return real(target, data)

        with patch.object(AtomicIO, "write_bytes", side_effect=failing), self.assertRaises(AtomicWriteError):
            self.approve(proposal)
        self.assertEqual(project.files, PromptProject(self.config).files)
        self.assertEqual(first["baseline_id"], self.invoke("verify")["baseline"]["baseline_id"])
        self.assertFalse((project.directory / "pending.json").exists())

    def test_release_references_only_an_intact_matching_baseline(self):
        service = TMOnboarding(self.project.config)
        service.apply(None, accepted_by="tester", fingerprint=service.preview().summary["fingerprint"])
        provider = Mock()
        runner = ProjectRunner(self.project.config, provider=provider)
        stale = runner.plan()
        record = self.approve()
        with self.assertRaisesRegex(ValueError, "Refresh"):
            runner.run(mode=BuildMode.RELEASE, run_id="old", plan=stale)
        result = runner.run(mode=BuildMode.RELEASE, run_id="current")
        payload = json.loads(result.build.bundle.manifest.read_text("utf-8"))
        self.assertEqual(record["baseline_id"], payload["prompt_baseline"]["baseline_id"])
        self.assertEqual(record["bundle"], payload["prompt_bundle"])
        self.assertEqual(sha256(self.template.read_bytes()).hexdigest(), payload["prompt_revision"])
        self.assertNotIn("tester", str(payload["prompt_baseline"]))
        provider.translate.assert_not_called()
        write(self.project.directory / "baseline.json", {"gate_passed": True})
        self.assertEqual("invalid", self.invoke("verify", code=1)["baseline"]["status"])

    def test_changed_material_during_run_does_not_promote_candidates(self):
        write(self.resource, [{"key": "play", "original": "Begin a new adventure", "translation": ""}])
        runner = ProjectRunner(self.project.config, provider=Mock())

        def translate(*args, **kwargs):
            write(self.template, "Style changed while the provider was working.")
            return ProviderResponse("[1] 开始冒险\n---END---")

        runner.provider.translate.side_effect = translate
        with self.assertRaisesRegex(ValueError, "during translation"):
            runner.run(mode=BuildMode.RELEASE, run_id="changed")
        self.assertEqual(1, len(runner.plan().pending))
        self.assertFalse(list(self.project.config.paths.output.rglob("*.manifest.json")))

    def test_same_outputs_path_and_different_suite_cannot_authorize(self):
        with self.assertRaises(WorkbenchError):
            compare(self.project, self.proposal, **{**self.inputs, "after": self.inputs["before"]})
        review = compare(self.project, self.proposal, **self.inputs)
        with self.assertRaises(WorkbenchError):
            accept(self.config, self.proposal, reviewer="test", review_id=review["review_id"],
                   suite="locked", **self.inputs)
        self.assertFalse(self.project.directory.exists())

    def test_equivalent_template_directories_share_the_real_decision_state(self):
        # Programmatic ProjectConfig callers can use noncanonical paths such as a Windows
        # short TEMP name. Exercise the same distinction on filesystems without 8.3 names.
        config = deepcopy(self.project.config)
        config.prompt.template = self.game / ".." / "game" / "prompt.md"
        self.assertNotEqual(config.prompt.template, self.template)
        self.assertTrue(config.prompt.template.samefile(self.template))
        self.assertEqual({"status": "unlocked"}, baseline_status(config, self.project.manifest))
        record = self.approve()
        self.assertEqual(record["baseline_id"], baseline_status(config, record["bundle"])["baseline_id"])
        write(self.project.directory / "pending.json", {})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            ProjectRunner(config).run(mode=BuildMode.PREVIEW, run_id="pending")
        self.assertFalse(config.tm.database.exists())

    def test_pending_decision_blocks_apply_and_run_without_creating_a_tm(self):
        self.project.directory.mkdir(parents=True)
        marker = write(self.project.directory / "pending.json", {})
        self.assertEqual("incomplete", self.invoke("verify", code=1)["baseline"]["status"])
        with self.assertRaises(WorkbenchError):
            self.approve()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            ProjectRunner(self.project.config).run(mode=BuildMode.PREVIEW, run_id="busy")
        self.assertFalse(self.project.config.tm.database.exists())
        self.assertEqual("{}", marker.read_text("utf-8"))

    def test_rejection_competing_with_acceptance_is_respected(self):
        from localizer.application import prompt_workbench

        original = prompt_workbench.compare
        review = original(self.project, self.proposal, **self.inputs)

        def interleave(*args, **kwargs):
            report = original(*args, **kwargs)
            reject(self.config, self.proposal, reviewer="another")
            return report

        with patch.object(prompt_workbench, "compare", side_effect=interleave), self.assertRaises(WorkbenchError):
            accept(self.config, self.proposal, reviewer="first", review_id=review["review_id"], **self.inputs)
        self.assertEqual(self.project.files, PromptProject(self.config).files)

    def test_successful_four_file_patch_is_byte_exact_and_pins_all_inputs(self):
        config = yaml.safe_load(self.config.read_text("utf-8"))
        config["prompt"]["background"] = "setting.md"
        write(self.config, yaml.safe_dump(config))
        write(self.game / "setting.md", "Original setting.")
        project = PromptProject(self.config)
        files = {"prompt": self.draft, "background": write(self.root / "bg.md", "New world."),
                 "rules": write(self.root / "rules.yaml", "schema_version: 1\n# only a comment"),
                 "glossary": write(self.root / "terms.yml", "schema_version: 1\nterms: []\n# notes\n")}
        self.draft.write_bytes(b"Use compact labels.\r\nTwo lines, no trailing newline.")
        proposal = project.propose(files)
        self.assertEqual(set(files), set(proposal["patches"]))
        for key, file in (("before", self.inputs["before"]), ("after", self.inputs["after"])):
            revision = proposal["source" if key == "before" else "proposed"]["revision"]
            write(file, {"bundle_revision": revision, "candidates": [json.loads(file.read_text("utf-8"))]})
        record = self.approve(proposal)
        self.assertEqual("declared", record["after"]["origin"])
        self.assertEqual({key: p.read_bytes() for key, p in files.items()}, PromptProject(self.config).files)
        self.assertEqual("locked", PromptProject(self.config).baseline["status"])
        (project.directory / "baseline.json").unlink()
        self.assertEqual("missing", PromptProject(self.config).baseline["status"])

    def test_cli_regression_and_rejection_leave_the_source_intact(self):
        out = self.root / "p.json"
        self.invoke("propose", "--prompt", self.draft, "--out", out)
        write(self.inputs["after"], dict(self.after, text=""))
        result = self.invoke("evaluate", out, "--cases", self.inputs["cases"][0],
                             "--before", self.inputs["before"], "--after", self.inputs["after"], code=1)
        self.assertFalse(result["gate_passed"])
        self.assertEqual("rejected", self.invoke("reject", out, "--reviewer", "tester")["decision"])
        self.assertEqual(self.project.files, PromptProject(self.config).files)

    def test_alternative_targets_cannot_point_into_sources_or_credentials(self):
        for value in ("../source/game.json", "../draft.md", "glossary.yaml", "project.yaml", ".env"):
            config = yaml.safe_load(self.config.read_text("utf-8"))
            config["prompt"]["template"] = value
            write(self.config, yaml.safe_dump(config))
            with self.assertRaises(WorkbenchError):
                PromptProject(self.config)
        self.assertEqual(self.project.files["prompt"], self.template.read_bytes())

    def test_io_failure_after_baseline_replace_rolls_back_and_allows_retry(self):
        real = AtomicIO.write_bytes
        baseline = self.project.directory / "baseline.json"

        def fail_late(target, data):
            real(target, data)
            if target == baseline:
                raise AtomicWriteError("interrupted after replacement")

        with patch.object(AtomicIO, "write_bytes", side_effect=fail_late), self.assertRaises(AtomicWriteError):
            self.approve()
        self.assertEqual(self.project.files, PromptProject(self.config).files)
        self.assertFalse(baseline.exists())
        self.assertFalse(list(self.project.directory.glob("accepted-*.json")))
        self.assertEqual("accepted", self.approve()["decision"])

    def test_external_edit_survives_rollback_and_blocks_a_new_decision(self):
        real = AtomicIO.write_bytes

        def interleave(target, data):
            real(target, data)
            if target == self.template:
                write(target, "External version")
                raise AtomicWriteError("interrupted")

        with patch.object(AtomicIO, "write_bytes", side_effect=interleave), self.assertRaises(RecoveryRequired):
            self.approve()
        self.assertEqual("External version", self.template.read_text("utf-8"))
        self.assertEqual("incomplete", PromptProject(self.config).baseline["status"])
        backup, = self.project.directory.glob("backup-*/prompt")
        self.assertEqual(self.project.files["prompt"], backup.read_bytes())

    def test_wrong_locales_or_mixed_suite_cannot_be_accepted(self):
        write(self.inputs["cases"][0], dict(self.case, target_locale="ja"))
        with self.assertRaisesRegex(WorkbenchError, "locales"):
            self.approve()
        self.assertFalse(self.project.directory.exists())

    def test_scaffold_uses_only_the_authorized_projected_features(self):
        unit = TranslationUnit("sample", "test", "ui", "key", "Unpublished\nsource {item}", "en-US", "zh-Hans",
                               translation="已有译文", context="Private context", placeholders=("{item}",),
                               plural_index=0)
        inventory = SimpleNamespace(resources=[SimpleNamespace(units=[unit])])
        with patch("localizer.application.prompt_proposal.inspect_resources", return_value=inventory):
            p = self.project.scaffold("Use basic terminology.", samples=1)
        body = self.project.replay(p)["prompt"].decode()
        for instruction in ("plural", "context", "multi-line", "repeated placeholder"):
            self.assertIn(instruction, body)
        for private in ("Unpublished", "已有译文", "Private context", "{item}"):
            self.assertNotIn(private, str(p))

    def test_runtime_captures_and_conflicting_output_protocol_are_rejected(self):
        for text in ("[1] In-game text\n---END---", "Return only JSON", '{"finish_reason":"stop"}',
                     "credentials: private", "input_tokens: 999"):
            write(self.draft, text)
            with self.subTest(text=text), self.assertRaises(WorkbenchError):
                self.project.propose({"prompt": self.draft})

    def test_locked_comparisons_expose_only_diagnostics_and_hashes(self):
        result = compare(self.project, self.proposal, suite="locked", **self.inputs)
        self.assertTrue(result["gate_passed"])
        record = accept(self.config, self.proposal, suite="locked", reviewer="tester",
                        review_id=result["review_id"], **self.inputs)
        self.assertEqual("locked", record["suite"])
        for answer in (self.after["text"], self.before["text"], self.case["source"]):
            self.assertNotIn(answer, str(result))
            self.assertNotIn(answer, str(record))
            self.assertNotIn(answer, self.template.read_text("utf-8"))

    def test_decoded_yaml_values_and_approval_metadata_cannot_hide_private_inputs(self):
        for extra in (r'"pass\u0077ord": "private"', r'note: "to\u006ben: private"'):
            with self.subTest(extra=extra), self.assertRaisesRegex(WorkbenchError, "private_or_runtime_input"):
                self.project.propose_text({"rules": self.rules.read_text("utf-8") + "\n" + extra})
        terms = [{"source": "hp", "target": self.case["references"][0]}]
        proposal = self.project.propose_text({"glossary": json.dumps({"schema_version": 1, "terms": terms})})
        with self.assertRaisesRegex(WorkbenchError, "locked reference"):
            compare(self.project, proposal, suite="locked", **self.inputs)
        result = compare(self.project, self.proposal, suite="locked", **self.inputs)
        with self.assertRaisesRegex(WorkbenchError, "locked reference"):
            accept(self.config, self.proposal, suite="locked", reviewer=self.case["references"][0],
                   review_id=result["review_id"], **self.inputs)
        with self.assertRaises(WorkbenchError):
            self.approve(reviewer="me\nprivate")
        self.assertFalse(self.project.directory.exists())

    def test_preexisting_hard_failures_remain_visible_without_candidate_contents(self):
        for name in ("after", "before"):
            write(self.inputs[name], {"case_id": "ui.health", "text": "Private output"})
        result = compare(self.project, self.proposal, **self.inputs)
        self.assertFalse(result["gate_passed"])
        self.assertEqual([], result["comparison"]["regressions"])
        self.assertEqual(["ui.health:0:placeholder_integrity"], result["failed_checks"])
        self.assertNotIn("Private output", str(result))

    def test_real_composer_before_after_in_isolated_copies_then_release(self):
        source = "Begin a new adventure"
        write(self.resource, [{"key": "play", "original": source, "translation": ""}])
        original = self.resource.read_bytes()
        proposal = self.project.scaffold("Prefer a two-character verb.")
        write(self.inputs["cases"][0], dict(
            self.case, source=source, references=["开始"],
            assertions=[dict(name="max_chars", severity="hard", params={"limit": 2}),
                        dict(name="protocol_complete", severity="hard")]))
        prompts, responses = [], []

        def translate(prompt, units):
            prompts.append(prompt)
            rendering = "开始" if "two-character verb" in prompt else "开始新的冒险"
            responses.append(ProviderResponse(f"[1] {rendering}\n---END---", finish_reason="stop"))
            return responses[-1]

        provider = Mock()
        provider.translate.side_effect = translate
        for name in ("before", "after"):
            sandbox = shutil.copytree(self.game, self.root / name)
            if name == "after":
                (sandbox / "prompt.md").write_bytes(self.project.replay(proposal)["prompt"])
            candidate = PromptProject(sandbox / "project.yaml")
            result = ProjectRunner(candidate.config, provider=provider).run(mode=BuildMode.PREVIEW, run_id=name)
            text = json.loads(result.build.rendered[0].read_text("utf-8"))[0]["translation"]
            write(self.inputs[name], {"bundle_revision": candidate.manifest["revision"], "candidates": [
                dict(case_id=self.case["id"], text=text, raw_response=responses[-1].text,
                     finish_reason=responses[-1].finish_reason)]})
        self.assertEqual(2, len(prompts))
        self.assertNotEqual(*prompts)
        self.assertTrue(all("---END---" in prompt and source in prompt for prompt in prompts))
        self.assertFalse(self.project.config.tm.database.exists())
        record = self.approve(proposal)
        self.assertEqual(-1, record["delta"]["hard_failures"])
        self.assertFalse(self.project.config.tm.database.exists())
        release = ProjectRunner(self.project.config, provider=provider).run(mode=BuildMode.RELEASE, run_id="approved")
        self.assertEqual(prompts[1], prompts[2])
        manifest = json.loads(release.build.bundle.manifest.read_text("utf-8"))
        self.assertEqual(record["baseline_id"], manifest["prompt_baseline"]["baseline_id"])
        self.assertEqual(original, self.resource.read_bytes())
