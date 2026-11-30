#!/usr/bin/env python3
"""State the five exit codes as measurements: run the entry, read the process's status.

The README's table says what 0, 1, 2, 3 and 4 mean, and a table cannot be checked by
reading it. This script builds seven minimal repositories in a temporary directory,
runs the real entry on each with the SCRIPTED provider, and reports the status the
operating system returned - never a constant the entry is supposed to produce. No
model, no key, no network.

Each arm is one row of that table or one of the three guards stated under it, so this
file and the table are the same claim in two forms. Exit 0 when every arm returns the
documented status; exit 1 when any arm disagrees, which is what makes a shifted
criterion check or a widened `violated` branch visible instead of silent.

The interpreter running this file is the interpreter the entry is driven with, so the
command below has one interpreter on both sides and the README's warning about two
interpreters does not apply to this check. That interpreter must still be able to see
pytest, which is what the scripted provider's own self-test is run with:

    uv run python bench/exit_codes.py

From a clean checkout, `uv sync` first, for the same reason.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRY = HERE / "run_task.py"
REQUEST = "Update labels/display.py so label() returns 'Ready' with this exact case."

TARGET = "labels/display.py"
BASE = "def label():\n    return 'draft'\n"
MET = "def label():\n    return 'Ready'\n"
CONTRADICTED = "def label():\n    return 'Ready'.upper()\n"

PUBLIC_OK = ("from labels.display import label\n\n\n"
             "def test_label_is_a_string():\n    assert isinstance(label(), str)\n")
PUBLIC_RED = ("from labels.display import label\n\n\n"
              "def test_label_is_a_string():\n    assert isinstance(label(), bytes)\n")
OWN_TEST = ("from labels.display import label\n\n\n"
            "def test_ac1_preserves_the_requested_case():\n    assert label() == 'Ready'\n")


@dataclass(frozen=True)
class Arm:
    """One row of the README's table, and everything needed to provoke it."""

    name: str
    means: str
    want_exit: int
    gate_reading: str | None = None
    criterion_reading: str | None = None
    #: files placed in the repository on top of the standard three
    files: tuple[tuple[str, str], ...] = ()
    #: the delivered TARGET, for arms about the delivery rather than the request
    delivered: str = MET
    #: whether the scripted provider writes its own self-test
    write_own_test: bool = True
    #: whether the receipt must say the criterion reading moved the exit code
    moved: bool | None = None
    #: counts the receipt's criterion block must report, key by key
    counts: dict = field(default_factory=dict)


ARMS: tuple[Arm, ...] = (
    Arm("accepted", "the repository's tests pass and nothing observed contradicts the request",
        0, "passed", "satisfied", counts={"criteria": 1, "violated": 0}),
    Arm("contradicted", "the tests pass but the run's own ledger says a criterion was violated",
        4, "passed", "violated", delivered=CONTRADICTED, moved=True,
        counts={"criteria": 1, "violated": 1}),
    Arm("no-reading", "the gate took no reading: no expected test, so nothing says pass or fail",
        3, "not-established", files=(("tests/test_public.py", ""),)),
    Arm("invalid", "the gate was green but a later reader could not be taken",
        2, "passed", files=(("tests/conftest.py", ""),)),
    Arm("gate-red", "the repository's own tests ran and failed",
        1, "failed", files=(("tests/test_public.py", PUBLIC_RED),)),
    Arm("four-cannot-hide-one", "a red gate with a violated criterion still exits 1, not 4",
        1, "failed", "violated", files=(("tests/test_public.py", PUBLIC_RED),),
        delivered=CONTRADICTED, moved=False),
    Arm("four-needs-a-verdict", "an undecidable row never becomes `violated`: still exit 0",
        0, "passed", "not-established", write_own_test=False,
        counts={"criteria": 1, "violated": 0, "unverifiable": 1}),
)


def build(root: Path, arm: Arm) -> tuple[Path, Path]:
    """Write one minimal repository and the scripted provider's reply file."""
    repo = root / "repo"
    files = {"labels/__init__.py": "", TARGET: BASE,
             "tests/test_public.py": PUBLIC_OK, **dict(arm.files)}
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def reply(path: str, text: str) -> dict:
        return {"status": "ok", "comment": "fixture", "file_path": path, "content": text}

    writes = [reply(TARGET, arm.delivered)]
    if arm.write_own_test:
        writes.insert(0, reply("tests/test_self.py", OWN_TEST))
    script = root / "fake-script.json"
    script.write_text(json.dumps({"write_test": writes}), encoding="utf-8")
    return repo, script


def run(arm: Arm, root: Path, entry: Path) -> dict:
    """Run the entry once and return what the process and its receipt said."""
    repo, script = build(root, arm)
    out = root / "out"
    argv = [sys.executable, "-B", str(entry), "--repo", str(repo), "--out", str(out),
            "--request", REQUEST, "--provider", "fake", "--fake-script", str(script),
            "--calls", "3", "--timeout", "30"]
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HELPAGENT_", "PYTEST"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    done = subprocess.run(argv, cwd=str(entry.parent.parent), env=env,
                          capture_output=True, text=True, timeout=600)
    row: dict = {"arm": arm.name, "exit": done.returncode}
    receipt = out / "run.json"
    if receipt.is_file():
        data = json.loads(receipt.read_text(encoding="utf-8"))
        criterion = data.get("criterion_reading") or {}
        row.update(gate_reading=data.get("gate_reading"),
                   criterion_reading=criterion.get("reading"),
                   counts=criterion.get("counts") or {},
                   moved_this_run=criterion.get("moved_this_run"))
    else:
        row["stderr_tail"] = (done.stderr or "").strip().splitlines()[-1:]
    return row


def check(arm: Arm, row: dict) -> str | None:
    """Why this arm disagrees with the table, or None when it agrees."""
    if row["exit"] != arm.want_exit:
        return f"exit {row['exit']} != {arm.want_exit}"
    if arm.gate_reading and row.get("gate_reading") != arm.gate_reading:
        return f"gate_reading {row.get('gate_reading')!r} != {arm.gate_reading!r}"
    if arm.criterion_reading and row.get("criterion_reading") != arm.criterion_reading:
        return (f"criterion_reading {row.get('criterion_reading')!r} "
                f"!= {arm.criterion_reading!r}")
    if arm.moved is not None and bool(row.get("moved_this_run")) is not arm.moved:
        return f"moved_this_run {row.get('moved_this_run')!r} != {arm.moved!r}"
    for key, want in arm.counts.items():
        got = (row.get("counts") or {}).get(key)
        if got != want:
            return f"counts[{key!r}] {got!r} != {want!r}"
    return None


def preflight(entry: Path) -> str | None:
    """Why this interpreter cannot drive the entry at all, or None when it can.

    Every arm below fails identically when the entry's own imports are missing, and
    a table of seven `exit 1 / None` rows reads as broken software rather than as
    the reader's environment. One import check, before any arm runs, separates the
    two - the same distinction the entry's own exit 3 makes between "the tests failed"
    and "nothing could be read".
    """
    # The entry resolves its own package root from __file__, so exercise it the way it
    # is really run. A copy outside bench/ cannot import `bench` at all, which is why
    # mutations of the entry must stay in place rather than being moved.
    probe = subprocess.run([sys.executable, "-B", str(entry), "--help"],
                           cwd=str(entry.parent.parent), capture_output=True,
                           text=True, timeout=300)
    if probe.returncode == 0:
        return None
    tail = (probe.stderr or "").strip().splitlines()
    reason = tail[-1] if tail else f"exit {probe.returncode}"
    return (f"this interpreter cannot run the entry: {reason}\n"
            f"  interpreter: {sys.executable}\n"
            f"  start it through `uv run`, or use one that has the entry's dependencies")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--keep", action="store_true",
                        help="keep the temporary trees and print where they are")
    parser.add_argument("--entry", default=str(ENTRY),
                        help="the entry to exercise (default: next to this file)")
    args = parser.parse_args(argv)
    entry = Path(args.entry).resolve()
    if not entry.is_file():
        print(f"no entry at {entry}")
        return 1
    blocked = preflight(entry)
    if blocked:
        print(f"CANNOT RUN: {blocked}")
        print("No arm was attempted, so nothing here is a statement about the exit codes.")
        return 2

    work = Path(tempfile.mkdtemp(prefix="helpagent-exit-codes-"))
    rows, failures = [], []
    try:
        for arm in ARMS:
            root = work / arm.name
            root.mkdir(parents=True)
            row = run(arm, root, entry)
            problem = check(arm, row)
            row["agrees"] = problem is None
            if problem:
                row["disagrees_because"] = problem
                failures.append(arm.name)
            rows.append(row)
    finally:
        if args.keep:
            print(f"kept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)

    width = max(len(arm.name) for arm in ARMS)
    print(f"{'arm':<{width}}  {'exit':>4}  {'gate_reading':<15}  criterion_reading")
    for row in rows:
        print(f"{row['arm']:<{width}}  {row['exit']:>4}  "
              f"{str(row.get('gate_reading')):<15}  {row.get('criterion_reading')}")
    print()
    if failures:
        print(f"DISAGREES: {len(failures)} of {len(ARMS)} arms: {', '.join(failures)}")
        for row in rows:
            if not row["agrees"]:
                print(f"  - {row['arm']}: {row['disagrees_because']}")
                for line in row.get("stderr_tail") or []:
                    print(f"    {line}")
        return 1
    print(f"OK: all {len(ARMS)} arms returned the documented status, taken from each "
          f"process itself")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
