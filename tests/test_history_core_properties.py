"""Generative counterparts to the numbered incidents imported in 54f34be."""

import json
import os
import unittest
from dataclasses import replace
from itertools import permutations, product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from localizer.adapters.providers.openai_compatible import (
    PermanentProviderError, ReadTimeoutError, TransientProviderError,
)
from localizer.adapters.publishers.github_release import UrllibGitHubReleaseClient
from localizer.application.local_build import BuildMode, LocalBuildPipeline
from localizer.application.publish import PublishOrchestrator
from localizer.compat.legacy import LegacyAccessPolicy, LegacyPhase, resolve_phase
from localizer.config.models import ProviderSection
from localizer.infrastructure.workspace import validate_run_id
from localizer.rules.loader import RulesLoadError, load_validation_rule
from localizer.rules.placeholder import PlaceholderRule
from localizer.rules.validation import ValidationRule
from tests import test_p0_regressions as p0, test_read_timeout_bisection as batch
from tests.test_rebuild_from_run import _CountingProvider, _Project


class CoreProperties(unittest.TestCase):
    def test_exact_allowlist_is_applied_during_translation(self):
        # H2/H3. No prefix or substring exemption, including across QA retries.
        for term, suffix in product(("КВ-1", "Танк", "П-34"), ("", "0", "x", "ы")):
            with self.subTest(term=term, suffix=suffix), TemporaryDirectory() as temp:
                root = Path(temp)
                rules = root / "rules.yaml"
                rules.write_text(f"schema_version: 1\ncyrillic:\n  exact_allowlist: {term}\n", "utf-8")
                with self.assertRaises(RulesLoadError):
                    load_validation_rule(rules)
                provider = batch._Provider(lambda *_: batch._response([f"型号 ({term}{suffix})"]))
                rule = ValidationRule(cyrillic_exact_allowlist=(term,))
                result = batch._Case().orchestrator(root, provider, validation_rule=rule).run(batch._units(1))
                self.assertEqual(bool(suffix), bool(result.failed))
                if not suffix:
                    self.assertEqual(1, result.requests)

    def test_release_paths_are_immutable_before_provider_work(self):
        # H4 / R16
        with TemporaryDirectory() as temp:
            project = _Project(Path(temp))
            provider = _CountingProvider()
            runner = project.runner(provider)
            for size in (1, 2, 32, 63, 64):
                name = "r" * size
                self.assertEqual(name, validate_run_id(name))
                for invalid in ("." + name, name + "/x", name + "\\x", name + "x" * 64):
                    with self.assertRaises(ValueError):
                        validate_run_id(invalid)
                (project.root / "out" / "release" / name).mkdir(parents=True)
                with self.assertRaises(FileExistsError):
                    runner.run(mode=BuildMode.RELEASE, run_id=name)
                self.assertFalse(provider.requested)

    def test_legacy_tm_save_prefixes_cannot_relax_authority(self):
        # H5 / R13. All prefixes that uniquely resolve to the legacy save option.
        option = "--save-tm"
        for phase, size, value in product(LegacyPhase, range(3, len(option) + 1), ("", "=1", "=0")):
            argv = ["--env", "RU", option[:size] + value]
            policy = LegacyAccessPolicy(phase)
            if phase is LegacyPhase.M1_M2:
                policy.validate_arguments(argv)
            else:
                with self.assertRaises(RuntimeError):
                    resolve_phase(phase, LegacyPhase.M1_M2)
                with self.assertRaises(RuntimeError):
                    policy.validate_arguments(argv)

    def test_provider_rejects_key_shapes_and_missing_token_errors_do_not_echo_input(self):
        # H6/H7. Uppercasing makes several examples otherwise valid variable names.
        with patch.dict(os.environ, {}, clear=True):
            for sample, transform in product(p0.H6CredentialEnvValidation.REAL_KEY_SHAPES,
                                             (str.lower, str.upper, str.swapcase)):
                value = transform(sample)
                with self.assertRaises(ValueError):
                    ProviderSection(base_url="https://example.invalid", api_key_env=value, model="m")
                with self.assertRaises(ValueError) as caught:
                    UrllibGitHubReleaseClient(token_env=value)
                self.assertNotIn(value, str(caught.exception))

    def test_retries_only_split_size_sensitive_failures(self):
        # H11/H12 / R02
        for n, budget in product((1, 3, 8, 13), range(3)):
            def run(script):
                provider = batch._Provider(script)
                with TemporaryDirectory() as temp:
                    worker = batch._Case().orchestrator(Path(temp), provider, max_transient_retries=budget)
                    result = worker.run(batch._units(n))
                self.assertEqual(len(provider.calls), result.requests)
                return provider.calls, result

            with self.subTest(n=n, budget=budget):
                self.assertEqual([n], run(lambda *_: PermanentProviderError("HTTP 401"))[0])
                self.assertEqual([n] * (1 + budget), run(lambda *_: TransientProviderError("429"))[0])
                for error in (ReadTimeoutError("timeout"), PermanentProviderError("context_length_exceeded")):
                    def limited(_, units):
                        return error if len(units) > 2 else batch._response(["译文"] * len(units))

                    calls, result = run(limited)
                    self.assertFalse(result.failed)
                    self.assertEqual(n, sum(size for size in calls if size <= 2))
                    self.assertLessEqual(len(calls), (2 * n - 1) * (1 + budget))

    def test_publish_failures_are_isolated_in_every_target_order(self):
        # H13 / F24. No credentials or remote calls.
        case = p0.H13MultiTargetPublishIsolatesFailures()
        errors = {"local": None, "github_release": TimeoutError(), "cloudflare_r2": NameError()}
        with TemporaryDirectory() as temp:
            bundle = case._bundle(Path(temp))
            before = bundle.artifact.read_bytes()
            def factory(target):
                return Mock(publish=Mock(side_effect=errors[target.type]))

            for order in permutations(errors):
                results = PublishOrchestrator(factory).publish(bundle, case._section(*order))
                self.assertEqual(order, tuple(row.target for row in results))
                for row in results:
                    self.assertEqual(row.target == "local", row.succeeded)
                    self.assertEqual(row.target == "github_release", row.retryable)
                self.assertEqual(before, bundle.artifact.read_bytes())

    def test_variant_tokens_are_flagged_even_after_restoring_original_tokens(self):
        # H15
        unit = replace(batch._units(1)[0], source_text="Осталось %(count)d дней")
        pipeline = LocalBuildPipeline()
        rule = PlaceholderRule()
        for pair, separator, case in product(("【】", "〔〕", "（）", "()"), ("_", " ", "-"), (str.upper, str.lower)):
            masked = rule.mask("剩余 %(count)d 天", namespace=pair + separator)
            token = case(masked.tokens[0][1:-1]).replace("_", separator)
            text = rule.restore(masked.masked_text + pair[0] + token + pair[1], masked)
            inspection = pipeline.inspect_unit(unit, text, "legacy_coordinate_exact")
            self.assertIn("placeholder_variant_residue", [record.code for record in inspection.records])

    def test_checkpoint_catches_up_after_short_write_failures(self):
        # R01 / R05 / R06. Every recoverable prefix of interrupted writes.
        from localizer.application import batch_orchestrator as module
        from localizer.infrastructure.atomic_io import AtomicIO
        from tests.test_checkpoint_durability import _ExplodingIO

        for n in range(1, module.JsonCheckpoint._MAX_CONSECUTIVE_FLUSH_FAILURES):
            with self.subTest(failures=n), TemporaryDirectory() as temp:
                path = Path(temp) / "进度.json"
                checkpoint = module.JsonCheckpoint(path, min_flush_interval=0)
                ids = [f"u{i}" for i in range(n)]
                with _ExplodingIO(module, failures=n) as io:
                    for identity in ids:
                        checkpoint.record_result(module.UnitResult(identity, "译文", "succeeded"))
                    self.assertEqual(0, io.remaining)
                for state in ("planned", "submitted", "received", "succeeded"):
                    checkpoint.record_batch(ids, state, batch_id="batch")
                checkpoint.finalize()
                restored = module.JsonCheckpoint(path)
                self.assertEqual(set(ids), set(restored.units))
                self.assertTrue(all(restored.succeeded(identity) == "译文" for identity in ids))
                self.assertEqual([ids], [b["identities"] for b in restored.batches if "identities" in b])
                self.assertEqual({n}, {b["size"] for b in restored.batches})
                self.assertEqual(path.read_bytes()[-n:], AtomicIO.read_bytes(path, tail_bytes=n))

    def test_accepted_debt_never_excuses_changed_details_or_new_work(self):
        # R07 / R25
        from localizer.application.quality_gate import (
            CARRIED_PROVENANCES, LegacyDebtBaseline, QARecord, QualityGate, QualityGateError,
        )

        known = QARecord("glossary_violation", "error", "", "a", details={"term": "A", "n": 1})
        for origin, term, path in product((*CARRIED_PROVENANCES, "machine"), ("A", "B"), (None, Path("qa"))):
            record = replace(known, provenance=origin, details={"n": 1, "term": term})
            gate = QualityGate(LegacyDebtBaseline([known.debt_key], path=path))
            if term == "A" and origin != "machine":
                self.assertTrue(gate.require_release([record]).passed)
            else:
                with self.assertRaises(QualityGateError) as caught:
                    gate.require_release([record])
                self.assertEqual(path is None and origin != "machine",
                                 "quality_gate.legacy_debt_baseline" in str(caught.exception))

    def test_rollback_export_omits_only_quarantined_glossary_violations(self):
        # R08 / R09 / R17. Check the exported data, independently of the index.
        from localizer.adapters.storage.glossary import GlossaryTerm
        from localizer.adapters.storage.sqlite_tm import SQLiteTranslationMemory
        from localizer.migrations.legacy_tm import LegacyTMExporter, LegacyTMSynchronizer

        for n in (1, 7, 8, 17):
            terms = [GlossaryTerm(f"Слово{i}", f"词{i}", status="reviewed",
                                  exclude_scope=("rank*.mo",)) for i in range(n)]
            keys = {str(i): {"ru": term.source, "zh": "其他"} for i, term in enumerate(terms)}
            with self.subTest(size=n), TemporaryDirectory() as temp:
                src, out = Path(temp) / "in.json", Path(temp) / "out.json"
                src.write_text(json.dumps({"a.mo": keys, "rank1.mo": keys}), "utf-8")
                with SQLiteTranslationMemory(Path(temp) / "tm.db") as tm:
                    sync = LegacyTMSynchronizer(tm, project_id="p", source_locale="ru-RU",
                                                target_locale="zh-Hans", glossary_terms=terms)
                    sync.sync(src)
                    exporter = LegacyTMExporter(tm, project_id="p")
                    exporter.export(out)
                    self.assertEqual({"rank1.mo": keys}, json.loads(out.read_text("utf-8")))
                    with self.assertRaises(FileExistsError):
                        exporter.export(src)
                    exporter.export(out, include_quarantined=True, overwrite=True)
                    self.assertEqual(json.loads(src.read_text("utf-8")), json.loads(out.read_text("utf-8")))

    def test_paratranz_requires_known_stage_and_versioned_resolutions(self):
        # R04 / R11
        from localizer.application.paratranz_sync import load_resolutions
        from localizer.config.models import WorkflowSection

        for stage in range(-2, 12):
            fields = dict(mode="paratranz", project_id=5, token_env="TEAM_TOKEN",
                          minimum_release_stage=stage, sync={"delete_policy": "report_only"})
            if stage in {0, 1, 2, 3, 5, 9}:
                self.assertTrue(WorkflowSection(**fields).sync.dry_run_by_default)
            else:
                with self.assertRaises(ValueError):
                    WorkflowSection(**fields)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "decisions.yml"
            for version, choice in product(range(-1, 4), ("local", "remote", "other")):
                path.write_text(f"schema_version: {version}\nresolutions:\n  key: {choice}", "utf-8")
                if version == 1 and choice != "other":
                    self.assertEqual({"key": choice}, load_resolutions(path))
                else:
                    with self.assertRaises(ValueError):
                        load_resolutions(path)

    def test_configured_filters_partition_provider_work(self):
        # R12. Vary the set of skipped keys through the production loader.
        from tests.test_filter_and_normalization_rules import RulesReachProductionTests

        for mask in range(1 << len(_Project.KEYS)):
            skip = [k for i, k in enumerate(_Project.KEYS) if mask & (1 << i)]
            rules = [{"id": k, "reason": "out of scope", "key_pattern": k} for k in skip]
            with self.subTest(mask=mask), TemporaryDirectory() as temp:
                project = RulesReachProductionTests()._project(Path(temp), {"filter_rules": rules})
                provider = _CountingProvider()
                runner = project.runner(provider)
                plan = runner.plan()
                self.assertEqual(set(skip), set(plan.filtered.values()))
                self.assertEqual(set(project.KEYS) - set(skip), {u.logical_key for u in plan.pending})
                runner.run(mode=BuildMode.PREVIEW, run_id="filtered")
                self.assertCountEqual([u.stable_identity for u in plan.pending], provider.requested)

    def test_queue_is_a_stable_permutation_scored_only_by_pending_work(self):
        # a024e40
        from localizer.application.project_runner import ProjectRunner
        from tests.test_resource_queue_scheduling import ResourceQueueSchedulingTests

        groups = ResourceQueueSchedulingTests._groups((("b", (2, 5)), ("c", (4, 3)), ("a", (10,))))
        for order, mask in product(permutations(groups), range(32)):
            units = [u for _, group in order for u in group]
            done = {u.stable_identity: "译" for i, u in enumerate(units) if mask & (1 << i)}
            checkpoint = Mock(succeeded=done.get)
            actual = ProjectRunner._ordered_resource_queue(order, checkpoint=checkpoint, token_counter=len)
            expected = sorted(
                (-sum(len(u.source_text) for u in group if u.stable_identity not in done),
                 group[0].relative_path, i, group) for i, (_, group) in enumerate(order)
            )
            self.assertEqual(expected, [(-r.estimated_work, r.relative_path, r.original_index, r.group)
                                        for r in actual])
