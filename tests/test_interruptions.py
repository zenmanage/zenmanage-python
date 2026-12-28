"""Runs ``interruptions.py``."""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).with_name("interruptions.py")


def _run_the_tests() -> None:
    sys.exit(pytest.main(["-q", "--no-cov", "-p", "no:cacheprovider", str(TESTS)]))


def test_a_load_can_be_interrupted_anywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever a signal handler raises, wherever it does: nobody waits forever for a load that
    was interrupted, and the next call can load the rules."""
    for name in list(os.environ):
        if name.startswith("COV"):
            monkeypatch.delenv(name)

    process = multiprocessing.get_context("spawn").Process(target=_run_the_tests)
    process.start()
    process.join(120)
    if process.is_alive():
        process.kill()
        process.join()
    assert process.exitcode == 0
