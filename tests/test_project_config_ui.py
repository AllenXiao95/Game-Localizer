"""Local project settings share one document and preserve the TM across variants."""
from __future__ import annotations

import codecs
import fnmatch
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from localizer.adapters.providers.openai_compatible import OpenAICompatibleProvider
from localizer.application.project_init import initialize_project
from localizer.application.tm_onboarding import TMOnboarding
from localizer.config import load_project_config
from localizer.config.editor import ProjectDocument
from localizer.infrastructure.atomic_io import AtomicIO
from localizer.ports.provider import ProviderResponse
from localizer.web import DashboardServer
from localizer.web.server import build_collector


class ProjectConfigurationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "harbor" / "project.yaml"
        self.source = self.root / "live"
        for name in ("live", "test", "update"):
            folder = self.root / name
            folder.mkdir()
            (folder / "menu.json").write_text(json.dumps([
                {"key": "start", "original": "Start", "translation": "开始"},
                {"key": "exit", "original": "Exit", "translation": "退出"},
            ]), encoding="utf-8")
        initialize_project(self.path.parent, project_id="harbor", source=self.source,
                           adapters=["paratranz_json"], source_locale="en-US", target_locale="zh-Hans")
        original = self.path.read_text(encoding="utf-8")
        original = original.replace("name: harbor", "name: harbor  # retain this")
        original += "\n# project-specific options\nreview: {reviewer: 'test-owner'}\n"
        self.path.write_bytes(codecs.BOM_UTF8 + original.replace("\n", "\r\n").encode())

    def start(self, *, enabled=True, multi=False):
        if multi:
            data = yaml.safe_load(self.path.read_bytes())
            del data["paths"]["source"]
            data["paths"].update(sources={"live": "../live", "test": "../test"}, default_variant="live")
            data["build"]["variant_overrides"] = {"test": {"variant": "staging"}}
            self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        collector = build_collector(self.path, self.root)
        server = DashboardServer(collector, port=0, enable_tasks=enabled).start_background()
        self.addCleanup(server.stop)
        self.server = server
        return server

    def call(self, action="", body=None, status=200, *, headers=None, server=None):
        client = HTTPConnection(*(server or self.server).address, timeout=12)
        try:
            client.request("POST" if body is not None else "GET", "/api/config" + action,
                           json.dumps(body).encode() if body is not None else None,
                           headers={"Content-Type": "application/json", "X-Localizer-Action": "1",
                                    **(headers or {})})
            response = client.getresponse()
            result = json.loads(response.read())
            self.assertEqual(status, response.status, result)
            return result
        finally:
            client.close()

    def save(self, changes, *, variant=""):
        loaded = self.call("?variant=" + variant)
        payload = dict(revision=loaded["revision"], changes=changes, variant=variant)
        preview = self.call("/validate", payload)
        return self.call("/save", dict(payload, preview_id=preview["preview_id"]))

    def test_review_threshold_is_strict_and_can_be_saved_at_both_extremes(self):
        self.start()
        current = self.call()
        key = "tm.review_threshold"
        self.assertEqual(80, current["fields"][key])
        for invalid in (-1, 101, True, 0.5, "80", None):
            self.call("/validate", dict(revision=current["revision"], changes={key: invalid}), 400)
        for cutoff in (0, 100):
            saved = self.save({key: cutoff})
            self.assertEqual(cutoff, self.call()["fields"][key])
            self.assertEqual(cutoff, saved["plan"]["reuse_analysis"]["review"]["threshold"])

    def test_preview_and_save_preserve_source_tm_yaml_and_credentials(self):
        server = self.start()
        before = self.path.read_bytes()
        tm = server.collector.config.tm.database
        resource = (self.source / "menu.json").read_bytes()
        with patch.dict(os.environ, {"HARBOR_KEY": "never-echo-this"}):
            values = self.call()
            self.assertTrue(values["needs_setup"])
            body = dict(revision=values["revision"], changes={
                "project.name": "港湾 #1", "project.game_version": "2.1.0",
                "provider.base_url": "https://translate.example/v1", "provider.model": "harbor-v2",
                "provider.api_key_env": "HARBOR_KEY", "provider.concurrency": 2,
                "provider.temperature": 0.4, "provider.context_window": 8192,
                "provider.max_output_tokens": 2048, "provider.timeout_seconds": 64,
                "tm.global_exact_match": "disabled", "build.compression": "stored",
                "build.archive_root": "lang/zh",
            })
            with patch("localizer.adapters.providers.openai_compatible.OpenAICompatibleProvider.translate",
                       side_effect=AssertionError("must not contact provider")):
                preview = self.call("/validate", body)
                self.assertEqual({"total": 2, "pending": 0, "embedded": 2, "filtered": 0, "tm_hits": 0},
                                 preview["plan"])
                self.assertEqual(before, self.path.read_bytes())
                self.assertFalse(tm.parent.exists())
                self.call("/save", body, 409)
                reply = self.call("/save", dict(body, preview_id=preview["preview_id"]))
            self.assertNotIn("never-echo-this", json.dumps([values, preview, reply]))
            self.assertEqual(before, Path(reply["backup"]).read_bytes())
            self.assertNotEqual(values["revision"], reply["revision"])
            self.assertEqual(self.call()["revision"], reply["revision"])
            saved = self.path.read_bytes()
            self.assertTrue(saved.startswith(codecs.BOM_UTF8))
            self.assertIn('name: "港湾 #1"  # retain this\r\n'.encode(), saved)
            self.assertIn(b"review: {reviewer: 'test-owner'}\r\n", saved)
            self.assertNotIn(b"\n", saved.replace(b"\r\n", b""))
            self.assertNotIn(b"never-echo-this", saved)
            self.assertFalse(tm.exists())
            self.assertEqual(resource, (self.source / "menu.json").read_bytes())
            self.assertFalse(reply["needs_setup"])
            self.assertEqual("harbor-v2", server.collector.overview()["provider"]["model"])
            self.assertEqual("港湾 #1", server.review.config.project.name)
            self.assertEqual(load_project_config(self.path), server.tasks.config)
            self.assertEqual("disabled", server.tasks.config.tm.global_exact_match)
            self.assertEqual("stored", server.tasks.config.build.compression)
            self.assertEqual("lang/zh", server.tasks.config.build.archive_root)

    def test_variant_plan_busy_reload_and_no_tm_overwrite(self):
        server = self.start(multi=True)
        service = TMOnboarding(server.task_services["live"].config)
        receipt = service.apply(fingerprint=service.preview().summary["fingerprint"], accepted_by="qa")
        self.assertEqual(2, receipt["written"])
        tm = service.config.tm.database
        original = tm.read_bytes()
        old = self.call("?variant=test")
        self.assertEqual("../test", old["fields"]["paths.source"])
        payload = dict(revision=old["revision"], variant="test",
                       changes={"paths.source": "../update", "project.game_version": "2.0.0"})
        preview = self.call("/validate", payload)
        self.assertEqual(2, preview["plan"]["tm_hits"])
        self.call("/validate", dict(payload, variant="live"), 409)
        request = dict(payload, preview_id=preview["preview_id"])
        with patch.object(server.task_services["live"], "_local_busy", return_value=True):
            self.call("/save", request, 409)
        for task in server.task_services.values():
            task._preflights["old"] = {"before": True}
        self.call("/save", request)
        self.assertEqual({}, server.task_services["live"]._preflights)
        self.assertEqual({}, server.task_services["test"]._preflights)
        self.assertEqual("staging", server.task_services["test"].config.build.variant)
        self.assertEqual("2.0.0", server.collector.config.project.game_version)
        # Windows TEMP may point to an 8.3 alias. The loader returns resolved paths.
        self.assertEqual(self.source.resolve(), server.task_services["live"].config.paths.source)
        self.assertEqual((self.root / "update").resolve(), server.task_services["test"].config.paths.source)
        self.assertEqual({"live": "../live", "test": "../update"}, yaml.safe_load(self.path.read_bytes())["paths"]["sources"])
        self.assertEqual(original, tm.read_bytes())
        self.assertEqual(2, server.task_services["test"].preview_onboarding({"variant": "test"})["plan"]["tm_hits"])

    def test_reviewed_examples_are_opt_in_and_never_resolve_a_pending_entry(self):
        resource = self.source / "menu.json"
        resource.write_text(json.dumps([
            {"key": "repair", "original": "Repair your vehicle", "translation": "修理你的战车"},
            {"key": "customize", "original": "Customize your vehicle", "context": "Garage", "translation": ""},
        ]), encoding="utf-8")
        service = self.start().tasks
        initial = service.preview_onboarding({})
        service.apply_onboarding({"fingerprint": initial["fingerprint"], "accepted_by": "qa"})
        values = self.call()
        self.assertEqual("disabled", values["fields"]["prompt.tm_references"])
        for key, value in (("tm_references", "all"), ("reference_limit", 9), ("reference_tokens", 0),
                           ("reference_tokens", True), ("reference_tokens", 2049)):
            self.call("/validate", dict(revision=values["revision"], changes={"prompt." + key: value}), 400)
        saved = self.save({"provider.base_url": "https://translate.example/v1", "provider.model": "test",
                           "prompt.tm_references": "reviewed", "prompt.reference_limit": 2,
                           "prompt.reference_tokens": 256})
        self.assertEqual((1, 1), (saved["plan"]["tm_hits"], saved["plan"]["pending"]))
        self.assertNotIn("修理你的战车", json.dumps(saved, ensure_ascii=False))
        settings = load_project_config(self.path).prompt
        self.assertEqual(("reviewed", 2, 256), (settings.tm_references, settings.reference_limit,
                                              settings.reference_tokens))
        with patch.object(OpenAICompatibleProvider, "translate", autospec=True,
                          return_value=ProviderResponse("[1] 自定义你的战车\n---END---")) as translate:
            request = dict(version="1.0.0", mode="preview", source_path=str(self.source))
            preflight = service.preflight(request)
            translate.assert_not_called()
            job = service.submit(dict(request, preflight_id=preflight["preflight_id"], run_id="examples"))
            service._executor.submit(lambda: None).result(timeout=20)
            final = service.task(job["task_id"])
            self.assertEqual("completed", final["status"], final["error"])
            translate.assert_called_once()
            _, prompt, units = translate.call_args.args
            self.assertIn("Garage", prompt)
            self.assertIn("修理你的战车", prompt)
            self.assertEqual(["customize"], [unit.logical_key for unit in units])

    def test_next_queued_preview_uses_saved_provider_for_only_the_gap(self):
        resource = self.source / "menu.json"
        data = json.loads(resource.read_bytes())
        data[1]["translation"] = ""
        resource.write_text(json.dumps(data), encoding="utf-8")
        server = self.start()
        service = server.tasks
        initial = service.preview_onboarding({})
        service.apply_onboarding({"fingerprint": initial["fingerprint"], "accepted_by": "qa"})
        with patch.object(OpenAICompatibleProvider, "translate", autospec=True,
                          return_value=ProviderResponse("[1] 退出\n---END---")) as translate:
            saved = self.save({"provider.base_url": "https://translate.example/v1",
                               "provider.model": "harbor-v3", "provider.api_key_env": "HARBOR_TEST_KEY"})
            self.assertEqual((1, 1), (saved["plan"]["tm_hits"], saved["plan"]["pending"]))
            request = dict(version="1.0.0", mode="preview", source_path=str(self.source))
            checked = service.preflight(request)
            translate.assert_not_called()
            job = service.submit(dict(request, preflight_id=checked["preflight_id"], run_id="after-save"))
            # The same single-worker queue runs this barrier after the job.
            service._executor.submit(lambda: None).result(timeout=20)
            final = service.task(job["task_id"])
            self.assertEqual("completed", final["status"], final["error"])
            self.assertEqual(1, final["result"]["tm_hits"])
            translate.assert_called_once()
            provider, _, units = translate.call_args.args
            self.assertEqual("harbor-v3", provider.settings.model)
            self.assertEqual("HARBOR_TEST_KEY", provider.settings.api_key_env)
            self.assertEqual(["exit"], [unit.logical_key for unit in units])
        self.assertEqual(1, server.collector.overview()["tm"]["formal"])

    def test_existing_credential_bearing_url_is_hidden_in_config_and_overview(self):
        raw = yaml.safe_load(self.path.read_bytes())
        raw["provider"]["base_url"] = "https://user:never-echo-this@example.org/v1?key=never-echo-this"
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        server = self.start()
        self.assertEqual("", self.call()["fields"]["provider.base_url"])
        self.assertEqual("", server.collector.overview()["provider"]["base_url"])

    def test_tokenizer_check_is_offline_revision_specific_and_exercises_encoding(self):
        config = self.start().tasks.config
        cache = config.cache.tokenizers
        original = self.path.read_bytes()
        self.assertEqual({"status": "builtin"}, self.call("/tokenizer"))
        self.assertEqual({"status": "missing"}, self.call("/tokenizer?model=vendor/local"))
        self.assertFalse(cache.exists())
        root = cache / "models--vendor--local"
        snapshot = root / "snapshots" / "a1b2"
        snapshot.mkdir(parents=True)
        (root / "refs").mkdir()
        (root / "refs" / "main").write_text("a1b2", encoding="utf-8")
        (snapshot / "tokenizer_config.json").write_text("{}", encoding="utf-8")
        self.assertEqual(["vendor/local"], self.call()["cached_tokenizers"])
        self.assertEqual("missing", self.call("/tokenizer?model=vendor/local")["status"])
        (snapshot / "tokenizer.json").write_text("{}", encoding="utf-8")
        auto = Mock()
        auto.from_pretrained.return_value.encode.return_value = [1, 2]
        with patch.dict(sys.modules, {"transformers": types.SimpleNamespace(AutoTokenizer=auto)}):
            self.assertEqual("missing", self.call("/tokenizer?model=vendor/local&revision=wrong")["status"])
            auto.from_pretrained.assert_not_called()
            checked = self.call("/tokenizer?model=vendor/local")
            self.assertEqual({"status": "ready", "source": str(snapshot.resolve())}, checked)
            auto.from_pretrained.assert_called_once_with(str(snapshot.resolve()), local_files_only=True)
            auto.from_pretrained.return_value.encode.assert_called_once()
            auto.from_pretrained.return_value.encode.side_effect = RuntimeError("private detail")
            self.assertEqual({"status": "invalid"}, self.call("/tokenizer?model=vendor/local"))
            self.assertEqual("missing", self.call("/tokenizer?model=vendor/different")["status"])
        self.assertEqual(original, self.path.read_bytes())
        self.assertFalse(config.tm.database.exists())

    def test_tokenizer_selection_is_independent_of_api_model_and_reversible(self):
        service = self.start().tasks
        self.save({"provider.tokenizer.model": "vendor/local", "provider.tokenizer.revision": "old",
                   "provider.tokenizer.local_files_only": True})
        self.assertEqual("old", service.config.provider.tokenizer.revision)
        self.assertEqual("missing", self.call("/tokenizer")["status"])
        self.save({"provider.base_url": "https://translate.example/v1", "provider.model": "other-api"})
        self.assertEqual("vendor/local", service.config.provider.tokenizer.model)
        self.assertTrue(service.config.provider.tokenizer.local_files_only)
        revision = self.call()["revision"]
        for changes in ({"provider.tokenizer.model": "vendor/next"},
                        {"provider.tokenizer.revision": "../x"},
                        {"provider.tokenizer.model": "../bad", "provider.tokenizer.revision": None},
                        {"provider.tokenizer.local_files_only": "true"}):
            self.call("/validate", dict(revision=revision, changes=changes), 400)
        self.call("/tokenizer?model=../bad", status=400)
        self.call("/tokenizer?model=vendor/local&revision=../x", status=400)
        self.save({"provider.tokenizer.model": "vendor/next", "provider.tokenizer.revision": None})
        self.assertIsNone(service.config.provider.tokenizer.revision)
        self.save({"provider.tokenizer.model": None, "provider.tokenizer.local_files_only": False})
        self.assertEqual({"status": "builtin"}, self.call("/tokenizer"))
        self.assertEqual("other-api", service.config.provider.model)
        self.assertIsNone(load_project_config(self.path).provider.tokenizer)

    @contextmanager
    def hub(self, endpoint="https://hub.example"):
        constants = types.SimpleNamespace(ENDPOINT=endpoint, HF_HUB_OFFLINE=False)
        hub = types.SimpleNamespace(constants=constants, snapshot_download=Mock())
        tokenizer = Mock()
        tokenizer.from_pretrained.return_value.encode.return_value = [1, 2]
        with patch.dict(os.environ, {"HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0"}), patch.dict(
            sys.modules, {"huggingface_hub": hub, "transformers": types.SimpleNamespace(AutoTokenizer=tokenizer)}
        ):
            yield hub, tokenizer

    def test_download_uses_selected_revision_and_rechecks_the_real_cache_without_saving(self):
        config = self.start(multi=True).task_services["test"].config
        before = self.path.read_bytes()
        endpoint = "/tokenizer/download"
        selection = {"model": "studio/lexicon", "tokenizer_revision": "v2", "variant": "test",
                     "revision": self.call("?variant=test")["revision"]}
        cache = config.cache.tokenizers
        repo = cache / "models--studio--lexicon"
        snapshot = repo / "snapshots" / "ab12"
        with self.hub() as (hub, tokenizer):
            def fetch(**kwargs):
                self.assertEqual("studio/lexicon", kwargs["repo_id"])
                self.assertEqual("v2", kwargs["revision"])
                self.assertEqual(cache, Path(kwargs["cache_dir"]))
                self.assertEqual(hub.constants.ENDPOINT, kwargs["endpoint"])
                patterns = kwargs["allow_patterns"]
                for name in ("tokenizer.json", "tokenizer_config.json", "merges.txt", "vocab.json"):
                    self.assertTrue(any(fnmatch.fnmatch(name, p) for p in patterns))
                for name in ("model.safetensors", "tokenizer.safetensors", "tokenizer.py", "pytorch_model.bin"):
                    self.assertFalse(any(fnmatch.fnmatch(name, p) for p in patterns))
                # A duplicate click during the transfer must not queue a second download.
                self.call(endpoint, selection, 409)
                snapshot.mkdir(parents=True)
                (repo / "refs").mkdir()
                (repo / "refs/v2").write_text("ab12", encoding="ascii")
                for name in ("tokenizer_config.json", "tokenizer.json"):
                    (snapshot / name).write_text("{}", encoding="utf-8")
                return str(snapshot)

            hub.snapshot_download.side_effect = fetch
            self.call(endpoint, dict(selection, variant="live"), 409)
            hub.snapshot_download.assert_not_called()
            response = self.call(endpoint, selection)
            self.assertTrue(response["downloaded"])
            self.assertEqual("ready", response["status"])
            self.assertEqual(["studio/lexicon"], response["cached_tokenizers"])
            self.assertEqual(str(snapshot.resolve()), response["source"])
            tokenizer.from_pretrained.assert_called_once_with(str(snapshot.resolve()), local_files_only=True)
            tokenizer.from_pretrained.return_value.encode.assert_called_once()
            self.assertFalse(self.call(endpoint, selection)["downloaded"])
            hub.snapshot_download.assert_called_once()
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(config.tm.database.exists())
        self.assertIsNone(config.provider.tokenizer)

    def test_download_offline_guards_and_untrusted_targets_never_reach_the_hub(self):
        self.start(enabled=False)
        self.call("/tokenizer/download", {}, 405)
        self.start()
        with self.hub() as (hub, _):
            endpoint = "/tokenizer/download"
            request = dict(model="studio/lexicon", revision=self.call()["revision"])
            self.call(endpoint, request, 403, headers={"Origin": "https://other.example"})
            self.call(endpoint, request, 403, headers={"X-Localizer-Action": ""})
            for bad in ({"model": None}, {"model": str(self.source)}, {"model": "../wrong"},
                        {"model": "https://other.example"}, {"tokenizer_revision": "../bad"},
                        {"tokenizer_revision": []}, {"endpoint": "https://other.example"},
                        {"cache_dir": str(self.source)}, {"local_files_only": False}):
                self.call(endpoint, {**request, **bad}, 400)
            for variable in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
                with patch.dict(os.environ, {variable: "1"}):
                    self.assertTrue(self.call()["tokenizer_download_offline"])
                    self.call(endpoint, request, 400)
            hub.constants.HF_HUB_OFFLINE = True
            self.call(endpoint, request, 400)
            hub.constants.HF_HUB_OFFLINE = False
            saved = self.save({"provider.tokenizer.model": "studio/lexicon",
                               "provider.tokenizer.local_files_only": True})
            self.call(endpoint, request, 409)
            self.call(endpoint, dict(request, revision=saved["revision"]), 400)
            hub.snapshot_download.assert_not_called()

    def test_download_failure_is_redacted_and_incomplete_or_invalid_cache_is_not_ready(self):
        config = self.start().tasks.config
        request = dict(model="studio/lexicon", revision=self.call()["revision"])
        endpoint = "/tokenizer/download"
        with self.hub() as (hub, tokenizer):
            hub.snapshot_download.side_effect = OSError("never-echo-this")
            error = self.call(endpoint, request, 400)
            self.assertNotIn("never-echo-this", json.dumps(error))
            hub.snapshot_download.assert_called_once()
            snapshot = config.cache.tokenizers / "models--studio--lexicon/snapshots/main"
            snapshot.mkdir(parents=True)
            hub.snapshot_download.side_effect = None
            hub.snapshot_download.return_value = str(snapshot)
            (snapshot / "tokenizer_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual("missing", self.call(endpoint, request)["status"])
            tokenizer.from_pretrained.assert_not_called()
            def complete(**kwargs):
                (snapshot / "tokenizer.json").write_text("{}", encoding="utf-8")
                return str(snapshot)
            hub.snapshot_download.side_effect = complete
            tokenizer.from_pretrained.return_value.encode.side_effect = RuntimeError("never-echo-this")
            result = self.call(endpoint, request)
            self.assertEqual("invalid", result["status"])
            self.assertNotIn("never-echo-this", json.dumps(result))

    def test_download_mirror_fallback_keeps_the_same_repository_and_revision(self):
        self.start()
        request = dict(model="studio/lexicon", tokenizer_revision="v1", revision=self.call()["revision"])
        with self.hub("https://hf-mirror.com") as (hub, _):
            hub.snapshot_download.side_effect = [OSError("mirror"), str(self.source)]
            self.assertEqual("missing", self.call("/tokenizer/download", request)["status"])
            first, second = [call.kwargs for call in hub.snapshot_download.call_args_list]
            self.assertEqual("https://hf-mirror.com", first["endpoint"])
            self.assertEqual({**first, "endpoint": "https://huggingface.co"}, second)

    def test_configured_local_tokenizer_directory_is_used_without_creating_cache(self):
        raw = yaml.safe_load(self.path.read_bytes())
        local = self.root / "local-tokenizer"
        local.mkdir()
        raw["provider"]["tokenizer"] = {"model": str(local), "local_files_only": False}
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        config = self.start().tasks.config
        auto = Mock()
        auto.from_pretrained.return_value.encode.return_value = [17]
        with patch.dict(sys.modules, {"transformers": types.SimpleNamespace(AutoTokenizer=auto)}):
            self.assertEqual("ready", self.call("/tokenizer")["status"])
            auto.from_pretrained.assert_called_once_with(str(local.resolve()), local_files_only=True)
        self.assertFalse(config.cache.tokenizers.exists())
        self.save({"provider.tokenizer.model": None})
        self.assertIsNone(load_project_config(self.path).provider.tokenizer)

    def test_validation_rejects_sensitive_invalid_and_unknown_values(self):
        server = self.start()
        before = self.path.read_bytes()
        revision = self.call()["revision"]
        for changes in ({"project.id": "other"}, {"languages.source": "ru"}, {"provider.api_key": "bad"},
                        {"tm.database": "elsewhere"}, {"tm.commit_policy": "always"}, {"paths.output": "."},
                        {"environment.auto_discover": True}, {"publish.targets": []}, {"provider.model": []},
                        {"provider.base_url": "https://u:never-echo-this@example.test"},
                        {"provider.base_url": "https://example.test/x?key=never-echo-this"},
                        {"provider.api_key_env": "sk-never-echo-this"}, {"provider.concurrency": True},
                        {"provider.max_output_tokens": 32000}, {"provider.timeout_seconds": -1},
                        {"build.password_env": "TEST_KEY"}, {"build.encryption": "aes256"},
                        {"build.archive_root": "../a"}, {"project.game_version": "v2.1"},
                        {"paths.source": "../missing"}, {"paths.source": ".."},
                        {"tm.global_exact_match": "all"}, {"provider.temperature": 4}, {}):
            with self.subTest(changes=list(changes)):
                error = self.call("/validate", dict(revision=revision, changes=changes), 400)
                self.assertNotIn("never-echo-this", json.dumps(error))
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(server.tasks.config.tm.database.parent.exists())

    def test_resource_root_cannot_overlap_a_sibling_workspace_or_output(self):
        server = self.start(multi=True)
        revision = self.call("?variant=test")["revision"]
        paths = server.task_services["live"].config.paths
        for folder in (paths.workspace, paths.output):
            nested = folder / "resources"
            nested.mkdir(parents=True)
            (nested / "menu.json").write_bytes((self.source / "menu.json").read_bytes())
            body = dict(variant="test", revision=revision, changes={"paths.source": str(nested)})
            self.call("/validate", body, 400)

    def test_new_keys_preserve_the_comments_on_existing_fields(self):
        text = self.path.read_text(encoding="utf-8-sig")
        text = text.replace("provider:\n", "provider:\n  # current provider\n")
        text = text.replace("review: {reviewer: 'test-owner'}", "review: {reviewer: 'test-owner'} # last")
        self.path.write_text(text.rstrip(), encoding="utf-8")
        doc = ProjectDocument(self.path.resolve(), "")
        _, _, saved = doc.prepare({"provider.temperature": 0.13, "tm.global_exact_match": "disabled"})
        self.assertIn("provider:\n  # current provider\n" + text.split("# current provider\n")[1].splitlines()[0],
                      saved.decode().replace("\r\n", "\n"))
        self.assertIn(b"review: {reviewer: 'test-owner'} # last", saved)

    def test_readonly_host_origin_and_action_guards(self):
        self.start(enabled=False)
        self.call(status=403)
        self.call("/tokenizer", status=403)
        self.call("/validate", {}, 405)
        self.call("/save", {}, 405)
        self.start()
        self.call(headers={"Host": "foreign.example"}, status=403)
        self.call("/validate", {}, 403, headers={"Origin": "https://other.example"})
        self.call("/save", {}, 403, headers={"X-Localizer-Action": ""})

    def test_stale_preview_between_windows_and_external_change(self):
        first = self.start()
        second = self.start()
        data = dict(revision=self.call()["revision"], changes={"project.name": "New"})
        preview = self.call("/validate", data)
        request = dict(data, preview_id=preview["preview_id"])
        self.call("/save", dict(request, changes={"project.name": "Other"}), 409)
        self.call("/save", request, server=first)
        saved = self.path.read_bytes()
        self.call("/save", request, 409, server=second)
        self.assertEqual(saved, self.path.read_bytes())
        active = self.call(server=first)
        self.path.write_bytes(saved + b"# external edit\n")
        self.call("/validate", dict(data, revision=active["revision"]), 409, server=first)
        self.assertEqual(saved + b"# external edit\n", self.path.read_bytes())

    def test_backup_failure_cannot_change_memory_or_disk(self):
        self.start()
        before = self.path.read_bytes()
        data = dict(revision=self.call()["revision"], changes={"project.name": "new"})
        preview = self.call("/validate", data)
        with patch.object(AtomicIO, "write_bytes", side_effect=PermissionError()):
            self.call("/save", dict(data, preview_id=preview["preview_id"]), 409)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual("harbor", self.server.tasks.config.project.name)

    def test_flow_yaml_add_defaults_remove_encryption_and_preserve_comments(self):
        raw = yaml.safe_load(self.path.read_bytes())
        del raw["build"]
        raw["provider"]["temperature"] = 0.1
        self.path.write_text(json.dumps(raw) + " # preserve me\n", encoding="utf-8")
        self.start()
        self.save({"provider.temperature": 0.6, "provider.concurrency": 7,
                   "build.encryption": "aes256", "build.password_env": "ZIP_PASSWORD"})
        self.assertEqual("aes256", self.server.tasks.config.build.encryption)
        self.assertIn("# preserve me", self.path.read_text(encoding="utf-8"))
        self.save({"build.encryption": "none", "build.password_env": None})
        self.assertIsNone(load_project_config(self.path).build.password_env)

    def test_config_save_during_preflight_cannot_restore_old_plan(self):
        server = self.start()
        task = server.tasks
        original = task._plan

        def race(*args, **kwargs):
            result = original(*args, **kwargs)
            self.save({"project.game_version": "3.0"})
            return result
        with patch.object(task, "_plan", race):
            with self.assertRaisesRegex(ValueError, "重新预检"):
                task.preflight({"version": "1.0.0", "mode": "preview", "source_path": str(self.source)})
        self.assertFalse(task._preflights)

    def test_reading_or_validating_does_not_load_dotenv(self):
        data = yaml.safe_load(self.path.read_bytes())
        data["environment"] = {"dotenv_files": ["fixture.env"], "override_existing": True}
        self.path.write_text(yaml.safe_dump(data), encoding="utf-8")
        (self.path.parent / "fixture.env").write_text("NOT_FOR_SETTINGS=private\n", encoding="utf-8")
        with patch.dict(os.environ, {"NOT_FOR_SETTINGS": "unchanged"}):
            doc = ProjectDocument(self.path.resolve(), "")
            doc.prepare({"project.name": "Edited"})
            self.assertEqual("unchanged", os.environ["NOT_FOR_SETTINGS"])
        self.assertNotIn("private", json.dumps(doc.fields(doc.model)))
