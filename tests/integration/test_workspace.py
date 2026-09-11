"""tools/workspace.py scenarios (a throwaway repo and temp config) against the test server."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from support import api  # noqa: E402


class Workspace(unittest.TestCase):
    def test_scenarios(self):
        p = subprocess.run([sys.executable, os.path.join(HERE, "workspace_scenarios.py")], capture_output=True, text=True,
                           timeout=300, env=dict(os.environ, LESSONS_SERVER=api.BASE))
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-2000:])
        self.assertIn("ALL OK", p.stdout)


if __name__ == "__main__":
    unittest.main()
