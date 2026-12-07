"""Regression tests for stdout encoding in scripts/fpl_cli.py.

The CLI prints live FPL data containing non-ASCII characters (player names
such as "Muharemović", currency "£"). On Windows, a piped or redirected
stdout uses the locale encoding (e.g. cp1252), which cannot encode those
characters, crashing the CLI with UnicodeEncodeError.

PYTHONIOENCODING=cp1252 forces the same failure mode on every platform so
the test reproduces the real-world bug deterministically.
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


class StdoutEncodingTests(unittest.TestCase):
    def test_printing_non_ascii_survives_cp1252_stdout(self):
        """Importing the CLI and printing a non-ASCII name must exit 0 on cp1252 stdout."""
        code = (
            "import sys; "
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
            "import fpl_cli; "
            "print('Muharemovi\u0107')"
        )
        env = dict(os.environ, PYTHONIOENCODING="cp1252")
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(
            result.returncode,
            0,
            "CLI crashed on non-UTF-8 stdout:\n"
            + result.stderr.decode("utf-8", errors="replace"),
        )
        self.assertIn("Muharemovi\u0107".encode("utf-8"), result.stdout)


if __name__ == "__main__":
    unittest.main()
