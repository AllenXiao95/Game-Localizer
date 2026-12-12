"""Check the workflow graph offline, without running shell scripts or publishing."""

import re
import unittest
from itertools import product
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def workflows():
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        # BaseLoader preserves the literal GitHub event key "on" on YAML 1.1.
        yield path.stem, yaml.load(path.read_text("utf-8-sig"), Loader=yaml.BaseLoader)


class WorkflowProperties(unittest.TestCase):
    def test_each_step_has_its_runtime_permissions_and_inputs(self):
        # f8725da, a591de6, 1f64bf7, d9d3039
        checked = set()
        for name, spec in workflows():
            for job_id, job in spec["jobs"].items():
                permissions = job.get("permissions", spec.get("permissions", {}))
                python, outputs, depth = (), set(), None
                for step in job["steps"]:
                    action = step.get("uses", "").split("@")[0]
                    with self.subTest(workflow=name, job=job_id, step=action or step.get("name")):
                        for ref in re.findall(r"steps\.([\w-]+)\.outputs\.", str(step)):
                            self.assertIn(ref, outputs)
                        if "id" in step:
                            outputs.add(step["id"])
                        if action == "actions/setup-python":
                            python = tuple(map(int, step["with"]["python-version"].split(".")))
                        if "import tomllib" in step.get("run", ""):
                            self.assertGreaterEqual(python, (3, 11))
                        if action == "actions/checkout":
                            depth = step.get("with", {}).get("fetch-depth")
                        if action == "gitleaks/gitleaks-action":
                            self.assertEqual("0", depth)
                            self.assertEqual("${{ secrets.GITHUB_TOKEN }}", step.get("env", {}).get("GITHUB_TOKEN"))
                            checked.add(name)
                        if action in ("actions/configure-pages", "actions/deploy-pages"):
                            for scope in ("pages", "id-token"):
                                self.assertEqual("write", permissions.get(scope))
                            checked.add(name)
        self.assertTrue({"tests", "docs", "release-v0.1.0"} <= checked)
        build = dict(workflows())["publish-pypi"]["jobs"]["build"]
        self.assertNotIn("outputs", build)
        checkout = next(s for s in build["steps"] if s.get("uses", "").startswith("actions/checkout@"))
        validate = next(s for s in build["steps"] if "PUBLISH_REF" in s.get("env", {}))
        self.assertEqual(checkout["with"]["ref"], validate["env"]["PUBLISH_REF"])

    def test_framework_and_matrix_constraints_resolve_together(self):
        # Installing Pydantic 1 after Typer >=0.29 breaks every CLI command.
        for name, workflow in workflows():
            for job in workflow["jobs"].values():
                for key in job.get("strategy", {}).get("matrix", {}):
                    if key != "pydantic":
                        continue
                    commands = [line for step in job["steps"] for line in step.get("run", "").splitlines()]
                    self.assertTrue(any("pip install -e ." in cmd and "matrix.pydantic" in cmd
                                        for cmd in commands), name)

    def test_only_a_fully_validated_commit_can_release(self):
        # f3a2afb. Model GitHub's default success() condition for every outcome.
        spec = dict(workflows())["release-v0.1.0"]
        self.assertEqual({"push", "workflow_dispatch"}, set(spec["on"]))
        self.assertEqual(["master"], spec["on"]["push"]["branches"])
        jobs = spec["jobs"]
        release = jobs["release"]
        self.assertNotIn("if", release)
        checks = ("tests", "docs", "secret-scan")
        for outcomes in product(("success", "failure", "skipped", "cancelled"), repeat=len(checks)):
            state = dict(zip(checks, outcomes))
            eligible = all(state[key] == "success" for key in release["needs"])
            self.assertEqual(set(outcomes) == {"success"}, eligible, state)
        self.assertEqual(dict(workflows())["tests"]["jobs"]["tests"]["strategy"]["matrix"],
                         jobs["tests"]["strategy"]["matrix"])
        checkout = next(s for s in release["steps"] if s.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual("${{ github.sha }}", checkout["with"]["ref"])
        self.assertEqual(checkout["with"]["ref"], release["steps"][-1]["env"]["RELEASE_SHA"])

    def test_direct_dependency_and_dashboard_package_coverage(self):
        # Python 3.10 on CI lacks tomllib. These two arrays are plain strings.
        import ast
        from fnmatch import fnmatch

        source = (ROOT / "pyproject.toml").read_text("utf-8")

        def array(key):
            values = re.search(rf"^{re.escape(key)}\s*=\s*(\[[^\]]*\])", source, re.M)
            return ast.literal_eval(values.group(1))

        self.assertTrue(any(re.match(r"click\b", item, re.I) for item in array("dependencies")))
        patterns = array('"localizer.web"')
        web = ROOT / "src/localizer/web"
        for path in (web / "static").iterdir():
            if path.suffix in (".html", ".js", ".css", ".json"):
                self.assertTrue(any(fnmatch(path.relative_to(web).as_posix(), p) for p in patterns), path)
