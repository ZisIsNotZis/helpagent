"""#1211: delivery identity is a claim about the whole tree, not about `applied`.

#1210 verified the files it wrote. That reading cannot see a path the judged tree has and
`--repo` does not - a newly created module (T-28's whole task), or simply a run that never
wrote back - because it starts from the list of paths the candidate emitted content for.
`compare_trees` enumerates BOTH trees instead, and these tests pin the three ways the
whole-tree reading could be wrong: reading True when a judged file is absent, reading True
when a byte differs, and reading False for cache artifacts the interpreter leaves behind.
"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from bench.run_task import compare_trees, tree_digest

CORPUS = Path(__file__).resolve().parents[2] / "bench" / "corpus" / "T-16-class-state-leak" / "repo"


def _tree(root: Path) -> Path:
    target = root / "tree"
    shutil.copytree(CORPUS, target)
    return target


def test_identical_trees_report_all_identical(tmp_path: Path):
    judged = _tree(tmp_path / "judged")
    repo = _tree(tmp_path / "repo")
    result = compare_trees(judged, repo)
    assert result["all_identical"] is True
    assert result["missing_in_repo"] == [] and result["differing"] == []
    assert result["judged_files"] == result["repo_files"] > 0


def test_a_newly_created_file_that_did_not_land_is_named(tmp_path: Path):
    """The T-28 shape: the task is to CREATE a file.

    This is exactly what `applied`-based verification could not see: nothing was written to
    the repo, so the per-file list is empty and its `all(...)` over an empty list is True.
    """
    judged = _tree(tmp_path / "judged")
    repo = _tree(tmp_path / "repo")
    (judged / "cart" / "registry.py").write_text("# new module\n")

    result = compare_trees(judged, repo)

    assert result["all_identical"] is False
    assert result["missing_in_repo"] == ["cart/registry.py"]
    assert result["differing"] == []


def test_a_single_differing_byte_is_named_not_averaged(tmp_path: Path):
    judged = _tree(tmp_path / "judged")
    repo = _tree(tmp_path / "repo")
    target = judged / "cart" / "cart.py"
    data = target.read_bytes()
    target.write_bytes(data[:-1] + (b"X" if data[-1:] != b"X" else b"Y"))

    result = compare_trees(judged, repo)

    assert result["all_identical"] is False
    assert result["differing"] == ["cart/cart.py"]


def test_a_file_only_the_repo_has_is_named(tmp_path: Path):
    """Direction check on the other side: delivery must not leave a stray file behind."""
    judged = _tree(tmp_path / "judged")
    repo = _tree(tmp_path / "repo")
    (repo / "cart" / "leftover.py").write_text("# not in the judged tree\n")

    result = compare_trees(judged, repo)

    assert result["all_identical"] is False
    assert result["extra_in_repo"] == ["cart/leftover.py"]


def test_cache_artifacts_do_not_decide_the_answer(tmp_path: Path):
    """A pytest/interpreter leftover is not a delivery difference.

    Without this, running the repo's tests between two digest calls would make delivery
    look broken - the same class of false negative #1184 hit with `__pycache__`.
    """
    judged = _tree(tmp_path / "judged")
    repo = _tree(tmp_path / "repo")
    (repo / "cart" / "__pycache__").mkdir()
    (repo / "cart" / "__pycache__" / "cart.cpython-314.pyc").write_bytes(b"junk")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "v").mkdir()
    (repo / ".pytest_cache" / "v" / "cache" / "lastfailed").parent.mkdir(parents=True)
    (repo / ".pytest_cache" / "v" / "cache" / "lastfailed").write_text("{}")

    result = compare_trees(judged, repo)

    assert result["all_identical"] is True
    assert "cart/__pycache__/cart.cpython-314.pyc" not in tree_digest(repo)


def test_the_reading_is_not_a_constant(tmp_path: Path):
    """Both directions over the same call: identical first, then not.

    A reader that only ever saw `True` (or only `False`) would pass one of the tests above
    by accident. This one drives the same function to both values on the same trees.
    """
    judged = _tree(tmp_path / "judged")
    repo = _tree(tmp_path / "repo")
    assert compare_trees(judged, repo)["all_identical"] is True
    (repo / "cart" / "cart.py").write_bytes(b"# changed\n")
    assert compare_trees(judged, repo)["all_identical"] is False


def test_digests_are_full_sha256(tmp_path: Path):
    root = _tree(tmp_path / "tree")
    digest = tree_digest(root)
    for rel, value in digest.items():
        assert value == hashlib.sha256((root / rel).read_bytes()).hexdigest(), rel
        assert len(value) == 64
