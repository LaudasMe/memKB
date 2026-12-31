"""Run unittest discovery in a temporary host and repository-independent cwd."""

import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
from helpers import REPO, isolated_workspace


def main():
    if sys.argv[1:] == ["--suite"]:
        sys.path.insert(0, str(REPO))
        suite = unittest.defaultTestLoader.discover(str(TESTS))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() and not result.skipped else 1

    with isolated_workspace() as workspace:
        completed = workspace.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--suite"],
            timeout=900,  # Includes both historical releases and real process-interruption tests.
        )
        print(completed.stdout, end="")
        print(completed.stderr, end="", file=sys.stderr)
        return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
