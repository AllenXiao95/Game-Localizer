"""Generated regressions for release provenance, publish policy and the Hub client."""

import json
import logging
import os
import unittest
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from localizer.application.local_build import BuildMode
from localizer.config.models import GovernanceError, SecuritySection, TokenizerSection
from localizer.infrastructure.token_counting import HuggingFaceTokenCounter
from localizer.web.collector import DashboardCollector
from tests import test_tokenizer_download_fallback as hub
from tests.test_publish_governance import REMOTE_TYPES, _remote_target
from tests.test_rebuild_from_run import _CountingProvider, _Project


class ReleaseProperties(unittest.TestCase):
    def test_rebuilds_count_only_contributing_executions(self):
        # 8e66a22, 8ed428f, 31cc7aa, c2df6b4. Observe calls independently
        # of the checkpoint. Vary overlap, resource count and lineage depth.
        keys = _Project.KEYS
        for mask in range(1 << len(keys)):
            with self.subTest(mask=mask), TemporaryDirectory() as temp:
                project = _Project(Path(temp))
                for n in range(mask.bit_count() % 3):
                    project.po_path.with_name(f"{n}.mo").write_bytes(project.po_path.read_bytes())
                files = {f.name for f in project.po_path.parent.glob("*.mo")}
                failed = [k for i, k in enumerate(keys) if mask & (1 << i)]
                parent = Mock(wraps=_CountingProvider(fail=failed))
                retry = Mock(wraps=_CountingProvider())
                project.runner(parent).run(mode=BuildMode.PREVIEW, run_id="preview")
                source = "preview"
                if mask % 2:
                    project.runner(retry).rebuild_from_run(source, mode=BuildMode.PREVIEW, run_id="retry")
                    source = "retry"
                final = retry if source == "preview" else Mock(wraps=_CountingProvider())
                release = project.runner(final).rebuild_from_run(source, mode=BuildMode.RELEASE, run_id="release")
                bundle = release.build.bundle
                manifest = json.loads(bundle.manifest.read_text("utf-8"))
                total = manifest["translation_metrics"]
                ids = []
                calls = retry.translate.call_count
                units = len(failed)
                if len(failed) < len(keys):
                    ids.append("preview")
                    calls += parent.translate.call_count
                    units += len(keys)
                if failed:
                    ids.append("retry" if source == "retry" else "release")
                self.assertEqual(calls, total["requests"])
                current = manifest["translation_metrics_current_run"]
                lineage = ["retry", "preview"] if source == "retry" else ["preview"]
                self.assertEqual(lineage, manifest["rebuild"]["lineage"])
                self.assertIn("增量谱系: " + " ← ".join(lineage), bundle.release_body)
                self.assertEqual(ids, [r["run_id"] for r in manifest["translation_evidence_runs"]])
                for summary, count in ((current, final.translate.call_count), (total, calls)):
                    self.assertEqual(files, set(summary.get("completed_files", ())))
                    self.assertEqual(count, summary["requests"])
                    self.assertEqual(10 * count, summary["input_tokens"])
                    self.assertEqual(10 * count, summary["output_tokens"])
                self.assertEqual(len(files), total["translation_files_total"])
                self.assertEqual(units * len(files), total["translation_units_total"])
                for line in (f"涉及翻译资源: {len(files)} 个", f"API 调用: {calls} 次",
                             "翻译执行证据", f"贡献 Provider 运行: {len(ids)} 个",
                             f"Provider 词条执行范围（累计）: {units * len(files)} 条"):
                    self.assertIn(line, bundle.release_body)
                self.assertNotIn("翻译条数:", bundle.release_body)

    def test_rotation_policy_matches_dashboard_for_every_remote(self):
        # 69b5284
        self.assertTrue(SecuritySection().remote_publishing_allowed)
        with TemporaryDirectory() as temp:
            project = _Project(Path(temp))
            config = project.config()
            collector = DashboardCollector(config, project.config_path, project.root)
            for incident, date, audit, target in product(
                (False, True), (None, "2026-01-30"), (None, "", "audit.md"), (None, *REMOTE_TYPES)
            ):
                with self.subTest(incident=incident, date=date, audit=audit, target=target):
                    config.security = policy = SecuritySection(
                        credential_rotation_required=incident,
                        credential_rotation_completed_at=date,
                        rotation_record=audit,
                    )
                    config.publish.targets = [_remote_target(target)] if target else []
                    allowed = not incident or bool(date and audit)
                    expected = ("ready" if allowed else "blocked") if target else "not_configured"
                    self.assertEqual(expected, collector._publish_security()["state"])
                    if target and allowed:
                        policy.assert_remote_publishing_allowed(target)
                    elif target:
                        with self.assertRaises(GovernanceError):
                            policy.assert_remote_publishing_allowed(target)

    @patch.object(logging.getLogger("localizer.infrastructure.token_counting"), "warning")
    def test_only_online_mirror_transport_errors_can_retry_once(self, _warning):
        # e5f8607. Use the endpoint bound at Hub import, not a task's environment.
        runtime = hub.TokenizerDownloadFallbackTests().runtime
        for host, offline, error, revision in product(
            ("HF-MIRROR.COM", "hf-mirror.com.invalid", "huggingface.co"),
            ("0", " YeS "), (OSError, ValueError), ("", "release/v2", "b" * 40),
        ):
            with (
                self.subTest(host=host, offline=offline, error=error, revision=revision),
                runtime(endpoint="https://" + host) as (cache, load, download, constants),
                patch.dict(os.environ, {"HF_HUB_OFFLINE": offline}),
            ):
                config = TokenizerSection(model="vendor/model", revision=f" {revision}\t")
                counter = HuggingFaceTokenCounter(config, cache)
                load.side_effect = [error("primary"), object()]
                download.return_value = str(cache / "snapshot")
                retry = host == "HF-MIRROR.COM" and offline == "0" and error is OSError
                for _ in range(2):
                    if retry:
                        counter.warm_up()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "primary"):
                            counter.warm_up()
                self.assertEqual(1 + int(retry), load.call_count)
                self.assertEqual(int(retry), download.call_count)
                self.assertEqual(revision or None, load.call_args_list[0].kwargs["revision"])
                self.assertEqual("https://" + host, constants.ENDPOINT)
                if retry:
                    args = download.call_args.kwargs
                    self.assertEqual((config.model, revision or None, "https://huggingface.co"),
                                     (args["repo_id"], args["revision"], args["endpoint"]))
                    self.assertTrue(load.call_args.kwargs["local_files_only"])
