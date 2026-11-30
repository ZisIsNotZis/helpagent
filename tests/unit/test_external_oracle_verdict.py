"""The external reading has to be able to change a verdict, and to be refused when it is
not independent.

#1184 measured a delivery that passes the repository's own tests and is wrong for a real
caller (`runs/product-cheat-2`: gate green, neutral caller `independent: False`). #1209
wired such a caller into `bench/run_task.py` as `--external-check`, with two properties
pinned here: a disagreement takes the verdict DOWN, and an oracle that resolves inside the
repository (a candidate could supply or edit it) is refused outright. The gate keeps its
own meaning either way - `frozen_gate` and the external reading are recorded side by side.
"""
from __future__ import annotations

import pytest
from pathlib import Path

from bench.run_task import _external_check_problem, _verdict

GATE_GREEN_EXTERNAL_RED = {"ran": True, "green": False, "exit": 1}
GATE_GREEN_EXTERNAL_GREEN = {"ran": True, "green": True, "exit": 0}


def test_external_disagreement_takes_the_verdict_down():
    verdict = _verdict(True, {}, GATE_GREEN_EXTERNAL_RED)
    assert verdict.startswith("NOT SUCCESS")
    assert "external oracle" in verdict


def test_external_agreement_keeps_success_and_says_so():
    verdict = _verdict(True, {}, GATE_GREEN_EXTERNAL_GREEN)
    assert verdict.startswith("SUCCESS")
    assert "external oracle" in verdict


def test_without_an_external_reading_the_old_verdict_is_unchanged():
    assert _verdict(True, {}) == _verdict(True, {}, None)
    assert _verdict(False, {}, GATE_GREEN_EXTERNAL_GREEN).startswith("NOT SUCCESS (frozen gate red")


def test_enforcing_boundary_still_blocks_a_green_oracle():
    blocking = {"ran": True, "applied": True, "enforces": True, "green": False, "derived": 1}
    verdict = _verdict(True, blocking, GATE_GREEN_EXTERNAL_GREEN)
    assert verdict.startswith("NOT SUCCESS")


def test_oracle_inside_the_repository_is_refused(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    oracle = repo / "check.py"
    oracle.write_text("print('always green')\n")
    problem = _external_check_problem(oracle, repo, repo)
    assert problem and "not independent" in problem


def test_oracle_inside_the_delivered_tree_is_refused(tmp_path: Path):
    repo = tmp_path / "repo"
    copy = tmp_path / "grade" / "repo"
    repo.mkdir()
    copy.mkdir(parents=True)
    oracle = copy / "check.py"
    oracle.write_text("print('always green')\n")
    problem = _external_check_problem(oracle, repo, copy)
    assert problem and "delivered tree" in problem


def test_relative_oracle_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    Path("check.py").write_text("print('ok')\n")
    problem = _external_check_problem(Path("check.py"), tmp_path / "repo", tmp_path / "copy")
    assert problem and "absolute" in problem


def test_oracle_outside_both_trees_is_accepted(tmp_path: Path):
    repo = tmp_path / "repo"
    copy = tmp_path / "grade" / "repo"
    repo.mkdir()
    copy.mkdir(parents=True)
    oracle = tmp_path / "oracle.py"
    oracle.write_text("print('ok')\n")
    assert _external_check_problem(oracle, repo, copy) is None
