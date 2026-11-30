"""#3223: the criterion reading is a SECOND book, and it is visible without a false positive.

Every assertion below was checked to go red for the defect it names: the phrase guard
against a source with the sentence deleted (rc 1 on the phrase assertion), and the
end-to-end arm against `criterion_notice` never being printed (rc 1 on that arm).

Two directions, both asserted here:

  * a ledger whose rows are all satisfied must NOT produce the contradicted-request line;
  * a ledger carrying a `violated` row MUST, and the line must name the frozen gate as a
    separate reading in the same breath.

#4479: the exit code IS asserted here now, in three arms, because the owner decided the
old split (visible line + unchanged exit code) still told a shell caller the wrong thing.
`exit_status` takes the criterion reading as an optional third argument and returns 4 for
`violated` only; the guards below pin all three directions - met stays 0, violated moves
to 4, and a red gate stays 1 rather than being swallowed by the new code.
"""
from types import SimpleNamespace

from bench.run_task import (CRITERION_READINGS, _criterion_line, criterion_notice,
                            criterion_reading, exit_status)

PHRASE = "request contradicted"


def row(ac_id, state, check="own-test", evidence="excerpt"):
    return {"ac_id": ac_id, "statement": f"{ac_id} statement", "state": state,
            "check": check, "evidence": evidence, "route": ""}


GATE = SimpleNamespace(green=True, anomaly=None, observed=True,
                       expected_files=["tests/test_public.py"])


def test_satisfied_ledger_reports_nothing_and_prints_nothing():
    ledger = [row("AC-1", "satisfied"), row("AC-2", "satisfied")]
    reading = criterion_reading(ledger)
    assert reading["reading"] == "satisfied"
    assert reading["counts"] == {"criteria": 2, "satisfied": 2, "violated": 0,
                                 "unverifiable": 0}
    assert reading["violated"] == []
    # The negative control, on the function that decides printing: a met request gets
    # no line at all - not an empty line, not a "all good" line.
    assert criterion_notice(reading, GATE) is None
    assert reading["changes_exit_code"] is False and reading["is_frozen_gate"] is False
    assert reading["raises_exit_code_to"] is None


def test_violated_ledger_is_visible_and_names_the_separate_gate_reading():
    ledger = [row("AC-1", "violated", "own-test",
                  "own-test node tests/test_self.py::test_ac1 is failing in the last report")]
    reading = criterion_reading(ledger)
    assert reading["reading"] == "violated"
    assert reading["counts"]["violated"] == 1
    line = _criterion_line(reading, GATE)
    assert line.startswith("[criterion] ") and PHRASE in line
    # Both books named in one line, so "the tests failed" cannot be read into a ledger row.
    assert "gate_reading=passed" in line
    assert "tests/test_public.py" in line
    # The line must state the consequence it actually has, and name the code.
    assert "exits 4, not 0" in line
    # The reading still declares its own effect rather than implying one.
    assert reading["changes_exit_code"] is True
    assert reading["raises_exit_code_to"] == 4


def test_unverifiable_and_empty_ledgers_are_not_reported_as_violations():
    unverifiable = criterion_reading([row("AC-1", "unverifiable", "", "no discriminating check")])
    assert unverifiable["reading"] == "not-established"
    assert unverifiable["violated"] == []
    assert criterion_notice(unverifiable, GATE) is None
    empty = criterion_reading([])
    assert empty["reading"] == "no-criteria"
    assert empty["counts"]["criteria"] == 0
    assert criterion_notice(empty, GATE) is None


def test_the_reading_object_is_what_the_exit_code_reads():
    """No second copy of the rule: the same object decides both the line and the code."""
    met = criterion_reading([row("AC-1", "satisfied")])
    bad = criterion_reading([row("AC-1", "violated")])
    undecided = criterion_reading([row("AC-1", "unverifiable")])
    gate = SimpleNamespace(green=True, anomaly=None, observed=True,
                           expected_files=["tests/test_public.py"])
    success = "SUCCESS (range: frozen gate - the repository's own tests pass)"
    assert exit_status(success, gate, met) == 0
    assert exit_status(success, gate, bad) == 4
    assert exit_status(success, gate, undecided) == 0
    # And the line printed for `bad` names the same code the function returns.
    line = _criterion_line(bad, gate)
    assert str(exit_status(success, gate, bad)) in line


def test_dataclass_rows_are_read_the_same_way_as_dict_rows():
    """The leaf emits dataclass rows; run.json carries dicts. One reading, one vocabulary."""
    rows = [SimpleNamespace(ac_id="AC-1", statement="s", state="violated",
                            check="own-test", evidence="e"),
            SimpleNamespace(ac_id="AC-2", statement="s2", state="satisfied",
                            check="own-test", evidence="e2")]
    reading = criterion_reading(rows)
    assert reading["reading"] == "violated"
    assert [item["ac_id"] for item in reading["violated"]] == ["AC-1"]
    assert set(CRITERION_READINGS) == {"violated", "satisfied", "not-established",
                                       "no-criteria"}


# ---- end-to-end: the same two directions through the ORDINARY CLI ----------
#
# The unit assertions above cannot see `main()`, so on their own they would stay green if
# the notice were never printed. These two arms go through `bench/run_task.py` with a fake
# provider and assert the printing itself. They are the reason "visible" is a claim about
# the ordinary entry rather than about a helper.
import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TARGET = "labels/display.py"
BASE = b"def label():\n    return 'draft'\n"
REQUEST = "Update labels/display.py so label() returns 'Ready' with this exact case."
PUBLIC_TEST = (b"from labels.display import label\n\n\n"
               b"def test_label_is_a_string():\n    assert isinstance(label(), str)\n")
OWN_TEST = ("from labels.display import label\n\n\n"
            "def test_ac1_preserves_the_requested_case():\n"
            "    assert label() == 'Ready'\n")


def _run(tmp_path: Path, delivered: bytes, name: str):
    repo, out = tmp_path / name / "repo", tmp_path / name / "out"
    for rel, raw in {"labels/__init__.py": b"", TARGET: BASE,
                     "tests/test_public.py": PUBLIC_TEST}.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    fake = tmp_path / name / "fake.json"
    fake.write_text(json.dumps({"write_test": [
        {"status": "ok", "comment": "fixture", "file_path": "tests/test_self.py",
         "content": OWN_TEST},
        {"status": "ok", "comment": "fixture", "file_path": TARGET,
         "content": delivered.decode("utf-8")},
    ]}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HELPAGENT_", "PYTEST"))}
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).absolute().parent),
                                   "/usr/local/bin", "/usr/bin", "/bin"))
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    done = subprocess.run([sys.executable, "-B", str(ROOT / "bench" / "run_task.py"),
                           "--repo", str(repo), "--out", str(out), "--request", REQUEST,
                           "--provider", "fake", "--fake-script", str(fake),
                           "--calls", "3", "--timeout", "30"],
                          cwd=ROOT, env=env, capture_output=True, timeout=120)
    stdout = done.stdout.decode("utf-8", "replace")
    receipt = json.loads((out / "delivery.json").read_text(encoding="utf-8"))
    report = json.loads((out / "run.json").read_text(encoding="utf-8"))
    return done.returncode, stdout, receipt, report


def test_violating_request_prints_and_met_request_does_not(tmp_path):
    """Two directions at the real entry; the gate stays green in BOTH arms."""
    met_rc, met_out, met_receipt, met_report = _run(tmp_path, b"def label():\n    return 'Ready'\n", "met")
    bad_rc, bad_out, bad_receipt, bad_report = _run(tmp_path,
                                                    b"def label():\n    return 'Ready'.upper()\n",
                                                 "contradicted")
    assert met_report["criterion_reading"]["reading"] == "satisfied"
    assert bad_report["criterion_reading"]["reading"] == "violated"
    # The request's book is carried by delivery.json too, not only by run.json.
    assert met_receipt["criterion_reading"] == met_report["criterion_reading"]
    assert bad_receipt["criterion_reading"] == bad_report["criterion_reading"]
    # The frozen gate is green in both arms - this is the case that used to be invisible.
    assert met_report["gate_reading"] == bad_report["gate_reading"] == "passed"
    assert met_report["gate"]["green"] is True and bad_report["gate"]["green"] is True
    # VISIBLE: the contradicted run says so at the ordinary entry, the met run does not.
    assert PHRASE not in met_out
    assert any(line.startswith("[criterion] ") and PHRASE in line
               for line in bad_out.splitlines()), bad_out
    # THE EXIT CODES, both directions through the real entry: a met request stays 0 and a
    # contradicted one is no longer reported as a success to a shell caller.
    assert met_rc == 0
    assert bad_rc == 4
    # The receipt states the MEASURED effect, not just the rule: the met arm did not move.
    assert met_report["criterion_reading"]["exit_code_before"] == 0
    assert met_report["criterion_reading"]["exit_code_after"] == 0
    assert met_report["criterion_reading"]["moved_this_run"] is False
    assert bad_report["criterion_reading"]["exit_code_before"] == 0
    assert bad_report["criterion_reading"]["exit_code_after"] == 4
    assert bad_report["criterion_reading"]["moved_this_run"] is True
    # And the line the caller reads must agree with the code it is about to return.
    assert any("exits 4, not 0" in line for line in bad_out.splitlines()), bad_out


def _run_with_red_public_test(tmp_path: Path):
    """A third arm: the repo's OWN tests fail, so the gate is red AND a criterion is violated.

    Without this arm a change could return 4 here and nobody would notice that a genuine
    test failure had stopped being exit 1. The red public test is the only thing that makes
    the gate fail; the run's own test still contradicts the request.
    """
    repo, out = tmp_path / "redgate" / "repo", tmp_path / "redgate" / "out"
    for rel, raw in {"labels/__init__.py": b"", TARGET: BASE,
                     "tests/test_public.py":
                         b"from labels.display import label\n\n\n"
                         b"def test_label_is_a_string():\n"
                         b"    assert isinstance(label(), int)\n"}.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    fake = tmp_path / "redgate" / "fake.json"
    fake.write_text(json.dumps({"write_test": [
        {"status": "ok", "comment": "fixture", "file_path": "tests/test_self.py",
         "content": OWN_TEST},
        {"status": "ok", "comment": "fixture", "file_path": TARGET,
         "content": "def label():\n    return 'Ready'.upper()\n"},
    ]}), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HELPAGENT_", "PYTEST"))}
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).absolute().parent),
                                   "/usr/local/bin", "/usr/bin", "/bin"))
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    done = subprocess.run([sys.executable, "-B", str(ROOT / "bench" / "run_task.py"),
                           "--repo", str(repo), "--out", str(out), "--request", REQUEST,
                           "--provider", "fake", "--fake-script", str(fake),
                           "--calls", "3", "--timeout", "30"],
                          cwd=ROOT, env=env, capture_output=True, timeout=120)
    stdout = done.stdout.decode("utf-8", "replace")
    report = json.loads((out / "run.json").read_text(encoding="utf-8"))
    return done.returncode, stdout, report


def test_a_red_gate_keeps_1_and_is_not_swallowed_by_the_new_code(tmp_path):
    """The guard that makes code 4 safe: it must only ever replace 0."""
    rc, stdout, report = _run_with_red_public_test(tmp_path)
    assert report["gate"]["green"] is False
    assert report["criterion_reading"]["reading"] == "violated"
    assert rc == 1, (rc, stdout)
    assert "exits 4, not 0" not in stdout
    # And the receipt must say it did NOT move - a violated row on a red gate is not a move.
    assert report["criterion_reading"]["exit_code_before"] == 1
    assert report["criterion_reading"]["exit_code_after"] == 1
    assert report["criterion_reading"]["moved_this_run"] is False

