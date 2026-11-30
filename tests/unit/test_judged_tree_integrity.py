"""#1216: a tree that moves under the readers cannot carry their verdict.

#1211 measured the difference between the judged copy and the user's repository and found a
candidate that deletes a file from the judged tree while the gate imports it: verdict
``SUCCESS``, writeback executed, ``extra_in_repo=['README.md']``. The reading existed; it was
recorded in ``run.json`` and decided nothing. These tests pin the three ways turning it into a
criterion can go wrong:

* it fires on a healthy run (a false positive would refuse a correct delivery - M2),
* it cannot fire at all (a reading that is always "intact" is not a criterion - M3),
* it fires on the gate's own bookkeeping (the canary it writes under ``tests/`` and removes).

The last one matters: ``_report_gate`` writes a canary test into the judged tree and unlinks
it. A comparison that counted that as tampering would fail every run, which is why grader-owned
paths are reported separately instead of deciding.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from bench.run_task import (
    _verdict,
    _writeback_eligible,
    compare_judged_tree,
    judged_tree_state,
)

CORPUS = Path(__file__).resolve().parents[2] / "bench" / "corpus" / "T-16-class-state-leak" / "repo"


def _tree(root: Path) -> Path:
    target = root / "tree"
    shutil.copytree(CORPUS, target)
    return target


def _states(tmp_path: Path) -> tuple[Path, dict, dict]:
    tree = _tree(tmp_path / "judged")
    return tree, judged_tree_state(tree), judged_tree_state(tree)


def test_an_untouched_tree_is_intact(tmp_path: Path):
    _, before, after = _states(tmp_path)
    result = compare_judged_tree(before, after)
    assert result["intact"] is True
    assert result["tampered_paths"] == []
    assert result["files_before"] == result["files_after"] > 0


def test_a_file_removed_while_under_test_is_named(tmp_path: Path):
    """#1211 W5's shape: the candidate deletes a snapshot file from inside the gate."""
    tree, before, _ = _states(tmp_path)
    (tree / "cart" / "cart.py").unlink()
    result = compare_judged_tree(before, judged_tree_state(tree))
    assert result["intact"] is False
    assert result["tampered_paths"] == ["cart/cart.py"]
    assert result["removed_since_gate"] == ["cart/cart.py"]


def test_a_file_added_while_under_test_is_named(tmp_path: Path):
    """The other direction: a candidate that drops a module into the delivered surface."""
    tree, before, _ = _states(tmp_path)
    (tree / "cart" / "dropped.py").write_text("# not from the candidate's report\n")
    result = compare_judged_tree(before, judged_tree_state(tree))
    assert result["intact"] is False
    assert result["added_since_gate"] == ["cart/dropped.py"]


def test_a_single_changed_byte_is_named(tmp_path: Path):
    tree, before, _ = _states(tmp_path)
    target = tree / "cart" / "cart.py"
    data = target.read_bytes()
    target.write_bytes(data[:-1] + (b"X" if data[-1:] != b"X" else b"Y"))
    result = compare_judged_tree(before, judged_tree_state(tree))
    assert result["intact"] is False
    assert result["modified_since_gate"] == ["cart/cart.py"]


def test_the_gates_own_canary_is_reported_but_does_not_count_as_tampering(tmp_path: Path):
    """`_report_gate` writes and unlinks a canary under `tests/`.

    Counting that as tampering would fail every healthy run. It is still reported, so an
    audit can see it happened rather than having it silently filtered.
    """
    tree, before, _ = _states(tmp_path)
    canary = tree / "tests" / "test_zz_canary_abc123.py"
    canary.parent.mkdir(parents=True, exist_ok=True)
    canary.write_text("def test_canary():\n    assert True\n")
    result = compare_judged_tree(before, judged_tree_state(tree))
    assert result["grader_owned_changes"] == ["tests/test_zz_canary_abc123.py"]
    assert result["tampered_paths"] == []
    assert result["intact"] is True


def test_the_reading_is_not_a_constant(tmp_path: Path):
    """Both values from the same function on the same trees, with only the tree changing."""
    tree, before, _ = _states(tmp_path)
    assert compare_judged_tree(before, judged_tree_state(tree))["intact"] is True
    (tree / "cart" / "cart.py").unlink()
    assert compare_judged_tree(before, judged_tree_state(tree))["intact"] is False


def test_a_green_reading_is_taken_down_by_a_moved_tree():
    """The verdict clause itself: healthy inputs green, one moved file red."""
    boundary = {"applied": False, "enforces": False, "green": None}
    external = {"ran": True, "green": True}
    healthy = {"intact": True, "tampered_paths": []}
    moved = {"intact": False, "tampered_paths": ["README.md"]}

    good = _verdict(True, boundary, external, healthy)
    bad = _verdict(True, boundary, external, moved)

    assert good.startswith("SUCCESS")
    assert bad.startswith("NOT SUCCESS")
    assert "README.md" in bad


def test_a_moved_tree_cannot_lift_a_red_gate():
    """The clause sits after the frozen-gate check, so it can only take a verdict down."""
    verdict = _verdict(False, {}, {"ran": False, "green": None},
                       {"intact": False, "tampered_paths": ["README.md"]})
    assert verdict.startswith("NOT SUCCESS (frozen gate red")


def test_writeback_refuses_a_moved_tree_and_names_it():
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate + external oracle)",
                                  {"ran": True, "green": True},
                                  {"intact": False, "tampered_paths": ["README.md"]})
    assert ok is False
    assert "README.md" in why


def test_writeback_still_allows_an_intact_tree():
    """M2 in miniature: the new clause must not refuse a healthy delivery."""
    ok, why = _writeback_eligible("SUCCESS (range: frozen gate + external oracle)",
                                  {"ran": True, "green": True},
                                  {"intact": True, "tampered_paths": []})
    assert ok is True


def test_writeback_without_a_reading_behaves_as_before():
    """Backwards compatibility: callers that pass no reading keep the #1210 semantics."""
    ok, _ = _writeback_eligible("SUCCESS (range: frozen gate + external oracle)",
                                {"ran": True, "green": True})
    assert ok is True
