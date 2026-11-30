"""Evidence boundaries for optional on-run retention and patch round-trips."""
import os
import shutil
import subprocess

import pytest

from bench.delivery_check import check_bytes
from bench.delivery_record import online_pass_ids, tree_digest_of
from bench.run_task import unified_diff

TEST = "tests/test_cart.py"
CASE = TEST + "::test_isolation"
OTHER = TEST + "::test_other"
CANARY = "tests/test_gate_canary.py::test_gate_canary"


def observed(passed, failed):
    return {"observed": True, "provenance": "kernel", "process_exit": 1 if failed else 0,
            "anomaly": "tests-failed" if failed else "", "n_tests": len(passed) + len(failed),
            "n_failed": len(failed), "n_errors": 0, "passed_ids": passed,
            "failed_ids": failed, "expected_files": [TEST]}


def test_only_the_same_discriminating_case_can_be_saved():
    baseline = observed([CANARY], [CASE, OTHER])
    early = observed([CANARY, CASE], [OTHER])
    assert online_pass_ids(TEST, baseline, early) == [CASE]
    assert online_pass_ids(TEST, baseline, observed([CANARY], [CASE, OTHER])) == []
    assert online_pass_ids(TEST, {**baseline, "n_errors": 1}, early) == []
    assert online_pass_ids(TEST, baseline, {**early, "n_errors": 1}) == []
    assert online_pass_ids(TEST, baseline, {**early, "observed": False}) == []
    assert online_pass_ids(TEST, baseline, {**early, "provenance": "model"}) == []
    assert online_pass_ids(TEST, baseline, {**early, "process_exit": 0}) == []
    assert online_pass_ids(TEST, baseline, {**early, "expected_files": []}) == []


@pytest.mark.parametrize("old,new", [("value = 0\n", "value = 1"),
                                      ("value = 0", "value = 1\n"),
                                      ("before\nlast", "after\nlast"),
                                      ("before\na\u2028b\n", "after\na\u2028b\n")])
def test_generated_patch_keeps_eof_bytes(tmp_path, old, new):
    if os.name != "posix" or not shutil.which("patch"):
        pytest.skip("round-trip invokes the local POSIX patch utility")
    (tmp_path / "cart.py").write_bytes(old.encode())
    patch = unified_diff({"cart.py": old}, {"cart.py": new}).encode()
    done = subprocess.run(["patch", "--batch", "-p1"], input=patch,
                          cwd=tmp_path, capture_output=True, timeout=10)
    assert done.returncode == 0, done.stdout + done.stderr
    assert (tmp_path / "cart.py").read_bytes() == new.encode()


def test_byte_question_distinguishes_delivered_and_rebuilt_copies(tmp_path):
    chosen = tmp_path / "grade/retained"
    chosen.mkdir(parents=True)
    (chosen / "cart.py").write_bytes(b"value = 1")
    rebuilt = tmp_path / "rebuilt"
    shutil.copytree(chosen, rebuilt)
    record = {"delivered": {"tree": "grade/retained", "tree_sha256_by_path": tree_digest_of(chosen)}}
    assert check_bytes(record, tmp_path, rebuilt)["outcome"] == "verified"
    (rebuilt / "cart.py").write_bytes(b"value = 1\n")
    result = check_bytes(record, tmp_path, rebuilt)
    assert result["outcome"] == "contradicted" and result["delivered"]["outcome"] == "verified"
    assert result["rebuilt"]["differing"] == ["cart.py"]
    assert check_bytes(record, tmp_path)["outcome"] == "verified"
