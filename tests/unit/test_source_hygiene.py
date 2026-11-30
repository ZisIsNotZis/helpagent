"""Shipped modules compile without warnings (2026-11-21).

``harness/tree_run.py``'s docstring for :func:`_plain_link_target` spelled the Win32
path ``\\?\C:\dir\file`` inside a non-raw string. Python reads ``\C`` as an invalid
escape and emits ``SyntaxWarning: "\C" is an invalid escape sequence`` when the module
is compiled — a defect that is invisible in a test run (warnings are only summarised)
and will become a hard ``SyntaxError`` in a future Python.

The scan is deliberately limited to the modules the project ships (top level of
``harness/`` and ``bench/``). ``bench/runs/**`` and ``bench/corpus/**`` hold captured
run artifacts, including deliberately broken source, so they are excluded.
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("path", sorted(
    [p for p in (ROOT / "harness").glob("*.py")] +
    [p for p in (ROOT / "bench").glob("*.py")] +
    [p for p in (ROOT / "bench" / "checks").glob("*.py")] +
    [p for p in (ROOT / "bench" / "projection").glob("*.py")],
    key=lambda p: p.name,
), ids=lambda p: p.name)
def test_shipped_module_compiles_without_warnings(path):
    source = path.read_text(encoding="utf-8")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        compile(source, str(path), "exec")
    noisy = [f"{w.category.__name__}: {w.message}" for w in caught]
    assert noisy == [], f"{path.name} compiles with warnings: {noisy}"
