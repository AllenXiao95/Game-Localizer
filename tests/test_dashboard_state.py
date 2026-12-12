"""Run the dashboard's browser code against deliberately reordered responses."""
import shutil
import subprocess
import unittest
from pathlib import Path

from localizer.web.server import STATIC_ROOT


class DashboardStateTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required for dashboard state tests")
    def test_response_order_and_draft_properties(self):
        fixture = Path(__file__).parent / "fixtures" / "dashboard-state.js"
        result = subprocess.run(
            ["node", fixture, STATIC_ROOT], capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
