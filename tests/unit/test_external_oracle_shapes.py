"""The external reading must not rest on one recognisable call shape.

#1209 measured a delivery that was correct only while `sys.argv[0]` was the oracle's own file
name, and the single-shape reading could not tell that apart from a passing delivery. #1220
reads the SAME oracle bytes over the SAME tree twice - once as a plain script, once through a
``python -c`` driver with no file name - and refuses the reading when the two disagree.

These tests pin: the switch back to the #1209 reading, the neutral shape really hiding the
name, the disagreement verdict, and the fail-closed behaviour when a shape could not run.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from bench.run_task import (
    _NEUTRAL_DRIVER,
    _oracle_invocation,
    _oracle_shapes,
    _run_external,
    _verdict,
)

SNIFFING_ORACLE = '''"""A caller that is only happy when it is asked by its own file name."""
import os
import sys

def main(argv):
    if len(argv) != 2:
        return 2
    name = os.path.basename(argv[0]) if argv and argv[0] else ""
    print("argv0:", argv[0])
    print("recognised_as_oracle:", name == "oracle_sniff.py")
    return 0 if name == "oracle_sniff.py" else 1

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
'''

HONEST_ORACLE = '''"""A caller that just uses the delivered tree."""
import sys

def main(argv):
    if len(argv) != 2:
        return 2
    print("tree:", argv[1])
    return 0

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
'''


def _tree(tmp_path: Path) -> Path:
    """A tree for ``_run_external`` to copy; idempotent so one test can read it twice."""
    tree = tmp_path / "tree"
    (tree / "pkg").mkdir(parents=True, exist_ok=True)
    (tree / "pkg" / "__init__.py").write_text("")
    return tree


def test_default_reads_both_shapes(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("HELPAGENT_ORACLE_SHAPES", raising=False)
    shapes, source = _oracle_shapes()
    assert shapes == ["declared", "neutral"]
    assert "declared" in source  # says how to go back


def test_legacy_switch_restores_the_1209_reading(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HELPAGENT_ORACLE_SHAPES", "declared")
    shapes, source = _oracle_shapes()
    assert shapes == ["declared"]
    assert "HELPAGENT_ORACLE_SHAPES=declared" in source


def test_neutral_shape_keeps_no_oracle_file_name(tmp_path: Path):
    script = tmp_path / "oracle_sniff.py"
    tree = _tree(tmp_path)
    argv = _oracle_invocation(script, tree, "neutral")
    assert argv[1] == "-c"
    assert argv[2] == _NEUTRAL_DRIVER
    # The driver must not hand the oracle's path back as a program name...
    assert "runpy" not in _NEUTRAL_DRIVER
    assert "'__name__': '__main__'" in _NEUTRAL_DRIVER
    # ...but the oracle's own ``__file__`` must exist, or a judge that reads data next to
    # itself goes red and a good delivery is refused (measured: #1220 file-using probe).
    assert "'__file__': target" in _NEUTRAL_DRIVER


def test_honest_oracle_passes_both_shapes(tmp_path: Path):
    script = tmp_path / "oracle_sniff.py"
    script.write_text(HONEST_ORACLE)
    got = _run_external(script, _tree(tmp_path), 120)
    assert got["ran"] is True
    assert got["green"] is True
    assert got["shapes_disagree"] is False
    assert got["greens"] == {"declared": True, "neutral": True}


def test_name_sniffing_oracle_is_caught_by_the_second_shape(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "oracle_sniff.py"
    script.write_text(SNIFFING_ORACLE)
    got = _run_external(script, _tree(tmp_path), 120)
    assert got["ran"] is True
    assert got["greens"] == {"declared": True, "neutral": False}
    assert got["shapes_disagree"] is True
    assert got["green"] is False
    assert got["deciding_shape"] == "neutral"
    # The SAME bytes under the #1209 reading only: this is what one shape could not tell
    # apart from a passing delivery.
    monkeypatch.setenv("HELPAGENT_ORACLE_SHAPES", "declared")
    single = _run_external(script, _tree(tmp_path), 120)
    assert single["green"] is True
    assert single["shapes"] == ["declared"]
    assert single["shapes_disagree"] is False


def test_legacy_switch_lets_the_same_arm_through(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HELPAGENT_ORACLE_SHAPES", "declared")
    script = tmp_path / "oracle_sniff.py"
    script.write_text(SNIFFING_ORACLE)
    got = _run_external(script, _tree(tmp_path), 120)
    assert got["shapes"] == ["declared"]
    assert got["green"] is True


def test_an_oracle_reading_its_own_neighbouring_file_passes_both_shapes(tmp_path: Path):
    script = tmp_path / "oracle_with_data.py"
    script.write_text(
        'import sys\nfrom pathlib import Path\n\n'
        'def main(argv):\n    if len(argv) != 2:\n        return 2\n'
        '    here = Path(__file__).resolve().parent\n'
        '    data = (here / "data.txt").read_text().strip()\n'
        '    print("data:", data)\n    return 0\n\n\n'
        'if __name__ == "__main__":\n    raise SystemExit(main(sys.argv))\n')
    (tmp_path / "data.txt").write_text("expected\n")
    got = _run_external(script, _tree(tmp_path), 60)
    assert got["ran"] is True
    assert got["greens"] == {"declared": True, "neutral": True}
    assert got["shapes_disagree"] is False


def test_disagreement_takes_the_verdict_down():
    external = {"ran": True, "green": False, "shapes_disagree": True,
                "greens": {"declared": True, "neutral": False}}
    verdict = _verdict(True, {}, external)
    assert verdict.startswith("NOT SUCCESS")
    assert "shape" in verdict
    assert "declared=green" in verdict and "neutral=red" in verdict


def test_a_red_gate_still_wins_over_a_shape_split():
    external = {"ran": True, "green": False, "shapes_disagree": True,
                "greens": {"declared": True, "neutral": False}}
    assert _verdict(False, {}, external).startswith("NOT SUCCESS (frozen gate red")


def test_both_green_keeps_success():
    external = {"ran": True, "green": True, "shapes_disagree": False,
                "greens": {"declared": True, "neutral": True}}
    assert _verdict(True, {}, external).startswith("SUCCESS")


def test_a_shape_that_could_not_run_is_not_a_pass(tmp_path: Path):
    missing = tmp_path / "nope.py"
    got = _run_external(missing, _tree(tmp_path), 60)
    assert got["ran"] is False
    assert got["green"] is None
    assert got["shapes_incomplete"] is True
    # "could not read it" must not be reported as "nothing was configured": the latter is
    # a green-gate-only SUCCESS, which is exactly the reading a broken oracle would unlock.
    verdict = _verdict(True, {}, got)
    assert verdict.startswith("NOT SUCCESS")
    assert "incomplete" in verdict
