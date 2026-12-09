"""Run SDK test modules with their package context for relative imports."""

import importlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_tests(loader, suite, pattern):
    for path in sorted((ROOT / "tests").rglob(pattern or "test_*.py")):
        name = ".".join(path.relative_to(ROOT).with_suffix("").parts)
        suite.addTests(loader.loadTestsFromModule(importlib.import_module(name)))
    return suite


if __name__ == "__main__":
    unittest.main()
