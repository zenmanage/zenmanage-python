"""Runs ``interruptions.py``."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_a_load_can_be_interrupted_anywhere() -> None:
    """Whatever a signal handler raises, wherever it does: nobody waits forever for a load that
    was interrupted, and the next call can load the rules."""
    without_coverage = {key: value for key, value in os.environ.items() if key[:3] != "COV"}
    options = ["-q", "--no-cov", "-p", "no:cacheprovider"]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *options, "interruptions.py"],
        cwd=Path(__file__).parent,
        env=without_coverage,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
