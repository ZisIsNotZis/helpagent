"""Repo-relative paths are POSIX everywhere a classifier reads them (2026-11-21).

Every classifier in :mod:`harness.staging` matches on forward slashes
(``is_test_path``, ``owned_paths``, ``withheld_path``, ``shadowing_path``). Any producer
that spells a key with ``str(Path)`` therefore hands those classifiers a name they read
as ordinary source. On Windows that is not a cosmetic difference — it silently widens
what the run may SEE and what it may OVERWRITE:

* ``bench/v2_leaf.load_task`` keyed every corpus file as ``tests\\test_x.py``, so the
  grader's own suite was STAGED into the blind view and handed to the model, and
  ``build_spec`` reported a near-empty grader set. That is exam leakage, the exact class
  the blind protocol exists to prevent.
* ``bench/blind_run.produced_files`` keyed the run's output the same way, so a produced
  ``tests\\test_x.py`` read as an ordinary file and was applied over the grader's suite
  instead of being restored.
* ``harness.leaf._normalize_test_path`` built relocation candidates with ``str(Path)``,
  so the parameter-layer tolerance could never relocate anything on Windows: the node
  died ``self-test-refused: not a test path`` after one call.

These tests are spelled against the CLASSIFIERS, not against a platform string, so they
hold on POSIX too (where ``str(Path)`` was already correct).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bench.blind_run import produced_files  # noqa: E402
from bench.v2_leaf import build_spec, load_task  # noqa: E402
from harness import tree_run  # noqa: E402
from harness.leaf import _normalize_test_path  # noqa: E402
from harness.staging import is_test_path, shadowing_path, stage_blind  # noqa: E402


def _corpus_task(name: str) -> Path:
    return ROOT / "bench" / "corpus" / name


@pytest.mark.parametrize("name", ["T-02-off-by-one", "T-31-parameter-threading"])
def test_corpus_keys_are_posix_so_the_grader_suite_stays_blind(name):
    """A corpus key that no classifier recognises stages the grader's suite."""
    task_dir = _corpus_task(name)
    if not task_dir.exists():
        pytest.skip(f"corpus task {name} is not present in this checkout")

    task = load_task(task_dir)
    backslashed = [rel for rel in task["files"] if chr(92) in rel]
    assert backslashed == [], "repo-relative keys must be POSIX spellings"

    spec = build_spec(task)
    invisible = [rel for rel in spec.files if is_test_path(rel) or rel.endswith("conftest.py")]
    assert invisible == [], f"the blind view still holds grader-owned paths: {invisible}"

    import tempfile

    workdir = Path(tempfile.mkdtemp()) / "work"
    workdir.mkdir()
    withheld = stage_blind(workdir, task["files"])
    staged_tests = [str(p.relative_to(workdir)) for p in workdir.rglob("test_*.py")]
    assert staged_tests == [], f"the grader's own tests were staged: {staged_tests}"
    assert any("test" in rel for rel in withheld), \
        f"the withheld list names no test path, so nothing was protected: {withheld}"


def test_produced_file_keys_are_posix_so_a_test_write_is_recognised(tmp_path):
    """A produced test file must be classified as a test path (restored, not applied)."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_leaf.py").write_text("def test_x():\n    assert True\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "calc.py").write_text("x = 1\n")

    produced = produced_files(tmp_path)

    assert "tests/test_leaf.py" in produced, sorted(produced)
    assert all(chr(92) not in rel for rel in produced), sorted(produced)
    assert [rel for rel in produced if is_test_path(rel)] == ["tests/test_leaf.py"]


def test_self_test_relocation_candidate_is_a_recognised_test_path(tmp_path):
    """The parameter-layer tolerance must be able to relocate on every platform."""
    from tests.unit.test_v2_leaf import make_spec

    spec = make_spec()
    for rel in spec.files:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(spec.files[rel])

    normalized, note = _normalize_test_path("pkg/calc.py", spec, tmp_path)

    assert note, "a non-test self-test path must be relocated, not refused"
    assert is_test_path(normalized), normalized
    assert chr(92) not in normalized, normalized


def test_readlink_target_is_recorded_in_the_plain_spelling(tmp_path):
    """On Windows ``os.readlink`` returns ``\\\\?\\C:\\...``; the record is compared to
    the plain path the link was made from, so the spellings must agree."""
    (tmp_path / "pkg").mkdir()
    target = tmp_path / "pkg" / "a.py"
    target.write_text("x = 1\n")
    link = tmp_path / "pkg" / "b.py"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks are unavailable here: {type(exc).__name__}")

    state = tree_run.snapshot_workdir(tmp_path)

    assert state.links["pkg/b.py"] == str(target)
    assert not state.links["pkg/b.py"].startswith("\\\\?\\"), state.links["pkg/b.py"]


def test_interpreter_startup_modules_count_as_import_shadows():
    """``sitecustomize``/``usercustomize`` run before pytest; the gate puts the repo root
    on PYTHONPATH explicitly, so a run-authored one is imported by the gate itself."""
    assert shadowing_path("sitecustomize.py") is True
    assert shadowing_path("usercustomize.py") is True
    assert shadowing_path("pkg/sitecustomize.py") is False   # not importable at startup
