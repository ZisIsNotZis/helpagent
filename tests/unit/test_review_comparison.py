"""Comparison describes actual file bytes, independently of any runner state."""
from pathlib import Path

import pytest

from bench.delivery_record import REVIEW_TREE, byte_evidence
from bench.review_comparison import render_review_comparison

TERMINAL = "grade/repo"


def _put(base: Path, tree: str, name: str, raw: bytes) -> None:
    p = base / tree / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)


@pytest.mark.parametrize(("side", "heading"), [(REVIEW_TREE, b"Review"), (TERMINAL, b"Terminal")])
def test_identical_then_one_byte_changed(tmp_path, side, heading):
    for tree in (TERMINAL, REVIEW_TREE):
        _put(tmp_path, tree, "x.py", b"a\r\nb")
    # Only one tree contains a cache; it is not content to compare.
    _put(tmp_path, side, "__pycache__/x.pyc", b"ignored")
    identical, first = render_review_comparison(tmp_path)
    assert b"1 identical, 0 changed, 0 added in review, 0 removed in review" in identical
    assert b"No differences: all compared file bytes are identical." in identical
    assert first["terminal_tree_sha256"] == first["review_tree_sha256"]

    _put(tmp_path, side, "x.py", b"a\r\nc")
    different, second = render_review_comparison(tmp_path)
    assert b"No differences" not in different
    assert b'CHANGED: "x.py"' in different
    digest = byte_evidence(b"a\r\nc")["sha256"].encode()
    assert b"  " + heading + b' (4 bytes; SHA-256 ' + digest + b'):\n    "a\\r\\n"\n    "c"' in different
    assert first["bytes"] != second["bytes"] == byte_evidence(different)
    changed_key = "review_tree_sha256" if side == REVIEW_TREE else "terminal_tree_sha256"
    for key in ("terminal_tree_sha256", "review_tree_sha256"):
        assert (first[key] != second[key]) is (key == changed_key)


def test_header_states_that_the_run_outcome_is_not_answerable_from_this_file(tmp_path):
    """#3223 guard: the header carries no other assertion, so it could be deleted silently.

    The report reads two trees of file bytes (#3049 keeps it independent of run.json).
    A reader must not be able to take its headings as "which side is better" or as "the
    run passed/failed", so the text has to SAY so. If this fails, restore the sentence -
    do not widen the assertion to whatever the file happens to contain.
    """
    _put(tmp_path, TERMINAL, "x.py", b"a\r\nb")
    _put(tmp_path, REVIEW_TREE, "x.py", b"a\r\nc")
    report, _ = render_review_comparison(tmp_path)
    lines = report.decode("utf-8").splitlines()
    # The direction line names what the direction means and denies it is a ranking.
    direction = [line for line in lines if line.startswith("Direction:")]
    assert direction == ["Direction: terminal -> review. File bytes only; "
                         "product caches are excluded."], direction
    must_say = {
        "neither side is endorsed": "Neither side is endorsed",
        "'Terminal' is not 'accepted'": "'Terminal' is what was delivered, not what was accepted",
        "the run outcome is not answerable here": "not answerable here",
    }
    header = "\n".join(lines[:12])
    for why, phrase in must_say.items():
        assert phrase in header, f"the header no longer says {why}: {phrase!r} missing"
    # The two destinations a reader must be sent to, named without being read (#3049).
    assert "gate_reading" in header and "criterion_ledger" in header, header
    # And the false impression the old wording created is gone, not merely contradicted.
    assert "the final delivery tree" not in report.decode("utf-8")


def test_single_sided_empty_and_binary_files_are_not_skipped(tmp_path):
    _put(tmp_path, REVIEW_TREE, "empty.cfg", b"")
    _put(tmp_path, TERMINAL, "old.cfg", b"\xff\r\n\x00")
    report, _ = render_review_comparison(tmp_path)
    assert b"0 identical, 0 changed, 1 added in review, 1 removed in review" in report
    added, removed = report.split(b'REMOVED (only in terminal): "old.cfg"')
    assert b'ADDED (only in review): "empty.cfg"\n  Review (0 bytes;' in added
    assert b'"" (empty file)' in added
    assert b"Terminal (4 bytes;" in removed
    assert b"Hex (not UTF-8):\n    ff0d0a00" in removed
