"""Regression tests for install.sh. Run: python3 -P -m unittest discover tests"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LauncherInterpreterTest(unittest.TestCase):
    def test_launcher_keeps_the_checked_python_when_path_differs(self):
        # Regression: the launcher ran bare `python3`, so a session whose PATH puts
        # /usr/local/bin first picked a Python without GObject and Atrium never opened.
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "prefix"
            subprocess.run(
                ["bash", str(ROOT / "install.sh")],
                env={**os.environ, "PREFIX": str(prefix)},
                check=True,
                capture_output=True,
            )
            launcher = (prefix / "bin" / "atrium").read_text()
            interpreter = re.search(r"exec (\S+) -P -m atrium", launcher).group(1).strip("'")
            self.assertTrue(os.path.isabs(interpreter), launcher)

            shadow = Path(tmp) / "shadow"
            shadow.mkdir()
            fake = shadow / "python3"
            fake.write_text("#!/bin/sh\nexit 1\n")
            fake.chmod(0o755)
            result = subprocess.run(
                [interpreter, "-I", "-c", "import gi"],
                env={**os.environ, "PATH": f"{shadow}:{os.environ['PATH']}"},
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
