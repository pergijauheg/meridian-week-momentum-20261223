"""Bind helper output-path tests (no network, no secrets)."""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "bind_helper", REPO_ROOT / "python" / "bind.py"
)
bind = importlib.util.module_from_spec(_spec)
sys.modules["bind_helper"] = bind
_spec.loader.exec_module(bind)


class DefaultOutPathTest(unittest.TestCase):
    def test_default_is_repo_root_regardless_of_cwd(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bind.resolve_out_path(), REPO_ROOT / "PREDICTED.json")
            self.assertEqual(bind.default_out_path(), REPO_ROOT / "PREDICTED.json")

    def test_env_override_still_wins(self) -> None:
        target = REPO_ROOT / "elsewhere" / "PREDICTED.json"
        with mock.patch.dict(os.environ, {"PREDICTED_OUT": str(target)}, clear=True):
            self.assertEqual(bind.resolve_out_path(), target.resolve())


if __name__ == "__main__":
    unittest.main()
