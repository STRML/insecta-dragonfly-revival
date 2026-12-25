"""Auto-install tests/hw_guard.py in every child Python subprocess."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _bootstrap() -> None:
    guard_path = Path(__file__).resolve().parent.parent / "hw_guard.py"
    spec = importlib.util.spec_from_file_location("_insecta_hw_guard", guard_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load hardware guard from {guard_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.install()


_bootstrap()
